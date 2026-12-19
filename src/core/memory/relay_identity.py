"""转述只关联已登记的人物，转发里的账号和 UID 都不用于创建或合并档案。"""

from typing import Set, Tuple
import re
import sqlite3

from src.core.platform_io.types import ConversationContext

# 仅在主人亲写的独立消息中解释确认语句。确认本身没有分享权限。
_CONFIRM = re.compile(
    r'(?:上条|刚才)?转发(?:里|中)(?:的)?(?P<name>[^，。！？\r\n]{1,48}?)'
    r'(?:就是|是)(?:群里(?:的)?)?\s*(?:QQ(?:号)?\s*)?(?P<account>[1-9][0-9]{4,11})[。！!]?',
    re.IGNORECASE,
)
# 整句匹配，避免把反问、假设、引用以及否定句当成确认。
_LABEL = r'[^，,。！!？?「」“”\s]{1,48}?'
_GROUP = r'(?:咱们|我们)?群(?:里|中)(?:的|那个)?\s*'
_NATURAL = re.compile(
    rf'(?:上条|刚才)?转发(?:消息|记录)?(?:里|中)的?\s*(?P<name>{_LABEL})\s*'
    rf'(?:就是|是)\s*{_GROUP}(?P<member>{_LABEL})[。！!]?'
)
_SAME = re.compile(
    rf'(?:(?:刚才)?转发(?:里|中)的?(?P<name>{_LABEL})|[他她])(?:和|跟){_GROUP}'
    rf'(?P<member>{_LABEL})(?:就是|是)同一个人[。！!]?'
)
_WINDOW = 300_000
REGISTERED = '按已登记的 QQ 号关联'
CONFIRMED = '转述人已确认当事人'
RECOGNIZED = '按转述人此前确认的称呼关联'


def previous_source(db: sqlite3.Connection, context: ConversationContext, mid: int, now: int) -> int | None:
    """只能补充紧邻的本人消息。身份确认后还可紧接着发一条独立的传话说明。"""
    row = db.execute(
        """SELECT id FROM messages WHERE stream_id=? AND id<? AND role='user'
           AND sender_person_id=? AND created_at BETWEEN ? AND ? ORDER BY id DESC LIMIT 1""",
        (context.stream.id, mid, context.person.id, now - _WINDOW, now),
    ).fetchone()
    if not row:
        return None
    confirmation = db.execute(
        """SELECT c.message_id FROM relay_confirmations c JOIN messages m ON m.id=c.message_id
           WHERE c.confirmation_id=? AND m.stream_id=? AND m.sender_person_id=? AND m.created_at>=?""",
        (row[0], context.stream.id, context.person.id, now - _WINDOW),
    ).fetchone()
    return confirmation[0] if confirmation else row[0]


def confirmed_people(
    db: sqlite3.Connection, context: ConversationContext, name: str, *,
    group: int | None = None, authored: bool = False,
) -> Set[int]:
    """只认同一转述人、同一私聊、双方仍在的共同群。只有主人亲写的说明可以用简称。"""
    if not name or name.isdecimal():
        return set()
    rows = db.execute(
        """SELECT DISTINCT c.subject_id FROM relay_confirmations c
           JOIN relay_events e USING(message_id, subject_id)
           JOIN group_memberships a ON a.stream_id=c.group_stream AND a.person_id=c.subject_id
           JOIN group_memberships b ON b.stream_id=c.group_stream AND b.person_id=e.relayer_id
           JOIN identities i ON i.person_id=c.subject_id AND i.platform='qq'
           WHERE e.relayer_id=:owner AND e.source_stream=:stream
           AND (:g IS NULL OR c.group_stream=:g)
           AND (e.source_name=:name OR (:short AND substr(e.source_name,1,length(:name))=:name))""",
        dict(owner=context.person.id, stream=context.stream.id, name=name, g=group,
             short=(authored or group is not None) and len(name) >= 2),
    )
    return {row[0] for row in rows}


def _matches(label: str, short: str) -> bool:
    """简称至少两个字。完整名称和其他人的简称重合也算歧义。"""
    return label == short or (len(short) >= 2 and label.startswith(short))


