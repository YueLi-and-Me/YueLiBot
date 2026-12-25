"""将主人给出的称呼与当前登录账号的好友、群或待审申请精确关联。"""

from __future__ import annotations

from typing import List

import re

from .service import Channel, Management, ManagementError, friends_snapshot
from .social_intent import Intent
from .store import Row, number

from src.core.platform_io.registry import StreamRegistry


def clean_name(value: str) -> str:
    return re.sub(r'[\r\n\t]', ' ', value.strip())[:60]


def target_key(value: str) -> str:
    return re.sub(r'^(?:好友\s*)?(?:QQ号?|群号|群聊|群)?[\s:：]*(?=\d+$)', '', value.strip(), flags=re.I).casefold()


def can_chat(channel: Channel, uid: str) -> bool:
    return (uid in channel.private_ids) == (channel.private_mode == 'whitelist')


def check_access(channel: Channel, intent: Intent, target: str) -> None:
    if intent.group:
        if target not in channel.group_ids:
            raise ManagementError('该群不在当前账号的群聊白名单中。')
        if intent.action == 'ask':
            raise ManagementError('代问并回报目前只支持好友私聊。要在群里提问，请指定发送的原话。')
    elif target in (channel.account, channel.owner):
        raise ManagementError('委托对象不能是当前登录账号或主人自己。')
    elif not can_chat(channel, target):
        if channel.private_mode == 'blacklist':
            raise ManagementError('该联系人在私聊黑名单中。')
        if intent.action in ('chat', 'ask'):
            raise ManagementError('对方不在私聊白名单内，暂时无法接收答复。请先开放该联系人的私聊权限。')


class SocialContacts:
    def __init__(self, service: Management, registry: StreamRegistry) -> None:
        self.service = service
        self.registry = registry

    async def requests(self, channel: Channel) -> List[Row]:
        # 普通申请仅依赖已持久化的实时事件。验证留言不能充当昵称或新指令。
        result = []
        for kind in ('friend', 'doubt'):
            pending = self.service.store.history(channel.account, False, 0, 500, 'pending', kind)
            if pending['total'] > 500:
                raise ManagementError('待办过多，请先到管理面板处理。')
            for item in pending['items']:
                if item['status'] != 'pending':
                    continue
                uid = item['user_id']
                nickname = item['nickname']
                if uid and not nickname:
                    person = self.registry.find_person_by_identity('qq', uid)
                    if person:
                        nickname = self.registry.display_name(person.id, 'qq')
                result.append({'id': uid, 'name': clean_name(nickname), 'request': item['id'],
                               'doubt': kind == 'doubt', 'comment': clean_name(item['comment'])})
        return result

    async def lookup_requests(self, channel: Channel, items: List[Row]) -> None:
        missing = [i for i in items if i['id'] and not i['name']]
        if len(missing) > 10:
            raise ManagementError('待核对昵称的申请较多，请用完整 QQ 号或在面板中处理。')
        for item in missing:
            profile = await self.service.profile(channel.account, item['id'])
            item['name'] = clean_name(profile.get('nickname', ''))

    async def candidates(self, channel: Channel, intent: Intent) -> List[Row]:
        if not intent.group and re.fullmatch(r'(?:群号|群聊|群)[\s:：]*[1-9][0-9]+', intent.target.strip()):
            raise ManagementError('群号不能作为私聊号码使用。')
        key = target_key(intent.target)
        if not key or len(key) > 60 or key in ('他', '她', '他们', '大家', '所有人'):
            raise ManagementError('请明确指定一个联系人或群聊。')
        numeric = number(key)
        if intent.action in ('approve', 'reject', 'requests'):
            items = await self.requests(channel)
            if intent.action == 'requests':
                return items
            if not numeric:
                await self.lookup_requests(channel, items)
            return [i for i in items if i['id'] and (i['id'] == numeric if numeric else i['name'].casefold() == key)]
        if intent.group:
            listing = await channel.call('get_group_list', {'no_cache': True})
            if not isinstance(listing, list):
                raise ManagementError('未能读取已加入的群聊。')
            records = [(number(g.get('group_id')), g.get('group_remark'), g.get('group_name')) for g in listing]
        else:
            grouped = 'napcat' not in channel.adapter.lower()
            data = await channel.call('get_friends_with_category' if grouped else 'get_friend_list', {})
            records = [(i['user_id'], i['remark'], i['nickname'])
                       for i in friends_snapshot(data, grouped)['friends']]
        known = self.registry.qq_contact_names(channel.group_ids) if not numeric and not intent.group else {}
        matches = []
        for uid, remark, nickname in records:
            if not uid or (numeric and uid != numeric):
                continue
            names = {v.strip().casefold() for v in (remark, nickname) if isinstance(v, str) and v.strip()}
            names.update(known.get(uid, ()))
            # 昵称含有搜索词只能用于查询，发送必须精确匹配或经主人选择。
            if numeric or key in names or (intent.action == 'find' and any(key in n for n in names)):
                matches.append({'id': uid, 'name': clean_name(remark or nickname or uid)})
        return matches
