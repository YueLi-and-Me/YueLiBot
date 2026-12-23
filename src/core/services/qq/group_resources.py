"""群管理只读资源。消息、验证答案和公告内容按需读取，不进入快照。"""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
from PIL import Image
from typing import List, Optional

import base64
import hmac
import json
import secrets

from .groups import Groups, find_member, nonnegative
from .service import Channel, ManagementError, rows
from .store import Row, number, text

# 版本需随答案更新。使用进程内随机密钥，避免公开摘要可用于枚举短答案。
_SETTINGS_KEY = secrets.token_bytes(32)

# 每个开关仅传入实际需要修改的字段，群搜索接口的 1 表示关闭。
SWITCHES = {
    'history': ('set_group_new_member_history_visibility', 'visible', 'new_member_history_visible'),
    'album': ('set_group_member_permissions', 'allow_member_upload_album', 'allow_member_upload_album'),
    'temporary': ('set_group_member_permissions', 'allow_member_temporary_session', 'allow_member_temporary_session'),
    'create': ('set_group_member_permissions', 'allow_member_create_group', 'allow_member_create_group'),
    'keyword': ('set_group_search', 'no_finger_open', 'no_finger_open'),
    'code': ('set_group_search', 'no_code_finger_open', 'no_code_finger_open'),
    'robot': ('set_group_robot_add_option', 'robot_member_switch', 'robot_member_switch'),
    'examine': ('set_group_robot_add_option', 'robot_member_examine', 'robot_member_examine'),
}
INVITE_POLICIES = ('disabled', 'require_approval', 'no_approval', 'no_approval_under_100')


def revision(data: Row) -> str:
    return sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def picture(value: str) -> str:
    """只接受小型静态图片字节，禁止由浏览器向协议端传入路径或下载地址。"""
    try:
        data = base64.b64decode(value, validate=True)
        if not 0 < len(data) <= 512 * 1024:
            raise ValueError
        with Image.open(BytesIO(data), formats=['PNG', 'JPEG', 'WEBP']) as image:
            if image.width * image.height > 8_000_000 or (image.format != 'JPEG' and image.is_animated):
                raise ValueError
            image.verify()
        with Image.open(BytesIO(data), formats=['PNG', 'JPEG', 'WEBP']) as checked:
            checked.load()
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ManagementError('请选择不超过 512 KB、800 万像素的静态 PNG、JPEG 或 WebP 图片', 400) from exc
    return 'base64://' + value


def require(condition: bool, message: str = '群内身份或权限不允许此操作', code: int = 403) -> None:
    if not condition:
        raise ManagementError(message, code)


def check_revision(payload: Row, current: Row) -> None:
    require(current['revision'] == payload['revision'], '内容或权限已变化，请刷新后再操作', 409)


def check_group(raw: Row, group: str) -> None:
    if 'group_id' in raw and number(raw['group_id']) != group:
        raise ManagementError('协议端回执与当前群不符', 502)


def message_text(value: object) -> str:
    if isinstance(value, str):
        return value[:3000]
    parts: List[str] = []
    if isinstance(value, list):
        for item in value:
            if not isinstance(item, dict):
                continue
            kind = item.get('type')
            data = item.get('data')
            if kind == 'text' and isinstance(data, dict):
                parts.append(text(data.get('text'), 3000))
            elif kind == 'at' and isinstance(data, dict):
                parts.append('@' + str(data.get('qq', '')))
            else:
                parts.append({'image': '[图片]', 'face': '[表情]', 'record': '[语音]', 'video': '[视频]',
                              'file': '[文件]', 'reply': '[引用]', 'forward': '[聊天记录]'}.get(kind, '[消息]'))
    return ''.join(parts)[:3000]


def message_record(raw: Row, group: str, essence: bool = False) -> Row:
    check_group(raw, group)
    if not essence:
        require(number(raw.get('group_id')) == group and raw.get('message_type', 'group') == 'group',
                '该消息不属于当前群')
    identifier = raw.get('message_id')
    if type(identifier) is not int or not -2147483648 <= identifier <= 2147483647 or not identifier:
        raise ManagementError('协议端未返回有效的消息编号', 502)
    sender = raw.get('sender') if isinstance(raw.get('sender'), dict) else {}
    user = number(raw.get('sender_id') if essence else raw.get('user_id') or sender.get('user_id'))
    require(bool(user), '无法确认消息发送者', 502)
    if not essence and sender.get('user_id') and number(sender['user_id']) != user:
        raise ManagementError('消息发送者信息不一致', 502)
    item = {
        'id': identifier, 'user': user, 'time': nonnegative(raw.get('sender_time' if essence else 'time')),
        'content': message_text(raw.get('content') if essence else raw.get('message', raw.get('raw_message'))),
    }
    sequence = raw.get('msg_seq' if essence else 'message_seq')
    item['revision'] = revision({**item, 'group': group, 'sequence': sequence})
    item['name'] = text(raw.get('sender_nick') if essence else sender.get('card') or sender.get('nickname'))
    item['operator'] = text(raw.get('operator_nick')) if essence else ''
    return item


