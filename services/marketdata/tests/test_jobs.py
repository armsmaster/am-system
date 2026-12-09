"""Журнал фоновых задач сервиса цен (решение 179): что пишет каждая задача и что видно в API."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from am_common.app import Resources
from am_common.clock import MOSCOW
from am_common.jobs import Tally
from am_common.testing import TokenFactory
from marketdata.commands import refresh_instruments
from marketdata.db import jobs, quote
from marketdata.rates import RateKind
from marketdata.refdata import refdata_client
from marketdata.repository import Repository
from marketdata.scheduler import (
    CbrRateLoader,
    RatesLoader,
    candles_worker,
    cbr_client,
    iss_client,
    load_candles_if_due,
    load_due_history,
    poll_if_due,
)
from marketdata.settings import MarketdataSettings

if TYPE_CHECKING:
    from conftest import World

pytestmark = pytest.mark.integration

NOW = datetime(2026, 10, 27, 11, 5, tzinfo=MOSCOW)
SECIDS = ["LQDT", "RU000A10F504", "SU26238RMFS4"]


async def prepared(resources: Resources) -> None:
    await refresh_instruments(resources.require_database(), refdata_client(resources))


def prefixes(tally: Tally) -> list[str]:
    """Чего касаются ошибки: текст до двоеточия."""
    return sorted(e.split(":")[0] for e in tally.errors)


async def test_instrument_list_counts_new_instruments(resources: Resources) -> None:
    database, refdata = resources.require_database(), refdata_client(resources)
    first, again = Tally(), Tally()

    total = await refresh_instruments(database, refdata, first)
    await refresh_instruments(database, refdata, again)

    # Новые бумаги получают режим торгов один раз; дальше работы нет — запуска в журнале нет.
    assert (first.done, first.note) == (total, f"бумаг в справочнике: {total}")
    assert again.done == 0


async def test_candle_slot_counts_bars_and_failed_instruments(resources: Resources) -> None:
    await prepared(resources)
    run = Tally()

    await load_candles_if_due(resources, refdata_client(resources), iss_client(resources), NOW, run)

    # Свечей пая в ответах ISS нет: обе его загрузки — ошибки, остальные бары записаны.
    assert (run.done, run.failed, run.note) == (96, 2, "бумаг: 3")
    assert prefixes(run) == ["LQDT, 15-мин бары", "LQDT, 60-мин бары"]


async def test_a_failed_write_spoils_only_its_bars(
    resources: Resources, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Свечи ISS получены, а база не приняла 15-минутные бары: часовые всё равно записаны."""
    await prepared(resources)
    original = Repository.add_candles

    async def add_candles(self: Repository, instrument_id: Any, timeframe: int, *args: Any) -> int:
        if timeframe == 15:
            raise SQLAlchemyError("disk full")
        return await original(self, instrument_id, timeframe, *args)

    monkeypatch.setattr(Repository, "add_candles", add_candles)
    run = Tally()

    await load_candles_if_due(resources, refdata_client(resources), iss_client(resources), NOW, run)

    assert (run.done, run.failed) == (18, 4)
    assert prefixes(run) == [
        "LQDT, 15-мин бары",
        "LQDT, 60-мин бары",
        "RU000A10F504, 15-мин бары",
        "SU26238RMFS4, 15-мин бары",
    ]
    assert all(e.endswith("disk full") for e in run.errors if not e.startswith("LQDT"))


async def test_intraday_poll_counts_instruments(resources: Resources, world: World) -> None:
    await prepared(resources)
    refdata, iss = refdata_client(resources), iss_client(resources)
    polled, failed = Tally(), Tally()

    await poll_if_due(resources, refdata, iss, NOW, polled)
    world.iss_down = True
    await poll_if_due(resources, refdata, iss, NOW.replace(minute=10), failed)

    assert (polled.done, polled.failed, polled.note) == (3, 0, "бумаг: 3")
    assert (failed.done, failed.failed, len(failed.errors)) == (0, 1, 1)


async def test_history_counts_loaded_and_failed_instruments(
    resources: Resources, world: World
) -> None:
    await prepared(resources)
    refdata, iss = refdata_client(resources), iss_client(resources)
    failed, loaded = Tally(), Tally()

    world.iss_down = True
    await load_due_history(resources, refdata, iss, NOW, failed)
    world.iss_down = False
    await load_due_history(resources, refdata, iss, NOW, loaded)

    assert (failed.done, failed.failed, prefixes(failed)) == (0, 3, SECIDS)
    assert (loaded.done, loaded.failed) == (3, 0)


def changed(
    block: str, pick: Callable[[dict[str, Any]], bool], **values: Any
) -> Callable[[dict[str, Any]], None]:
    """Правка записанного ответа ISS: в строках блока, которые выбрал ``pick``, — эти значения."""

    def change(payload: dict[str, Any]) -> None:
        table = payload[block]
        for name in values:
            if name not in table["columns"]:
                table["columns"].append(name)
                for row in table["data"]:
                    row.append(None)
        for row in table["data"]:
            if pick(dict(zip(table["columns"], row, strict=True))):
                for name, value in values.items():
                    row[table["columns"].index(name)] = value

    return change


async def vwaps(resources: Resources) -> set[Decimal]:
    async with resources.require_database().session() as session:
        found = await session.execute(select(quote.c.value).where(quote.c.price_type == "vwap"))
    return {row.value for row in found}


