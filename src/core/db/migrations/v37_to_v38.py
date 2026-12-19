"""v37 -> v38：保留转述来源和授权范围，旧聊天不推定群内分享许可。"""

import sqlite3

from .registry import register

from src.core.db.schema import RELAY_EVENTS_INDEX, RELAY_EVENTS_TABLE


@register(37)
def migrate(db: sqlite3.Connection) -> None:
    """新表没有历史前身，沿用新库建表语句，事务由迁移管理器提交。"""
    db.execute(RELAY_EVENTS_TABLE)
    db.execute(RELAY_EVENTS_INDEX)