def _by_name(
    db: sqlite3.Connection, context: ConversationContext, source: int, match: re.Match[str],
) -> Tuple[str, str] | None:
    """只在紧邻的转发发言者和已登记的共同群成员之间寻找唯一对应。"""
    name, member = match['name'], match['member']
    if member.isdecimal() or member.endswith(('吗', '么', '吧', '嘛', '呢')):
        return None
    labels = [row[0] for row in db.execute(
        'SELECT source_name FROM relay_pending WHERE message_id=?', (source,),
    ) if not name or _matches(row[0], name)]
    if len(labels) != 1:
        return None
    rows = db.execute(
        """SELECT DISTINCT i.person_id,i.external_id,i.display_name,g.group_card FROM identities i
           JOIN group_memberships g ON g.person_id=i.person_id
           JOIN group_memberships r ON r.stream_id=g.stream_id AND r.person_id=?
           JOIN streams s ON s.id=g.stream_id AND s.kind='group' AND s.platform='qq'
           WHERE i.platform='qq' AND i.person_id<>r.person_id""",
        (context.person.id,),
    )
    accounts = {account for _, account, nickname, card in rows
                if _matches(nickname, member) or _matches(card, member)}
    if len(accounts) != 1:
        return None
    return accounts.pop(), labels[0]


def _confirm(
    db: sqlite3.Connection, context: ConversationContext, source: int, mid: int,
    account: str, name: str,
) -> None:
    """按已核对的完整账号复核共同群，不能改派有确定归属的原话。"""
    contacts = db.execute(
        """SELECT i.person_id, i.display_name, g.stream_id, g.group_card FROM identities i
           JOIN group_memberships g ON g.person_id=i.person_id
           JOIN group_memberships r ON r.stream_id=g.stream_id AND r.person_id=?
           JOIN streams s ON s.id=g.stream_id AND s.kind='group' AND s.platform='qq'
           WHERE i.platform='qq' AND i.external_id=? AND i.person_id<>r.person_id""",
        (context.person.id, account),
    ).fetchall()
    if len(contacts) != 1:
        return
    subject, nickname, group, card = contacts[0]
    # 只说账号时，姓名或名片必须能和原话对上；不同称呼需要明确说出对应关系。
    names = {name} if name else {nickname, card} - {''}
    pending = [row for row in db.execute(
        'SELECT source_name, excerpt, relay_line FROM relay_pending WHERE message_id=?', (source,),
    ) if row[0] in names and row[1]]
    events = db.execute(
        """SELECT subject_id, source_name FROM relay_events WHERE message_id=?
           AND relayer_id=? AND source_stream=?""", (source, context.person.id, context.stream.id),
    ).fetchall()
    selected = [row for row in events if row[1] in names]
    if len(selected) + len(pending) != 1:
        return
    if pending:
        if any(row[0] == subject for row in events):
            return
        label, excerpt, line = pending[0]
        db.execute(
            """INSERT INTO relay_events
               (message_id, subject_id, relayer_id, source_stream, source_name, evidence, excerpt, relay_line)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (source, subject, context.person.id, context.stream.id, label, CONFIRMED, excerpt, line),
        )
    elif selected[0][0] != subject:
        return
    else:
        db.execute(
            'UPDATE relay_events SET evidence=? WHERE message_id=? AND subject_id=?',
            (CONFIRMED, source, subject),
        )
    db.execute(
        """INSERT INTO relay_confirmations(message_id,subject_id,confirmation_id,group_stream)
           VALUES (?,?,?,?) ON CONFLICT(message_id,subject_id) DO NOTHING""",
        (source, subject, mid, group),
    )


def process_confirmation(
    db: sqlite3.Connection, context: ConversationContext, mid: int, now: int, text: str, who: str,
) -> None:
    """处理上一份转发的确认，待确认数据不能延续到无关会话或下一条消息。"""
    explicit = _CONFIRM.fullmatch(text)
    natural = _NATURAL.fullmatch(text) or _SAME.fullmatch(text)
    if explicit or natural or who.isdecimal():
        source = previous_source(db, context, mid, now)
        if source is not None:
            if explicit:
                resolved = explicit['account'], explicit['name'].strip()
            elif natural:
                resolved = _by_name(db, context, source, natural)
            else:
                resolved = who, ''
            if resolved:
                _confirm(db, context, source, mid, *resolved)
    # 从少量待确认行反查主键，避免每条私聊都枚举整段历史。
    db.execute(
        """DELETE FROM relay_pending WHERE message_id<? AND EXISTS (
           SELECT 1 FROM messages m WHERE m.id=relay_pending.message_id
           AND m.stream_id=? AND m.sender_person_id=?)""",
        (mid, context.stream.id, context.person.id),
    )
