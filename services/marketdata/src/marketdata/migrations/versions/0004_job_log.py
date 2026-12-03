"""Журнал фоновых задач (решение 179): запуски и отметки проверок.

Миграции пишутся только вперёд: откат делается новой миграцией.
"""

from am_common.jobs import create_job_tables

revision = "0004"
down_revision = "0003"


def upgrade() -> None:
    create_job_tables()
