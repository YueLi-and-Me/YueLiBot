"""持久化 QQ 委托，按登录号、主人和入站编号去重。中断的写入不自动重发。"""

from __future__ import annotations

from dataclasses import asdict
from typing import List, Optional
from uuid import uuid4

import json

from .service import Channel, ManagementError
from .social_intent import Intent
from .store import Row, Store, now


LABELS = {
    'running': '执行中', 'choice': '等你指定对象', 'waiting': '等待对方答复', 'done': '已完成',
    'reporting': '回报中', 'failed': '未完成', 'unknown': '结果待核实', 'cancelled': '已取消',
    'expired': '已过期', 'partial': '已通过申请，后续步骤未确认', 'unreported': '收到答复，回报未确认',
}


class SocialTasks:
    def __init__(self, store: Store) -> None:
        self.store = store
        with store.open() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS social_tasks (
                    id TEXT PRIMARY KEY, account TEXT NOT NULL, owner TEXT NOT NULL, source TEXT NOT NULL,
                    origin INTEGER NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL,
                    state TEXT NOT NULL, intent TEXT NOT NULL, choices TEXT NOT NULL DEFAULT '[]',
                    target TEXT NOT NULL DEFAULT '', receipt TEXT NOT NULL DEFAULT '',
                    sent_row INTEGER NOT NULL DEFAULT 0, answer TEXT NOT NULL DEFAULT '',
                    UNIQUE(account,owner,source)
                );
                CREATE INDEX IF NOT EXISTS social_pending ON social_tasks(account,owner,state,target);
                UPDATE social_tasks SET state='unknown' WHERE state='running';
                UPDATE social_tasks SET state='unreported' WHERE state='reporting';
            """)

    def reserve(self, channel: Channel, source: str, origin: int, intent: Intent) -> str:
        identifier = uuid4().hex[:8]
        with self.store.open() as db:
            cursor = db.execute("""INSERT INTO social_tasks
                (id,account,owner,source,origin,created,expires,state,intent)
                VALUES(?,?,?,?,?,?,?,'running',?) ON CONFLICT(account,owner,source) DO NOTHING""",
                (identifier, channel.account, channel.owner, source, origin, now(), now() + 86400,
                 json.dumps(asdict(intent), ensure_ascii=False)))
            return identifier if cursor.rowcount else ''

    def change(self, identifier: str, state: str, **fields: object) -> None:
        if state not in LABELS or not fields.keys() <= {
                'target', 'receipt', 'choices', 'intent', 'expires', 'sent_row', 'answer'}:
            raise ValueError('委托更新参数错误')
        keys = ['state', *fields]
        with self.store.open() as db:
            db.execute('UPDATE social_tasks SET ' + ','.join(k + '=?' for k in keys) + ' WHERE id=?',
                       (state, *fields.values(), identifier))

    def list(self, channel: Channel, state: str = '', target: str = '') -> List[Row]:
        with self.store.open() as db:
            db.execute("UPDATE social_tasks SET state='expired' WHERE expires<=? AND state IN ('choice','waiting')",
                       (now(),))
            query = 'SELECT * FROM social_tasks WHERE account=? AND owner=?'
            params = [channel.account, channel.owner]
            if state:
                query += ' AND state=?'
                params.append(state)
            else:
                query += " AND json_extract(intent,'$.action') NOT IN ('requests','status','find','select','cancel')"
            if target:
                query += ' AND target=?'
                params.append(target)
            query += ' ORDER BY rowid DESC'
            if not state:
                query += ' LIMIT 10'
            return [dict(r) for r in db.execute(query, params)]

    def claim(self, channel: Channel, identifier: str, expected: str, state: str) -> None:
        """取消、确认和答复竞争同一个条件更新，只有一个处理者可继续。"""
        with self.store.open() as db:
            updated = db.execute("""UPDATE social_tasks SET state=? WHERE id=? AND account=? AND owner=?
                                    AND expires>? AND state=?""",
                                 (state, identifier, channel.account, channel.owner, now(), expected))
            if not updated.rowcount:
                raise ManagementError('该委托已变化或过期。')

    def find_choice(self, channel: Channel, selected: str) -> Optional[Row]:
        choices = self.list(channel, 'choice')
        if not choices:
            return None
        row = choices[0]
        candidates = [item for item in json.loads(row['choices']) if item['id'] == selected]
        if len(candidates) != 1:
            raise ManagementError('这个号码无法唯一匹配刚才的候选，请重新说明委托。')
        return {**row, 'chosen': candidates[0]}
