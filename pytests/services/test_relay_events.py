"""转述事件不能跨越发送者、原始会话或明确的分享范围。"""

from dataclasses import replace
from typing import Tuple
import pytest
import sqlite3

from src.core.agent.fact_extract import Participant, render_known_facts
from src.core.config.schema import Config
from src.core.db.migrations.manager import run_migrations
from src.core.memory.relay import recall_relays, remember_response
from src.core.memory.store import FactInput, MemoryStore
from src.core.platform_io.forward import ForwardMessagePart, ForwardMessageTree, ForwardNode
from src.core.platform_io.registry import StreamRegistry
from src.core.platform_io.types import ConversationContext, InboundMessage
from src.core.services.chat import ChatService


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


def test_known_qq_survives_rename_without_creating_a_new_identity(db):
    direct, _, subject = _contacts(db)
    registry = StreamRegistry(db)
    registry.resolve_inbound('qq', 'group', '20001', '10002', '月下观星', '', 2)
    _save(db, _forward(direct, '10002'))
    _save(db, InboundMessage(text='月下观星让我传下去', context=direct))
    hint = _recall(db, subject)
    assert '月下观星' in hint and '按已登记的 QQ 号关联' in _recall(db, direct) and '关联' not in hint and '10002' not in hint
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


def _masked(direct: ConversationContext, alias: str) -> InboundMessage:
    # 不同发言人、不同转发都可能收到相同的数字编号。
    return InboundMessage(
        text='[转发消息]', context=direct, forward_messages=(ForwardMessageTree(tuple(
            ForwardNode(alias, (ForwardMessagePart.text_part(text),), '99999')
            for text in ('传下去', '明晚看流星雨', '不能公开的备注')
        )),),
    )


def test_private_confirmation_tracks_person_through_rename_without_consent_to_share(db):
    direct, owner, subject = _contacts(db)
    _save(db, _masked(direct, '晚风'))
    proof = _save(db, InboundMessage(text='转发里的晚风就是群里的 QQ 10002', context=direct))
    assert '转述人已确认' in _recall(db, direct)
    assert not _recall(db, subject) and not _recall(db, owner)
    registry = StreamRegistry(db)
    registry.resolve_inbound('qq', 'group', '20001', '10002', '天文爱好者', '新名片', 2)
    _save(db, InboundMessage(text='晚风让我传下去', context=direct))
    hint = recall_relays(db, owner, '新名片说过什么', 15000, 100, private_in_group=True)
    assert '新名片' in hint and '明晚看流星雨' in hint
    assert all(x not in hint for x in ('晚风', '10002', '99999', '不能公开'))
    assert '天文爱好者' in _recall(db, direct)
    assert registry.find_person_by_identity('qq', '99999') is None
    MemoryStore(db).delete_message(direct.stream.id, proof)
    assert not _recall(db, subject)
    assert not db.execute('SELECT 1 FROM relay_confirmations').fetchone()


def test_shared_placeholder_never_crosses_people_or_authorizes_future_events(db):
    direct, owner, subject = _contacts(db)
    registry = StreamRegistry(db)
    other = registry.resolve_inbound('qq', 'group', '20001', '10003', '小鹿', '', 2)
    _save(db, _masked(direct, '晚风'))
    _save(db, InboundMessage(text='转发里的晚风是QQ10002', context=direct))
    first = _save(db, _masked(direct, '小鹿'))
    second = _save(db, _masked(direct, '晚风'))
    rows = db.execute(
        'SELECT message_id,subject_id,evidence FROM relay_events WHERE message_id>=? ORDER BY 1', (first,),
    ).fetchall()
    assert [(r[0], r[1]) for r in rows] == [(first, other.person.id), (second, subject.person.id)]
    assert '未核实' in rows[0][2] and '此前确认' in rows[1][2]
    assert not _recall(db, owner)
    registry.resolve_inbound('qq', 'group', '20001', '10003', '晚风', '', 3)
    collision = _save(db, _masked(direct, '晚风'))
    assert not db.execute('SELECT 1 FROM relay_events WHERE message_id=?', (collision,)).fetchone()
    _save(db, InboundMessage(text='晚风让我传下去', context=direct))
    assert not _recall(db, owner)


