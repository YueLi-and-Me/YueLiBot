"""验证合并转发从 QQ 事件到主体 HTTP 载荷的完整入站链。"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

import gzip
import httpx
import json
import pytest
import zlib

from src.core.api.http import PlatformInboundBody
from src.core.platform_io.forward import forward_tree_from_payload, forward_tree_to_payload
from src.platforms.onebot11.backend import BackendClient
from src.platforms.onebot11.config import (
    GroupAccessConfig,
    ProtocolConnectionConfig,
    AdapterDocument,
    OwnerConfig,
    PrivateAccessConfig,
)
from src.platforms.onebot11.events import QqInboundEvent
from src.platforms.onebot11.forward import unreadable_forward_tree
from src.platforms.onebot11.forward_archive import expand_archive
from src.platforms.onebot11.runner import (
    OneBot11Runner,
    _mark_forward_unreadable,
    _replace_forward_placeholders,
)
from src.platforms.onebot11.transport import ActionError


def _document() -> AdapterDocument:
    return AdapterDocument(
        inner={'version': '0.1.0'},
        napcat=ProtocolConnectionConfig(
            enabled=True,
            self_qq='13579',
            host='127.0.0.1',
            port=1,
            token='protocol-secret',
            reconnect_interval_sec=0.01,
            action_timeout_sec=0.2,
        ),
        owner=OwnerConfig(qq='24680'),
        private=PrivateAccessConfig(mode='whitelist', list=[]),
        group=GroupAccessConfig(mode='whitelist', list=['86420']),
    )


def _payload(data: Dict[str, Any]) -> Dict[str, Any]:
    return {
        'post_type': 'message',
        'message_type': 'group',
        'message_id': 5001,
        'group_id': 86420,
        'user_id': 97531,
        'self_id': 13579,
        'message': [{'type': 'forward', 'data': data}],
        'sender': {'user_id': 97531, 'nickname': '群友甲', 'card': '甲'},
    }


def _forward_messages(text: str = '内层正文') -> List[Dict[str, Any]]:
    return [{
        'sender': {'nickname': '内层用户', 'card': ''},
        'message': [{'type': 'text', 'data': {'text': text}}],
    }]


class _Transport:
    def __init__(
        self,
        payload: Dict[str, Any],
        response: Dict[str, Any] | None = None,
        nested: Dict[str, Any] | None = None,
    ) -> None:
        self._payload = payload
        self._response = response
        # 按资源编号给出的响应，用于区分根转发与逐层补取的嵌套转发；
        # 值为异常实例时表示该层取内容失败。
        self._nested = nested or {}
        self.actions: List[Tuple[str, Dict[str, Any]]] = []

    async def iter_events(self):
        yield self._payload

    async def call_action(
        self,
        action: str,
        params: Dict[str, Any],
    ) -> Dict[str, Any]:
        self.actions.append((action, params))
        message_id = str(params.get('message_id') or '')
        if message_id in self._nested:
            result = self._nested[message_id]
            if isinstance(result, Exception):
                raise result
            return result
        if self._response is None:
            raise AssertionError(f'未预期的 action：{action}')
        return self._response


class _Backend:
    def __init__(self) -> None:
        self.events: List[QqInboundEvent] = []

    async def submit_inbound(self, event: QqInboundEvent) -> None:
        self.events.append(event)


async def test_runner_fetches_forward_tree_before_submission() -> None:
    """事件只含资源编号时，应先取完整树再提交主体。"""
    transport = _Transport(
        _payload({'id': 'root-forward'}),
        {'data': {'messages': _forward_messages()}},
    )
    backend = _Backend()
    runner = OneBot11Runner(
        _document(),
        backend_port=1,
        token='backend-secret',
        transport=transport,
        backend=backend,
    )

    await runner._consume_protocol_events('13579', '月璃')

    assert transport.actions == [
        ('get_forward_msg', {'message_id': 'root-forward'}),
    ]
    assert len(backend.events) == 1
    event = backend.events[0]
    assert event.text == '[转发消息：内层用户：内层正文｜共 1 条]'
    assert event.forward_messages[0].nodes[0].sender_name == '内层用户'
    assert event.forward_messages[0].nodes[0].parts[0].text == '内层正文'


async def test_runner_uses_inline_forward_content_without_network_call() -> None:
    """事件已内联完整正文时不重复请求协议端。"""
    transport = _Transport(_payload({'id': 'root', 'content': _forward_messages('内联')}))
    backend = _Backend()
    runner = OneBot11Runner(
        _document(),
        backend_port=1,
        token='backend-secret',
        transport=transport,
        backend=backend,
    )

    await runner._consume_protocol_events('13579', '月璃')

    assert transport.actions == []
    assert backend.events[0].forward_messages[0].nodes[0].parts[0].text == '内联'


def _nested_root_response(nested_id: str) -> Dict[str, Any]:
    """构造一层只含嵌套转发编号、不内联内层正文的根响应。"""
    return {'data': {'messages': [{
        'sender': {'nickname': '外层用户'},
        'message': [{'type': 'forward', 'data': {'id': nested_id}}],
    }]}}


async def test_runner_fetches_nested_forward_content_by_id() -> None:
    """协议端不内联内层正文时，按编号逐层补取而不是丢弃整棵根树。"""
    transport = _Transport(
        _payload({'id': 'root'}),
        _nested_root_response('inner'),
        nested={'inner': {'data': {'messages': _forward_messages('内层正文')}}},
    )
    backend = _Backend()
    runner = OneBot11Runner(
        _document(),
        backend_port=1,
        token='backend-secret',
        transport=transport,
        backend=backend,
    )

    await runner._consume_protocol_events('13579', '月璃')

    assert transport.actions == [
        ('get_forward_msg', {'message_id': 'root'}),
        ('get_forward_msg', {'message_id': 'inner'}),
    ]
    tree = backend.events[0].forward_messages[0]
    nested = tree.nodes[0].parts[0].nested
    assert nested is not None
    assert nested.nodes[0].parts[0].text == '内层正文'


async def test_runner_degrades_nested_fetch_failure_to_text_part() -> None:
    """内层取内容失败时根树保留，内层降级为文本片段占位。"""
    transport = _Transport(
        _payload({'id': 'root'}),
        _nested_root_response('inner'),
        nested={'inner': ActionError('get_forward_msg', {'status': 'failed'})},
    )
    backend = _Backend()
    runner = OneBot11Runner(
        _document(),
        backend_port=1,
        token='backend-secret',
        transport=transport,
        backend=backend,
    )

    await runner._consume_protocol_events('13579', '月璃')

    assert len(backend.events) == 1
    event = backend.events[0]
    # 根解析成功：正文换成含预览的形态，树照常暴露给读取工具；降级的
    # 嵌套层在预览里以失败文本出现，如实反映「这一层读不到」。
    assert event.text == (
        '[转发消息：外层用户：[这一层的转发内容读取失败]｜共 1 条]'
    )
    assert len(event.forward_messages) == 1
    part = event.forward_messages[0].nodes[0].parts[0]
    assert part.kind == 'text'
    assert part.text == '[这一层的转发内容读取失败]'


async def test_runner_marks_whole_message_unreadable_when_root_fetch_fails() -> None:
    """根级取内容失败（全部根失败）时与基线一致：不暴露树、正文标记失败。"""
    transport = _Transport(
        _payload({'id': 'root'}),
        nested={'root': ActionError('get_forward_msg', {'status': 'failed'})},
    )
    backend = _Backend()
    runner = OneBot11Runner(
        _document(),
        backend_port=1,
        token='backend-secret',
        transport=transport,
        backend=backend,
    )

    await runner._consume_protocol_events('13579', '月璃')

    assert len(backend.events) == 1
    # 读取工具的声明按会话给出，可读与不可读的转发在正文里必须长得不一样，
    # 否则模型只能挨个编号试到失败。
    assert backend.events[0].text == '[转发消息：内容读取失败]'
    assert backend.events[0].forward_messages == ()


async def test_runner_keeps_root_count_with_placeholder_tree_on_partial_failure() -> None:
    """三根转发中间失败：根数不变、失败位是占位树、正文按位置区分形态。"""
    payload = {
        'post_type': 'message',
        'message_type': 'group',
        'message_id': 5002,
        'group_id': 86420,
        'user_id': 97531,
        'self_id': 13579,
        'message': [
            {'type': 'text', 'data': {'text': '转发合集：'}},
            {'type': 'forward', 'data': {'id': 'first'}},
            {'type': 'forward', 'data': {'id': 'second'}},
            {'type': 'forward', 'data': {'id': 'third'}},
        ],
        'sender': {'user_id': 97531, 'nickname': '群友甲', 'card': '甲'},
    }
    transport = _Transport(
        payload,
        nested={
            'first': {'data': {'messages': _forward_messages('第一条')}},
            'second': ActionError('get_forward_msg', {'status': 'failed'}),
            'third': {'data': {'messages': _forward_messages('第三条')}},
        },
    )
    backend = _Backend()
    runner = OneBot11Runner(
        _document(),
        backend_port=1,
        token='backend-secret',
        transport=transport,
        backend=backend,
    )

    await runner._consume_protocol_events('13579', '月璃')

    assert len(backend.events) == 1
    event = backend.events[0]
    # 根数量与正文占位个数一一对应是工具编号对齐的唯一依据。
    assert len(event.forward_messages) == 3
    assert event.forward_messages[0].nodes[0].parts[0].text == '第一条'
    assert event.forward_messages[1] == unreadable_forward_tree()
    assert event.forward_messages[2].nodes[0].parts[0].text == '第三条'
    # 第 i 个占位只反映第 i 个根的结果：成功根是预览，失败根是失败形态。
    assert event.text == (
        '转发合集：'
        '[转发消息：内层用户：第一条｜共 1 条]'
        '[转发消息：内容读取失败]'
        '[转发消息：内层用户：第三条｜共 1 条]'
    )


def test_forward_placeholder_replacement_aligns_by_position() -> None:
    """按位置替换的原文保持，与个数不对齐时的退路。"""
    assert _replace_forward_placeholders(
        '甲[转发消息]乙[转发消息]丙', ['A', 'B'],
    ) == '甲A乙B丙'
    # 占位个数与根数不一致（如被引用摘要混入同形文本）时不做任何替换。
    assert _replace_forward_placeholders('甲[转发消息]乙[转发消息]丙', ['A']) is None
    # 全失败分支保留全量替换语义：不存在可读的转发，多标不冤枉任何树。
    assert _mark_forward_unreadable('[转发消息] x [转发消息]', 1) == (
        '[转发消息：内容读取失败] x [转发消息：内容读取失败]'
    )


async def test_backend_serializes_forward_tree_only_when_present() -> None:
    """主体 HTTP 新字段保留完整树，普通消息载荷不凭空增加字段。"""
    seen: List[Dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(json.loads(request.content)))
        return httpx.Response(200, json={'accepted': True})

    client = BackendClient(1, 'backend-secret')
    client._http = httpx.AsyncClient(
        base_url='http://127.0.0.1:1',
        transport=httpx.MockTransport(handler),
    )
    transport = _Transport(
        _payload({'id': 'root'}),
        {'data': {'messages': _forward_messages()}},
    )
    backend = _Backend()
    runner = OneBot11Runner(
        _document(),
        backend_port=1,
        token='backend-secret',
        transport=transport,
        backend=backend,
    )
    await runner._consume_protocol_events('13579', '月璃')
    event = backend.events[0]

    try:
        await client.submit_inbound(event)
        await client.submit_inbound(QqInboundEvent(
            stream_kind='group',
            stream_external_id='86420',
            sender_external_id='97531',
            sender_nickname='群友甲',
            sender_group_card='甲',
            bot_name='月璃',
            text='普通消息',
            mentioned_me=False,
            external_message_id='5002',
        ))
    finally:
        await client.close()

    assert seen[0]['forwardMessages'][0]['nodes'][0]['senderName'] == '内层用户'
    assert 'forwardMessages' not in seen[1]


def test_platform_inbound_model_rejects_broken_forward_tree() -> None:
    """主体请求模型在产生归属和落库副作用前拒绝半合法消息树。"""
    base = {
        'platform': 'qq',
        'streamKind': 'group',
        'streamExternalId': '86420',
        'senderExternalId': '97531',
        'senderNickname': '群友甲',
        'senderGroupCard': '甲',
        'botName': '月璃',
        'text': '[转发消息]',
        'mentionedMe': False,
        'externalMessageId': '5001',
    }
    valid = {
        'nodes': [{
            'senderName': '内层用户',
            'parts': [{'kind': 'text', 'text': '正文'}],
        }],
    }

    body = PlatformInboundBody.model_validate({
        **base,
        'forwardMessages': [valid],
    })

    assert body.forward_messages == [valid]
    with pytest.raises(ValueError, match=r'forwardMessages\[0\].*nodes 不能为空'):
        PlatformInboundBody.model_validate({
            **base,
            'forwardMessages': [{'nodes': []}],
        })


async def test_runner_carries_nested_media_sources_without_extra_actions() -> None:
    """按编号补取的内层图片与视频随树提交，入站不为媒体多发任何协议端请求。

    适配器不知道主体侧识别开关，也不该为每张转发图片调用 get_image：
    动作序列里只能有逐层取转发内容的两次调用。
    """
    image = {
        'type': 'image',
        'data': {'file': 'in.jpg', 'url': 'https://gchat.qpic.cn/in?rkey=r', 'sub_type': 0},
    }
    video = {
        'type': 'video',
        'data': {'file': 'in.mp4', 'url': 'https://multimedia.nt.qq.com.cn/in?rkey=r'},
    }
    transport = _Transport(
        _payload({'id': 'root'}),
        _nested_root_response('inner'),
        nested={'inner': {'data': {'messages': [{
            'sender': {'nickname': '内层用户', 'card': ''},
            'message': [{'type': 'text', 'data': {'text': '看这个'}}, image, video],
        }]}}},
    )
    backend = _Backend()
    runner = OneBot11Runner(
        _document(),
        backend_port=1,
        token='backend-secret',
        transport=transport,
        backend=backend,
    )

    await runner._consume_protocol_events('13579', '月璃')

    assert [action for action, _params in transport.actions] == [
        'get_forward_msg', 'get_forward_msg',
    ]
    nested = backend.events[0].forward_messages[0].nodes[0].parts[0].nested
    assert nested is not None
    assert [part.kind for part in nested.nodes[0].parts] == ['text', 'image', 'video']
    assert nested.nodes[0].parts[1].source == 'https://gchat.qpic.cn/in?rkey=r'
    assert nested.nodes[0].parts[2].file == 'in.mp4'
    body = PlatformInboundBody.model_validate({
        'platform': 'qq',
        'streamKind': 'group',
        'streamExternalId': '86420',
        'senderExternalId': '97531',
        'senderNickname': '群友甲',
        'senderGroupCard': '甲',
        'botName': '月璃',
        'text': backend.events[0].text,
        'mentionedMe': False,
        'externalMessageId': '5001',
        'forwardMessages': [
            forward_tree_to_payload(tree) for tree in backend.events[0].forward_messages
        ],
    })
    assert forward_tree_from_payload(body.forward_messages[0]) == (
        backend.events[0].forward_messages[0]
    )


def _field(number: int, body: bytes) -> bytes:
    length = len(body)
    size = bytes([length]) if length < 128 else bytes([128 | (length & 127), length >> 7])
    return bytes([number * 8 + 2]) + size + body


def _card(name: str) -> str:
    return f'<msg serviceID="35" m_resid="" m_fileName="{name}"><item><title>记录</title></item></msg>'


def _wire_node(name: str, text: str = '', child: str = '') -> bytes:
    header = _field(7, _field(6, name.encode()))
    if child:
        elem = _field(12, _field(1, b'\x01' + zlib.compress(_card(child).encode())))
    else:
        elem = _field(1, _field(1, text.encode()))
    return _field(1, header) + _field(3, _field(1, _field(2, elem)))


def _archive(*records: Tuple[str, bytes], resource: str = 'outer') -> str:
    def block(name: str, node: bytes) -> bytes:
        return _field(2, _field(1, name.encode()) + _field(2, _field(1, node)))

    body = block('MultiMsg', _wire_node('甲', child='part-a'))
    body += b''.join(block(name, node) for name, node in records)
    return _field(1, _field(3, resource.encode()) + _field(4, gzip.compress(body))).hex()


def _outer() -> List[Dict[str, Any]]:
    return [{'sender': {'nickname': '甲'}, 'message': [
        {'type': 'xml', 'data': {'data': _card('part-a'), 'resid': '35'}},
    ]}]


@pytest.mark.parametrize('inline', [False, True])
async def test_first_receipt_reads_both_archive_levels_once(inline: bool) -> None:
    """只有外层编号，两个子记录均无独立编号；整个测试不初始化聊天数据库。"""
    data: Dict[str, Any] = {'id': 'outer'}
    if inline:
        data['content'] = _outer()
    body = _archive(
        ('part-b', _wire_node('丙', text='只存在于最内层的原文')),
        ('part-a', _wire_node('乙', child='part-b')),
    )
    transport = _Transport(_payload(data), {'data': body}, {'outer': {'data': {'messages': _outer()}}})
    backend = _Backend()
    runner = OneBot11Runner(_document(), 1, '', transport=transport, backend=backend, read_forward_archive=True)
    await runner._consume_protocol_events('13579', '月璃')
    assert [a for a, _ in transport.actions] == ([] if inline else ['get_forward_msg']) + ['send_packet']
    params = transport.actions[-1][1]
    assert params['cmd'] == 'trpc.group.long_msg_interface.MsgService.SsoRecvLongMsg'
    assert b'outer' in bytes.fromhex(params['data']) and b'part-' not in bytes.fromhex(params['data'])
    root = backend.events[0].forward_messages[0]
    saved = forward_tree_from_payload(forward_tree_to_payload(root))
    middle = saved.nodes[0].parts[0].nested
    assert middle is not None and middle.nodes[0].sender_name == '乙'
    inner = middle.nodes[0].parts[0].nested
    assert inner is not None and inner.nodes[0].sender_name == '丙'
    assert inner.nodes[0].parts[0].text == '只存在于最内层的原文'


@pytest.mark.parametrize('enabled', [False, True])
async def test_missing_archive_keeps_outer_preview_without_guessing(enabled: bool) -> None:
    transport = _Transport(_payload({'id': 'outer'}), {'data': 'ff'}, {'outer': {'data': _outer()}})
    backend = _Backend()
    runner = OneBot11Runner(_document(), 1, '', transport=transport, backend=backend, read_forward_archive=enabled)
    await runner._consume_protocol_events('13579', '月璃')
    assert len(transport.actions) == 1 + int(enabled)
    part = backend.events[0].forward_messages[0].nodes[0].parts[0]
    assert part.kind == 'text' and '聊天记录卡片' in part.text


@pytest.mark.parametrize('body,reason', [
    (_archive(('part-a', _wire_node('人', '不能串包')), resource='another'), '编号与请求不符'),
    (_archive(('part-a', b''), ('part-a', b'')), '重复'),
    (_archive(('part-a', _wire_node('人', child='part-a'))), '循环'),
    (_archive(('part-b', _wire_node('其他人', '不能跨包'))), '缺少 XML'),
    ('0aff7f', '截断'),
])
def test_archive_is_scoped_and_bounded(body: str, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        expand_archive(_outer(), 'outer', body)


def test_inner_image_uses_only_same_package_and_fixed_media_host() -> None:
    header = _field(8, _field(4, '群成员'.encode()))
    path = b'/download?appid=10&fileid=sample&url=ignored'
    paths = _field(1, _field(2, _field(1, path)))
    common = b'\x08\x30' + _field(2, paths) + b'\x18\x0a'
    # 图片属于第 53 号扩展，键的可变长编码为 aa 03。
    element = b'\xaa\x03' + bytes([len(common)]) + common
    record = _field(1, header) + _field(3, _field(1, _field(2, element)))
    raw = _archive(('part-a', record))
    prefix = 'https://multimedia.nt.qq.com.cn/download?'

    def image(url: str) -> Dict[str, Any]:
        messages = _outer()
        messages[0]['message'].append({'type': 'image', 'data': {'url': url}})
        child = expand_archive(messages, 'outer', raw)[0]['message'][0]['data']['content'][0]
        assert child['sender']['nickname'] == '群成员'
        return child['message'][0]

    assert image(prefix + 'appid=10&rkey=sample')['data']['url'] == (
        prefix + 'appid=10&fileid=sample&spec=0&rkey=sample'
    )
    for other in ('', prefix + 'appid=99&rkey=sample', 'https://example.invalid/download?appid=10&rkey=sample'):
        assert image(other) == {'type': 'image', 'data': {}}
