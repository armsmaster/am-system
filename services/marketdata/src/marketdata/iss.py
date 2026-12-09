"""MOEX ISS для рыночных данных: итоги дня, данные дня, свечи и ставки (решения 60, 63, 72, 153).

Итоги дня — история торгов: закрытие, средневзвешенная, рыночная цена,
признаваемая котировка, НКД и номинал на дату торгов. Данные дня —
с задержкой 15 минут: bid, ask, последняя сделка, средневзвешенная,
НКД и номинал на дату расчётов. Свечи — OHLC за час, тоже с задержкой.
Ставки — индексы KEYRATE и RUSFAR (вопрос 76). Средневзвешенную вне цен
сделок дня не берём (решение 185).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, cast

import httpx2

from am_common.clock import MOSCOW
from marketdata.prices import PriceType

MARKETS = {"bond": "bonds", "fund_share": "shares"}
HISTORY_COLUMNS = (
    "TRADEDATE,BOARDID,CLOSE,WAPRICE,MARKETPRICE3,ADMITTEDQUOTE,ACCINT,FACEVALUE,"
    "LOW,HIGH,VALUE,VOLUME"
)
INDEX_COLUMNS = "TRADEDATE,BOARDID,CLOSE"
SECURITIES_COLUMNS = {
    "bonds": "SECID,BOARDID,ACCRUEDINT,SETTLEDATE,FACEVALUEONSETTLEDATE",
    "shares": "SECID,BOARDID",
}
MARKETDATA_COLUMNS = (
    "SECID,BOARDID,BID,OFFER,LAST,WAPRICE,LOW,HIGH,VALTODAY,VOLTODAY,"
    "NUMTRADES,TRADINGSTATUS,UPDATETIME,SYSTIME"
)
# Итог дня относится к концу дня по Москве: вечером он сменяет внутридневные цены.
END_OF_DAY = time(23, 59, 59)
BATCH = 10  # бумаг в одном запросе данных дня
CANDLE_COLUMNS = "begin,open,high,low,close,volume"
CANDLE_PAGE = 500  # ISS отдаёт свечи страницами по 500, без курсора
TRADING = "T"
# Средневзвешенная из оборота — не грубее четырёх знаков после запятой.
VWAP_PLACES = 4

_DAILY_PRICES = {
    PriceType.CLOSE: "CLOSE",
    PriceType.VWAP: "WAPRICE",
    PriceType.MARKET_PRICE: "MARKETPRICE3",
    PriceType.ADMITTED_QUOTE: "ADMITTEDQUOTE",
}


class IssError(Exception):
    """ISS не ответил или ответил не так, как ожидалось."""


@dataclass(frozen=True, slots=True)
class DailyRow:
    """Итог торгового дня по бумаге."""

    day: date
    prices: dict[PriceType, Decimal] = field(default_factory=dict)
    accrued: Decimal | None = None  # на дату торгов
    face_value: Decimal | None = None  # на дату торгов
    problems: tuple[str, ...] = ()  # что не так с данными ISS — для журнала задачи

    @property
    def time(self) -> datetime:
        return datetime.combine(self.day, END_OF_DAY, tzinfo=MOSCOW)


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Данные дня по бумаге: цены на ``time`` и НКД с номиналом на дату расчётов."""

    secid: str
    time: datetime | None
    prices: dict[PriceType, Decimal] = field(default_factory=dict)
    settle_date: date | None = None
    accrued: Decimal | None = None
    face_value: Decimal | None = None
    problems: tuple[str, ...] = ()  # что не так с данными ISS — для журнала задачи


@dataclass(frozen=True, slots=True)
class Candle:
    """Свеча ISS: OHLC за интервал, начало — по Москве."""

    start: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None


def bar_start(moment: datetime, minutes: int) -> datetime:
    """Начало бара длиной ``minutes``, в который попадает ``moment``: от полуночи по Москве
    бары идут подряд, как и бары скрипта. 15 минут — 10:00, 10:15…; 4 часа — 08:00, 12:00…"""
    local = moment.astimezone(MOSCOW)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    since_midnight = local.hour * 60 + local.minute
    return midnight + timedelta(minutes=since_midnight - since_midnight % minutes)


def resample(candles: Sequence[Candle], minutes: int) -> list[Candle]:
    """Свечи короче ``minutes`` — в бары по ``minutes`` минут (решения 178 и 180).

    Бар начинается на границе, кратной ``minutes`` от полуночи по Москве (``bar_start``).
    Открытие — у первой свечи бара, закрытие — у последней, максимум и минимум — по всем,
    объём — сумма. ISS отдаёт свечи только за минуты со сделками, по порядку времени.
    """
    bars: list[Candle] = []
    for candle in candles:
        start = bar_start(candle.start, minutes)
        if bars and bars[-1].start == start:
            last = bars[-1]
            volume = (
                None
                if last.volume is None and candle.volume is None
                else (last.volume or Decimal(0)) + (candle.volume or Decimal(0))
            )
            bars[-1] = Candle(
                start=start,
                open=last.open,
                high=max(last.high, candle.high),
                low=min(last.low, candle.low),
                close=candle.close,
                volume=volume,
            )
        else:
            bars.append(replace(candle, start=start))
    return bars