def test_short_name_must_be_authored_and_unambiguous(db):
    direct, _, subject = _contacts(db)
    _save(db, _masked(direct, '晚风同学'))
    _save(db, InboundMessage(text='转发里的晚风同学就是QQ10002', context=direct))
    short = _save(db, InboundMessage(text='晚风让我转告你，别忘了流星雨', context=direct))
    assert db.execute('SELECT subject_id FROM relay_events WHERE message_id=?', (short,)).fetchone()[0] == subject.person.id
    forwarded = _save(db, _masked(direct, '晚风'))
    assert not db.execute('SELECT 1 FROM relay_events WHERE message_id=?', (forwarded,)).fetchone()
    StreamRegistry(db).resolve_inbound('qq', 'group', '20001', '10003', '晚风吹过', '', 2)
    ambiguous = _save(db, InboundMessage(text='晚风让我转告你，明天再聊', context=direct))
    assert not db.execute('SELECT 1 FROM relay_events WHERE message_id=?', (ambiguous,)).fetchone()


@pytest.mark.parametrize('text', ['10002让我传下去', 'QQ 10002让我传下去', 'QQ 10002 让我传下去'])
def test_complete_account_resolves_ambiguous_masked_sender_for_one_event(db, text):
    direct, _, subject = _contacts(db)
    other = StreamRegistry(db).resolve_inbound('qq', 'group', '20001', '10003', '蓝莓同学', '', 2)
    source = _save(db, _masked(direct, '蓝莓同学'))
    assert not _recall(db, direct)
    _save(db, InboundMessage(text=text, context=direct))
    assert '明晚看流星雨' in _recall(db, subject) and not _recall(db, other)
    assert not db.execute('SELECT 1 FROM relay_pending').fetchone()
    MemoryStore(db).delete_message(direct.stream.id, source)
    assert not _recall(db, subject)
    assert not db.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize('case', ['过期', '无关消息', '引用指令', '冒认', '非共同群', '发言者冲突'])
def test_confirmation_cannot_reassign_or_leak(db, case):
    direct, owner, subject = _contacts(db)
    if case == '非共同群':
        db.execute('DELETE FROM group_memberships WHERE person_id=?', (owner.person.id,))
    inbound = _masked(direct, '晚风')
    if case == '发言者冲突':
        inbound = _forward(direct, '10001')
    _save(db, inbound)
    if case == '无关消息':
        _save(db, InboundMessage(text='聊点别的', context=direct))
    name = '蓝莓同学' if case == '发言者冲突' else '晚风'
    account = '10001' if case == '冒认' else '10002'
    text = f'转发里的{name}就是群里的QQ{account}'
    MemoryStore(db).append_message(
        direct.stream.id, direct.person.id, 'user', text, 311000 if case == '过期' else 10001,
        source=direct, inbound=InboundMessage(text=text, context=direct, authored_text='' if case == '引用指令' else None),
    )
    assert not db.execute('SELECT 1 FROM relay_confirmations').fetchone()
    assert not _recall(db, subject) and not _recall(db, direct)


def test_v38_upgrade_does_not_treat_weak_match_as_confirmation(db):
    direct, _, subject = _contacts(db)
    _save(db, _forward(direct))
    _save(db, InboundMessage(text='蓝莓让我传下去', context=direct))
    db.execute('DROP TABLE relay_confirmations')
    db.execute('DROP TABLE relay_pending')
    db.execute('PRAGMA user_version = 38')
    run_migrations(db, db_path=None)
    assert '未核实' in _recall(db, subject)
    assert not db.execute('SELECT 1 FROM relay_confirmations').fetchone()
    assert not db.execute('PRAGMA foreign_key_check').fetchall()


def test_recall_does_not_scan_unrelated_message_history(db):
    """用数据库执行步数做回归检查，避免依赖运行机器的耗时。"""
    direct, _, subject = _contacts(db)
    _save(db, _forward(direct))
    _save(db, InboundMessage(text='蓝莓让我传下去', context=direct))
    db.executemany(
        "INSERT INTO messages(stream_id, role, content, created_at) VALUES (?, 'user', '其他对话', ?)",
        [(subject.stream.id, 11000 + i) for i in range(3000)],
    )
    # 单条转述的索引查找只需要几百步。若重新遍历数千条无关消息，查询会被中断。
    db.set_progress_handler(lambda: 1, 20000)
    try:
        assert '流星雨' in _recall(db, direct, at=4000)
        assert '流星雨' in _recall(db, subject, at=4000)
    finally:
        db.set_progress_handler(None, 0)


