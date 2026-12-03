"""Журнал фоновых задач (решение 179) — с настоящим PostgreSQL."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Connection, MetaData, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from am_common.app import create_app
from am_common.clock import MOSCOW
from am_common.db import Database
from am_common.jobs import (
    CLEANUP_EVERY,
    RECOVERED,
    Job,
    JobLog,
    JobTables,
    Tally,
    create_job_tables,
    every,
    job_tables,
    jobs_router,
)
from am_common.migrations import schema_diff
from am_common.settings import ServiceSettings
from am_common.testing import TokenFactory

type SettingsFactory = Callable[..., ServiceSettings]

pytestmark = pytest.mark.integration

START = datetime(2026, 12, 3, 9, 0, tzinfo=MOSCOW)
CATALOG = [
    Job("iss_candles", "Бары ISS", "каждые 15 минут", "новые бары", 60),
    Job("iss_history", "Итоги дня ISS", "утром", "бумаги", 300),
    Job("refdata_sync", "Сверка справочника", "раз в день", "бумаги", 5),
]


class Clock:
    """Часы, которые двигает тест."""

    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def tick(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
async def database(postgres_url: str, schema: str) -> AsyncIterator[Database]:
    db = Database(postgres_url, schema)
    yield db
    await db.dispose()


@pytest.fixture
async def tables(database: Database) -> JobTables:
    metadata = MetaData()
    found = job_tables(metadata)
    async with database.engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
    return found


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def log(database: Database, tables: JobTables, clock: Clock) -> JobLog:
    return JobLog(database, tables, clock=clock)


async def runs(database: Database, tables: JobTables) -> list[dict[str, Any]]:
    async with database.session() as session:
        rows = await session.execute(select(tables.run).order_by(tables.run.c.id))
    return [
        {k: v for k, v in row._asdict().items() if k not in {"id", "job"}}
        | {"job": row.job, "started": row.started_at.astimezone(MOSCOW).time().isoformat()}
        for row in rows
    ]


def brief(found: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [(r["job"], r["status"], r["done"], r["failed"], r["note"], r["error"]) for r in found]


async def test_run_is_visible_while_it_works_and_keeps_the_result(
    log: JobLog, database: Database, tables: JobTables, clock: Clock
) -> None:
    async with log.run("iss_candles") as run:
        [running] = await runs(database, tables)
        assert (running["status"], running["finished_at"]) == ("running", None)
        clock.tick(seconds=40)
        run.add(done=12)
        run.add(done=3)
        run.note = "бары: 15 новых по 6 бумагам"

    [finished] = await runs(database, tables)
    assert brief([finished]) == [("iss_candles", "ok", 15, 0, "бары: 15 новых по 6 бумагам", None)]
    assert finished["finished_at"] - finished["started_at"] == timedelta(seconds=40)


async def test_quiet_run_is_recorded_only_when_there_was_work(
    log: JobLog, database: Database, tables: JobTables, clock: Clock
) -> None:
    async with log.run("iss_history", quiet=True):
        pass
    assert await runs(database, tables) == []

    # Работа началась — запуск виден как «идёт»; повторное начало ничего не добавляет.
    async with log.run("iss_history", quiet=True) as run:
        await run.begin()
        await run.begin()
        assert brief(await runs(database, tables)) == [("iss_history", "running", 0, 0, None, None)]
        run.add(done=2)
    # Сделал что-то, не объявив начала, — запись появляется в конце, со временем начала.
    clock.tick(minutes=5)
    async with log.run("iss_history", quiet=True) as run:
        clock.tick(seconds=3)
        run.add(done=1)

    found = await runs(database, tables)
    assert brief(found) == [
        ("iss_history", "ok", 2, 0, None, None),
        ("iss_history", "ok", 1, 0, None, None),
    ]
    assert found[1]["started"] == "09:05:00"


async def test_first_quiet_run_after_a_broken_one_shows_the_job_works_again(
    database: Database, tables: JobTables, clock: Clock
) -> None:
    """Решение 181: шаг задачи упал целиком — первый запуск без работы после него
    записывается, и карточка задачи не держит давний сбой как текущее состояние. Ошибки по
    отдельным бумагам так не снимаются: их проверит следующий запуск с работой."""
    log = JobLog(database, tables, clock=clock)

    async def nothing(run: Tally) -> None:
        run.add()

    async def noted(run: Tally) -> None:
        run.note = "бумаг в справочнике: 120"

    async def broken(run: Tally) -> None:
        raise OSError("All connection attempts failed")

    async def partly(run: Tally) -> None:
        run.add(done=3, failed=1)

    async def all_failed(run: Tally) -> None:
        run.add(failed=2)

    await log.attempt("instruments", broken, retry_on=(OSError,))
    clock.tick(minutes=1)
    await log.attempt("instruments", noted, retry_on=(OSError,))
    clock.tick(minutes=1)
    await log.attempt("instruments", nothing, retry_on=(OSError,))
    await log.attempt("iss_candles", partly, retry_on=(OSError,))
    await log.attempt("iss_candles", nothing, retry_on=(OSError,))
    await log.attempt("iss_history", all_failed, retry_on=(OSError,))
    await log.attempt("iss_history", nothing, retry_on=(OSError,))

    assert brief(await runs(database, tables)) == [
        ("instruments", "failed", 0, 0, None, "OSError: All connection attempts failed"),
        ("instruments", "ok", 0, 0, "бумаг в справочнике: 120", None),
        ("iss_candles", "partial", 3, 1, None, None),
        ("iss_history", "failed", 0, 2, None, None),
    ]


async def test_after_a_restart_the_last_breakdown_is_read_from_the_journal(
    database: Database, tables: JobTables, clock: Clock
) -> None:
    """Решение 181: новый экземпляр сервиса узнаёт из журнала, что прошлый запуск сорвался
    или оборвался при остановке, — и тоже записывает первый запуск без работы."""
    before = JobLog(database, tables, clock=clock)
    with pytest.raises(OSError, match="нет связи"):
        async with before.run("instruments"):
            raise OSError("нет связи")
    with pytest.raises(asyncio.CancelledError):
        async with before.run("iss_history"):
            raise asyncio.CancelledError
    async with before.run("iss_candles") as run:
        run.add(failed=1)

    clock.tick(minutes=5)
    after = JobLog(database, tables, clock=clock)
    for job in ("instruments", "iss_history", "iss_candles", "refdata_sync"):
        async with after.run(job, quiet=True):
            pass

    assert brief(await runs(database, tables)) == [
        ("instruments", "failed", 0, 0, None, "OSError: нет связи"),
        ("iss_history", "running", 0, 0, None, None),
        ("iss_candles", "failed", 0, 1, None, None),
        ("instruments", "ok", 0, 0, RECOVERED, None),
        ("iss_history", "ok", 0, 0, RECOVERED, None),
    ]


async def test_errors_decide_the_status(log: JobLog, database: Database, tables: JobTables) -> None:
    async with log.run("iss_candles") as run:
        run.add(done=5, failed=1)
        run.error("LQDT: ISS не ответил")
    async with log.run("iss_candles") as run:
        run.add(failed=2)
    async with log.run("iss_candles", quiet=True) as run:
        run.error("предупреждение без счётчиков")
    with pytest.raises(RuntimeError, match="нет связи"):
        async with log.run("iss_candles", quiet=True) as run:
            raise RuntimeError("нет связи")

    assert brief(await runs(database, tables)) == [
        ("iss_candles", "partial", 5, 1, None, "LQDT: ISS не ответил"),
        ("iss_candles", "failed", 0, 2, None, None),
        ("iss_candles", "partial", 0, 0, None, "предупреждение без счётчиков"),
        ("iss_candles", "failed", 0, 0, None, "RuntimeError: нет связи"),
    ]


async def test_a_stopped_service_leaves_the_run_running(
    log: JobLog, database: Database, tables: JobTables
) -> None:
    with pytest.raises(asyncio.CancelledError):
        async with log.run("iss_candles"):
            raise asyncio.CancelledError

    assert brief(await runs(database, tables)) == [("iss_candles", "running", 0, 0, None, None)]


async def test_old_runs_are_removed_once_an_hour(
    database: Database, tables: JobTables, clock: Clock
) -> None:
    log = JobLog(database, tables, clock=clock, keep=timedelta(minutes=30))
    async with log.run("a"):
        pass  # первая уборка — сразу, удалять нечего
    clock.tick(minutes=40)
    async with log.run("b"):
        pass  # «a» уже старше 30 минут, но с уборки не прошёл час — ждём
    assert [r["job"] for r in await runs(database, tables)] == ["a", "b"]

    clock.tick(seconds=CLEANUP_EVERY.total_seconds() - 40 * 60)
    async with log.run("c"):
        pass
    assert [r["job"] for r in await runs(database, tables)] == ["b", "c"]


async def test_attempt_marks_the_check_and_survives_expected_errors(
    log: JobLog, database: Database, tables: JobTables, caplog: pytest.LogCaptureFixture
) -> None:
    async def nothing(run: Tally) -> None:
        run.add()  # работы нет — запуска в журнале нет, только отметка проверки

    async def some(run: Tally) -> None:
        run.add(done=2)

    async def broken(run: Tally) -> None:
        raise OSError("нет связи")

    async def bug(run: Tally) -> None:
        raise ValueError("ошибка в коде")

    await log.attempt("iss_history", nothing, retry_on=(OSError,))
    await log.attempt("iss_history", some, retry_on=(OSError,))
    await log.attempt("iss_history", broken, retry_on=(OSError,))
    with pytest.raises(ValueError, match="ошибка в коде"):
        await log.attempt("iss_history", bug, retry_on=(OSError,))

    assert [r[1:3] for r in brief(await runs(database, tables))] == [
        ("ok", 2),
        ("failed", 0),
        ("failed", 0),
    ]
    assert "job iss_history failed, will retry: нет связи" in caplog.text
    async with database.session() as session:
        assert [r.job for r in await session.execute(select(tables.check))] == ["iss_history"]


async def test_tally_without_journal_keeps_the_result_in_memory() -> None:
    tally = Tally()
    await tally.begin()
    tally.add(done=3, failed=1)
    tally.error("LQDT: 404")

    assert (tally.done, tally.failed, tally.errors) == (3, 1, ["LQDT: 404"])


def test_schedule_in_words() -> None:
    assert [every(s) for s in (0.5, 2, 60, 300, 900, 3600, 7200)] == [
        "каждые 1 сек",
        "каждые 2 сек",
        "каждую минуту",
        "каждые 5 мин",
        "каждые 15 мин",
        "каждый час",
        "каждые 2 ч",
    ]


async def test_check_keeps_the_last_time(
    log: JobLog, database: Database, tables: JobTables, clock: Clock
) -> None:
    await log.checked("iss_candles")
    clock.tick(minutes=1)
    await log.checked("iss_candles")
    written = clock.now
    clock.tick(seconds=10)
    await log.checked("iss_candles")  # 10 секунд назад уже отмечено — в базу не пишем
    async with database.session() as session:
        rows = (await session.execute(select(tables.check))).all()
    assert [(r.job, r.checked_at) for r in rows] == [("iss_candles", written)]


async def test_journal_trouble_does_not_stop_the_job(tables: JobTables, clock: Clock) -> None:
    broken = Database("postgresql+asyncpg://nobody:wrong@127.0.0.1:1/none", "public")
    log = JobLog(broken, tables, clock=clock)
    try:
        await log.checked("iss_candles")
        async with log.run("iss_candles") as run:
            run.add(done=1)
        async with log.run("iss_candles", quiet=True) as run:
            run.add(done=1)
        # Прошлый запуск из журнала не прочитать — запуск без работы просто не пишем.
        async with log.run("iss_history", quiet=True):
            pass
        assert not await log.broken("iss_history")
    finally:
        await broken.dispose()


async def test_migration_creates_the_same_tables(postgres_url: str, schema: str) -> None:
    engine = create_async_engine(postgres_url)

    def migrate(connection: Connection) -> None:
        connection.execute(text(f'SET search_path TO "{schema}"'))
        with Operations.context(MigrationContext.configure(connection)):
            create_job_tables()

    async with engine.begin() as connection:
        await connection.run_sync(migrate)
    await engine.dispose()
    metadata = MetaData()
    job_tables(metadata)
    assert await schema_diff(postgres_url, schema, metadata) == []


# --- API для администратора -------------------------------------------------------


@pytest.fixture
def api(
    *,
    postgres_url: str,
    schema: str,
    tables: JobTables,
    clock: Clock,
    tokens: TokenFactory,
    make_settings: SettingsFactory,
) -> Iterator[Callable[..., Any]]:
    settings = make_settings(database_url=SecretStr(postgres_url), database_schema=schema)
    app = create_app(
        settings,
        routers=[jobs_router(tables, CATALOG, clock=clock)],
        http_transport=tokens.transport(),
    )
    admin = {"Authorization": f"Bearer {tokens.issue(roles=['admin'])}"}

    with TestClient(app) as client:

        def get(path: str, headers: dict[str, str] = admin, **params: Any) -> Any:
            response = client.get(path, params=params, headers=headers)
            return response.json() if response.status_code == 200 else response.status_code

        yield get


async def filled(log: JobLog, clock: Clock) -> None:
    """Сутки работы: запуски со всеми итогами, один оборвался."""
    async with log.run("iss_candles") as run:
        run.add(done=4)
    clock.tick(minutes=15)
    async with log.run("iss_candles") as run:
        run.add(done=3, failed=1)
        run.error("LQDT: 404")
    clock.tick(minutes=15)
    async with log.run("iss_history") as run:
        run.add(failed=6)
    clock.tick(minutes=15)
    with pytest.raises(asyncio.CancelledError):
        async with log.run("iss_candles"):
            raise asyncio.CancelledError
    await log.checked("iss_candles")


async def test_jobs_show_the_last_run_and_a_day_of_results(
    api: Callable[..., Any], log: JobLog, clock: Clock
) -> None:
    await filled(log, clock)
    clock.tick(minutes=10)
    await log.checked("refdata_sync")

    jobs = api("/jobs")

    assert [j["id"] for j in jobs] == ["iss_candles", "iss_history", "refdata_sync"]
    candles, history, refdata = jobs
    assert (candles["title"], candles["schedule"], candles["measure"]) == (
        "Бары ISS",
        "каждые 15 минут",
        "новые бары",
    )
    assert candles["last"]["status"] == "running"
    assert datetime.fromisoformat(candles["checked_at"]) == START + timedelta(minutes=45)
    assert datetime.fromisoformat(candles["last_ok_at"]) == START
    assert candles["day"] == {"ok": 1, "partial": 1, "failed": 0}
    assert (history["last"]["status"], history["last_ok_at"], history["day"]["failed"]) == (
        "failed",
        None,
        1,
    )
    assert (refdata["last"], refdata["day"]) == (None, {"ok": 0, "partial": 0, "failed": 0})
    # Не отвечает задача, которая не проверяла работу дольше трёх своих проверок (но не
    # чаще отметок — раз в 30 секунд): запуск идёт — отвечает, отметок нет — не отвечает.
    assert [j["silent"] for j in jobs] == [False, True, False]
    clock.tick(seconds=89)
    assert api("/jobs")[2]["silent"] is False
    clock.tick(seconds=2)
    assert api("/jobs")[2]["silent"] is True

    # Через час оборванный запуск больше не «идёт» — и задача, которая с тех пор не
    # проверяла работу, не отвечает.
    clock.tick(hours=1)
    assert [(j["last"] or {}).get("status") for j in api("/jobs")] == [
        "interrupted",
        "failed",
        None,
    ]
    assert api("/jobs")[0]["silent"] is True


async def test_runs_are_filtered_by_job_status_and_period(
    api: Callable[..., Any], log: JobLog, clock: Clock
) -> None:
    await filled(log, clock)
    clock.tick(hours=2)

    every = api("/jobs/runs")
    assert [(r["job"], r["status"]) for r in every["items"]] == [
        ("iss_candles", "interrupted"),
        ("iss_history", "failed"),
        ("iss_candles", "partial"),
        ("iss_candles", "ok"),
    ]
    assert every["counts"] == {"interrupted": 1, "failed": 1, "partial": 1, "ok": 1}
    assert every["more"] is False
    assert every["items"][2]["error"] == "LQDT: 404"

    candles = api("/jobs/runs", job=["iss_candles"], status=["ok", "interrupted"])
    assert [r["status"] for r in candles["items"]] == ["interrupted", "ok"]
    # Счётчики — по задаче и периоду, без фильтра по итогу.
    assert candles["counts"] == {"interrupted": 1, "partial": 1, "ok": 1}

    middle = api(
        "/jobs/runs",
        since=(START + timedelta(minutes=10)).isoformat(),
        till=(START + timedelta(minutes=40)).isoformat(),
    )
    assert [r["status"] for r in middle["items"]] == ["failed", "partial"]

    page = api("/jobs/runs", limit=2)
    assert (len(page["items"]), page["more"]) == (2, True)


def test_journal_is_for_the_administrator(api: Callable[..., Any], tokens: TokenFactory) -> None:
    trader = {"Authorization": f"Bearer {tokens.issue(roles=['trading'])}"}

    assert api("/jobs", headers=trader) == 403
    assert api("/jobs/runs", headers=trader) == 403
