"""独立保存 QQ 管理数据。账号关系变更不会修改人物、记忆或聊天准入名单。"""

from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from uuid import uuid4

import json
import sqlite3
import time

Row = Dict[str, Any]


def now() -> int:
    return int(time.time())


def number(value: Any) -> str:
    """未解析的 QQ 身份可能为 0，不能将其当作可操作的 QQ 号。"""
    text = str(value)
    return text if text.isascii() and text.isdigit() and 0 < len(text) <= 16 and text[0] != '0' else ''


def text(value: Any, limit: int = 500) -> str:
    return value[:limit] if isinstance(value, str) else ''


def request_record(account: str, payload: Row, source: str) -> Row:
    """统一实时申请、被过滤的好友申请和群系统消息。只在服务端保存原始标识。"""
    if source == 'event':
        kind = payload.get('request_type')
        if kind not in ('friend', 'group'):
            raise ValueError('未知申请类型')
    else:
        kind = source
    group = number(payload.get('group_id'))
    if kind == 'group' and not group:
        raise ValueError('群申请缺少群号')
    flag = payload.get('uid' if kind == 'doubt' else 'flag')
    if type(flag) not in (int, str) or not str(flag).strip() or len(str(flag)) > 2048:
        raise ValueError('申请缺少有效标识')
    flag = str(flag)
    stamp = payload.get('reqTime' if kind == 'doubt' else 'time', 0)
    stamp = int(stamp) if str(stamp).isascii() and str(stamp).isdigit() and len(str(stamp)) <= 13 else 0
    if stamp > 10**11:
        stamp //= 1000
    # 普通好友 flag 可能只标识申请人。相同账号再次申请应当有独立的历史记录。
    identity = [account, kind, group, flag, stamp if kind != 'group' else 0]
    key = sha256(json.dumps(identity).encode()).hexdigest()
    subtype = payload.get('sub_type')
    user = number(payload.get('user_id' if source == 'event' or kind == 'doubt' else 'requester_uin'))
    return {
        'id': key, 'account': account, 'kind': kind, 'flag': flag, 'group_id': group,
        'sub_type': subtype if subtype in ('add', 'invite') else '',
        'user_id': user, 'nickname': text(payload.get('nick' if kind == 'doubt' else 'requester_nick')),
        'group_name': text(payload.get('group_name')), 'invitor': number(payload.get('invitor_uin')),
        'target': number(payload.get('invited_id' if source == 'event' else 'target_uin')),
        'comment': text(payload.get({'event': 'comment', 'doubt': 'msg', 'group': 'message'}[source]), 2000),
        'source': text(payload.get('source')), 'reason': text(payload.get('reason')),
        'received': stamp or now(), 'status': 'external' if payload.get('checked') is True else 'pending',
    }


