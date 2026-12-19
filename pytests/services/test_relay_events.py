"""转述事件不能跨越发送者、原始会话或明确的分享范围。"""

from typing import Tuple
import sqlite3

import pytest

from src.core.config.schema import Config
from src.core.db.migrations.manager import run_migrations
from src.core.memory.relay import recall_relays, remember_response
from src.core.memory.store import MemoryStore
from src.core.platform_io.forward import ForwardMessagePart, ForwardMessageTree, ForwardNode
from src.core.platform_io.registry import StreamRegistry
from src.core.platform_io.types import ConversationContext, InboundMessage
from src.core.services.chat import ChatService
from src.core.services.chat.forward_links import link_local_forwards


def _contacts(db: sqlite3.Connection) -> Tuple[ConversationContext, ConversationContext, ConversationContext]:
    registry = StreamRegistry(db)
    registry.link_identity(registry.owner_person(), 'qq', '10001', '小林')
    direct = registry.resolve_inbound('qq', 'direct', '10001', '10001', '小林', '', 1)
    owner = registry.resolve_inbound('qq', 'group', '20001', '10001', '小林', '', 1)
    subject = registry.resolve_inbound('qq', 'group', '20001', '10002', '蓝莓同学', '', 1)
    return direct, owner, subject


def _forward(context: ConversationContext, account: str = '99001') -> InboundMessage:
    tree = ForwardMessageTree(tuple(
        ForwardNode('蓝莓同学', (ForwardMessagePart.text_part(line),), account)
        for line in ['传下去', '明晚天台看流星雨', '私下商量的惊喜不要告诉其他人']
    ))
    return InboundMessage(text='[转发消息]', context=context, forward_messages=(tree,))


def _save(db: sqlite3.Connection, inbound: InboundMessage) -> int:
    return MemoryStore(db).append_message(
        inbound.context.stream.id, inbound.context.person.id, 'user', inbound.text,
        10000, source=inbound.context, inbound=inbound,
    )


def _recall(db, context, at=100, enabled=True):
    return recall_relays(db, context, '蓝莓说的流星雨', 15000, at, private_in_group=enabled)


def test_two_stage_relay_and_revocation(db):
    direct, owner, subject = _contacts(db)
    source = _save(db, _forward(direct))
    assert not _recall(db, owner)
    approval = _save(db, InboundMessage(text='蓝莓让我传下去', context=direct))
    response = MemoryStore(db).append_message(direct.stream.id, None, 'assistant', '<say>私下的回复</say>', 10100)
    remember_response(db, direct, (approval,), response)
    assert '私下的回复' in _recall(db, direct)
    assert '私下的回复' not in _recall(db, direct, approval)
    assert not _recall(db, owner, source)
    assert not _recall(db, subject, enabled=False)
    for person in (subject, owner):
        hint = _recall(db, person)
        assert '明晚天台看流星雨' in hint and '小林转述了蓝莓同学' in hint
        assert '已回应过' in hint
        assert '私下' not in hint and '99001' not in hint
    registry = StreamRegistry(db)
    assert registry.find_person_by_identity('qq', '99001') is None
    stranger = registry.resolve_inbound('qq', 'group', '20001', '10003', '访客', '', 3)
    assert not _recall(db, stranger)
    other = registry.resolve_inbound('qq', 'group', '20002', '10002', '蓝莓同学', '', 3)
    assert not _recall(db, other)
    MemoryStore(db).delete_message(direct.stream.id, approval)
    assert not _recall(db, subject)
    assert db.execute('SELECT count(*) FROM facts').fetchone()[0] == 0


@pytest.mark.parametrize('case', ['重名', '账号冲突', '多群', '伪造说明', '无关补发', '授权已撤回'])
def test_ambiguous_or_unapproved_relay_stays_private(db, case):
    direct, owner, subject = _contacts(db)
    registry = StreamRegistry(db)
    if case == '重名':
        registry.resolve_inbound('qq', 'group', '20001', '10009', '蓝莓同学', '', 2)
    if case == '多群':
        registry.resolve_inbound('qq', 'group', '20002', '10002', '蓝莓同学', '', 2)
        registry.resolve_inbound('qq', 'group', '20002', '10001', '小林', '', 2)
    source = _save(db, _forward(direct, '10001' if case == '账号冲突' else '99001'))
    if case == '无关补发':
        _save(db, InboundMessage(text='换个话题', context=direct))
    _save(db, InboundMessage(
        text='蓝莓让我传下去', authored_text='' if case == '伪造说明' else None, context=direct,
    ))
    if case == '授权已撤回':
        MemoryStore(db).delete_message(direct.stream.id, source)
    assert not _recall(db, subject)
    assert not _recall(db, owner)


def test_plain_report_private_and_survives_migration(db):
    direct, _, subject = _contacts(db)
    db.execute('DROP TABLE relay_events')
    db.execute('PRAGMA user_version = 37')
    run_migrations(db, db_path=None)
    _save(db, InboundMessage(text='蓝莓同学让我转告你：明晚看流星雨', context=direct))
    assert '明晚看流星雨' in _recall(db, direct)
    assert not _recall(db, subject)