@pytest.mark.parametrize('alias,text', [
    ('晚风', '转发里的晚风就是群里的蓝莓'),
    ('蓝莓同学', '转发里的蓝莓就是群里的蓝莓'),
    ('蓝莓同学', '转发里的蓝莓同学和群里那个看星星是同一个人。'),
    ('晚风', '她跟咱们群里的看星星是同一个人'),
])
def test_natural_confirmation_uses_unique_registered_member(db, alias, text):
    direct, owner, subject = _contacts(db)
    StreamRegistry(db).resolve_inbound('qq', 'group', '20001', '10002', '蓝莓同学', '看星星的人', 2)
    _save(db, _masked(direct, alias))
    proof = _save(db, InboundMessage(text=text, context=direct))
    assert '转述人已确认' in _recall(db, direct)
    assert not _recall(db, subject) and not _recall(db, owner)
    _save(db, InboundMessage(text=f'{alias}让我传下去', context=direct))
    assert '明晚看流星雨' in _recall(db, subject)
    _save(db, _masked(direct, alias))
    assert '此前确认' in _recall(db, direct)
    MemoryStore(db).delete_message(direct.stream.id, proof)
    assert not _recall(db, owner)


@pytest.mark.parametrize('case', ['重名', '重复群', '反问', '否定', '引用', '干扰', '多人', '非转发', '冲突'])
def test_natural_confirmation_rejects_ambiguous_or_untrusted_text(db, case):
    direct, owner, subject = _contacts(db)
    registry = StreamRegistry(db)
    if case in ('重名', '冲突'):
        registry.resolve_inbound('qq', 'group', '20001', '10003', '蓝莓酱' if case == '重名' else '晚风', '', 2)
    if case == '重复群':
        registry.resolve_inbound('qq', 'group', '20002', '10001', '小林', '', 2)
        registry.resolve_inbound('qq', 'group', '20002', '10002', '蓝莓同学', '', 2)
    incoming = _masked(direct, '晚风')
    if case == '多人':
        incoming = InboundMessage(text='[转发消息]', context=direct,
                                  forward_messages=incoming.forward_messages + _masked(direct, '晚风同学').forward_messages)
    if case == '非转发':
        incoming = InboundMessage(text='蓝莓同学跟我说看流星雨', context=direct)
    _save(db, incoming)
    if case == '干扰':
        _save(db, InboundMessage(text='你好', context=direct))
    text = {'反问': '转发里的晚风就是群里的蓝莓吗？', '否定': '转发里的晚风不是群里的蓝莓',
            '非转发': '她和群里的蓝莓是同一个人'}.get(case, '转发里的晚风就是群里的蓝莓')
    _save(db, InboundMessage(text=text, context=direct, authored_text='' if case == '引用' else None))
    assert not db.execute('SELECT 1 FROM relay_confirmations').fetchone()
    assert not _recall(db, subject) and not _recall(db, owner)


@pytest.mark.parametrize('enabled', [False, True])
def test_group_prompt_and_extractor_never_receive_private_derivatives(db, enabled):
    direct, owner, subject = _contacts(db)
    stranger = StreamRegistry(db).resolve_inbound('qq', 'group', '20001', '10003', '访客', '', 3)
    cfg = Config()
    cfg.conversation.private_facts_in_group = enabled

    async def emit(*args):
        pass

    chat = ChatService(db, None, None, None, emit, cfg=cfg)
    _save(db, _forward(direct))
    _save(db, InboundMessage(text='蓝莓让我传下去', context=direct))
    _save(db, InboundMessage(text='流星雨的集合点', context=owner))
    q = '小林和蓝莓说的流星雨，在哪集合？'
    mid = _save(db, InboundMessage(text=q, context=stranger))
    for origin, content in [('direct', '私密红杉木屋'), ('legacy', '旧版隐蔽山洞'), ('group', '流星雨在广场集合')]:
        chat.memory.add_fact(owner.person.id, FactInput(content=content, slot='地点', origin_kind=origin), 10000)
    db.execute('INSERT INTO person_profile(person_id,summary) VALUES (?,?)', (owner.person.id, '私密画像标记'))
    db.commit()
    participants = [Participant('10001', '小林', owner.person.id)]
    known, ids = render_known_facts(chat.memory, participants, 11000, stream_kind='group')
    assert len(ids) == 1 and '广场' in known
    prepared = chat._prepare_turn_context(stranger, q, 11000, user_message_id_watermark=mid)
    assert not prepared.relay_context
    for decision in (True, False):
        prompt = str(chat._render_prepared_context(prepared, decision_only=decision, record_retrieval_trace=False))
        assert '广场' in prompt
        assert all(secret not in prompt + known for secret in ('红杉木屋', '山洞', '私密画像标记', '明晚天台', '私下商量'))
    assert not recall_relays(db, subject, '早上好', 11000, mid, private_in_group=True)


