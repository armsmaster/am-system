"""Ежедневная синхронизация справочника с MOEX ISS.

Каждые несколько минут фоновая задача проверяет: наступило ли время
синхронизации и выполнялась ли она сегодня. Запись в таблице ``sync_run``
гарантирует, что при нескольких экземплярах сервиса синхронизацию
выполнит один из них. Зависший запуск (экземпляр упал посередине)
через час заберёт другой экземпляр. Запуск с ошибками (ISS не ответил
по части бумаг) через час повторится целиком: повторная сверка бумаги,
у которой ничего не изменилось, новой версии не создаёт.

Проверки и запуски сверки пишутся в журнал задач (решение 179).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError

from am_common.app import Resources, Worker
from am_common.clock import moscow_now
from am_common.events import SYSTEM_ACTOR
from am_common.jobs import Job, JobLog, Tally, every
from refdata.commands import sync_all
from refdata.db import jobs
from refdata.iss import IssClient
from refdata.repository import Repository
from refdata.settings import RefdataSettings

logger = logging.getLogger(__name__)

RETRY_AFTER = timedelta(hours=1)


def job_catalog(settings: RefdataSettings) -> list[Job]:
    """Задачи сервиса в журнале."""
    schedule = (
        f"ежедневно после {settings.sync_at:%H:%M}, проверка {every(settings.sync_check_seconds)}"
    )
    return [
        Job(
            "iss_sync",
            "Сверка справочника с ISS",
            schedule,
            "бумаги",
            check_seconds=settings.sync_check_seconds,
        )
    ]


async def run_daily_sync_if_due(
    resources: Resources, settings: RefdataSettings, now: datetime, run: Tally | None = None
) -> bool:
    """Выполняет сегодняшнюю синхронизацию, если пора и её ещё никто не выполнил.

    В итог работы — сколько бумаг сверено, по скольким ISS не ответил, сколько новых версий.
    """
    run = run or Tally()
    if now.time() < settings.sync_at:
        return False
    database = resources.require_database()
    async with database.session() as session, session.begin():
        claimed = await Repository(session).claim_sync_run(now.date(), now, RETRY_AFTER)
    if not claimed:
        return False

    await run.begin()
    iss = IssClient(resources.http, settings.iss_url, timeout=settings.iss_timeout)
    stats = await sync_all(database, iss, SYSTEM_ACTOR, clock=lambda: now)
    async with database.session() as session, session.begin():
        await Repository(session).finish_sync_run(
            now.date(), moscow_now(), stats.checked, stats.changed, stats.failed
        )
    run.add(done=stats.checked - stats.failed, failed=stats.failed)
    for error in stats.errors:
        run.error(error)
    run.note = f"новых версий: {stats.changed}"
    logger.info(
        "daily ISS sync: checked=%s changed=%s failed=%s",
        stats.checked,
        stats.changed,
        stats.failed,
    )
    return True


def daily_sync_worker(
    settings: RefdataSettings, clock: Callable[[], datetime] = moscow_now
) -> Worker:
    async def daily_iss_sync(resources: Resources) -> None:
        log = JobLog(resources.require_database(), jobs)
        while True:
            await log.attempt(
                "iss_sync",
                lambda run: run_daily_sync_if_due(resources, settings, clock(), run),
                retry_on=(SQLAlchemyError, OSError),
            )
            await asyncio.sleep(settings.sync_check_seconds)

    return daily_iss_sync
