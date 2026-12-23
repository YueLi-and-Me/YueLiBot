"""验证图文分段、目标交接、媒体归档与会话隔离。"""

from dataclasses import replace
from io import BytesIO
from typing import List

import asyncio
import base64

from PIL import Image

import pytest

from src.core.llm_models.snapshot import _redact
from src.core.platform_io.types import InboundMessage
from src.core.services.chat import ChatService
from src.core.services.chat.agent_protocol import reply_source_notes
from src.core.services.media.chat_image import ChatImageDescriber
from src.core.services.media.turn_images import PreviewCollector, RecentImages, attach_images, select_images

from .test_conversation_agent_mode import _ToolCallProvider
from .test_scene_batching import _Provider, _RecordingBroker, _config, _noop, _person, _run_turn


def _png(color: str) -> bytes:
    data = BytesIO()
    Image.new('RGB', (40, 30), color).save(data, 'PNG')
    return data.getvalue()


def _source(color: str) -> str:
    return 'base64://' + base64.b64encode(_png(color)).decode('ascii')


def _pictures(messages: List[dict]) -> List[str]:
    return [
        block['image_url']['url'] for message in messages if isinstance(message['content'], list)
        for block in message['content'] if block['type'] == 'image_url'
    ]


@pytest.mark.parametrize('plan,reply', [(False, False), (False, True), (True, False), (True, True)])
async def test_turn_target_and_background_archive(db, plan: bool, reply: bool) -> None:
    cfg = _config()
    cfg.vision.chat_image_enabled = True
    cfg.vision.planner_images = plan
    cfg.vision.replyer_images = reply
    vision = _Provider([['一张纯色图片']])
    release = asyncio.Event()
    if plan and reply:
        vision.before_call[0] = release.wait
    planner = _ToolCallProvider(
        'reply', '{"mind":"看看第一张","target":1,"reasons":["direct_question"],"length":"brief","reference":"看颜色"}',
    )
    replyer = _Provider([['<say>红色</say>']])
    broker = _RecordingBroker()
    chat = ChatService(
        db, planner, None, None, _noop, cfg=cfg, broker=broker,
        planner_provider=planner, replyer_provider=replyer, image_describer=ChatImageDescriber(cfg, vision),
    )
    a = _person(chat._registry, '97531', '小李')
    b = _person(chat._registry, '24680', '小王')
    for context, color in ((a, 'red'), (b, 'blue')):
        await chat.send(InboundMessage(
            text='@月璃 什么颜色 [图片]', context=context, mentioned_me=True, image_sources=(_source(color),),
        ))
    batch = chat._buffers[a.stream.id]
    tasks = [item.image_description_task for item in batch]
    try:
        await asyncio.wait_for(_run_turn(chat, a.stream.id), timeout=4)
        assert len(broker.dispatched) == 1
        assert len(_pictures(planner.messages[0])) == (2 if plan else 0)
        assert len(_pictures(replyer.messages[0])) == (1 if reply else 0)
        if reply:
            assert '小李 的图片' in str(replyer.messages[0][-2])
            assert '小王' not in str(replyer.messages[0][-2])
        if plan and reply:
            assert _pictures(replyer.messages[0]) == _pictures(planner.messages[0])[-1:]
            assert not all(task.done() for task in tasks)
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert vision.calls == 2
    assert '一张纯色图片' in chat.memory.message_content(a.stream.id, 1)


async def test_recent_quote_requires_protocol_and_same_stream(db) -> None:
    chat = ChatService(db, _Provider([]), None, None, _noop, cfg=_config())
    a = _person(chat._registry, '97531', '小李')
    b = _person(chat._registry, '24680', '小王')
    private = _person(chat._registry, '97531', '小李', 'direct')
    cache = RecentImages()
    own = cache.bind(InboundMessage(
        text='[图片]', context=a, external_message_id='77', image_sources=('source',),
    ), 1, 100, '小李')
    assert cache.bind(InboundMessage(text='看这个', context=a), 2, 200, '小李')[0].source is own[0].source
    assert not cache.bind(InboundMessage(text='看这个 [引用77]', context=b), 3, 300, '小王')
    assert not cache.bind(InboundMessage(text='看这个', context=private, quoted_ids=('77',)), 4, 400, '小李')
    quote = InboundMessage(text='什么颜色', context=b, quoted_ids=('77',))
    assert cache.bind(quote, 5, 500, '小王')[0].source is own[0].source
    assert not cache.bind(quote, 6, 301_000, '小王')