class IssClient:
    def __init__(self, http: httpx2.AsyncClient, base_url: str, *, timeout: float = 20.0) -> None:
        self._http = http
        self._base = base_url.rstrip("/")
        self._timeout = timeout

    async def history(
        self, secid: str, kind: str, board: str | None, since: date, till: date
    ) -> list[DailyRow]:
        """Итоги дней с ``since`` по ``till``."""
        path = f"history/engines/stock/markets/{MARKETS[kind]}/securities/{secid}.json"
        return [
            parse_daily(row, turnover=kind == "fund_share")
            for row in await self._history_rows(path, since, till, HISTORY_COLUMNS)
            if board is None or row["BOARDID"] == board
        ]

    async def index_history(
        self, secid: str, since: date, till: date
    ) -> list[tuple[date, Decimal]]:
        """Значения индекса ISS по дням: ключевая ставка (KEYRATE), RUSFAR — в % годовых."""
        path = f"history/engines/stock/markets/index/securities/{secid}.json"
        return [
            (date.fromisoformat(row["TRADEDATE"]), value)
            for row in await self._history_rows(path, since, till, INDEX_COLUMNS)
            if (value := _decimal(row.get("CLOSE"))) is not None
        ]

    async def _history_rows(
        self, path: str, since: date, till: date, columns: str
    ) -> list[dict[str, Any]]:
        """ISS отдаёт историю страницами по 100 строк."""
        found: list[dict[str, Any]] = []
        start = 0
        while True:
            payload = await self._get(
                path,
                **{
                    "from": since.isoformat(),
                    "till": till.isoformat(),
                    "start": str(start),
                    "history.columns": columns,
                },
            )
            found += rows(payload, "history")
            [cursor] = rows(payload, "history.cursor")
            start = int(cursor["INDEX"]) + int(cursor["PAGESIZE"])
            if start >= int(cursor["TOTAL"]):
                return found

    async def candles(
        self, secid: str, kind: str, board: str, since: date, interval: int = 60
    ) -> list[Candle]:
        """Свечи режима торгов ``board`` с ``since`` по сегодня; интервал — в минутах."""
        path = (
            f"engines/stock/markets/{MARKETS[kind]}/boards/{board}/securities/{secid}/candles.json"
        )
        found: list[Candle] = []
        start = 0
        while True:
            payload = await self._get(
                path,
                **{
                    "from": since.isoformat(),
                    "interval": str(interval),
                    "start": str(start),
                    "iss.only": "candles",
                    "candles.columns": CANDLE_COLUMNS,
                },
            )
            page = rows(payload, "candles")
            found += [parse_candle(row) for row in page]
            if len(page) < CANDLE_PAGE:
                return found
            start += len(page)

    async def snapshots(
        self, kind: str, instruments: Sequence[tuple[str, str | None]]
    ) -> list[Snapshot]:
        """Данные дня по бумагам одного рынка: (код, основной режим торгов)."""
        market = MARKETS[kind]
        boards = dict(instruments)
        result: list[Snapshot] = []
        for offset in range(0, len(instruments), BATCH):
            chunk = [secid for secid, _ in instruments[offset : offset + BATCH]]
            payload = await self._get(
                f"engines/stock/markets/{market}/securities.json",
                securities=",".join(chunk),
                **{
                    "iss.only": "securities,marketdata",
                    "securities.columns": SECURITIES_COLUMNS[market],
                    "marketdata.columns": MARKETDATA_COLUMNS,
                },
            )
            result += parse_snapshots(payload, boards, turnover=kind == "fund_share")
        return result

    async def _get(self, path: str, **params: str) -> dict[str, Any]:
        try:
            response = await self._http.get(
                f"{self._base}/{path}",
                params={"iss.meta": "off", **params},
                timeout=self._timeout,
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx2.HTTPError, ValueError) as exc:
            raise IssError(f"ISS request {path} failed: {exc}") from exc
        if not isinstance(payload, dict):
            raise IssError(f"ISS request {path}: unexpected answer")
        return payload


def rows(payload: Mapping[str, Any], block: str) -> list[dict[str, Any]]:
    table = payload.get(block)
    if not isinstance(table, Mapping):
        raise IssError(f"ISS response has no block {block!r}")
    columns = table["columns"]
    return [dict(zip(columns, row, strict=True)) for row in table["data"]]


def checked_vwap(
    vwap: Decimal | None,
    low: Decimal | None,
    high: Decimal | None,
    turnover: tuple[Decimal | None, Decimal | None] | None = None,
) -> tuple[Decimal | None, str | None]:
    """Средневзвешенная ISS, если она внутри цен сделок дня (решение 185).

    Средняя цена сделок не бывает ниже самой низкой сделки и выше самой высокой.
    Вышла — это сбой данных биржи: 07.12.2026 ISS отдала по LQDT 2,151 при сделках
    2,1514–2,1515. Тогда берём оборот / объём, если он внутри цен сделок; ``turnover`` —
    оборот и объём в штуках, есть только у паёв: у облигаций оборот — в рублях
    номинала, и цены из него точно не получить. Нет — средневзвешенную не берём.
    Второе значение — что случилось, словами для журнала задачи.
    """
    if vwap is None or low is None or high is None or low <= vwap <= high:
        return vwap, None
    problem = f"VWAP ISS {vwap} вне цен сделок дня {low}–{high}"
    value, volume = turnover or (None, None)
    if value is not None and volume:
        places = max(VWAP_PLACES, _places(low), _places(high))
        computed = (value / volume).quantize(Decimal(1).scaleb(-places), ROUND_HALF_UP)
        if low <= computed <= high:
            return computed, f"{problem}, взята оборот / объём {computed}"
    return None, f"{problem}, не записана"


