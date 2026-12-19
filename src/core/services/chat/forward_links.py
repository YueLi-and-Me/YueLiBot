"""把没有独立资源的聊天记录卡片与本会话已保存的原消息对照。"""

from dataclasses import replace
from typing import Dict, List, Tuple
import re
import sqlite3

from src.core.agent.history import strip_say_tags, strip_side_effect_tags
from src.core.platform_io.forward import ForwardMessagePart, ForwardMessageTree, ForwardNode
from src.core.platform_io.types import InboundMessage


def _key(text: str) -> str:
    """平台可能把一个回复按标点拆成多个气泡，只消除这些边界。"""
    return re.sub(r'[\s，。！？、,.!?]+', '', text)


def _previous_exchanges(
    db: sqlite3.Connection, stream_id: int, before: int,
) -> Dict[str, List[Tuple[int, str, str]]]:
    """只索引同会话中由一份转发及紧随其后的回复组成的片段。"""
    rows = db.execute(
        """SELECT id, role, content FROM messages WHERE stream_id=? AND id<?
           ORDER BY id DESC LIMIT 100""", (stream_id, before),
    ).fetchall()
    matches: Dict[str, List[Tuple[int, str, str]]] = {}
    pending = None
    follow_ups = 0
    for mid, role, content in reversed(rows):
        if role == 'user':
            if content.startswith('[转发消息：'):
                pending = (mid, content)
                follow_ups = 0
            elif pending:
                follow_ups += 1
                if follow_ups > 1:
                    pending = None
            continue
        if pending and role == 'assistant' and '<say' in content:
            reply = strip_say_tags(strip_side_effect_tags(content))
            matches.setdefault(_key(reply), []).append((*pending, reply))
        pending = None
    return matches


def link_local_forwards(
    db: sqlite3.Connection, inbound: InboundMessage, message_id: int, bot_name: str,
) -> InboundMessage:
    """只对本人私聊做精确对照。匹配材料单列来源，不能伪装成协议端返回的内层。"""
    context = inbound.context
    if (not inbound.forward_messages or context.stream.kind != 'direct'
            or context.stream.platform != 'qq' or context.identity is None):
        return inbound
    owner = context.identity
    names = {bot_name, inbound.bot_name} - {'', None}
    previous: Dict[str, List[Tuple[int, str, str]]] | None = None

    def reference(card: str) -> ForwardMessageTree | None:
        nonlocal previous
        rows = card.split('｜')
        if len(rows) < 4 or rows[1] != f'{owner.display_name}：（聊天记录）':
            return None
        replies = [row.partition('：') for row in rows[2:-1]]
        if not all(name in names and separator and text and '…' not in text for name, separator, text in replies):
            return None
        key = _key(''.join(text for _, _, text in replies))
        if len(key) < 10:
            return None
        if previous is None:
            previous = _previous_exchanges(db, context.stream.id, message_id)
        candidates = previous.get(key, [])
        if len(candidates) != 1:
            return None
        mid, original, reply = candidates[0]
        # 不把聊天记录中未选中的夹叙消息或其他会话的同名记录拼进来。
        return ForwardMessageTree((
            ForwardNode('本会话匹配的转发', (ForwardMessagePart.text_part(
                f'消息 [{mid}] {original}，可尝试按本会话编号 {mid} 查阅原转发。',
            ),)),
            ForwardNode('本会话匹配的回复', (ForwardMessagePart.text_part(reply),)),
        ))

    def link_tree(tree: ForwardMessageTree) -> ForwardMessageTree:
        nodes = []
        for node in tree.nodes:
            parts = []
            for part in node.parts:
                if part.nested is not None:
                    parts.append(ForwardMessagePart.forward_part(link_tree(part.nested)))
                    continue
                parts.append(part)
                if (node.sender_external_id == owner.external_id
                        and part.text.startswith('[聊天记录卡片：')):
                    related = reference(part.text)
                    if related:
                        parts.append(ForwardMessagePart.text_part('（下附本会话匹配记录，仅作对照）'))
                        parts.append(ForwardMessagePart.forward_part(related))
            nodes.append(replace(node, parts=tuple(parts)))
        return ForwardMessageTree(tuple(nodes))

    return replace(inbound, forward_messages=tuple(link_tree(tree) for tree in inbound.forward_messages))
