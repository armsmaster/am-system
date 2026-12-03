"""Журнал фоновых задач (решение 179): когда задача работала, чем кончилось, сколько сделано.

Фоновые задачи сервисов — загрузки, опросы, сверки, пересчёты — работают без человека.
Чтобы было видно, идут ли они и где ошибаются, каждая пишет:

- запуски — в таблицу ``job_run`` схемы своего сервиса: начало, конец, итог, счётчики,
  что сделано словами, ошибки;
- проверки «есть ли работа» — в ``job_check``: одна строка на задачу со временем последней
  проверки. Так видно, что задача жива, даже когда работы нет.

Запуск, в котором задача ничего не сделала, не записывается (``quiet``): иначе журнал
заполнили бы проверки «работы нет» каждые 5 минут. Исключение — первый такой запуск после
сорвавшегося: шаг задачи упал целиком (нет связи, нет базы) или оборвался при остановке
сервиса. По нему видно, что задача снова работает (решение 181). Ошибки по отдельным
бумагам так не «снимаются»: их проверит следующий запуск с работой. Запуски старше 30 дней
удаляются.

Администратор смотрит журнал в разделе «Фоновые задачи»: ``GET /jobs`` — задачи сервиса
с последним запуском, ``GET /jobs/runs`` — запуски с фильтрами.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from types import TracebackType
from typing import Annotated, NamedTuple, Self

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    Identity,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    and_,
    case,
    delete,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.elements import ColumnElement

from am_common.app import DbSession
from am_common.auth import Principal, Role, require_any_role
from am_common.clock import moscow_now
from am_common.db import Database

logger = logging.getLogger(__name__)

# Запуски хранятся месяц: этого хватает, чтобы разобрать сбой, и журнал не растёт.
KEEP = timedelta(days=30)
# Старые запуски удаляем не чаще раза в час на экземпляр сервиса.
CLEANUP_EVERY = timedelta(hours=1)
# Отметку «задача жива» пишем не чаще: задачи, которые проверяют работу каждые
# несколько секунд, не должны писать в базу так же часто.
CHECK_EVERY = timedelta(seconds=30)
# Задача не отвечает, если не отмечалась дольше трёх своих проверок: экземпляр
# остановлен или цикл задачи завис.
SILENT_AFTER_CHECKS = 3
# Запуск, который «идёт» дольше часа, оборвался вместе с экземпляром сервиса.
STUCK_AFTER = timedelta(hours=1)
# Текст ошибок — не длиннее: остальное есть в логах сервиса.
MAX_ERROR = 4000
# Итог словами у запуска без работы, который записан, потому что прошлый сорвался.
RECOVERED = "работы не было, ошибок нет"


class JobStatus(StrEnum):
    RUNNING = "running"  # идёт
    OK = "ok"  # без ошибок
    PARTIAL = "partial"  # что-то сделано, по части — ошибки
    FAILED = "failed"  # ничего не сделано из-за ошибок
    INTERRUPTED = "interrupted"  # оборвался: экземпляр остановили посередине


def broke(status: str | None, failed: int) -> bool:
    """Запуск сорвался целиком: шаг задачи упал с исключением (решение 181).

    Это «ошибка» без счётчика ошибок: по счётчику «ошибка» — только когда все части
    работы не удались (``failed`` без ``done``), а такие ошибки проверит следующая работа.
    """
    return status == JobStatus.FAILED and failed == 0


class JobTables(NamedTuple):
    run: Table
    check: Table


def job_tables(metadata: MetaData) -> JobTables:
    """Таблицы журнала в схеме сервиса. Создаёт их миграция сервиса: ``create_job_tables``."""
    run = Table(
        "job_run",
        metadata,
        Column("id", BigInteger, Identity(), primary_key=True),
        Column("job", Text, nullable=False),
        Column("started_at", DateTime(timezone=True), nullable=False),
        Column("finished_at", DateTime(timezone=True)),
        Column("status", Text, nullable=False),
        Column("done", Integer, nullable=False, server_default="0"),
        Column("failed", Integer, nullable=False, server_default="0"),
        Column("note", Text),
        Column("error", Text),
        Index("job_run_started", "started_at"),
        Index("job_run_job", "job", "started_at"),
    )
    check = Table(
        "job_check",
        metadata,
        Column("job", Text, primary_key=True),
        Column("checked_at", DateTime(timezone=True), nullable=False),
    )
    return JobTables(run, check)


def create_job_tables() -> None:
    """Таблицы журнала — для миграции сервиса (``upgrade``), те же, что в ``job_tables``."""
    from alembic import op  # noqa: PLC0415 — нужен только миграциям

    metadata = MetaData()
    job_tables(metadata)
    # Соединение миграции: таблицы и индексы — в схеме сервиса, в её транзакции.
    metadata.create_all(op.get_bind())


def every(seconds: float) -> str:
    """Расписание словами для журнала: «каждые 2 сек», «каждые 15 мин», «каждый час»."""
    minute = 60
    if seconds < minute:
        return f"каждые {max(1, round(seconds))} сек"
    minutes = round(seconds / minute)
    if minutes == 1:
        return "каждую минуту"
    if minutes == minute:
        return "каждый час"
    if minutes % minute == 0:
        return f"каждые {minutes // minute} ч"
    return f"каждые {minutes} мин"


@dataclass(frozen=True, slots=True)
class Job:
    """Фоновая задача сервиса: как её показывать в журнале."""

    id: str
    title: str  # что делает — словами, для журнала
    schedule: str  # когда работает
    measure: str  # что считает «сделано»: «новые бары», «бумаги»
    check_seconds: float  # как часто проверяет, есть ли работа

    def silent(self, checked_at: datetime | None, last: RunOut | None, now: datetime) -> bool:
        """Задача не отвечает: давно не проверяла работу и сейчас не работает.

        Долгий запуск (загрузка истории, пересчёт многих фондов) проверки не делает —
        пока он идёт, задача отвечает.
        """
        if last is not None and last.status is JobStatus.RUNNING:
            return False
        if checked_at is None:
            return True
        every = max(timedelta(seconds=self.check_seconds), CHECK_EVERY)
        return now - checked_at > every * SILENT_AFTER_CHECKS


class JobLog:
    """Запись запусков и проверок задач сервиса в его журнал."""

    def __init__(
        self,
        database: Database,
        tables: JobTables,
        *,
        clock: Callable[[], datetime] = moscow_now,
        keep: timedelta = KEEP,
    ) -> None:
        self._database = database
        self._tables = tables
        self._clock = clock
        self._keep = keep
        self._cleaned: datetime | None = None
        self._checked: dict[str, datetime] = {}
        # Сорвался ли последний записанный запуск задачи; из базы читается один раз.
        self._broken: dict[str, bool] = {}

    async def checked(self, job: str) -> None:
        """Задача проверила, есть ли работа: она жива, даже если работы нет."""
        now = self._clock()
        last = self._checked.get(job)
        if last is not None and now - last < CHECK_EVERY:
            return
        self._checked[job] = now
        statement = pg_insert(self._tables.check).values(job=job, checked_at=now)
        try:
            async with self._database.session() as session, session.begin():
                await session.execute(
                    statement.on_conflict_do_update(
                        index_elements=[self._tables.check.c.job], set_={"checked_at": now}
                    )
                )
        except (SQLAlchemyError, OSError) as exc:
            logger.warning("job %s check not recorded: %s", job, exc)

    def run(self, job: str, *, quiet: bool = False) -> JobRun:
        """Запуск задачи: ``async with log.run("iss_candles") as run: …``.

        С ``quiet`` запуск попадёт в журнал, только если задача начала работу
        (``await run.begin()``), что-то сделала или упала.
        """
        return JobRun(self, job, quiet=quiet)

    async def attempt(
        self,
        job: str,
        work: Callable[[Tally], Awaitable[object]],
        *,
        retry_on: tuple[type[Exception], ...],
    ) -> None:
        """Один шаг цикла задачи: отметка «жива», тихий запуск в журнале, работа.

        Ошибка из ``retry_on`` — в журнал и в лог, задача повторит на следующем шаге;
        другие ошибки останавливают задачу — их покажет ``/ready``.
        """
        await self.checked(job)
        try:
            async with self.run(job, quiet=True) as run:
                await work(run)
        except retry_on as exc:
            logger.warning("job %s failed, will retry: %s", job, exc)

    async def broken(self, job: str) -> bool:
        """Последний записанный запуск задачи сорвался или оборвался (решение 181).

        Тогда и запуск без работы попадёт в журнал: карточка задачи перестанет показывать
        давний сбой как текущее состояние. После перезапуска сервиса узнаём это из базы.
        """
        if job not in self._broken:
            statement = (
                select(self._tables.run.c.status, self._tables.run.c.failed)
                .where(self._tables.run.c.job == job)
                .order_by(self._tables.run.c.started_at.desc())
                .limit(1)
            )
            try:
                async with self._database.session() as session:
                    last = (await session.execute(statement)).first()
            except (SQLAlchemyError, OSError) as exc:
                logger.warning("job %s last run not read: %s", job, exc)
                return False
            # «Идёт» в базе, когда этот экземпляр задачу ещё не записывал, — запуск прежнего
            # экземпляра, остановленного посередине: он покажется оборванным.
            self._broken[job] = last is not None and (
                last.status == JobStatus.RUNNING or broke(last.status, last.failed)
            )
        return self._broken[job]

    async def _insert(self, values: dict[str, object]) -> int:
        async with self._database.session() as session, session.begin():
            result = await session.execute(
                insert(self._tables.run).values(**values).returning(self._tables.run.c.id)
            )
            return int(result.scalar_one())

    async def _finish(self, run_id: int, values: dict[str, object]) -> None:
        now = self._clock()
        async with self._database.session() as session, session.begin():
            await session.execute(
                update(self._tables.run).where(self._tables.run.c.id == run_id).values(**values)
            )
            if self._cleaned is None or now - self._cleaned >= CLEANUP_EVERY:
                await session.execute(
                    delete(self._tables.run).where(self._tables.run.c.started_at < now - self._keep)
                )
                self._cleaned = now


class Tally:
    """Итог работы задачи: счётчики, итог словами, ошибки по частям работы.

    Функции задач заполняют его одинаково — в журнале (``JobRun``) или без него:
    в тестах и командах итог просто остаётся в памяти.
    """

    def __init__(self) -> None:
        self.done = 0
        self.failed = 0
        self.note: str | None = None
        self.errors: list[str] = []

    async def begin(self) -> None:
        """Работа началась. Без журнала отмечать это некуда."""

    def add(self, done: int = 0, failed: int = 0) -> None:
        self.done += done
        self.failed += failed

    def error(self, text: str) -> None:
        """Ошибка по части работы: по одной бумаге, по одному фонду."""
        self.errors.append(text)


class JobRun(Tally):
    """Один запуск задачи в журнале."""

    def __init__(self, log: JobLog, job: str, *, quiet: bool) -> None:
        super().__init__()
        self._log = log
        self._job = job
        self._quiet = quiet
        self._id: int | None = None
        self._started = log._clock()

    async def __aenter__(self) -> Self:
        self._started = self._log._clock()
        if not self._quiet:
            await self.begin()
        return self

    async def begin(self) -> None:
        """Работа началась: запуск виден в журнале как «идёт»."""
        if self._id is not None:
            return
        try:
            self._id = await self._log._insert(
                {"job": self._job, "started_at": self._started, "status": JobStatus.RUNNING}
            )
        except (SQLAlchemyError, OSError) as exc:
            logger.warning("job %s start not recorded: %s", self._job, exc)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc is not None and not isinstance(exc, Exception):
            # Остановка сервиса: запуск останется «идёт» и покажется оборванным.
            return
        if exc is not None:
            self.errors.append(f"{type(exc).__name__}: {exc}")
        if self._id is None and self._quiet and not (self.done or self.failed or self.errors):
            if not await self._log.broken(self._job):
                return
            self.note = self.note or RECOVERED
        status = (
            JobStatus.FAILED
            if exc is not None or (self.failed and not self.done)
            else JobStatus.PARTIAL
            if self.failed or self.errors
            else JobStatus.OK
        )
        values: dict[str, object] = {
            "finished_at": self._log._clock(),
            "status": status,
            "done": self.done,
            "failed": self.failed,
            "note": self.note,
            "error": "\n".join(self.errors)[:MAX_ERROR] or None,
        }
        try:
            if self._id is None:
                await self._log._insert({"job": self._job, "started_at": self._started, **values})
            else:
                await self._log._finish(self._id, values)
        except (SQLAlchemyError, OSError) as log_error:
            logger.warning("job %s result not recorded: %s", self._job, log_error)
            return
        self._log._broken[self._job] = broke(status, self.failed)


class RunOut(BaseModel):
    id: int
    job: str
    started_at: datetime
    finished_at: datetime | None
    status: JobStatus
    done: int
    failed: int
    note: str | None
    error: str | None


class RunsOut(BaseModel):
    items: list[RunOut]
    # Сколько запусков с каждым итогом за период — без фильтра по итогу.
    counts: dict[JobStatus, int]
    # Запусков больше, чем отдано: сузьте период или задачи.
    more: bool


class DayOut(BaseModel):
    """Запуски за последние сутки по итогам."""

    ok: int
    partial: int
    failed: int


class JobOut(BaseModel):
    id: str
    title: str
    schedule: str
    measure: str
    checked_at: datetime | None
    # Давно не проверяла, есть ли работа, и сейчас не работает: экземпляр остановлен.
    silent: bool
    last: RunOut | None
    last_ok_at: datetime | None
    day: DayOut


Admin = Annotated[Principal, Depends(require_any_role(Role.ADMIN))]


def jobs_router(
    tables: JobTables, catalog: Sequence[Job], *, clock: Callable[[], datetime] = moscow_now
) -> APIRouter:
    """``GET /jobs`` и ``GET /jobs/runs`` — журнал задач сервиса; видит только администратор."""
    router = APIRouter(tags=["jobs"])
    run, check = tables

    def out(row: object, now: datetime) -> RunOut:
        found = RunOut.model_validate(row, from_attributes=True)
        if found.status is JobStatus.RUNNING and now - found.started_at > STUCK_AFTER:
            return found.model_copy(update={"status": JobStatus.INTERRUPTED})
        return found

    @router.get("/jobs", response_model=list[JobOut])
    async def jobs(_admin: Admin, session: DbSession) -> list[JobOut]:
        now = clock()
        checks = {r.job: r.checked_at for r in await session.execute(select(check))}
        latest = (
            select(run).ext(distinct_on(run.c.job)).order_by(run.c.job, run.c.started_at.desc())
        )
        last = {r.job: out(r, now) for r in await session.execute(latest)}
        ok = {
            r.job: r.at
            for r in await session.execute(
                select(run.c.job, func.max(run.c.started_at).label("at"))
                .where(run.c.status == JobStatus.OK)
                .group_by(run.c.job)
            )
        }
        counts: dict[tuple[str, str], int] = {
            (r.job, r.status): r.runs
            for r in await session.execute(
                select(run.c.job, run.c.status, func.count().label("runs"))
                .where(run.c.started_at >= now - timedelta(days=1))
                .group_by(run.c.job, run.c.status)
            )
        }
        return [
            JobOut(
                id=job.id,
                title=job.title,
                schedule=job.schedule,
                measure=job.measure,
                checked_at=checks.get(job.id),
                silent=job.silent(checks.get(job.id), last.get(job.id), now),
                last=last.get(job.id),
                last_ok_at=ok.get(job.id),
                day=DayOut(
                    ok=counts.get((job.id, JobStatus.OK), 0),
                    partial=counts.get((job.id, JobStatus.PARTIAL), 0),
                    failed=counts.get((job.id, JobStatus.FAILED), 0),
                ),
            )
            for job in catalog
        ]

    @router.get("/jobs/runs", response_model=RunsOut)
    async def runs(
        _admin: Admin,
        session: DbSession,
        *,
        job: Annotated[list[str] | None, Query()] = None,
        status: Annotated[list[JobStatus] | None, Query()] = None,
        since: datetime | None = None,
        till: datetime | None = None,
        limit: Annotated[int, Query(ge=1, le=1000)] = 300,
    ) -> RunsOut:
        """Запуски новыми сверху; ``since``/``till`` — по началу запуска. Счётчики по итогам —
        за тот же период и задачи, без фильтра по итогу: для переключателей итога."""
        now = clock()
        stuck = now - STUCK_AFTER
        state = case(
            (
                and_(run.c.status == JobStatus.RUNNING, run.c.started_at < stuck),
                JobStatus.INTERRUPTED.value,
            ),
            else_=run.c.status,
        )
        scope: list[ColumnElement[bool]] = []
        if job:
            scope.append(run.c.job.in_(job))
        if since is not None:
            scope.append(run.c.started_at >= since)
        if till is not None:
            scope.append(run.c.started_at < till)
        counts = {
            r.state: r.runs
            for r in await session.execute(
                select(state.label("state"), func.count().label("runs"))
                .where(*scope)
                .group_by(state)
            )
        }
        statement = select(run).where(*scope)
        if status:
            statement = statement.where(state.in_([s.value for s in status]))
        rows = list(
            await session.execute(
                statement.order_by(run.c.started_at.desc(), run.c.id.desc()).limit(limit + 1)
            )
        )
        return RunsOut(
            items=[out(r, now) for r in rows[:limit]],
            counts={JobStatus(k): v for k, v in counts.items()},
            more=len(rows) > limit,
        )

    return router