async def essence_items(channel: Channel, group: str) -> List[Row]:
    data = await channel.call('get_essence_msg_list', {'group_id': int(group)})
    return [message_record(item, group, True) for item in rows(data)]


async def notices(channel: Channel, group: str) -> List[Row]:
    data = await channel.call('_get_group_notice', {'group_id': int(group)})
    items = []
    for raw in rows(data):
        check_group(raw, group)
        message = raw.get('message')
        identifier = text(raw.get('notice_id'), 257)
        if not identifier or len(identifier) > 256 or not isinstance(message, dict):
            raise ManagementError('群公告缺少编号或正文', 502)
        item = {
            'id': identifier, 'user': number(raw.get('sender_id')), 'time': nonnegative(raw.get('publish_time')),
            'content': text(message.get('text'), 10000), 'pinned': raw.get('pinned') == 1,
            'newcomers': raw.get('send_to_new_members') is True,
        }
        item['reads'] = nonnegative(raw.get('read_num'))
        images = message.get('images', message.get('image', []))
        item['images'] = len(images) if isinstance(images, list) else 0
        # 只绑定图片标识，忽略会变化的下载地址和阅读人数。
        ids = [i.get('id') for i in images if isinstance(i, dict)] if isinstance(images, list) else []
        item['revision'] = revision({**item, 'group': group, 'ids': ids, 'reads': None})
        items.append(item)
    return items


async def settings(channel: Channel, group: str) -> Row:
    data = await channel.call('get_group_admin_settings', {'group_id': int(group)})
    if not isinstance(data, dict):
        raise ManagementError('无法读取当前群设置', 502)
    check_group(data, group)
    mode = data.get('add_type')
    policy = data.get('member_invite_policy')
    state: Row = {
        'mode': (5 if mode == 55 else mode) if type(mode) is int and mode in (1, 2, 3, 4, 5, 55) else None,
        'question': text(data.get('group_question')), 'answer_set': bool(data.get('group_answer')),
        'invite': policy if policy in INVITE_POLICIES else None,
    }
    for key, (_, _, field) in SWITCHES.items():
        value = data.get(field)
        if key in ('code', 'keyword', 'robot', 'examine'):
            state[key] = (value == (0 if key in ('code', 'keyword') else 1)
                          if type(value) is int and value in (0, 1) else None)
        else:
            state[key] = value if type(value) is bool else None
    source = revision({**state, 'group': group, 'answer': data.get('group_answer')})
    state['revision'] = hmac.new(_SETTINGS_KEY, source.encode(), sha256).hexdigest()
    return state


async def permissions(channel: Channel, group: str, user: str) -> Row:
    data = await channel.call('get_group_admin_permissions', {'group_id': int(group), 'user_id': int(user)})
    require(isinstance(data, dict) and number(data.get('user_id')) == user
            and number(data.get('group_id')) == group, '管理员权限回执与当前目标不符', 502)
    result: Row = {}
    for key, field in [('kick', 'kick_member'), ('recall', 'recall_member_message'), ('receive', 'receive_verify')]:
        result[key] = data.get(field) if type(data.get(field)) is bool else None
    limit = data.get('kick_member_per_day')
    result['daily'] = limit if type(limit) is int and limit >= 0 and result['kick'] else None
    result['revision'] = revision({**result, 'group': group, 'user': user})
    return result


class GroupResources(Groups):
    async def inspect(self, account: str, group: str, version: str, section: str,
                      user: Optional[str] = None, anchor: int = 0) -> Row:
        channel = self.service.online(account)
        async with channel.group_lock:
            self.current(channel, group, version)
            fresh = await self._read_group(channel, group, persist=False)
            role = fresh['role']
            require(role != 'unknown', '当前群内身份未确认')
            if section == 'settings':
                require(role in ('owner', 'admin'))
                return await settings(channel, group)
            if section == 'permissions':
                member = find_member(fresh, user or '')
                require(role == 'owner' and bool(member and member['role'] == 'admin'))
                return await permissions(channel, group, member['user_id'])
            if section == 'notices':
                return {'items': await notices(channel, group)}
            if section == 'essence':
                return {'items': await essence_items(channel, group)}
            require(section == 'messages', '未知资源', 400)
            params = {'group_id': int(group), 'count': 32 if anchor else 31, 'reverse_order': True}
            if anchor:
                params['message_id'] = anchor
            data = await channel.call('get_group_msg_history', params)
            if not isinstance(data, dict):
                raise ManagementError('群消息列表结构无效', 502)
            items = [message_record(raw, group) for raw in rows(data.get('messages'))]
            # 协议按群内消息序号升序返回，锚点也在结果中。同秒消息不能按时间戳重新排序。
            history = [m for m in reversed(items) if m['id'] != anchor]
            return {'items': history[:30], 'older': len(history) > 30}
