"""群资料、入群规则、管理员授权及内容管理。只有明确匹配的业务动作可以写入。"""

from __future__ import annotations

from typing import Dict, Tuple

import asyncio

from .groups import find_member
from .group_resources import (
    GroupResources, SWITCHES, check_revision, essence_items, message_record, notices, permissions,
    picture, require, settings,
)
from .service import Channel, ManagementError
from .store import Row

PROFILE = {
    'name': ('set_group_name', 'group_name'), 'remark': ('set_group_remark', 'remark'),
    'card': ('set_group_card', 'card'), 'title': ('set_group_special_title', 'special_title'),
}
STAFF = {'promote', 'demote', 'permissions', 'receive'}
RULES = {'join', 'invite', *SWITCHES}


def change_rule(payload: Row) -> Tuple[str, Row, Row]:
    op = payload['op']
    if op == 'join':
        mode = payload['mode']
        question = payload['question'].strip()
        answer = payload['answer'].strip()
        require(bool(question) == (mode in (4, 5)) and bool(answer) == (mode == 4),
                '请按所选入群方式填写问题和答案', 400)
        args, expected = {'add_type': mode}, {'mode': mode}
        if mode in (4, 5):
            args['group_question'] = question
            expected['question'] = question
        if mode == 4:
            args['group_answer'] = answer
        return 'set_group_add_option', args, expected
    if op == 'invite':
        return 'set_group_member_invite_policy', {'policy': payload['policy']}, {'invite': payload['policy']}
    action, argument, _ = SWITCHES[op]
    enabled = payload['enable']
    value = enabled
    if op in ('keyword', 'code'):
        value = int(not enabled)
    elif op in ('robot', 'examine'):
        value = int(enabled)
    return action, {argument: value}, {op: enabled}


def change_permissions(payload: Row) -> Tuple[str, Row, Row]:
    if payload['op'] == 'receive':
        return 'set_group_admin_receive_verify', {'enable': payload['enable']}, {'receive': payload['enable']}
    require('kick' in payload or 'recall' in payload, '请指定要修改的权限', 400)
    if payload.get('kick') is True:
        require(payload.get('daily') in (0, 5, 10, 20, 50, 100, 200), '移出权限需要有效的每日上限', 400)
    else:
        require('daily' not in payload, '仅开启移出权限时允许设置每日上限', 400)
    fields = {'kick': 'kick_member', 'recall': 'recall_member_message', 'daily': 'kick_member_per_day'}
    return ('set_group_admin_permissions', {v: payload[k] for k, v in fields.items() if k in payload},
            {k: payload[k] for k in fields if k in payload})


def member_target(previous: Row, fresh: Row, user: str) -> Row:
    old = find_member(previous, user)
    current = find_member(fresh, user)
    if not old or not current or current['role'] == 'unknown' or any(
            old[k] != current[k] for k in ('role', 'joined', 'card', 'title')):
        raise ManagementError('成员身份或资料已变化，请刷新后重新核对')
    return current


async def message_action(channel: Channel, group: str, fresh: Row, payload: Row) -> str:
    identifier, op = payload['message_id'], payload['op']
    if op == 'unfeature':
        require(fresh['role'] in ('owner', 'admin'))
        item = next((m for m in await essence_items(channel, group) if m['id'] == identifier), None)
        require(bool(item), '这条精华消息已不存在', 409)
        check_revision(payload, item)
        return 'delete_essence_msg'
    raw = await channel.call('get_msg', {'message_id': identifier})
    require(isinstance(raw, dict) and raw.get('message_id') == identifier, '无法确认消息编号', 409)
    item = message_record(raw, group)
    check_revision(payload, item)
    if op == 'feature':
        require(fresh['role'] in ('owner', 'admin'))
        return 'set_essence_msg'
    require(op == 'recall', '不支持的消息操作', 400)
    if item['user'] != channel.account:
        member = find_member(fresh, item['user'])
        require(bool(member and member['manageable']), '不能撤回该成员的消息')
        require(fresh['role'] == 'owner' or fresh['permissions']['recall'] is True, '管理员撤回权限已关闭或无法确认')
    return 'delete_msg'