async def test_duplicate_limits_and_snapshot(db) -> None:
    chat = ChatService(db, _Provider([]), None, None, _noop, cfg=_config())
    a = _person(chat._registry, '97531', '小李')
    cache = RecentImages()
    links = []
    for i, color in enumerate(('red', 'red', 'green', 'blue', 'white', 'orange')):
        inbound = InboundMessage(text='[表情包]', context=a, emoji_sources=('source',), emoji_sub_types=(1,))
        link, = cache.bind(inbound, i + 1, i, '小李')
        await PreviewCollector(link.source, 0, 1).capture(_png(color), True, 0)
        links.append(link)
    selected = select_images(links, reply=False)
    assert len(selected) == 4
    assert len(select_images(links, reply=True)) == 3
    assert len(next(iter(selected.values()))[1]) == 2
    protocol = {'role': 'user', 'content': '输出协议'}
    rendered = attach_images([protocol], selected, reply=False)
    assert rendered[-1] is protocol
    assert '表情包' in str(rendered)
    assert 'base64' not in str(_redact(rendered))
    assert 'base64' in str(rendered)


@pytest.mark.parametrize('first', [True, False])
async def test_adjacent_picture_stays_with_sender(db, first: bool) -> None:
    cfg = _config()
    cfg.vision.chat_image_enabled = cfg.vision.replyer_images = True
    provider = _Provider([['红色']])
    chat = ChatService(
        db, provider, None, None, _noop, cfg=cfg, planner_provider=provider,
        replyer_provider=provider, image_describer=ChatImageDescriber(cfg, provider),
    )
    a = _person(chat._registry, '97531', '小李')
    b = _person(chat._registry, '24680', '小王')
    photo = InboundMessage(text='[图片]', context=a, authored_text='', image_sources=(_source('red'),))
    question = InboundMessage(text='@月璃 怎么样', context=a, mentioned_me=True, authored_text='怎么样')
    for msg in ((photo, question) if first else (question, photo)):
        await chat.send(msg)
    batch = chat._buffers[a.stream.id]
    image, target = batch if first else reversed(batch)
    await image.image_description_task
    links = chat._reply_image_links(batch, [target.message_id])
    assert links[0].source.message_id == image.message_id
    assert not chat._reply_image_links([image, replace(target, context=b)], [target.message_id])
    assert not chat._reply_image_links([image, replace(target, quoted_ids=('999',))], [target.message_id])


async def test_reply_source_without_pictures(db) -> None:
    planner = _ToolCallProvider(
        'reply', '{"mind":"回应引用者","target":2,"reasons":["direct_question"],"length":"brief","reference":"问是谁"}',
    )
    replyer = _Provider([['<say>小李说的</say>']])
    chat = ChatService(
        db, planner, None, None, _noop, cfg=_config(), broker=_RecordingBroker(),
        planner_provider=planner, replyer_provider=replyer,
    )
    a = _person(chat._registry, '97531', '小李')
    b = _person(chat._registry, '24680', '小王')
    await chat.send(InboundMessage(text='我刚下班', context=a, external_message_id='98765'))
    await chat.send(InboundMessage(
        text='@月璃 谁下班了', context=b, mentioned_me=True, quoted_ids=('98765',),
    ))
    origin, target = chat._buffers[a.stream.id]
    mixed = [origin, replace(target, has_forward=True, has_video=True)]
    assert '片中对白' in reply_source_notes(mixed, [2])
    assert '合并转发' in reply_source_notes(mixed, [2])
    assert not reply_source_notes(mixed, [1])
    await _run_turn(chat, a.stream.id)
    assert '引用了[1]' in planner.messages[0][-1]['content']
    assert '回应 [2] 的发送者（引用了[1]' in replyer.messages[0][-2]['content']
    assert '98765' not in replyer.messages[0][-2]['content']