async def test_relay_reaches_both_prompt_stages(db):
    direct, owner, subject = _contacts(db)
    cfg = Config()
    cfg.conversation.private_facts_in_group = True

    async def emit(*args):
        pass

    chat = ChatService(db, None, None, None, emit, cfg=cfg)
    await chat.send(_forward(direct, '10002'))
    await chat.send(InboundMessage(text='蓝莓让我传下去', context=direct))
    incoming = InboundMessage(text='今晚的流星雨呢', context=subject)
    await chat.send(incoming)
    watermark = chat.memory.latest_message_id(subject.stream.id)
    now = chat.memory.last_message_at(subject.stream.id)
    prepared = chat._prepare_turn_context(subject, incoming.text, now, user_message_id_watermark=watermark)
    for decision in (True, False):
        prompt = chat._render_prepared_context(prepared, decision_only=decision, record_retrieval_trace=False)
        assert any('明晚天台看流星雨' in item['content'] and item['role'] == 'user' for item in prompt)
        assert '私下商量' not in str(prompt)
    mixed = chat._prepare_turn_context(
        subject, incoming.text, now, user_message_id_watermark=watermark,
        batch_person_ids=(subject.person.id, owner.person.id),
    )
    assert not mixed.relay_context


def test_owner_can_share_a_single_attributed_statement(db):
    direct, _, subject = _contacts(db)
    _save(db, InboundMessage(text='蓝莓同学让我转告大家：明晚天台看流星雨', context=direct))
    assert '明晚天台看流星雨' in _recall(db, subject)


def test_local_card_matches_only_one_exchange_in_same_direct_stream(db):
    direct, owner, _ = _contacts(db)
    store = MemoryStore(db)
    card = ForwardMessagePart.text_part(
        '[聊天记录卡片：小林和小夏的聊天记录｜小林：（聊天记录）｜小夏：带上望远镜｜小夏：明晚我们天台见｜卡片只带预览，打不开]'
    )
    tree = ForwardMessageTree((ForwardNode('小林', (card,), '10001'),))
    inbound = InboundMessage(context=direct, text='[转发消息]', forward_messages=(tree,))
    for index, stream in enumerate((owner.stream.id, direct.stream.id, direct.stream.id)):
        source_id = store.append_message(stream, direct.person.id, 'user', '[转发消息：蓝莓：看流星雨]')
        store.append_message(stream, direct.person.id, 'user', '这句不能带出去')
        reply_id = store.append_message(stream, None, 'assistant', '<say>带上望远镜，明晚我们天台见</say>')
        linked = link_local_forwards(db, inbound, reply_id + 1, '小夏')
        parts = linked.forward_messages[0].nodes[0].parts
        if index != 1:
            assert parts == (card,)
        else:
            assert parts[-1].nested is not None
            assert f'消息 [{source_id}]' in str(parts[-1].nested)
            assert '这句不能带出去' not in str(parts[-1].nested)
            assert link_local_forwards(db, inbound, reply_id, '小夏') == inbound


def test_known_qq_survives_rename_without_creating_a_new_identity(db):
    direct, _, subject = _contacts(db)
    registry = StreamRegistry(db)
    registry.resolve_inbound('qq', 'group', '20001', '10002', '月下观星', '', 2)
    _save(db, _forward(direct, '10002'))
    _save(db, InboundMessage(text='月下观星让我传下去', context=direct))
    hint = _recall(db, subject)
    assert '月下观星' in hint and '按已登记的 QQ 号关联' in hint and '10002' not in hint
    assert registry.find_person_by_identity('qq', '10002').id == subject.person.id


def test_qq_disambiguates_same_name_but_never_redirects_conflicting_account(db):
    direct, _, subject = _contacts(db)
    registry = StreamRegistry(db)
    other = registry.resolve_inbound('qq', 'group', '20001', '10003', '蓝莓同学', '', 2)
    _save(db, _forward(direct, '10002'))
    _save(db, InboundMessage(text='10002让我传下去', context=direct))
    assert '流星雨' in _recall(db, subject) and not _recall(db, other)
    registry.resolve_inbound('qq', 'group', '20001', '10003', '橙子', '', 3)
    mid = _save(db, _forward(direct, '10003'))
    assert not db.execute('SELECT 1 FROM relay_events WHERE message_id=?', (mid,)).fetchone()


def test_reused_forward_id_does_not_assign_all_nodes_to_one_person(db):
    direct, _, subject = _contacts(db)
    member = StreamRegistry(db).resolve_inbound('qq', 'group', '20001', '10003', '小鹿', '', 2)
    tree = ForwardMessageTree((
        ForwardNode('蓝莓同学', (ForwardMessagePart.text_part('观星'),), '10002'),
        ForwardNode('小鹿', (ForwardMessagePart.text_part('露营'),), '10002'),
    ))
    _save(db, InboundMessage(text='[转发消息]', context=direct, forward_messages=(tree,)))
    result = db.execute('SELECT subject_id, excerpt, evidence FROM relay_events').fetchall()
    assert {r[0]: r[1] for r in result} == {subject.person.id: '观星', member.person.id: '露营'}
    assert all('未核实' in r[2] for r in result)
