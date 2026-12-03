"""Журнал фоновых задач (решение 179): запуски и отметки проверок.

Миграции пишутся только вперёд: откат делается новой миграцией.
"""

from am_common.jobs import create_job_tables

revision = "0010"
down_revision = "0009"


def upgrade() -> None:
    create_job_tables()