async def test_vwap_outside_the_day_trades_goes_to_the_journal(
    resources: Resources, world: World
) -> None:
    # Решение 185: ISS отдала средневзвешенную вне цен сделок дня. У пая — оборот / объём,
    # у облигации средневзвешенной нет; в журнале запуск — с ошибками по этим бумагам.
    await prepared(resources)
    world.iss_changes |= {
        "intraday_shares.json": changed(
            "marketdata",
            lambda row: row["SECID"] == "LQDT",
            WAPRICE=2.118,
            LOW=2.1188,
            HIGH=2.1189,
            VALTODAY=2118840.0,
            VOLTODAY=1000000,
        ),
        "intraday_bonds.json": changed(
            "marketdata", lambda row: row["SECID"] == "SU26238RMFS4", LOW=51.75, HIGH=51.8
        ),
    }
    run = Tally()

    await poll_if_due(resources, refdata_client(resources), iss_client(resources), NOW, run)

    assert sorted(run.errors) == [
        "LQDT: VWAP ISS 2.118 вне цен сделок дня 2.1188–2.1189, взята оборот / объём 2.1188",
        "SU26238RMFS4: VWAP ISS 51.809 вне цен сделок дня 51.75–51.8, не записана",
    ]
    assert run.done == 3
    # Записаны средневзвешенная линкера как есть и пая — из оборота; облигации — нет.
    assert await vwaps(resources) == {Decimal("99.81"), Decimal("2.1188")}


async def test_daily_vwap_outside_the_day_trades_goes_to_the_journal(
    resources: Resources, world: World
) -> None:
    await prepared(resources)
    world.iss_changes["history_LQDT_0.json"] = changed(
        "history",
        lambda row: row["TRADEDATE"] == "2026-10-20",
        WAPRICE=2.113,
        LOW=2.1133,
        HIGH=2.1134,
        VALUE=2113300.0,
        VOLUME=1000000,
    )
    run = Tally()

    await load_due_history(resources, refdata_client(resources), iss_client(resources), NOW, run)

    assert run.errors == [
        "LQDT, 20.10.2026: VWAP ISS 2.113 вне цен сделок дня 2.1133–2.1134,"
        " взята оборот / объём 2.1133"
    ]
    assert (run.done, run.failed) == (3, 0)
    assert Decimal("2.1133") in await vwaps(resources)
    assert Decimal("2.113") not in await vwaps(resources)


async def test_rates_count_values_and_failures(resources: Resources, world: World) -> None:
    refdata, iss = refdata_client(resources), iss_client(resources)
    iss_failed, iss_loaded, cbr_failed, cbr_loaded = Tally(), Tally(), Tally(), Tally()

    world.iss_down = True
    await RatesLoader(iss).load_due(resources, refdata, NOW, iss_failed)
    world.iss_down = False
    await RatesLoader(iss).load_due(resources, refdata, NOW, iss_loaded)
    # RUONIA в тестовых ответах ЦБ — по 06.11: спрашиваем 09.11 после публикации.
    published = datetime(2026, 11, 9, 15, 30, tzinfo=MOSCOW)
    world.cbr_down = True
    await CbrRateLoader(cbr_client(resources), RateKind.RUONIA).load_due(
        resources, refdata, published, cbr_failed
    )
    world.cbr_down = False
    await CbrRateLoader(cbr_client(resources), RateKind.RUONIA).load_due(
        resources, refdata, published, cbr_loaded
    )

    assert (iss_failed.failed, prefixes(iss_failed)) == (2, ["KEYRATE", "RUSFAR"])
    assert (iss_loaded.done, iss_loaded.failed) == (10, 0)
    assert (cbr_failed.done, cbr_failed.failed, len(cbr_failed.errors)) == (0, 1, 1)
    assert (cbr_loaded.done, cbr_loaded.failed) == (7, 0)


async def finished(resources: Resources) -> list[Any]:
    async with resources.require_database().session() as session:
        rows = await session.execute(select(jobs.run).where(jobs.run.c.status != "running"))
    return list(rows)


async def test_worker_writes_the_job_log_seen_by_the_administrator(
    settings: MarketdataSettings,
    resources: Resources,
    client: TestClient,
    tokens: TokenFactory,
) -> None:
    await prepared(resources)
    quick = settings.model_copy(update={"candles_seconds": 0.05})
    task = asyncio.ensure_future(candles_worker(quick, clock=lambda: NOW)(resources))
    for _ in range(100):
        if await finished(resources):
            break
        await asyncio.sleep(0.05)
    # Ещё пара шагов: тот же слот уже взят, работы нет — новых запусков нет.
    await asyncio.sleep(0.2)
    task.cancel()

    admin = {"Authorization": f"Bearer {tokens.issue(roles=['admin'])}"}
    found = client.get("/jobs", headers=admin).json()
    assert [j["id"] for j in found] == [
        "iss_candles",
        "iss_intraday",
        "iss_history",
        "iss_rates",
        "cbr_ruonia",
        "cbr_key_rate",
        "instruments",
    ]
    candles, *_, instruments = found
    assert (candles["schedule"], candles["measure"]) == ("каждые 15 мин", "новые бары")
    assert found[2]["schedule"] == "после 06:30, проверка каждые 5 мин"
    assert instruments["schedule"] == "каждую минуту"
    assert candles["checked_at"] is not None
    last = candles["last"]
    assert (last["status"], last["done"], last["failed"], last["note"]) == (
        "partial",
        96,
        2,
        "бумаг: 3",
    )
    runs = client.get("/jobs/runs", headers=admin, params={"job": "iss_candles"}).json()
    assert len(runs["items"]) == 1
    trader = {"Authorization": f"Bearer {tokens.issue(roles=['trading'])}"}
    assert client.get("/jobs", headers=trader).status_code == 403