class GroupActions(GroupResources):
    async def edit(self, account: str, actor: str, group: str, payload: Row) -> Row:
        op = payload['op']
        user = payload.get('user', '')
        subject = user or str(payload.get('message_id', '')) or payload.get('notice_id', '')
        expected: Dict[str, object] = {}
        notice_ids = set()

        async def prepare(channel: Channel, previous: Row, fresh: Row) -> Tuple[str, Row]:
            role = fresh['role']
            require(role != 'unknown')
            manager = role in ('owner', 'admin')
            owner = role == 'owner'
            params: Row = {'group_id': int(group)}
            if user:
                member = member_target(previous, fresh, user)
                params['user_id'] = int(user)
            if op in PROFILE:
                if op in ('name', 'remark'):
                    require(manager or op == 'remark')
                    require(previous['group'][op] == fresh['group'][op], '群资料已变化，请重新核对', 409)
                elif op == 'card':
                    require(user == account or member['manageable'])
                else:
                    require(owner, '只有群主可设置专属头衔')
                value = payload['value'].strip()
                require(op != 'name' or bool(value), '群名称不能为空', 400)
                action, field = PROFILE[op]
                expected[op] = value
                return action, {**params, field: value}
            if op == 'portrait':
                require(manager)
                return 'set_group_portrait', {**params, 'file': await asyncio.to_thread(picture, payload['image'])}
            if op in STAFF:
                require(owner and user != account, '仅群主可管理其他成员的管理员身份及权限')
                require(payload['confirm'] == user, '确认的 QQ 号不符', 400)
                target_role = 'member' if op == 'promote' else 'admin'
                require(member['role'] == target_role, '目标身份不符合操作条件', 409)
                if op in ('promote', 'demote'):
                    expected['role'] = 'admin' if op == 'promote' else 'member'
                    return 'set_group_admin', {**params, 'enable': op == 'promote'}
                current_permissions = await permissions(channel, group, user)
                check_revision(payload, current_permissions)
                fields = ['receive'] if op == 'receive' else [key for key in ('kick', 'recall') if key in payload]
                require(all(current_permissions[k] is not None for k in fields), '管理员原权限无法确认', 409)
                action, args, values = change_permissions(payload)
                expected.update(values)
                return action, {**params, **args}
            if op in RULES:
                require(manager)
                if op in ('album', 'temporary', 'create'):
                    require(owner, '只有群主可修改成员权限')
                require(payload['confirm'] == group, '确认的群号不符', 400)
                current = await settings(channel, group)
                check_revision(payload, current)
                require(current.get('mode' if op == 'join' else op) is not None, '未能确认原群设置', 409)
                action, args, values = change_rule(payload)
                expected.update(values)
                return action, {**params, **args}
            if op in ('feature', 'unfeature', 'recall'):
                action = await message_action(channel, group, fresh, payload)
                return action, {'message_id': payload['message_id']}
            require(manager)
            if op == 'remove_notice':
                require(payload['confirm'] == group, '确认的群号不符', 400)
                current_notice = next((n for n in await notices(channel, group) if n['id'] == subject), None)
                require(bool(current_notice), '该公告已不存在', 409)
                check_revision(payload, current_notice)
                return '_del_group_notice', {**params, 'notice_id': subject}
            require(op == 'publish' and bool(payload['content'].strip()), '公告正文不能为空', 400)
            params.update(content=payload['content'].strip(), pinned=int(payload['pinned']),
                          send_to_new_members=payload['newcomers'], is_show_edit_card=int(payload['edit_card']),
                          tip_window_type=int(not payload['popup']), confirm_required=int(payload['confirm_read']))
            if payload.get('image'):
                params['image'] = await asyncio.to_thread(picture, payload['image'])
            notice_ids.update(n['id'] for n in await notices(channel, group))
            return '_send_group_notice', params

        async def confirm(channel: Channel, result: Row, started: int) -> Tuple[str, str]:
            # 缺少可靠反查接口时保留明确回执，不能将缓存命中或查无消息当作撤回成功。
            if op in ('portrait', 'recall'):
                noun = '群头像' if op == 'portrait' else '消息撤回'
                return 'acknowledged', f'协议端已确认，请在 QQ 中核实{noun}结果'
            if op in ('publish', 'remove_notice'):
                latest = await notices(channel, group)
                if op == 'publish':
                    matched = any(n['id'] not in notice_ids and n['user'] == account
                                  and n['content'].strip() == payload['content'].strip()
                                  and n['pinned'] == payload['pinned'] and n['newcomers'] == payload['newcomers']
                                  and ('image' not in payload or n['images'] > 0) for n in latest)
                else:
                    matched = not any(n['id'] == subject for n in latest)
            elif op in ('feature', 'unfeature'):
                present = any(m['id'] == payload['message_id'] for m in await essence_items(channel, group))
                matched = present == (op == 'feature')
            else:
                if op in RULES:
                    actual = await settings(channel, group)
                elif op in ('permissions', 'receive'):
                    actual = await permissions(channel, group, user)
                else:
                    actual = find_member(result, user) if user else result['group']
                matched = bool(actual) and all(actual.get(k) == v for k, v in expected.items())
            if not matched:
                raise ManagementError('协议端已确认，但读取结果与预期不符，请在 QQ 中核实')
            if op == 'publish':
                return 'success', '已核对公告正文、置顶和新成员设置，提醒及确认选项请在 QQ 中查看'
            if op == 'join' and payload['mode'] == 4:
                return 'acknowledged', '已核对入群方式和问题，正确答案请在 QQ 中确认'
            return 'success', '已重新读取并核对操作结果'

        return await self.perform(account, actor, group, payload['version'], op, subject, prepare, confirm)
