"""v38 -> v39：保存转述人明确确认的归属，不把旧昵称匹配升级为确认。"""

import sqlite3

from .registry import register

from src.core.db.schema import RELAY_CONFIRMATIONS_TABLE, RELAY_PENDING_TABLE, RELAY_REVOKE_CONFIRMATION


@register(38)
def migrate(db: sqlite3.Connection) -> None:
    """旧事件和原有分享范围原样保留。"""
    db.execute(RELAY_PENDING_TABLE)
    db.execute(RELAY_CONFIRMATIONS_TABLE)
    db.execute(RELAY_REVOKE_CONFIRMATION)