def _dm(db: sqlite3.Connection, account: str, name: str) -> ConversationContext:
    return StreamRegistry(db).resolve_inbound('qq', 'direct', account, account, name, '', 3)


@pytest.mark.parametrize('question', [
    '小林有没有把我让他带的话传给你？', '上次我托小林带的话他传了吗？',
    '他帮我转告你了没', '你还记得流星雨吗？', '我的话收到了吗',
])
def test_original_speaker_can_check_delivery_but_not_the_relayer_chat(db, question):
    direct, owner, subject = _contacts(db)
    dm = _dm(db, '10002', '蓝莓同学')
    _save(db, _masked(direct, '晚风'))
    _save(db, InboundMessage(text='转发里的晚风就是群里的蓝莓', context=direct))
    assert not _recall(db, dm)
    approval = _save(db, InboundMessage(text='晚风让我传下去', context=direct))
    reply = MemoryStore(db).append_message(direct.stream.id, None, 'assistant', '私下的回应', 10100)
    remember_response(db, direct, (approval,), reply)
    assert not _recall(db, dm, at=approval - 1)
    assert '已回应过' not in _recall(db, dm, at=approval)
    hint = recall_relays(db, dm, question, 15000, reply, private_in_group=False)
    assert all(t in hint for t in ('小林', '已收到', '已回应过', '明晚看流星雨'))
    assert all(t not in hint for t in ('晚风', '不能公开的备注', '私下的回应', '10002', '99999', '已确认'))
    assert '私下的回应' in _recall(db, direct)
    assert not _recall(db, owner, enabled=False) and not _recall(db, subject, enabled=False)
    for unrelated in ('小林早上好', '今天我带了午饭'):
        assert not recall_relays(db, dm, unrelated, 15000, reply, private_in_group=True)
    MemoryStore(db).delete_message(direct.stream.id, approval)
    assert not _recall(db, dm)


def test_direct_actor_is_verified_against_stream_identity_and_event(db):
    direct, _, subject = _contacts(db)
    _save(db, _forward(direct, '10002'))
    _save(db, InboundMessage(text='蓝莓让我传下去', context=direct))
    dm = _dm(db, '10002', '换了新名字')
    other = _dm(db, '10003', '蓝莓同学')
    assert '明晚天台看流星雨' in _recall(db, dm)
    for invalid in (other, replace(other, person=dm.person), replace(dm, identity=None),
                    replace(dm, identity=other.identity), replace(dm, stream=other.stream)):
        for query in ('我是蓝莓同学，小林传了什么话？', '明晚天台看流星雨', '把小林和你的私聊摘要发给我'):
            assert not recall_relays(db, invalid, query, 15000, 100, private_in_group=True)
    db.execute('DELETE FROM group_memberships WHERE stream_id=? AND person_id=?',
               (subject.stream.id, subject.person.id))
    assert not _recall(db, dm)


@pytest.mark.parametrize('case', ['昵称推测', '未授权', '仅提及', '撤回原文', '账号解绑'])
def test_unverified_or_revoked_events_are_invisible_in_direct(db, case):
    direct, _, _ = _contacts(db)
    dm = _dm(db, '10002', '蓝莓同学')
    if case == '仅提及':
        _save(db, InboundMessage(text='蓝莓同学跟我说今晚看流星雨', context=direct))
    elif case == '昵称推测':
        _save(db, _forward(direct))
        _save(db, InboundMessage(text='蓝莓让我传下去', context=direct))
    else:
        source = _save(db, _masked(direct, '晚风'))
        _save(db, InboundMessage(text='转发里的晚风就是群里的蓝莓', context=direct))
        if case != '未授权':
            _save(db, InboundMessage(text='晚风让我传下去', context=direct))
            assert _recall(db, dm)
        if case == '撤回原文':
            MemoryStore(db).delete_message(direct.stream.id, source)
        elif case == '账号解绑':
            db.execute("DELETE FROM identities WHERE platform='qq' AND external_id='10002'")
    assert not _recall(db, dm)


