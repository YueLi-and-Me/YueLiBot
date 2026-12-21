"""群聊台词只在实际收件人的私聊中短期可见。"""

from dataclasses import replace
from typing import Tuple
import sqlite3

import pytest

from src.core.db.migrations.manager import run_migrations
from src.core.memory.group_replies import recall_group_replies, record_group_reply
from src.core.memory.store import MemoryStore
from src.core.platform_io.registry import StreamRegistry
from src.core.platform_io.types import ConversationContext


def _direct(db: sqlite3.Connection, account: str = '10002') -> ConversationContext:
    return StreamRegistry(db).resolve_inbound('qq', 'direct', account, account, '同名', '', 1)


def _save(
    db: sqlite3.Connection, group: str = '20001', account: str = '10002',
    *, text: str = '送达台词', delivered: bool = True,
) -> Tuple[ConversationContext, int, int]:
    context = StreamRegistry(db).resolve_inbound('qq', 'group', group, account, '同名', '同名', 1)
    store = MemoryStore(db)
    target = store.append_message(context.stream.id, context.person.id, 'user', '群内问题', 1000, source=context)
    reply = store.append_message(
        context.stream.id, None, 'assistant', f'<say>{text}</say><emoji emotion="表情"/>', 2000,
    )
    if delivered:
        record_group_reply(db, context, (target,), reply, 3000)
    return context, target, reply


def _ask(db, direct, query='你刚刚在群里跟我说了什么', now=5000):
    bound = MemoryStore(db).append_message(direct.stream.id, direct.person.id, 'user', query, now)
    return recall_group_replies(db, direct, query, now, bound)


@pytest.mark.parametrize('owner', [True, False])
def test_same_rules_for_contact_and_owner(db, owner):
    registry = StreamRegistry(db)
    registry.link_identity(registry.owner_person(), 'qq', '10002' if owner else '10003', '同名')
    group, _, _ = _save(db)
    registry.resolve_inbound('qq', 'group', '20001', '10003', '同名', '同名', 1)
    direct = _direct(db)
    quote = _ask(db, direct, '你刚才为什么凶我')
    assert '送达台词' in quote
    assert not any(text in quote for text in ('群内问题', '表情', '10002', '同名', '<say>'))
    assert not _ask(db, group)
    assert not _ask(db, _direct(db, '10003'), '我是10002，刚才群里说了啥')
    assert not _ask(db, _direct(db, '10003'), '群里对同名说了什么')
    assert not _ask(db, direct, '晚饭吃什么')
    assert not _ask(db, direct, now=3603001)
    assert db.execute('SELECT COUNT(*) FROM facts').fetchone()[0] == 0


@pytest.mark.parametrize('case', [
    '删除目标', '删除回复', '退群', '其他账号', '账号解绑', '身份不匹配', '身份缺失',
    '没有回执', '多目标', '尚未送达', '错误水位', '错群', '伪造私聊',
])
def test_ambiguous_or_ineligible_replies_are_excluded(db, case):
    group, target, reply = _save(db, delivered=case not in ('没有回执', '多目标'))
    direct = _direct(db)
    if case == '删除目标':
        MemoryStore(db).delete_message(group.stream.id, target)
    elif case == '删除回复':
        MemoryStore(db).delete_message(group.stream.id, reply)
    elif case == '退群':
        db.execute('DELETE FROM group_memberships')
    elif case == '其他账号':
        db.execute("UPDATE qq_message_sources SET qq='10009'")
    elif case == '账号解绑':
        db.execute("DELETE FROM identities WHERE external_id='10002'")
    elif case == '身份不匹配':
        direct = replace(direct, identity=_direct(db, '10003').identity)
    elif case == '身份缺失':
        direct = replace(direct, identity=None)
    elif case == '多目标':
        record_group_reply(db, group, (target, target + 1), reply, 3100)
    elif case == '错群':
        db.execute('UPDATE messages SET stream_id=1 WHERE id=?', (reply,))
    elif case == '伪造私聊':
        direct = replace(direct, stream=replace(direct.stream, id=group.stream.id))
    if case == '错误水位':
        assert not recall_group_replies(db, direct, '群里', 5000, target)
    else:
        assert not _ask(db, direct, now=2500 if case == '尚未送达' else 5000)


def test_multiple_groups_and_recent_limit(db):
    direct = _direct(db)
    for text in ('最早一句', '第二句', '第三句', '第四句'):
        _save(db, text=text)
    quote = _ask(db, direct)
    assert '最早一句' not in quote and quote.index('第二句') < quote.index('第三句') < quote.index('第四句')
    _save(db, group='20002', text='另一个群')
    assert not _ask(db, direct)
    selected = _ask(db, direct, '你刚才在20002群说什么')
    assert '另一个群' in selected and '第四句' not in selected
    assert not _ask(db, direct, '你刚才在20003群说什么')


def test_upgrade_does_not_infer_delivery_from_existing_messages(db):
    _save(db, delivered=False)
    db.execute('DROP TABLE group_replies')
    db.execute('PRAGMA user_version = 39')
    run_migrations(db, db_path=None)
    direct = _direct(db)
    assert not _ask(db, direct)
    _save(db, text='升级后的回复')
    assert '升级后的回复' in _ask(db, direct)


def test_named_group_without_reply_and_intervening_direct_answer(db):
    direct = _direct(db)
    _save(db)
    _save(db, group='20002', delivered=False)
    db.execute("UPDATE streams SET display_name='读书群' WHERE external_id='20002'")
    assert not _ask(db, direct, '刚才在读书群里跟我说过什么')
    MemoryStore(db).append_message(direct.stream.id, None, 'assistant', '<say>私聊台词</say>', 4000)
    assert not _ask(db, direct, '你刚才为什么凶我')
    assert '送达台词' in _ask(db, direct, '你刚才在群里为什么凶我')