class Store:
    """每次事务只操作本地文件。不得在持有数据库事务时等待协议响应。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        with self.open() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS accounts (
                    account TEXT PRIMARY KEY, name TEXT NOT NULL, adapter TEXT NOT NULL, seen INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS snapshots (
                    account TEXT, kind TEXT, body TEXT NOT NULL, updated INTEGER NOT NULL,
                    PRIMARY KEY (account, kind)
                );
                CREATE TABLE IF NOT EXISTS requests (
                    id TEXT PRIMARY KEY, account TEXT NOT NULL, received INTEGER NOT NULL,
                    status TEXT NOT NULL, body TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS by_account ON requests(account, status, received DESC);
                CREATE INDEX IF NOT EXISTS by_applicant ON requests(
                    account, json_extract(body,'$.kind'), json_extract(body,'$.flag'), received DESC
                );
                CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY, account TEXT NOT NULL, actor TEXT NOT NULL,
                    operation TEXT NOT NULL, target TEXT NOT NULL, subject TEXT NOT NULL,
                    created INTEGER NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS by_time ON operations(account, created DESC);
            """)
            # 进程中断时远端可能已写入，禁止按失败自动重试。
            db.execute("UPDATE requests SET status='unknown' WHERE status='processing'")
            db.execute("""UPDATE operations SET status='unknown', detail='服务重启，需核对 QQ 实际状态'
                          WHERE status='processing'""")

    @contextmanager
    def open(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=2)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def register(self, account: str, name: str, adapter: str) -> None:
        with self.open() as db:
            db.execute('INSERT OR REPLACE INTO accounts VALUES (?,?,?,?)', (account, name, adapter, now()))

    def accounts(self) -> List[Row]:
        with self.open() as db:
            return [dict(row) for row in db.execute("""
                SELECT a.*, (SELECT count(*) FROM requests r WHERE r.account=a.account
                AND r.status IN ('pending','processing','unknown')) AS pending FROM accounts a ORDER BY seen DESC, account
            """)]

    def save(self, account: str, kind: str, data: Row) -> None:
        body = json.dumps(data, ensure_ascii=False)
        with self.open() as db:
            db.execute('INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?)', (account, kind, body, now()))

    def snapshot(self, account: str, kind: str) -> Optional[Row]:
        with self.open() as db:
            row = db.execute('SELECT body,updated FROM snapshots WHERE account=? AND kind=?',
                             (account, kind)).fetchone()
        if row is None:
            return None
        return {**json.loads(row['body']), 'updated': row['updated']}

    def ingest(self, account: str, items: List[Row], source: str) -> int:
        invalid = 0
        with self.open() as db:
            for payload in items:
                try:
                    entry = request_record(account, payload, source)
                except ValueError:
                    invalid += 1
                    continue
                old = db.execute('SELECT * FROM requests WHERE account=? AND id=?',
                                 (account, entry['id'])).fetchone()
                if old:
                    # 重复推送和补拉只能补充信息，不能让已处理的申请重新变成待办。
                    previous = json.loads(old['body'])
                    updated = {**previous, **{k: v for k, v in entry.items() if v}}
                    updated['received'] = old['received']
                    updated['status'] = old['status']
                    if old['status'] == 'pending' and entry['status'] == 'external':
                        updated['status'] = 'external'
                    entry = updated
                elif entry['kind'] in ('friend', 'doubt') and entry['status'] == 'pending':
                    # 同一申请人复用标识时仅最新一条可操作，保留旧留言与接收时间。
                    previous = db.execute("""SELECT id,received FROM requests WHERE account=?
                        AND json_extract(body,'$.kind')=? AND json_extract(body,'$.flag')=?
                        ORDER BY received DESC LIMIT 1""",
                                          (account, entry['kind'], entry['flag'])).fetchone()
                    if previous:
                        if previous['received'] > entry['received']:
                            entry['status'] = 'superseded'
                        else:
                            db.execute("UPDATE requests SET status='superseded' WHERE id=? AND status='pending'",
                                       (previous['id'],))
                db.execute('INSERT OR REPLACE INTO requests VALUES (?,?,?,?,?)',
                           (entry['id'], account, entry['received'], entry['status'],
                            json.dumps(entry, ensure_ascii=False)))
        return invalid

    def friend_added(self, account: str, user: str) -> None:
        if not user:
            return
        with self.open() as db:
            db.execute("""UPDATE requests SET status='external' WHERE account=? AND status='pending'
                AND json_extract(body, '$.kind') IN ('friend','doubt')
                AND json_extract(body, '$.user_id')=?""", (account, user))

    def request(self, account: str, key: str) -> Optional[Row]:
        with self.open() as db:
            row = db.execute('SELECT body,status FROM requests WHERE account=? AND id=?',
                             (account, key)).fetchone()
        return {**json.loads(row['body']), 'status': row['status']} if row else None

    def history(self, account: str, audit: bool, offset: int, limit: int, status: str = '',
                kind: str = '', search: str = '') -> Row:
        params: List[Any] = [account]
        where = 'account=?'
        if audit:
            table, order = 'operations', 'created DESC, rowid DESC'
        else:
            table, order = 'requests', 'received DESC, rowid DESC'
            if status == 'history':
                where += " AND status NOT IN ('pending','processing','unknown')"
            elif status == 'pending':
                where += " AND status IN ('pending','processing','unknown')"
            if kind:
                where += " AND json_extract(body,'$.kind')=?"
                params.append(kind)
            if search:
                keys = ('user_id', 'nickname', 'comment', 'group_name', 'group_id', 'invitor', 'target')
                where += ' AND (' + ' OR '.join(
                    f"instr(lower(json_extract(body,'$.{key}')),lower(?))>0" for key in keys
                ) + ')'
                params.extend([search] * len(keys))
        with self.open() as db:
            total = db.execute(f'SELECT count(*) FROM {table} WHERE {where}', params).fetchone()[0]
            rows = db.execute(f'SELECT * FROM {table} WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?',
                              [*params, limit, offset]).fetchall()
        if audit:
            return {'total': total, 'items': [dict(row) for row in rows]}
        items = []
        for row in rows:
            data = json.loads(row['body'])
            del data['flag']
            data['status'] = row['status']
            items.append(data)
        return {'total': total, 'items': items}

    def begin(self, account: str, actor: str, op: str, target: str, subject: str,
              request_id: str = '', expected: str = 'pending') -> str:
        operation_id = uuid4().hex
        with self.open() as db:
            if request_id:
                cursor = db.execute("""UPDATE requests SET status='processing'
                    WHERE id=? AND account=? AND status=?""", (request_id, account, expected))
                if cursor.rowcount != 1:
                    raise ValueError('申请已变更，请刷新后查看')
            db.execute("INSERT INTO operations VALUES (?,?,?,?,?,?,?,'processing','')",
                       (operation_id, account, actor, op, target, subject, now()))
        return operation_id

    @staticmethod
    def _has_newer(db: sqlite3.Connection, key: str) -> bool:
        """同一好友标识下有更新的申请时，旧申请不可恢复为待办。"""
        row = db.execute("""SELECT 1 FROM requests old JOIN requests newer
            ON newer.account=old.account AND newer.received>old.received
            AND json_extract(newer.body,'$.kind')=json_extract(old.body,'$.kind')
            AND json_extract(newer.body,'$.flag')=json_extract(old.body,'$.flag')
            WHERE old.id=? AND json_extract(old.body,'$.kind') IN ('friend','doubt') LIMIT 1""",
                         (key,)).fetchone()
        return row is not None

    def has_newer(self, key: str) -> bool:
        with self.open() as db:
            return self._has_newer(db, key)

    def finish(self, operation_id: str, status: str, detail: str, request_id: str = '',
               decision: str = '') -> None:
        with self.open() as db:
            db.execute('UPDATE operations SET status=?, detail=? WHERE id=?', (status, detail, operation_id))
            if request_id:
                if decision == 'pending' and self._has_newer(db, request_id):
                    decision = 'superseded'
                db.execute('UPDATE requests SET status=? WHERE id=?', (decision, request_id))