def _checked(
    prices: dict[PriceType, Decimal],
    row: Mapping[str, Any],
    turnover: tuple[str, str] | None,
) -> tuple[str, ...]:
    """Проверяет средневзвешенную в ``prices`` по ценам сделок дня из ``row``."""
    pair = None
    if turnover is not None:
        value, volume = turnover
        pair = (_decimal(row.get(value)), _decimal(row.get(volume)))
    vwap, problem = checked_vwap(
        prices.pop(PriceType.VWAP, None), _price(row.get("LOW")), _price(row.get("HIGH")), pair
    )
    if vwap is not None:
        prices[PriceType.VWAP] = vwap
    return () if problem is None else (problem,)


def parse_daily(row: Mapping[str, Any], *, turnover: bool = False) -> DailyRow:
    """Итог дня; ``turnover`` — у бумаги оборот в штуках (пай), из него можно взять
    средневзвешенную взамен неверной."""
    prices = {
        kind: price for kind, column in _DAILY_PRICES.items() if (price := _price(row.get(column)))
    }
    problems = _checked(prices, row, ("VALUE", "VOLUME") if turnover else None)
    return DailyRow(
        day=date.fromisoformat(row["TRADEDATE"]),
        prices=prices,
        accrued=_decimal(row.get("ACCINT")),
        face_value=_price(row.get("FACEVALUE")),
        problems=problems,
    )


def parse_candle(row: Mapping[str, Any]) -> Candle:
    prices = [_price(row.get(column)) for column in ("open", "high", "low", "close")]
    if any(price is None for price in prices):
        raise IssError(f"candle without prices: {row!r}")
    open_, high, low, close = (price for price in prices if price is not None)
    return Candle(
        start=datetime.fromisoformat(row["begin"]).replace(tzinfo=MOSCOW),
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=_decimal(row.get("volume")),
    )


def parse_snapshots(
    payload: Mapping[str, Any], boards: Mapping[str, str | None], *, turnover: bool = False
) -> list[Snapshot]:
    def wanted(row: Mapping[str, Any]) -> bool:
        board = boards.get(row["SECID"], "")
        return row["SECID"] in boards and (board is None or row["BOARDID"] == board)

    settlement = {row["SECID"]: row for row in rows(payload, "securities") if wanted(row)}
    result: list[Snapshot] = []
    for row in rows(payload, "marketdata"):
        if not wanted(row):
            continue
        security = settlement.get(row["SECID"], {})
        trading = row.get("TRADINGSTATUS") == TRADING
        prices: dict[PriceType, Decimal] = {}
        problems: tuple[str, ...] = ()
        if trading:
            prices = {
                kind: price
                for kind, column in ((PriceType.BID, "BID"), (PriceType.ASK, "OFFER"))
                if (price := _price(row.get(column)))
            }
            if (row.get("NUMTRADES") or 0) > 0:
                prices |= {
                    kind: price
                    for kind, column in ((PriceType.LAST, "LAST"), (PriceType.VWAP, "WAPRICE"))
                    if (price := _price(row.get(column)))
                }
                problems = _checked(prices, row, ("VALTODAY", "VOLTODAY") if turnover else None)
        settle = security.get("SETTLEDATE")
        result.append(
            Snapshot(
                secid=row["SECID"],
                time=_moment(row) if trading else None,
                prices=prices,
                settle_date=date.fromisoformat(settle) if settle else None,
                accrued=_decimal(security.get("ACCRUEDINT")),
                face_value=_price(security.get("FACEVALUEONSETTLEDATE")),
                problems=problems,
            )
        )
    return result


def _moment(row: Mapping[str, Any]) -> datetime:
    """Время данных: дата — из времени ISS, часы — из времени обновления (с задержкой)."""
    day = datetime.fromisoformat(row["SYSTIME"]).date()
    return datetime.combine(day, time.fromisoformat(row["UPDATETIME"]), tzinfo=MOSCOW)


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        # Через строку: ISS отдаёт числа JSON, float даёт «хвост» в младших знаках.
        return Decimal(str(value))
    except ArithmeticError as exc:
        raise IssError(f"not a number: {value!r}") from exc


def _price(value: Any) -> Decimal | None:
    number = _decimal(value)
    return number if number is not None and number > 0 else None


def _places(value: Decimal) -> int:
    """Знаков после запятой: 2.1514 — 4, 2.15 — 2."""
    return max(0, -cast(int, value.normalize().as_tuple().exponent))