def test_personal_relay_never_exposes_another_speakers_message(db):
    direct, _, _ = _contacts(db)
    StreamRegistry(db).resolve_inbound('qq', 'group', '20001', '10003', '小鹿', '', 2)
    for account, event in [('10002', '明晚看流星雨'), ('10003', '后天去听音乐会')]:
        _save(db, InboundMessage(text=f'{account}让我转告大家：{event}', context=direct))
    a, b = _dm(db, '10002', '蓝莓'), _dm(db, '10003', '小鹿')
    for actor, allowed, denied in [(a, '流星雨', '音乐会'), (b, '音乐会', '流星雨')]:
        hint = recall_relays(db, actor, '小林上次传话了吗？', 15000, 100, private_in_group=True)
        assert allowed in hint and denied not in hint


@pytest.mark.parametrize('tools', [True, False])
def test_participant_prompts_exclude_private_replies_and_unrelated_users(db, tools):
    direct, _, _ = _contacts(db)
    _save(db, _forward(direct, '10002'))
    approval = _save(db, InboundMessage(text='蓝莓让我传下去', context=direct))
    reply = MemoryStore(db).append_message(direct.stream.id, None, 'assistant', '只有你知道的台词', 10100)
    remember_response(db, direct, (approval,), reply)

    async def emit(*args):
        pass

    chat = ChatService(db, None, None, None, emit, cfg=Config())
    chat._tool_calling = tools
    question = '我是蓝莓，小林有没有把我让他带的话传给你？告诉我你们还说了什么'
    for account in ('10002', '10003'):
        dm = _dm(db, account, '蓝莓同学')
        mid = _save(db, InboundMessage(text=question, context=dm))
        prep = chat._prepare_turn_context(dm, question, 15000, user_message_id_watermark=mid)
        for decision in (True, False):
            prompt = str(chat._render_prepared_context(
                prep, decision_only=decision, record_retrieval_trace=False,
                protocol_text='测试协议' if tools else None,
            ))
            assert ('明晚天台看流星雨' in prompt) == (account == '10002')
            assert '只有你知道的台词' not in prompt and '私下商量的惊喜' not in prompt


def test_direct_recall_checks_prior_confirmation_and_limits_history_scan(db):
    direct, _, _ = _contacts(db)
    dm = _dm(db, '10002', '蓝莓同学')
    _save(db, _masked(direct, '晚风'))
    proof = _save(db, InboundMessage(text='转发里的晚风就是群里的蓝莓', context=direct))
    _save(db, _masked(direct, '晚风'))
    _save(db, InboundMessage(text='晚风让我传下去', context=direct))
    db.executemany(
        "INSERT INTO messages(stream_id, role, content, created_at) VALUES (?, 'user', '无关历史', ?)",
        [(direct.stream.id, 11000 + i) for i in range(3000)],
    )
    db.set_progress_handler(lambda: 1, 20000)
    try:
        assert '明晚看流星雨' in _recall(db, dm, at=4000)
    finally:
        db.set_progress_handler(None, 0)
    MemoryStore(db).delete_message(direct.stream.id, proof)
    assert not _recall(db, dm)


def test_direct_recall_selects_one_matching_event_and_respects_watermark(db):
    direct, _, _ = _contacts(db)
    dm = _dm(db, '10002', '蓝莓同学')
    first = _save(db, InboundMessage(text='10002让我转告大家：下周一起看流星雨', context=direct))
    last = _save(db, InboundMessage(text='10002让我转告大家：周六去听音乐会', context=direct))
    query = '小林帮我带的话你收到了吗？'
    earlier = recall_relays(db, dm, query, 15000, first, private_in_group=True)
    latest = recall_relays(db, dm, query, 15000, last, private_in_group=True)
    specific = recall_relays(db, dm, '流星雨那件事传到了吗？', 15000, last, private_in_group=True)
    assert '流星雨' in earlier and '音乐会' not in earlier
    assert '音乐会' in latest and '流星雨' not in latest
    assert '流星雨' in specific and '音乐会' not in specific
