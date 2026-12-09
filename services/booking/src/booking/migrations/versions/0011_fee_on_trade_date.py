"""Решение 184: комиссия по сделке списывается в дату сделки.

Уже введённые сделки — и их будущие версии — списывают комиссию по-прежнему, в дату
расчётов: история не меняется. Новые сделки — в дату сделки.
Миграции пишутся только вперёд: откат делается новой миграцией.
"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"


def upgrade() -> None:
    op.add_column(
        "trade_version",
        sa.Column("fee_on_trade_date", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.alter_column("trade_version", "fee_on_trade_date", server_default=sa.true())
