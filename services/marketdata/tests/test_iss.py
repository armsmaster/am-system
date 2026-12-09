"""MOEX ISS: итоги дня и данные дня — на записанных ответах настоящего ISS (27.10.2026)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest

from am_common.clock import MOSCOW
from marketdata.iss import (
    Candle,
    IssClient,
    IssError,
    bar_start,
    checked_vwap,
    parse_candle,
    parse_daily,
    parse_snapshots,
    resample,
    rows,
)
from marketdata.prices import PriceType

FIXTURES = Path(__file__).parent / "fixtures" / "iss"


def load(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return data


def recorded(request: httpx2.Request) -> httpx2.Response:
    """Отдаёт записанный ответ по пути и номеру страницы; запоминать запросы — в тесте."""
    path = request.url.path
    if "/history/" in path:
        secid = path.rsplit("/", 1)[1].removesuffix(".json")
        name = f"history_{secid}_{request.url.params['start']}"
    else:
        name = f"intraday_{path.split('/')[5]}"
    return httpx2.Response(200, json=load(name))


def client(handler: Any = recorded) -> IssClient:
    return IssClient(
        httpx2.AsyncClient(transport=httpx2.MockTransport(handler)), "http://iss.test/iss/"
    )


async def test_history_of_a_bond_with_iss_dates() -> None:
    days = await client().history(
        "SU26238RMFS4", "bond", "TQOB", date(2026, 10, 20), date(2026, 10, 26)
    )

    assert [d.day for d in days] == [
        date(2026, 10, 20),
        date(2026, 10, 21),
        date(2026, 10, 22),
        date(2026, 10, 23),
        date(2026, 10, 26),
    ]
    last = days[-1]
    assert last.prices == {
        PriceType.CLOSE: Decimal("51.856"),
        PriceType.VWAP: Decimal("51.782"),
        PriceType.MARKET_PRICE: Decimal("51.781"),
    }
    # НКД и номинал — на дату торгов; итог дня — на конец дня по Москве.
    assert (last.accrued, last.face_value) == (Decimal("28.2"), Decimal("1000"))
    assert last.time == datetime(2026, 10, 26, 23, 59, 59, tzinfo=MOSCOW)


async def test_history_comes_in_pages() -> None:
    starts: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        starts.append(request.url.params["start"])
        assert request.url.params["history.columns"].startswith("TRADEDATE,BOARDID")
        return recorded(request)

    days = await client(handler).history(
        "RU000A10F504", "bond", "TQCB", date(2026, 5, 15), date(2026, 10, 26)
    )

    assert starts == ["0", "100"]
    assert len(days) == 116
    assert (days[0].day, days[0].face_value) == (date(2026, 5, 15), Decimal("1000"))


async def test_fund_share_history_has_no_accrued_interest() -> None:
    days = await client().history(
        "LQDT", "fund_share", None, date(2026, 10, 20), date(2026, 10, 26)
    )

    assert days[0].prices[PriceType.VWAP] == Decimal("2.1133")
    assert (days[0].accrued, days[0].face_value) == (None, None)


async def test_other_boards_are_skipped() -> None:
    days = await client().history(
        "SU26238RMFS4", "bond", "PSOB", date(2026, 10, 20), date(2026, 10, 26)
    )

    assert days == []


async def test_snapshots_of_bonds_and_fund_shares() -> None:
    iss = client()

    bonds = await iss.snapshots("bond", [("SU26238RMFS4", "TQOB"), ("RU000A10F504", None)])
    shares = await iss.snapshots("fund_share", [("LQDT", "TQBR")])

    ofz = next(s for s in bonds if s.secid == "SU26238RMFS4")
    assert ofz.time == datetime(2026, 10, 27, 9, 25, 8, tzinfo=MOSCOW)
    assert ofz.prices == {
        PriceType.BID: Decimal("51.75"),
        PriceType.ASK: Decimal("51.765"),
        PriceType.LAST: Decimal("51.765"),
        PriceType.VWAP: Decimal("51.809"),
    }
    # НКД и номинал — на дату расчётов.
    assert (ofz.settle_date, ofz.accrued, ofz.face_value) == (
        date(2026, 10, 28),
        Decimal("28.59"),
        Decimal("1000"),
    )
    linker = next(s for s in bonds if s.secid == "RU000A10F504")
    assert linker.face_value == Decimal("1065.92")
    [fund] = shares
    assert (fund.settle_date, fund.accrued) == (None, None)
    assert fund.prices[PriceType.VWAP] == Decimal("2.1188")


def test_no_prices_outside_trading_and_without_trades() -> None:
    payload = load("intraday_bonds")
    columns = payload["marketdata"]["columns"]
    closed, quiet = (list(row) for row in payload["marketdata"]["data"])
    closed[columns.index("TRADINGSTATUS")] = "N"
    quiet[columns.index("NUMTRADES")] = 0
    payload["marketdata"]["data"] = [closed, quiet]

    found = {
        s.secid: s for s in parse_snapshots(payload, {"RU000A10F504": None, "SU26238RMFS4": None})
    }

    assert (found["RU000A10F504"].time, found["RU000A10F504"].prices) == (None, {})
    # Сделок не было — только заявки.
    assert set(found["SU26238RMFS4"].prices) == {PriceType.BID, PriceType.ASK}


def test_other_securities_in_the_answer_are_ignored() -> None:
    assert parse_snapshots(load("intraday_bonds"), {"SU26238RMFS4": "PSOB"}) == []


@pytest.mark.parametrize(
    ("handler", "message"),
    [
        (lambda r: (_ for _ in ()).throw(httpx2.ConnectError("down", request=r)), "failed"),
        (lambda r: httpx2.Response(500), "failed"),
        (lambda r: httpx2.Response(200, content=b"not json"), "failed"),
        (lambda r: httpx2.Response(200, json=[]), "unexpected answer"),
        (lambda r: httpx2.Response(200, json={}), "no block"),
    ],
)
async def test_iss_failures(handler: Any, message: str) -> None:
    with pytest.raises(IssError, match=message):
        await client(handler).history(
            "SU26238RMFS4", "bond", None, date(2026, 10, 26), date(2026, 10, 26)
        )


def number(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


# (VWAP, минимум, максимум, оборот и объём) → что берём и чем кончается запись в журнал.
VWAP_CASES: list[tuple[tuple[Any, ...], str | None, str | None]] = [
    (("2.1515", "2.1514", "2.1515", None), "2.1515", None),
    (("2.151", None, None, None), "2.151", None),  # без минимума и максимума не проверить
    ((None, "2.1514", "2.1515", None), None, None),
    # LQDT 07.12.2026: оборот 5 550 864 068,97 / объём 2 580 029 848 = 2,151473.
    (
        ("2.151", "2.1514", "2.1515", ("5550864068.97", "2580029848")),
        "2.1515",
        "VWAP ISS 2.151 вне цен сделок дня 2.1514–2.1515, взята оборот / объём 2.1515",
    ),
    # Облигация: оборота в штуках нет — средневзвешенную не берём.
    (
        ("51.809", "51.75", "51.8", None),
        None,
        "VWAP ISS 51.809 вне цен сделок дня 51.75–51.8, не записана",
    ),
    # Оборот / объём тоже вне цен сделок, объёма нет, оборота нет — не берём.
    (("2.151", "2.1514", "2.1515", ("2000000", "1000000")), None, "не записана"),
    (("2.151", "2.1514", "2.1515", ("0", "0")), None, "не записана"),
    (("2.151", "2.1514", "2.1515", (None, "1000000")), None, "не записана"),
    # Знаков — не меньше четырёх, а у цен сделок с пятью — пять.
    (("2.17", "2.15", "2.16", ("215473", "100000")), "2.1547", "оборот / объём 2.1547"),
    (("1.2", "1.23456", "1.2346", ("123457", "100000")), "1.23457", "оборот / объём 1.23457"),
]


@pytest.mark.parametrize(("given", "expected", "problem"), VWAP_CASES)
def test_vwap_must_lie_within_the_day_trades(
    given: tuple[Any, ...], expected: str | None, problem: str | None
) -> None:
    # Решение 185: средняя цена сделок не бывает ниже самой низкой и выше самой высокой.
    vwap, low, high, turnover = given
    pair = None if turnover is None else (number(turnover[0]), number(turnover[1]))

    found, said = checked_vwap(number(vwap), number(low), number(high), pair)

    assert found == number(expected)
    if problem is None:
        assert said is None
    else:
        assert said is not None
        assert said.endswith(problem)


def test_daily_vwap_of_lqdt_on_7_december() -> None:
    # Настоящий случай: ISS отдала WAPRICE 2,151 при сделках дня 2,1514–2,1515.
    row = {
        "TRADEDATE": "2026-12-07",
        "BOARDID": "TQBR",
        "CLOSE": 2.1515,
        "WAPRICE": 2.151,
        "MARKETPRICE3": 2.1515,
        "LOW": 2.1514,
        "HIGH": 2.1515,
        "VALUE": 5550864068.97,
        "VOLUME": 2580029848,
    }

    fund = parse_daily(row, turnover=True)
    bond = parse_daily(row)

    assert fund.prices[PriceType.VWAP] == Decimal("2.1515")
    assert fund.problems == (
        "VWAP ISS 2.151 вне цен сделок дня 2.1514–2.1515, взята оборот / объём 2.1515",
    )
    assert PriceType.VWAP not in bond.prices
    assert bond.prices[PriceType.CLOSE] == Decimal("2.1515")
    assert bond.problems == ("VWAP ISS 2.151 вне цен сделок дня 2.1514–2.1515, не записана",)


def test_broken_number() -> None:
    payload = {"history": {"columns": ["TRADEDATE", "WAPRICE"], "data": [["2026-10-26", "abc"]]}}

    with pytest.raises(IssError, match="not a number"):
        parse_daily(rows(payload, "history")[0])


async def test_candles_come_in_pages() -> None:
    asked: list[httpx2.URL] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        asked.append(request.url)
        start = int(request.url.params["start"])
        # ISS отдаёт свечи страницами по 500, без курсора: страница короче — последняя.
        data = [
            [
                f"2026-10-{1 + (start + i) // 24:02d} {(start + i) % 24:02d}:00:00",
                51.7,
                51.8,
                51.6,
                51.75,
                100,
            ]
            for i in range(500 if start == 0 else 3)
        ]
        columns = ["begin", "open", "high", "low", "close", "volume"]
        return httpx2.Response(200, json={"candles": {"columns": columns, "data": data}})

    candles = await client(handler).candles("SU26238RMFS4", "bond", "TQOB", date(2026, 10, 1))

    assert len(candles) == 503
    first = candles[0]
    assert (first.start, first.close, first.volume) == (
        datetime(2026, 10, 1, 0, 0, tzinfo=MOSCOW),
        Decimal("51.75"),
        Decimal("100"),
    )
    assert (
        asked[0].path
        == "/iss/engines/stock/markets/bonds/boards/TQOB/securities/SU26238RMFS4/candles.json"
    )
    assert {k: asked[0].params[k] for k in ("from", "interval", "iss.only")} == {
        "from": "2026-10-01",
        "interval": "60",
        "iss.only": "candles",
    }
    assert [url.params["start"] for url in asked] == ["0", "500"]


def test_a_candle_without_a_price_is_refused() -> None:
    with pytest.raises(IssError, match="candle without prices"):
        parse_candle(
            {"begin": "2026-10-27 10:00:00", "open": 51.7, "high": 51.8, "low": 51.6, "close": None}
        )


def test_minute_candles_become_quarter_hour_bars() -> None:
    """Решение 178: 15-минутный бар — от первой до последней минутной свечи четверти часа."""

    def minute(clock: str, prices: str, volume: str | None) -> Candle:
        hour, minute = map(int, clock.split(":"))
        o, h, low, c = map(Decimal, prices.split())
        when = datetime(2026, 12, 3, hour, minute, tzinfo=MOSCOW)
        return Candle(when, o, h, low, c, None if volume is None else Decimal(volume))

    bars = resample(
        [
            minute("10:01", "99.70 99.72 99.70 99.71", "10"),
            minute("10:07", "99.71 99.75 99.69 99.74", None),
            minute("10:14", "99.74 99.74 99.73 99.73", "5"),
            minute("10:15", "99.73 99.73 99.73 99.73", None),
            minute("10:52", "99.76 99.76 99.76 99.76", None),
            minute("10:59", "99.77 99.78 99.76 99.78", None),
        ],
        15,
    )

    assert [
        (b.start.time().isoformat("minutes"), b.open, b.high, b.low, b.close, b.volume)
        for b in bars
    ] == [
        (
            "10:00",
            Decimal("99.70"),
            Decimal("99.75"),
            Decimal("99.69"),
            Decimal("99.73"),
            Decimal(15),
        ),
        ("10:15", Decimal("99.73"), Decimal("99.73"), Decimal("99.73"), Decimal("99.73"), None),
        ("10:45", Decimal("99.76"), Decimal("99.78"), Decimal("99.76"), Decimal("99.78"), None),
    ]
    assert resample([], 15) == []


def test_bars_of_any_length_start_from_moscow_midnight() -> None:
    """Решение 180: бар любой длины до 4 часов начинается на границе, кратной его длине
    от полуночи по Москве, — как бары скрипта."""
    price = Decimal(100)

    def candle(when: datetime) -> Candle:
        return Candle(when, price, price, price, price, None)

    def starts(clocks: list[str], minutes: int) -> list[str]:
        moments = [datetime(2026, 12, 3, int(c[:2]), int(c[3:]), tzinfo=MOSCOW) for c in clocks]
        return [
            b.start.time().isoformat("minutes")
            for b in resample([candle(m) for m in moments], minutes)
        ]

    assert starts(["10:03", "10:09", "10:12"], 10) == ["10:00", "10:10"]
    # 7 минут: 10:03 — 603-я минута суток, бар начался на 602-й, в 10:02.
    assert starts(["10:03", "10:08", "10:09"], 7) == ["10:02", "10:09"]
    # 4 часа из часовых свечей: 04:00–08:00, 08:00–12:00, 12:00–16:00.
    assert starts(["07:00", "08:00", "11:00", "12:00"], 240) == ["04:00", "08:00", "12:00"]
    # Время свечи в другом поясе — бар всё равно по Москве.
    utc = datetime(2026, 12, 3, 7, 3, tzinfo=UTC)
    assert bar_start(utc, 10) == datetime(2026, 12, 3, 10, 0, tzinfo=MOSCOW)
