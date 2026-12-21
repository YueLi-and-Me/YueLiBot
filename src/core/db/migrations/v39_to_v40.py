"""v39 -> v40：建立群聊回复关联，不按相邻消息或昵称推断历史回复对象。"""

import sqlite3

from .registry import register

from src.core.db.schema import GROUP_REPLIES_INDEX, GROUP_REPLIES_TABLE


@register(39)
def migrate(db: sqlite3.Connection) -> None:
    """旧消息没有持久化投递凭据，从升级后第一次成功投递开始记。"""
    db.execute(GROUP_REPLIES_TABLE)
    db.execute(GROUP_REPLIES_INDEX)
