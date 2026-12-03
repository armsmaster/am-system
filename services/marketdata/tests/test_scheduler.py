"""Фоновые задачи: список бумаг, история ISS, данные дня ISS — и что из этого видно в API."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from am_common.app import Resources
from am_common.clock import MOSCOW
from am_common.db import Database
from am_common.migrations import schema_diff
from am_common.testing import TokenFactory
from marketdata.commands import refresh_instruments
from marketdata.db import (
    accrued_interest,
    bar,
    candle_poll,
    face_value,
    iss_poll,
    metadata,
    outbox,
    quote,
)
from marketdata.dema import DEFAULT_HALF_LIFE, HalfLife, dema
from marketdata.dema import Bar as DemaBar
from marketdata.iss import Candle
from marketdata.prices import PriceType, Rule
from marketdata.queries import price_views
from marketdata.queries import series as chart_series
from marketdata.refdata import refdata_client
from marketdata.repository import InstrumentRecord, Repository, RuleRecord
from marketdata.scheduler import (
    candle_timeframes,
    candles_worker,
    history_target,
    history_worker,
    instruments_worker,
    intraday_worker,
    iss_client,
    live,
    load_candles_if_due,
    load_due_history,
    poll_if_due,
)
from marketdata.settings import MarketdataSettings

if TYPE_CHECKING:
    from conftest import World

pytestmark = pytest.mark.integration

OFZ = UUID("00000000-0000-0000-0000-000000026238")
LINKER = UUID("00000000-0000-0000-0000-00000010f504")
FUND = UUID("00000000-0000-0000-0000-0000000001d7")
NOW = datetime(2026, 10, 27, 11, 5, tzinfo=MOSCOW)


def at(day: int, hour: int, minute: int = 0, month: int = 10) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=MOSCOW)


async def prepared(resources: Resources) -> None:
    await refresh_instruments(resources.require_database(), refdata_client(resources))


async def count(resources: Resources, table: Any, **where: Any) -> int:
    async with resources.require_database().session() as session:
        statement = select(table)
        for name, value in where.items():
            statement = statement.where(table.c[name] == value)
        return len((await session.execute(statement)).all())


async def test_instrument_list_and_boards_come_from_refdata(resources: Resources) -> None:
    await prepared(resources)

    async with resources.require_database().session() as session:
        records = {r.secid: r for r in await Repository(session).instruments()}
    assert {s: (r.board, r.short_name) for s, r in records.items()} == {
        "LQDT": ("TQBR", "ВИМ Ликвидность"),
        "RU000A10F504": ("TQCB", "ВЭБ2Р-58"),
        "SU26238RMFS4": ("TQOB", "ОФЗ 26238"),
    }


async def test_history_target_waits_for_the_morning(
    resources: Resources, settings: MarketdataSettings
) -> None:
    refdata = refdata_client(resources)

    # Вторник утром: итоги понедельника уже есть.
    assert await history_target(refdata, settings, at(27, 7)) == date(2026, 10, 26)
    # Понедельник до 6:30: итогов пятницы ещё может не быть — берём четверг.
    assert await history_target(refdata, settings, at(26, 6)) == date(2026, 10, 22)
    # Четверг 5.11 днём: среда 4.11 — праздник, последний торговый день — 3.11.
    assert await history_target(refdata, settings, at(5, 12, month=11)) == date(2026, 11, 3)


async def test_history_is_loaded_once_per_day(resources: Resources, world: World) -> None:
    await prepared(resources)
    refdata, iss = refdata_client(resources), iss_client(resources)

    assert await load_due_history(resources, refdata, iss, NOW) == 3
    assert await load_due_history(resources, refdata, iss, NOW) == 0

    # Итоги прошлых дней меняют оценку позиций — одно событие на загрузку.
    async with resources.require_database().session() as session:
        [event] = [row.payload for row in await session.execute(select(outbox.c.payload))]
    assert (event["type"], event["actor"]["username"]) == ("prices.backfilled", "system")
    assert [i["secid"] for i in event["data"]["instruments"]] == [
        "LQDT",
        "RU000A10F504",
        "SU26238RMFS4",
    ]
    assert event["data"]["since"] == min(i["since"] for i in event["data"]["instruments"])

    assert await count(resources, quote, instrument_id=OFZ) == 5 * 3  # закрытие, VWAP, рыночная
    assert await count(resources, face_value, instrument_id=LINKER) == 116
    assert await count(resources, accrued_interest, instrument_id=FUND) == 0
    async with resources.require_database().session() as session:
        record = await Repository(session).get(OFZ)
    assert record.history_till == date(2026, 10, 26)
    assert (
        world.requests.count(
            "/iss/history/engines/stock/markets/bonds/securities/RU000A10F504.json"
        )
        == 2
    )


async def test_failed_history_is_retried_later(resources: Resources, world: World) -> None:
    await prepared(resources)
    refdata, iss = refdata_client(resources), iss_client(resources)
    world.iss_down = True

    assert await load_due_history(resources, refdata, iss, NOW) == 0

    world.iss_down = False
    assert await load_due_history(resources, refdata, iss, NOW) == 3


async def test_failed_save_releases_the_claim(
    resources: Resources, monkeypatch: pytest.MonkeyPatch
) -> None:
    await prepared(resources)
    refdata, iss = refdata_client(resources), iss_client(resources)

    async def broken(*_args: Any) -> None:
        raise SQLAlchemyError("insert failed")

    with monkeypatch.context() as patch:
        patch.setattr(Repository, "upsert_points", broken)
        assert await load_due_history(resources, refdata, iss, NOW) == 0

    # Сразу, без получасового ожидания захвата.
    assert await load_due_history(resources, refdata, iss, NOW) == 3


async def test_history_already_claimed_by_another_instance(resources: Resources) -> None:
    await prepared(resources)
    async with resources.require_database().session() as session, session.begin():
        for instrument_id in (OFZ, LINKER, FUND):
            await Repository(session).claim_history(instrument_id, NOW, timedelta(minutes=30))

    assert (
        await load_due_history(resources, refdata_client(resources), iss_client(resources), NOW)
        == 0
    )


async def test_intraday_poll_once_per_slot_during_trading(resources: Resources) -> None:
    await prepared(resources)
    refdata, iss = refdata_client(resources), iss_client(resources)

    assert await poll_if_due(resources, refdata, iss, NOW) is True
    assert await poll_if_due(resources, refdata, iss, at(27, 11, 9)) is False  # тот же слот
    # До начала торгов, после конца, в праздник — не опрашиваем.
    assert await poll_if_due(resources, refdata, iss, at(27, 6, 0)) is False
    assert await poll_if_due(resources, refdata, iss, at(27, 23, 58)) is False
    assert await poll_if_due(resources, refdata, iss, at(4, 12, month=11)) is False

    # 4 цены по двум облигациям и по паю; НКД и номинал на дату расчётов — по облигациям.
    assert await count(resources, quote) == 12
    assert await count(resources, accrued_interest, as_of=date(2026, 10, 28)) == 2
    async with resources.require_database().session() as session:
        [slot] = (await session.execute(select(iss_poll))).all()
    assert (slot.slot.astimezone(MOSCOW).time(), slot.polled, slot.failed) == (time(11, 5), 3, 0)


async def settlement_events(resources: Resources) -> list[dict[str, Any]]:
    async with resources.require_database().session() as session:
        payloads = (await session.execute(select(outbox.c.payload))).scalars().all()
    return [p["data"] for p in payloads if p["type"] == "settlement.updated"]


async def test_new_settlement_data_recalculates_today(resources: Resources) -> None:
    """Пересчёт дня мог пройти до того, как ISS опубликовал НКД и номинал на T+1:
    новые значения ставят фонды с бумагой в пересчёт с сегодня (решение 149)."""
    await prepared(resources)
    refdata, iss = refdata_client(resources), iss_client(resources)

    assert await poll_if_due(resources, refdata, iss, NOW) is True
    [first] = await settlement_events(resources)
    assert first["since"] == "2026-10-27"
    assert sorted(i["secid"] for i in first["instruments"]) == ["RU000A10F504", "SU26238RMFS4"]

    # Следующий опрос с теми же значениями — без события.
    assert await poll_if_due(resources, refdata, iss, at(27, 11, 10)) is True
    assert len(await settlement_events(resources)) == 1

    # ISS исправил НКД на дату расчётов по ОФЗ — событие только по ней.
    async with resources.require_database().session() as session, session.begin():
        await session.execute(
            update(accrued_interest)
            .where(accrued_interest.c.instrument_id == OFZ)
            .values(value=Decimal(0))
        )
    assert await poll_if_due(resources, refdata, iss, at(27, 11, 15)) is True
    *_, last = await settlement_events(resources)
    assert [i["secid"] for i in last["instruments"]] == ["SU26238RMFS4"]


async def test_failed_intraday_poll_is_recorded(resources: Resources, world: World) -> None:
    await prepared(resources)
    world.iss_down = True

    assert (
        await poll_if_due(resources, refdata_client(resources), iss_client(resources), NOW) is True
    )

    async with resources.require_database().session() as session:
        [slot] = (await session.execute(select(iss_poll))).all()
    assert (slot.polled, slot.failed) == (0, 1)


async def test_history_without_trading_is_not_announced(resources: Resources, world: World) -> None:
    await prepared(resources)
    world.iss_empty = {"LQDT", "RU000A10F504", "SU26238RMFS4"}

    refdata, iss = refdata_client(resources), iss_client(resources)

    assert await load_due_history(resources, refdata, iss, NOW) == 3
    assert await count(resources, outbox) == 0


async def test_instruments_wait_for_their_board(resources: Resources) -> None:
    """Без режима торгов ISS отдаёт строки всех режимов — такие бумаги ждут."""
    await prepared(resources)
    async with resources.require_database().session() as session, session.begin():
        await Repository(session).set_board(LINKER, None)
    refdata, iss = refdata_client(resources), iss_client(resources)

    assert await load_due_history(resources, refdata, iss, NOW) == 2
    assert await poll_if_due(resources, refdata, iss, NOW) is True
    assert await count(resources, quote, instrument_id=LINKER) == 0


async def test_a_point_twice_in_one_answer_is_stored_once(resources: Resources) -> None:
    await prepared(resources)
    point = {"instrument_id": OFZ, "as_of": date(2026, 10, 28), "source": "iss_settlement"}
    async with resources.require_database().session() as session, session.begin():
        await Repository(session).upsert_points(
            accrued_interest,
            [{**point, "value": Decimal("28.58")}, {**point, "value": Decimal("28.59")}],
        )

    async with resources.require_database().session() as session:
        points = await Repository(session).points(accrued_interest, OFZ)
    assert points == {date(2026, 10, 28): Decimal("28.59")}


async def test_nothing_to_poll_without_instruments(resources: Resources) -> None:
    assert (
        await poll_if_due(resources, refdata_client(resources), iss_client(resources), NOW) is True
    )
    assert await count(resources, quote) == 0


async def test_without_refdata_weekdays_are_trading_days(
    resources: Resources, world: World
) -> None:
    await prepared(resources)
    world.refdata_down = True

    # Справочник недоступен: 4.11 считаем рабочей средой.
    assert (
        await poll_if_due(
            resources, refdata_client(resources), iss_client(resources), at(4, 12, month=11)
        )
        is True
    )


@pytest.mark.parametrize(
    "make_worker",
    [
        instruments_worker,
        # Часы — во время торгов: в выходной опрос данных дня не идёт в БД и не падает.
        lambda s: history_worker(s, clock=lambda: NOW),
        lambda s: intraday_worker(s, clock=lambda: NOW),
        lambda s: candles_worker(s, clock=lambda: NOW),
    ],
    ids=["instruments", "history", "intraday", "candles"],
)
async def test_workers_keep_running_after_errors(
    settings: MarketdataSettings,
    caplog: pytest.LogCaptureFixture,
    make_worker: Callable[[MarketdataSettings], Any],
) -> None:
    broken = Database(
        "postgresql+asyncpg://user:secret@127.0.0.1:1/am", "marketdata", connect_timeout=0.2
    )
    quick = settings.model_copy(
        update={
            "refdata_sync_seconds": 0.05,
            "history_check_seconds": 0.05,
            "intraday_seconds": 0.05,
            "candles_seconds": 0.05,
        }
    )

    def refdata(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/token"):
            return httpx2.Response(200, json={"access_token": "t", "expires_in": 300})
        return httpx2.Response(200, json=[])

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(refdata)) as http:
        resources = Resources(settings=quick, http=http, database=broken, redis=None)
        worker = make_worker(quick)
        task = asyncio.ensure_future(worker(resources))
        await asyncio.sleep(1)

        assert not task.done()
        task.cancel()
    await broken.dispose()
    assert "will retry" in caplog.text


async def test_accrued_interest_and_face_value_on_dates(
    client: TestClient, tokens: TokenFactory, resources: Resources, world: World
) -> None:
    # История ISS загружена — как утром после фоновой задачи.
    await prepared(resources)
    await load_due_history(resources, refdata_client(resources), iss_client(resources), NOW)
    token = tokens.issue(subject="u-ops", username="ops", roles=["operations"])
    headers = {"Authorization": f"Bearer {token}"}

    def get(path: str, **params: str) -> Any:
        return client.get(path, params=params, headers=headers).json()

    # Точка ISS как есть; воскресенье — от начала купонного периода: 35,40 / 182 × 144 дня.
    assert get(f"/instruments/{OFZ}/accrued-interest", date="2026-10-26") == {
        "date": "2026-10-26",
        "value": "28.200000",
        "method": "iss",
        "note": "точка ISS",
    }
    sunday = get(f"/instruments/{OFZ}/accrued-interest", date="2026-10-25")
    assert (sunday["value"], sunday["method"]) == ("28.01", "period_start")
    # Линкер: номинал между точками растёт каждый день.
    saturday = get(f"/instruments/{LINKER}/face-value", date="2026-05-16")
    assert (saturday["value"], saturday["method"]) == ("1000.39", "geometric")
    # Отметка для оценки — номинал на дату расчётов T+1, как НКД (решение 149): в пятницу
    # 23.10 — номинал понедельника 26.10, с индексацией за выходные.
    friday, monday = (
        get(f"/instruments/{LINKER}/face-value", date=day)["value"]
        for day in ("2026-10-23", "2026-10-26")
    )
    [mark] = get(f"/instruments/{LINKER}/marks", **{"from": "2026-10-23", "till": "2026-10-23"})
    assert (mark["settle_date"], mark["face_value"]) == ("2026-10-26", monday)
    assert friday < monday
    # До выпуска номинала нет; у пая нет НКД; без справочника НКД на день без точки не досчитать.
    assert (
        get(f"/instruments/{LINKER}/face-value", date="2026-05-01")["detail"]["code"] == "not_found"
    )
    assert get(f"/instruments/{FUND}/accrued-interest", date="2026-10-25")["detail"]["code"] == (
        "not_found"
    )
    world.refdata_down = True
    assert get(f"/instruments/{OFZ}/accrued-interest", date="2026-10-24")["detail"]["code"] == (
        "refdata_unavailable"
    )


# --- бары ISS: часовые свечи и 15-минутные из минутных (решения 153–155, 178) -------


async def iss_bars(
    resources: Resources, instrument_id: UUID, timeframe: int = 60
) -> list[datetime]:
    async with resources.require_database().session() as session:
        rows = await session.execute(
            select(bar.c.start_at)
            .where(
                bar.c.instrument_id == instrument_id,
                bar.c.source == "iss",
                bar.c.timeframe == timeframe,
            )
            .order_by(bar.c.start_at)
        )
    return [row.start_at.astimezone(MOSCOW) for row in rows]


async def candle_slots(resources: Resources) -> list[tuple[time, int, int]]:
    async with resources.require_database().session() as session:
        rows = (await session.execute(select(candle_poll).order_by(candle_poll.c.slot))).all()
    return [(r.slot.astimezone(MOSCOW).time(), r.polled, r.failed) for r in rows]


def candle_requests(world: World) -> list[str]:
    return [url for url in world.iss_urls if url.split("?")[0].endswith("/candles.json")]


async def test_candles_are_loaded_once_per_slot_and_only_closed(
    resources: Resources, world: World
) -> None:
    await prepared(resources)
    refdata, iss = refdata_client(resources), iss_client(resources)

    assert await load_candles_if_due(resources, refdata, iss, NOW) is True
    assert (
        await load_candles_if_due(resources, refdata, iss, at(27, 11, 14)) is False
    )  # тот же слот

    # По новой бумаге — свечи за 30 дней: часовые и минутные. Свеча 10:00 закончится
    # в 11:00 и с задержкой ISS станет видна в 11:15 — в 11:05 её ещё нет.
    assert all("from=2026-09-27" in url for url in candle_requests(world))
    assert {url.split("interval=")[1].split("&")[0] for url in candle_requests(world)} == {
        "60",
        "1",
    }
    starts = await iss_bars(resources, OFZ)
    assert (len(starts), starts[0], starts[-1]) == (15, at(26, 7), at(27, 9))
    assert [s.time() for s in await iss_bars(resources, LINKER)] == [time(7), time(8), time(9)]
    # 15-минутные бары — из минутных свечей; бар 10:30 закрылся в 10:45 и виден с 11:00,
    # бар 10:45 — ещё нет.
    quarters = await iss_bars(resources, OFZ, 15)
    assert (len(quarters), quarters[0], quarters[-1]) == (63, at(26, 7), at(27, 10, 30))
    assert len(await iss_bars(resources, LINKER, 15)) == 15
    # Свечей пая в ответах ISS нет — ошибка учтена (часовые и минутные), остальные загружены.
    assert await candle_slots(resources) == [(time(11, 0), 96, 2)]

    # Следующий слот: свеча 10:00 и бар 10:45 закрыты, уже записанные не дублируются.
    world.iss_urls.clear()
    assert await load_candles_if_due(resources, refdata, iss, at(27, 11, 20)) is True
    assert all("from=2026-10-27" in url for url in candle_requests(world) if "LQDT" not in url)
    assert len(await iss_bars(resources, OFZ)) == 16
    assert (await iss_bars(resources, OFZ, 15))[-1] == at(27, 10, 45)
    assert (await candle_slots(resources))[-1] == (time(11, 15), 4, 2)


async def test_candles_skip_matured_bonds_and_wait_on_days_off(
    resources: Resources, world: World
) -> None:
    world.instruments[1]["maturity_date"] = "2026-10-01"  # линкер погашен
    await prepared(resources)
    refdata, iss = refdata_client(resources), iss_client(resources)

    # В субботу новые бумаги всё равно получают свечи за 30 дней; погашенные — нет.
    assert await load_candles_if_due(resources, refdata, iss, at(31, 12)) is True
    assert len(await iss_bars(resources, OFZ)) == 16
    assert len(await iss_bars(resources, OFZ, 15)) == 64
    assert await iss_bars(resources, LINKER) == []
    assert not any("RU000A10F504" in url for url in candle_requests(world))

    # Ночью после торгового дня — за последнюю вечернюю свечу.
    world.iss_urls.clear()
    assert await load_candles_if_due(resources, refdata, iss, at(31, 0, 30)) is True
    assert any("SU26238RMFS4" in url for url in candle_requests(world))

    # В выходной днём по бумагам со свечами не спрашиваем — только по тем, где их нет.
    world.iss_urls.clear()
    assert await load_candles_if_due(resources, refdata, iss, at(1, 12, month=11)) is True
    assert [url.split("/securities/")[1].split("/")[0] for url in candle_requests(world)] == [
        "LQDT",
        "LQDT",
    ]


async def test_no_candle_is_closed_early_in_the_morning(resources: Resources) -> None:
    await prepared(resources)
    refdata, iss = refdata_client(resources), iss_client(resources)

    # В 08:00 свеча линкера 07:00 ещё не видна: закроется с задержкой ISS в 08:15.
    # А 15-минутные бары 07:00–07:30 уже закрыты и видны: DEMA обновляется внутри часа.
    assert await load_candles_if_due(resources, refdata, iss, at(27, 8)) is True
    assert await iss_bars(resources, LINKER) == []
    assert [s.time() for s in await iss_bars(resources, LINKER, 15)] == [
        time(7),
        time(7, 15),
        time(7, 30),
    ]
    assert await candle_slots(resources) == [(time(8, 0), 66, 2)]


def dema_rule(timeframe: int | None, valid_from: datetime) -> RuleRecord:
    """Правило VWAP → DEMA по барам ``timeframe`` минут с H = 60 минут; без длины — только VWAP."""
    rule = Rule((PriceType.VWAP, PriceType.DEMA), timeframe, Decimal(60)) if timeframe else Rule()
    return RuleRecord(valid_from, rule, "trader", "проверка")


def candle_pairs(world: World) -> list[tuple[str, str]]:
    """Какие свечи спрашивали у ISS: код бумаги и интервал."""
    return sorted(
        (url.split("/securities/")[1].split("/")[0], url.split("interval=")[1].split("&")[0])
        for url in candle_requests(world)
    )


def test_bar_lengths_follow_the_rules() -> None:
    """Решение 180: кроме часовых и 15-минутных баров — длина DEMA из правила, которое
    действует сейчас или вступит позже. Прежним правилам бары уже не нужны. Бары из целых
    часов собираются из часовых свечей, остальные — из минутных."""
    history = [dema_rule(30, at(20, 10)), dema_rule(None, at(26, 10)), dema_rule(240, at(28, 10))]

    assert candle_timeframes([], NOW) == [60, 15]
    assert candle_timeframes(history, NOW) == [60, 240, 15]
    assert candle_timeframes([dema_rule(10, at(26, 10))], NOW) == [60, 10, 15]
    assert candle_timeframes([dema_rule(15, at(26, 10))], NOW) == [60, 15]


async def test_bars_of_the_rule_length_come_from_the_same_iss_candles(
    resources: Resources, world: World
) -> None:
    """Решение 180: правило просит DEMA по 10-минутным барам — загрузчик собирает их из тех же
    минутных свечей ISS, что и 15-минутные, и DEMA правила считается по ним."""
    await prepared(resources)
    database = resources.require_database()
    async with database.session() as session, session.begin():
        repo = Repository(session)
        await repo.add_rule(LINKER, dema_rule(10, at(26, 10)))
        await repo.add_rule(OFZ, dema_rule(120, at(28, 10)))  # вступит послезавтра
    refdata, iss = refdata_client(resources), iss_client(resources)

    assert await load_candles_if_due(resources, refdata, iss, NOW) is True

    # Новые длины ISS не нагружают: свечи каждого интервала по бумаге — одним запросом.
    assert candle_pairs(world) == [
        (secid, interval)
        for secid in ("LQDT", "RU000A10F504", "SU26238RMFS4")
        for interval in ("1", "60")
    ]
    # Минутные свечи линкера — в :05, :20, :35 и :50: 10-минутные бары — :00, :20, :30, :50.
    # Бар 10:30 закрылся в 10:40 и виден с 10:55, бар 10:50 — ещё нет.
    tens = await iss_bars(resources, LINKER, 10)
    assert [s.time() for s in tens[:4]] == [time(7), time(7, 20), time(7, 30), time(7, 50)]
    assert (len(tens), tens[-1]) == (15, at(27, 10, 30))
    # 2-часовые бары ОФЗ — из часовых свечей, от полуночи по Москве: 06:00, 08:00…
    twos = await iss_bars(resources, OFZ, 120)
    assert (len(twos), twos[0], twos[-1]) == (9, at(26, 6), at(27, 8))

    async with database.session() as session:
        bars = await Repository(session).bars(LINKER, 10, ending_by=NOW, iss=True)
        [view] = await price_views(session, refdata, NOW, [LINKER])
    expected = dema(bars, [HalfLife(since=at(26, 10), minutes=Decimal(60))])
    [smoothed] = [c for c in view.candidates if c.type is PriceType.DEMA]
    assert (smoothed.source, smoothed.time, smoothed.value) == (
        "iss",
        at(27, 10, 40),
        expected[-1].value,
    )

    # В выходной правило сменилось на 5-минутные бары — их догружают сразу, а бумаги,
    # у которых нужные бары есть, ждут торгов. 10-минутные линкеру больше не нужны.
    async with database.session() as session, session.begin():
        await Repository(session).add_rule(LINKER, dema_rule(5, at(31, 12)))
    world.iss_urls.clear()
    assert await load_candles_if_due(resources, refdata, iss, at(1, 12, month=11)) is True
    assert candle_pairs(world) == [("LQDT", "1"), ("LQDT", "60"), ("RU000A10F504", "1")]
    fives = await iss_bars(resources, LINKER, 5)
    assert (len(fives), fives[0], fives[-1]) == (16, at(27, 7, 5), at(27, 10, 50))
    assert len(await iss_bars(resources, LINKER, 10)) == 15


async def test_candles_are_written_again_and_again(resources: Resources) -> None:
    """Условие частичного индекса — текстом, а не параметром. С параметром Postgres через
    пять одинаковых запросов переходит на общий план, перестаёт находить индекс, и каждая
    следующая запись свечи падает — свечи на работающей машине перестают сохраняться."""
    await prepared(resources)
    async with resources.require_database().session() as session, session.begin():
        repo = Repository(session)
        price = Decimal("51.8")
        for hour in range(7, 19):
            candle = Candle(at(27, hour), price, price, price, price, volume=Decimal(1))
            assert await repo.add_candles(OFZ, 60, [candle], NOW) == 1
        assert await repo.add_candles(OFZ, 60, [candle], NOW) == 0


def test_live_instruments() -> None:
    def record(kind: str, maturity: date | None) -> InstrumentRecord:
        return InstrumentRecord(OFZ, "X", None, kind, "X", "TQOB", None, maturity)

    alive = [
        record("bond", date(2026, 10, 27)),
        record("bond", None),
        record("fund_share", None),
    ]
    assert live([*alive, record("bond", date(2026, 10, 26))], date(2026, 10, 27)) == alive


async def test_default_dema_from_iss_candles_until_script_bars_are_fresher(
    resources: Resources,
) -> None:
    await prepared(resources)
    refdata, iss = refdata_client(resources), iss_client(resources)
    await load_candles_if_due(resources, refdata, iss, NOW)
    database = resources.require_database()

    async with database.session() as session:
        repo = Repository(session)
        candles = await repo.bars(OFZ, 60, ending_by=NOW, iss=True)
        [view] = await price_views(session, refdata, NOW, [OFZ])
        found = await chart_series(session, OFZ, at(27, 0), NOW)
        # Окно — последние бары, по порядку времени.
        assert [b.start for b in await repo.bars(OFZ, 60, ending_by=NOW, iss=True, last=2)] == [
            at(27, 8),
            at(27, 9),
        ]

    # DEMA по умолчанию — по часовым свечам ISS с H = 240 минут; в оценку не идёт.
    expected = dema(candles, [HalfLife(since=at(1, 0, month=1), minutes=DEFAULT_HALF_LIFE)])
    [smoothed] = [c for c in view.candidates if c.type is PriceType.DEMA]
    assert (smoothed.source, smoothed.time, smoothed.value) == (
        "iss",
        at(27, 10),
        expected[-1].value,
    )
    assert view.price is None
    # График с 27.10: свечи прогрева — из понедельника, значения те же, что по всем свечам.
    assert [p.value for p in found.dema] == [p.value for p in expected if p.time >= at(27, 0)]
    assert len(found.bars[60]) == 3

    # Бары скрипта того же таймфрейма свежее — DEMA и свечи графика по ним.
    async with database.session() as session, session.begin():
        await Repository(session).add_bars(
            [
                {
                    "instrument_id": OFZ,
                    "source": "quik",
                    "timeframe": 60,
                    "start_at": at(27, 10),
                    "open": Decimal("51.81"),
                    "high": Decimal("51.82"),
                    "low": Decimal("51.80"),
                    "close": Decimal("51.81"),
                    "batch_id": UUID(int=1),
                }
            ]
        )
    async with database.session() as session:
        [view] = await price_views(session, refdata, NOW, [OFZ])
        found = await chart_series(session, OFZ, at(27, 0), NOW)
    [smoothed] = [c for c in view.candidates if c.type is PriceType.DEMA]
    assert (smoothed.source, smoothed.time, smoothed.value) == (
        "bars",
        at(27, 11),
        Decimal("51.81"),
    )
    assert [b.close for b in found.bars[60]] == [Decimal("51.81")]


async def test_default_dema_moves_to_quarter_hours_on_december_3(
    resources: Resources,
) -> None:
    """Решение 178: с 03.12.2026 DEMA по умолчанию — по 15-минутным барам и обновляется
    каждые 15 минут; на моменты до этого дня — по часовым свечам, как раньше."""
    await prepared(resources)
    database = resources.require_database()
    refdata = refdata_client(resources)

    def candle(start: datetime, close: str) -> Candle:
        price = Decimal(close)
        return Candle(start, price, price, price, price, volume=None)

    hourly = [candle(at(2, h, month=12), "51.70") for h in range(7, 19)]
    quarters = [
        candle(at(3, 7, m, month=12), close)
        for m, close in ((0, "51.80"), (15, "51.82"), (30, "51.84"), (45, "51.86"))
    ]
    async with database.session() as session, session.begin():
        repo = Repository(session)
        await repo.add_candles(OFZ, 60, hourly, NOW)
        await repo.add_candles(OFZ, 15, quarters, NOW)

    async with database.session() as session:
        [evening] = await price_views(session, refdata, at(2, 23, 59, month=12), [OFZ])
        [morning] = await price_views(session, refdata, at(3, 8, 5, month=12), [OFZ])
        found = await chart_series(session, OFZ, at(3, 0, month=12), at(3, 8, 5, month=12))

    def smoothed(view: Any) -> tuple[datetime, Decimal]:
        [c] = [c for c in view.candidates if c.type is PriceType.DEMA]
        return c.time, c.value

    # 02.12 — по часовым свечам; 03.12 в 08:05 — по 15-минутным, последний бар — 07:45–08:00.
    assert smoothed(evening) == (at(2, 19, month=12), Decimal("51.70"))
    half_life = [HalfLife(since=at(1, 0, month=1), minutes=DEFAULT_HALF_LIFE)]
    expected = dema(
        [DemaBar(c.start, 15, c.open, c.high, c.low, c.close) for c in quarters],
        half_life,
    )
    assert smoothed(morning) == (at(3, 8, month=12), expected[-1].value)
    assert [p.time for p in found.dema] == [at(3, 7, m, month=12) for m in (15, 30, 45)] + [
        at(3, 8, month=12)
    ]


async def test_migrations_match_the_model(settings: MarketdataSettings) -> None:
    assert settings.database_url is not None
    assert settings.database_schema is not None
    diff = await schema_diff(
        settings.database_url.get_secret_value(), settings.database_schema, metadata
    )
    assert diff == []
