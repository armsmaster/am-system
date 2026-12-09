"""Фоновые задачи: список бумаг из справочника, история и ставки ISS, данные дня ISS,
бары ISS (часовые, 15-минутные и длины из правил бумаг), RUONIA от Банка России.

Каждая задача раз в несколько минут проверяет, есть ли работа. При нескольких
экземплярах сервиса работу забирает один: загрузку истории — по бумаге
(захват в ``instrument``), опрос данных дня — по 5-минутному слоту (``iss_poll``),
свечи — по 15-минутному (``candle_poll``).

Проверки и запуски с работой пишутся в журнал задач (решение 179): администратор видит,
когда задача работала, сколько сделала и где ошиблась.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from itertools import groupby
from typing import cast
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from am_common.app import Resources, Worker
from am_common.calendar import is_trading_day, previous_trading_day
from am_common.clock import MOSCOW, moscow_now
from am_common.db import Database
from am_common.events import SYSTEM_ACTOR
from am_common.jobs import Job, JobLog, Tally, every
from marketdata.backfill import announce, past_days
from marketdata.cbr import CbrClient, CbrError
from marketdata.commands import load_history, poll_intraday, refresh_instruments
from marketdata.db import jobs
from marketdata.dema import HOURLY, QUARTER
from marketdata.iss import Candle, IssClient, IssError, resample
from marketdata.queries import calendar_around, rule_at
from marketdata.rates import CBR, ISS, ISS_INDICES, RateKind
from marketdata.refdata import RefdataClient, RefdataUnavailableError, refdata_client
from marketdata.repository import InstrumentRecord, Repository, RuleRecord
from marketdata.settings import MarketdataSettings

logger = logging.getLogger(__name__)

# Загрузку истории, начатую упавшим экземпляром, через полчаса заберёт другой.
STALE_AFTER = timedelta(minutes=30)
# Историю ставок догружаем назад, если она начинается позже нужного больше чем на неделю:
# в выходные и праздники ставок нет, и первая дата бывает на пару дней позже начала.
RATES_SLACK = timedelta(days=7)
# Бары ISS: часовые свечи (решение 153), 15-минутные — из минутных свечей (решение 178)
# и бары длины из правила бумаги (решение 180). Открытые данные — с задержкой 15 минут;
# последнюю вечернюю свечу забираем в первый час следующего дня.
MINUTE = 1
ISS_DELAY = timedelta(minutes=15)
AFTER_SESSION = time(1, 0)
_ERRORS = (SQLAlchemyError, OSError, RefdataUnavailableError)


def job_catalog(settings: MarketdataSettings) -> list[Job]:
    """Задачи сервиса в журнале: что делают, когда, что считают сделанным, как часто
    проверяют работу — по этому видно, что задача не отвечает."""
    checks = settings.history_check_seconds
    history = f"после {settings.history_at:%H:%M}, проверка {every(checks)}"
    cbr = f"после {settings.ruonia_at:%H:%M}, проверка {every(checks)}"
    trading = f"{every(settings.intraday_seconds)} во время торгов"
    # Задачи со слотами проверяют, не начался ли слот, чаще слота: раз в минуту.
    candles_check = min(settings.candles_seconds, 60.0)
    intraday_check = min(settings.intraday_seconds, 60.0)
    return [
        Job(
            "iss_candles",
            "Бары ISS: часовые и 15-минутные",
            every(settings.candles_seconds),
            "новые бары",
            check_seconds=candles_check,
        ),
        Job("iss_intraday", "Цены дня ISS", trading, "бумаги с данными", intraday_check),
        Job("iss_history", "Итоги торгов ISS по бумагам", history, "бумаги", checks),
        Job("iss_rates", "Ключевая ставка и RUSFAR из ISS", history, "значения ставок", checks),
        Job("cbr_ruonia", "RUONIA от Банка России", cbr, "значения ставки", checks),
        Job("cbr_key_rate", "Ключевая ставка от Банка России", cbr, "значения ставки", checks),
        Job(
            "instruments",
            "Список бумаг из справочника",
            every(settings.refdata_sync_seconds),
            "новые бумаги",
            check_seconds=settings.refdata_sync_seconds,
        ),
    ]


def iss_client(resources: Resources) -> IssClient:
    settings = cast(MarketdataSettings, resources.settings)
    return IssClient(resources.http, settings.iss_url, timeout=settings.iss_timeout)


def cbr_client(resources: Resources) -> CbrClient:
    settings = cast(MarketdataSettings, resources.settings)
    return CbrClient(resources.http, settings.cbr_url, timeout=settings.cbr_timeout)


async def published_through(refdata: RefdataClient, now: datetime, at: time) -> date:
    """Последний торговый день, данные за который источник публикует назавтра к ``at``."""
    exceptions = await calendar_around(refdata, now.date())
    last = previous_trading_day(now.date() - timedelta(days=1), exceptions)
    if now.time() < at:
        last = previous_trading_day(last - timedelta(days=1), exceptions)
    return last


async def history_target(
    refdata: RefdataClient, settings: MarketdataSettings, now: datetime
) -> date:
    """Последний торговый день, итоги которого ISS уже опубликовал."""
    return await published_through(refdata, now, settings.history_at)


async def load_due_history(
    resources: Resources,
    refdata: RefdataClient,
    iss: IssClient,
    now: datetime,
    run: Tally | None = None,
) -> int:
    """Догружает историю ISS по бумагам, у которых её нет до последнего торгового дня.

    Итоги прошлых дней меняют оценку позиций — одно событие на загрузку.
    """
    run = run or Tally()
    settings = cast(MarketdataSettings, resources.settings)
    database = resources.require_database()
    target = await history_target(refdata, settings, now)
    async with database.session() as session:
        records = await _with_board(Repository(session))
    loaded = 0
    first_days: list[tuple[UUID, date]] = []
    for record in records:
        since = (
            record.history_till + timedelta(days=1)
            if record.history_till
            else settings.history_from
        )
        if since > target:
            continue
        async with database.session() as session, session.begin():
            if not await Repository(session).claim_history(record.id, now, STALE_AFTER):
                continue
        await run.begin()
        try:
            first = await load_history(database, iss, record, since, target, run=run)
        except (IssError, SQLAlchemyError) as exc:
            # Захват снимаем сразу: иначе следующая попытка ждала бы полчаса.
            logger.warning("ISS history for %s failed, will retry: %s", record.secid, exc)
            run.add(failed=1)
            run.error(f"{record.secid}: {exc}")
            async with database.session() as session, session.begin():
                await Repository(session).finish_history(record.id, None)
            continue
        if first is not None:
            first_days.append((record.id, first))
        loaded += 1
        run.add(done=1)
    earliest = past_days(first_days, now.astimezone(MOSCOW).date())
    if earliest:
        async with database.session() as session, session.begin():
            await announce(session, earliest, {r.id: r.secid for r in records}, SYSTEM_ACTOR)
    return loaded


class RatesLoader:
    """Ключевая ставка и RUSFAR из индексов ISS: до последнего торгового дня и назад —
    на 5 лет (решение 157).

    Захват не нужен: ставка на дату записывается поверх, повторная загрузка безвредна.
    Историю назад спрашиваем раз за жизнь экземпляра: если у ISS нет таких старых
    значений, иначе спрашивали бы их на каждом цикле.
    """

    def __init__(self, iss: IssClient) -> None:
        self._iss = iss
        self._backfilled: set[RateKind] = set()

    async def load_due(
        self,
        resources: Resources,
        refdata: RefdataClient,
        now: datetime,
        run: Tally | None = None,
    ) -> int:
        run = run or Tally()
        settings = cast(MarketdataSettings, resources.settings)
        database = resources.require_database()
        target = await history_target(refdata, settings, now)
        start = now.date() - timedelta(days=settings.rates_history_days)
        loaded = 0
        for kind, secid in ISS_INDICES.items():
            async with database.session() as session:
                repo = Repository(session)
                first, last = (
                    await repo.first_rate_date(kind, ISS),
                    await repo.last_rate_date(kind, ISS),
                )
            backfill = kind not in self._backfilled
            periods = _rate_periods(start, first, last, target, backfill=backfill)
            if not periods:
                continue
            try:
                values = [
                    v
                    for since, till in periods
                    for v in await self._iss.index_history(secid, since, till)
                ]
            except IssError as exc:
                logger.warning("ISS index %s failed, will retry: %s", secid, exc)
                run.add(failed=1)
                run.error(f"{secid}: {exc}")
                continue
            self._backfilled.add(kind)
            received = moscow_now()
            async with database.session() as session, session.begin():
                await Repository(session).upsert_rates(
                    [
                        {
                            "kind": kind.value,
                            "as_of": day,
                            "source": ISS,
                            "value": value,
                            "received_at": received,
                            "batch_id": None,
                        }
                        for day, value in values
                    ]
                )
            loaded += len(values)
            run.add(done=len(values))
        return loaded


def _rate_periods(
    start: date, first: date | None, last: date | None, target: date, *, backfill: bool
) -> list[tuple[date, date]]:
    """Что догрузить: всё с ``start``, если ставок нет; иначе — назад до ``start``
    (если ``backfill``) и вперёд до ``target``."""
    if first is None or last is None:
        return [(start, target)]
    periods: list[tuple[date, date]] = []
    if backfill and first - start > RATES_SLACK:
        periods.append((start, first - timedelta(days=1)))
    if last < target:
        periods.append((last + timedelta(days=1), target))
    return periods


class CbrRateLoader:
    """Ставка из веб-сервиса Банка России до последнего опубликованного дня: RUONIA
    (решение 148) и ключевая ставка — её история для базиса (решение 157).

    Пока ставки за ожидаемый день нет, ЦБ спрашиваем не чаще ``ruonia_retry_seconds``:
    иначе в торговый день, когда ЦБ не работает, задача спрашивала бы каждые 5 минут.
    Время попытки — в памяти экземпляра: несколько экземпляров спросят по разу, это
    безвредно — ставка на дату записывается поверх. Историю назад, на 5 лет
    (решение 157), — тоже раз за жизнь экземпляра.
    """

    def __init__(self, cbr: CbrClient, kind: RateKind) -> None:
        self._cbr = cbr
        self._kind = kind
        self._tried: datetime | None = None
        self._backfilled = False

    async def load_due(
        self,
        resources: Resources,
        refdata: RefdataClient,
        now: datetime,
        run: Tally | None = None,
    ) -> int:
        run = run or Tally()
        settings = cast(MarketdataSettings, resources.settings)
        database = resources.require_database()
        target = await published_through(refdata, now, settings.ruonia_at)
        start = now.date() - timedelta(days=settings.rates_history_days)
        async with database.session() as session:
            repo = Repository(session)
            first = await repo.first_rate_date(self._kind, CBR)
            last = await repo.last_rate_date(self._kind, CBR)
        # История за 5 лет — для базиса RUONIA к ключевой ставке (решение 157).
        backfill = not self._backfilled and first is not None and first - start > RATES_SLACK
        if last is not None and last >= target and not backfill:
            return 0
        retry = timedelta(seconds=settings.ruonia_retry_seconds)
        if self._tried is not None and now - self._tried < retry:
            return 0
        self._tried = now
        # Последние дни — заново: ЦБ мог исправить ставку задним числом.
        since = (
            start
            if last is None or backfill
            else last - timedelta(days=settings.ruonia_refresh_days)
        )
        try:
            values = await self._cbr.rates(self._kind, since, target)
        except CbrError as exc:
            logger.warning("CBR %s failed, will retry: %s", self._kind.value, exc)
            run.add(failed=1)
            run.error(str(exc))
            return 0
        self._backfilled = True
        received = moscow_now()
        async with database.session() as session, session.begin():
            await Repository(session).upsert_rates(
                [
                    {
                        "kind": self._kind.value,
                        "as_of": day,
                        "source": CBR,
                        "value": value,
                        "received_at": received,
                        "batch_id": None,
                    }
                    for day, value in values
                ]
            )
        run.add(done=len(values))
        return len(values)


async def poll_if_due(
    resources: Resources,
    refdata: RefdataClient,
    iss: IssClient,
    now: datetime,
    run: Tally | None = None,
) -> bool:
    """Опрашивает данные дня ISS, если идут торги и этот слот ещё никто не взял."""
    run = run or Tally()
    settings = cast(MarketdataSettings, resources.settings)
    if not settings.intraday_from <= now.time() <= settings.intraday_till:
        return False
    if not is_trading_day(now.date(), await calendar_around(refdata, now.date())):
        return False
    step = max(1, int(settings.intraday_seconds // 60))
    slot = now.replace(minute=now.minute - now.minute % step, second=0, microsecond=0)
    database = resources.require_database()
    async with database.session() as session, session.begin():
        repo = Repository(session)
        if not await repo.claim_poll(slot):
            return False
        records = await _with_board(repo)
    await run.begin()
    run.note = f"бумаг: {len(records)}"
    try:
        polled, failed = await poll_intraday(database, iss, records, now.date(), run), 0
    except IssError as exc:
        logger.warning("ISS intraday poll failed: %s", exc)
        polled, failed = 0, 1
        run.error(str(exc))
    run.add(done=polled, failed=failed)
    async with database.session() as session, session.begin():
        await Repository(session).finish_poll(slot, moscow_now(), polled, failed)
    return True


def live(records: Sequence[InstrumentRecord], today: date) -> list[InstrumentRecord]:
    """Живые бумаги (решение 153): облигация ещё не погашена; паи — все."""
    return [
        r
        for r in records
        if r.kind != "bond" or r.maturity_date is None or r.maturity_date >= today
    ]


def candle_interval(timeframe: int) -> int:
    """Интервал свечей ISS, из которых собираем бар: бары из целых часов — из часовых свечей,
    остальные — из минутных."""
    return HOURLY if timeframe % HOURLY == 0 else MINUTE


def candle_timeframes(history: Sequence[RuleRecord], now: datetime) -> list[int]:
    """Длины баров ISS по бумаге: часовые и 15-минутные — всегда (решения 153 и 178), а ещё
    таймфрейм DEMA из правила, которое действует сейчас или вступит позже (решение 180):
    по нему DEMA правила и считается. Порядок — по интервалу свечей ISS, затем по длине."""
    rules = [rule_at(history, now), *(r.rule for r in history if r.valid_from > now)]
    wanted = {HOURLY, QUARTER} | {r.dema_timeframe for r in rules if r.dema_timeframe}
    return sorted(wanted, key=lambda t: (-candle_interval(t), t))


async def load_candles_if_due(
    resources: Resources,
    refdata: RefdataClient,
    iss: IssClient,
    now: datetime,
    run: Tally | None = None,
) -> bool:
    """Догружает бары ISS по живым бумагам, если этот слот ещё никто не взял: часовые
    свечи, 15-минутные бары из минутных и бары длины, которую просит правило бумаги.

    В торговый день (и в первый час после него — за последнюю вечернюю свечу) —
    по всем живым бумагам; в остальные дни — только бары, которых по бумаге ещё нет.
    Ошибка по одной бумаге не мешает остальным: она учтена в ``failed``. Слот торгового
    дня виден в журнале, даже если новых баров нет; в другие дни — только с работой.
    """
    run = run or Tally()
    settings = cast(MarketdataSettings, resources.settings)
    step = max(1, int(settings.candles_seconds // 60))
    slot = now.replace(minute=now.minute - now.minute % step, second=0, microsecond=0)
    exceptions = await calendar_around(refdata, now.date())
    trading = is_trading_day(now.date(), exceptions) or (
        now.time() < AFTER_SESSION and is_trading_day(now.date() - timedelta(days=1), exceptions)
    )
    database = resources.require_database()
    async with database.session() as session, session.begin():
        repo = Repository(session)
        if not await repo.claim_candle_poll(slot):
            return False
        records = live(await _with_board(repo), now.date())
        histories = await repo.rules([r.id for r in records])
    if trading:
        await run.begin()
    run.note = f"бумаг: {len(records)}"
    loader = _CandleLoader(
        database,
        iss,
        now=now,
        trading=trading,
        backfill_from=now.date() - timedelta(days=settings.candles_backfill_days),
        run=run,
    )
    for record in records:
        await loader.load(record, candle_timeframes(histories.get(record.id, []), now))
    async with database.session() as session, session.begin():
        await Repository(session).finish_candle_poll(
            slot, moscow_now(), loader.added, loader.failed
        )
    return True


@dataclass
class _CandleLoader:
    """Бары ISS одного слота: что записано и где ошибки."""

    database: Database
    iss: IssClient
    now: datetime
    trading: bool
    backfill_from: date
    run: Tally
    added: int = 0
    failed: int = 0

    async def load(self, record: InstrumentRecord, timeframes: Sequence[int]) -> None:
        """Бары бумаги. Свечи одного интервала спрашиваем у ISS один раз — с самой ранней
        нужной даты — и собираем из них бары всех длин: уже записанные не повторятся."""
        for interval, group in groupby(timeframes, key=candle_interval):
            due: dict[int, date] = {}
            for timeframe in group:
                async with self.database.session() as session:
                    last = await Repository(session).last_candle(record.id, timeframe)
                if last is None or self.trading:
                    due[timeframe] = last.date() if last else self.backfill_from
            if not due:
                continue
            try:
                candles = await self.iss.candles(
                    record.secid, record.kind, cast(str, record.board), min(due.values()), interval
                )
            except IssError as exc:
                for timeframe in due:
                    self._fail(record, timeframe, exc)
                continue
            for timeframe in due:
                await self._save(record, timeframe, candles, interval)

    async def _save(
        self, record: InstrumentRecord, timeframe: int, candles: list[Candle], interval: int
    ) -> None:
        bars = candles if interval == timeframe else resample(candles, timeframe)
        # Закрытый бар закончился не меньше 15 минут назад: данные ISS с задержкой.
        length = timedelta(minutes=timeframe)
        closed = [b for b in bars if b.start + length + ISS_DELAY <= self.now]
        try:
            async with self.database.session() as session, session.begin():
                added = await Repository(session).add_candles(
                    record.id, timeframe, closed, moscow_now()
                )
        except SQLAlchemyError as exc:
            self._fail(record, timeframe, exc)
            return
        self.added += added
        self.run.add(done=added)

    def _fail(self, record: InstrumentRecord, timeframe: int, exc: Exception) -> None:
        logger.warning("ISS %s-min bars for %s failed: %s", timeframe, record.secid, exc)
        self.failed += 1
        self.run.add(failed=1)
        self.run.error(f"{record.secid}, {timeframe}-мин бары: {exc}")


async def _with_board(repo: Repository) -> list[InstrumentRecord]:
    """Бумаги с известным режимом торгов. Пока режима нет, ISS отдал бы строки всех
    режимов сразу (TQOB и SPOB) — такие бумаги ждут следующей сверки со справочником."""
    return [r for r in await repo.instruments() if r.board is not None]


def instruments_worker(settings: MarketdataSettings) -> Worker:
    async def instrument_list(resources: Resources) -> None:
        refdata, database = refdata_client(resources), resources.require_database()
        log = JobLog(database, jobs)
        while True:
            await log.attempt(
                "instruments",
                lambda run: refresh_instruments(database, refdata, run),
                retry_on=_ERRORS,
            )
            await asyncio.sleep(settings.refdata_sync_seconds)

    return instrument_list


def history_worker(
    settings: MarketdataSettings, clock: Callable[[], datetime] = moscow_now
) -> Worker:
    async def iss_history(resources: Resources) -> None:
        refdata, iss = refdata_client(resources), iss_client(resources)
        cbr, rates = cbr_client(resources), RatesLoader(iss)
        ruonia = CbrRateLoader(cbr, RateKind.RUONIA)
        key_rate = CbrRateLoader(cbr, RateKind.KEY_RATE)
        log = JobLog(resources.require_database(), jobs)
        while True:
            # Шаги независимы: сбой итогов торгов не задерживает ставки.
            await log.attempt(
                "iss_history",
                lambda run: load_due_history(resources, refdata, iss, clock(), run),
                retry_on=_ERRORS,
            )
            await log.attempt(
                "iss_rates",
                lambda run: rates.load_due(resources, refdata, clock(), run),
                retry_on=_ERRORS,
            )
            await log.attempt(
                "cbr_ruonia",
                lambda run: ruonia.load_due(resources, refdata, clock(), run),
                retry_on=_ERRORS,
            )
            await log.attempt(
                "cbr_key_rate",
                lambda run: key_rate.load_due(resources, refdata, clock(), run),
                retry_on=_ERRORS,
            )
            await asyncio.sleep(settings.history_check_seconds)

    return iss_history


def intraday_worker(
    settings: MarketdataSettings, clock: Callable[[], datetime] = moscow_now
) -> Worker:
    async def iss_intraday(resources: Resources) -> None:
        refdata, iss = refdata_client(resources), iss_client(resources)
        log = JobLog(resources.require_database(), jobs)
        while True:
            await log.attempt(
                "iss_intraday",
                lambda run: poll_if_due(resources, refdata, iss, clock(), run),
                retry_on=_ERRORS,
            )
            # Проверяем чаще слота, чтобы не пропустить его начало.
            await asyncio.sleep(min(settings.intraday_seconds, 60.0))

    return iss_intraday


def candles_worker(
    settings: MarketdataSettings, clock: Callable[[], datetime] = moscow_now
) -> Worker:
    async def iss_candles(resources: Resources) -> None:
        refdata, iss = refdata_client(resources), iss_client(resources)
        log = JobLog(resources.require_database(), jobs)
        while True:
            await log.attempt(
                "iss_candles",
                lambda run: load_candles_if_due(resources, refdata, iss, clock(), run),
                retry_on=_ERRORS,
            )
            # Проверяем чаще слота, чтобы не пропустить его начало.
            await asyncio.sleep(min(settings.candles_seconds, 60.0))

    return iss_candles
