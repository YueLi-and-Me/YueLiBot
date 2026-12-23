"""群资料和管理权限。每次写入均按实际登录账号重新读取群成员与角色。"""

from __future__ import annotations

from typing import Awaitable, Callable, Dict, List, Optional, Tuple
from uuid import uuid4

from .service import Channel, Management, ManagementError, rows
from .store import Row, now, number, text

ROLES = {'owner': 2, 'admin': 1, 'member': 0}
MAX_MUTE_SECONDS = 30 * 24 * 60 * 60


def nonnegative(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


def group_record(raw: Row) -> Row:
    group = number(raw.get('group_id'))
    if not group:
        raise ManagementError('群资料缺少有效群号', 502)
    state = raw.get('group_all_shut')
    return {
        'group_id': group, 'name': text(raw.get('group_name')), 'remark': text(raw.get('group_remark')),
        'count': nonnegative(raw.get('member_count')), 'capacity': nonnegative(raw.get('max_member_count')),
        'created': nonnegative(raw.get('group_create_time')), 'level': nonnegative(raw.get('group_level')),
        'description': text(raw.get('group_description'), 4000), 'memo': text(raw.get('group_memo'), 4000),
        'whole': state == -1 if type(state) is int and state in (-1, 0) else None,
    }


def member_records(data: object, group: str, account: str) -> Tuple[List[Row], str]:
    members: Dict[str, Row] = {}
    for raw in rows(data):
        user = number(raw.get('user_id'))
        if not user or user in members or number(raw.get('group_id')) != group:
            raise ManagementError('群成员编号重复、无效或与当前群不符', 502)
        role = raw.get('role')
        until = raw.get('shut_up_timestamp')
        members[user] = {
            'user_id': user, 'nickname': text(raw.get('nickname')), 'card': text(raw.get('card')),
            'role': role if isinstance(role, str) and role in ROLES else 'unknown',
            'title': text(raw.get('title')), 'level': text(raw.get('level'), 32),
            'joined': nonnegative(raw.get('join_time')), 'last_sent': nonnegative(raw.get('last_sent_time')),
            'muted_until': nonnegative(until), 'mute_known': type(until) is int and until >= 0,
            'robot': raw.get('is_robot') is True,
        }
    # 单人查询在目标已退群时也可能给出普通成员占位信息，权限仅取自本群完整名单。
    own_role = members[account]['role'] if account in members else 'unknown'
    for item in members.values():
        item['manageable'] = (item['user_id'] != account and item['role'] in ROLES
                              and ROLES.get(own_role, 0) > ROLES[item['role']])
    return sorted(members.values(), key=lambda m: -ROLES.get(m['role'], -1)), own_role


def find_member(snapshot: Row, user: str) -> Optional[Row]:
    return next((m for m in snapshot['members'] if m['user_id'] == user), None)


def command(snapshot: Row, op: str, user: str, duration: int, reject: bool) -> Tuple[str, Row]:
    if snapshot['role'] not in ('owner', 'admin'):
        raise ManagementError('当前登录账号在群内没有管理权限或身份待确认', 403)
    params: Row = {'group_id': int(snapshot['group']['group_id'])}
    if op in ('whole_on', 'whole_off'):
        state = snapshot['group']['whole']
        if state is None:
            raise ManagementError('协议端未提供全员禁言状态，暂时无法切换')
        if state == (op == 'whole_on'):
            raise ManagementError('全员禁言状态已变化，请刷新后核对')
        return 'set_group_whole_ban', {**params, 'enable': op == 'whole_on'}

    member = find_member(snapshot, user)
    if not member:
        raise ManagementError('目标成员已不在本群，请刷新名单')
    if not member['manageable']:
        raise ManagementError('不能管理自己、群主、同级或身份未确认的成员', 403)
    params['user_id'] = int(user)
    if op == 'kick':
        if snapshot['role'] == 'admin' and snapshot['permissions']['kick'] is not True:
            raise ManagementError('当前管理员没有移出成员权限或权限尚未确认', 403)
        return 'set_group_kick', {**params, 'reject_add_request': reject}
    if not member['mute_known']:
        raise ManagementError('协议端未提供有效的成员禁言状态，请在 QQ 核实')
    if op == 'unmute':
        if member['muted_until'] <= now():
            raise ManagementError('该成员已不在禁言中')
        return 'set_group_ban', {**params, 'duration': 0}
    if op != 'mute' or not 1 <= duration <= MAX_MUTE_SECONDS:
        raise ManagementError('禁言时长须在 1 秒到 30 天之间', 400)
    return 'set_group_ban', {**params, 'duration': duration}


class Groups:
    def __init__(self, service: Management) -> None:
        self.service = service
        self.store = service.store

    def cached(self, account: str, group: str = '') -> Optional[Row]:
        if group and not number(group):
            raise ManagementError('群号无效', 400)
        return self.store.snapshot(account, 'group:' + group if group else 'groups')

    async def refresh(self, account: str, group: str = '') -> Row:
        channel = self.service.online(account)
        async with channel.group_lock:
            if not group:
                data = await channel.call('get_group_list', {'no_cache': True})
                items = [group_record(raw) for raw in rows(data)]
                ids = {g['group_id'] for g in items}
                if len(ids) != len(items):
                    raise ManagementError('群列表中有重复群号，未覆盖本地快照', 502)
                for previous in list(channel.group_versions):
                    if previous not in ids:
                        channel.group_versions.pop(previous)
                result = {'groups': items, 'updated': now()}
                self.store.save(account, 'groups', result)
                return result
            listing = self.cached(account)
            if not number(group) or not listing or not any(g['group_id'] == group for g in listing['groups']):
                raise ManagementError('请先同步当前账号的群列表并选择已加入的群', 404)
            channel.group_versions.pop(group, None)
            return await self._read_group(channel, group)

    async def _permissions(self, channel: Channel, group: str, role: str) -> Row:
        permissions: Row = {'kick': role == 'owner', 'daily': None, 'recall': None, 'verify': None, 'error': ''}
        if role != 'admin':
            return permissions
        # 移出权限可以被群主单独收回。读取失败不授予该权限，也不影响读取群资料。
        permissions['kick'] = None
        try:
            data = await channel.call('get_group_admin_permissions', {
                'group_id': int(group), 'user_id': int(channel.account),
            })
        except ManagementError as exc:
            permissions['error'] = f'管理员权限读取失败，已停用移出功能。{exc}'
            return permissions
        if (not isinstance(data, dict) or number(data.get('group_id')) != group
                or number(data.get('user_id')) != channel.account):
            permissions['error'] = '管理员权限回执与当前身份不符，已停用移出功能'
            return permissions
        for field, key in [('kick_member', 'kick'), ('recall_member_message', 'recall'), ('receive_verify', 'verify')]:
            if type(data.get(field)) is bool:
                permissions[key] = data[field]
        daily = data.get('kick_member_per_day')
        if permissions['kick'] and type(daily) is int and daily >= 0:
            permissions['daily'] = daily
        if permissions['kick'] is None:
            permissions['error'] = '协议端未确认管理员的移出权限，已停用移出功能'
        return permissions

    async def _read_group(self, channel: Channel, group: str, *, persist: bool = True) -> Row:
        event_key = 'group:' + group
        revision = channel.refreshed.get(event_key)
        params = {'group_id': int(group), 'no_cache': True}
        info = await channel.call('get_group_info', params)
        if not isinstance(info, dict) or number(info.get('group_id')) != group:
            raise ManagementError('协议端返回了其他群的资料或资料不完整', 502)
        data = await channel.call('get_group_member_list', params)
        members, role = member_records(data, group, channel.account)
        permissions = await self._permissions(channel, group, role)
        if channel.closed or revision != channel.refreshed.get(event_key):
            raise ManagementError('读取期间群状态有变化，请重新同步')
        snapshot = {
            'group': group_record(info), 'members': members, 'role': role, 'permissions': permissions,
            'version': uuid4().hex, 'updated': now(),
        }
        if persist:
            self.store.save(channel.account, event_key, snapshot)
            # 群名和个人备注出现在群列表中，离线重开面板时也应与详情一致。
            listing = self.cached(channel.account)
            if listing:
                for item in listing['groups']:
                    if item['group_id'] == group and item != snapshot['group']:
                        item.update(snapshot['group'])
                        self.store.save(channel.account, 'groups', listing)
                        break
            channel.group_versions[group] = snapshot['version']
        return snapshot

    async def moderate(self, account: str, actor: str, group: str, version: str, op: str,
                       user: str = '', duration: int = 0, reject: bool = False) -> Row:
        # 先检查页面已知的操作条件，避免无效输入使原快照失效。锁内仍需重新核对。
        command(self.current(self.service.online(account), group, version), op, user, duration, reject)

        async def prepare(channel: Channel, previous: Row, fresh: Row) -> Tuple[str, Row]:
            action, params = command(fresh, op, user, duration, reject)
            if op == 'kick' and previous['permissions']['daily'] != fresh['permissions']['daily']:
                raise ManagementError('管理员每日移出上限已变化，请重新核对')
            if user:
                old = find_member(previous, user)
                current = find_member(fresh, user)
                keys = ('role', 'joined', 'muted_until', 'mute_known')
                if not old or not current or any(old[k] != current[k] for k in keys):
                    raise ManagementError('成员身份、入群时间或禁言状态已变化，请重新核对')
            return action, params

        async def confirm(channel: Channel, result: Row, started: int) -> Tuple[str, str]:
            return 'success', verify(result, op, user, duration, reject, started)

        return await self.perform(account, actor, group, version, 'kick_reject' if reject else op, user,
                                  prepare, confirm)

    def current(self, channel: Channel, group: str, version: str) -> Row:
        previous = self.cached(channel.account, group)
        if (not group or not previous or previous['version'] != version
                or channel.group_versions.get(group) != version):
            raise ManagementError('群资料已变化或账号已重连，请先同步当前群')
        return previous

    async def perform(self, account: str, actor: str, group: str, version: str, operation: str, subject: str,
                      prepare: Callable[[Channel, Row, Row], Awaitable[Tuple[str, Row]]],
                      confirm: Callable[[Channel, Row, int], Awaitable[Tuple[str, str]]]) -> Row:
        """各类群写操作共享账号锁、操作记录、发送前核对和回执处理。"""
        channel = self.service.online(account)
        async with channel.group_lock:
            previous = self.current(channel, group, version)
            target = f'群 {group}' + (f' · {subject}' if subject else '')
            identifier = self.service.begin_operation(account, actor, 'group.' + operation, target, group)
            sent = False
            acknowledged = False
            started = 0

            def check_before_send() -> None:
                nonlocal sent, started
                if channel.group_versions.get(group) != fresh['version']:
                    raise ManagementError('群内身份或状态已变化，请重新核对')
                sent = True
                started = now()

            try:
                fresh = await self._read_group(channel, group)
                if previous['role'] != fresh['role']:
                    raise ManagementError('当前账号的群内身份已变化，请重新核对')
                action, params = await prepare(channel, previous, fresh)
                await channel.call(action, params, check_before_send)
                acknowledged = True
                result = await self._read_group(channel, group)
                status, detail = await confirm(channel, result, started)
                self.store.finish(identifier, status, detail)
                return {'operation_id': identifier, 'snapshot': result, 'detail': detail, 'status': status}
            except ManagementError as exc:
                # 查权限阶段的超时可确定尚未写入。收到写回执后核验失败则无法判定结果。
                uncertain = acknowledged or (sent and exc.uncertain)
                if uncertain:
                    channel.group_versions.pop(group, None)
                message = str(exc) if sent else f'未发送管理命令。{exc}'
                self.store.finish(identifier, 'unknown' if uncertain else 'failed', message)
                raise ManagementError(message, exc.status, uncertain) from exc
            except BaseException:
                channel.group_versions.pop(group, None)
                self.store.finish(identifier, 'unknown' if sent else 'failed',
                                  '操作中断，请检查群状态' if sent else '操作中断，未发送管理命令')
                raise
            finally:
                self.service.busy.discard(account)


def verify(snapshot: Row, op: str, user: str, duration: int, reject: bool, started: int) -> str:
    if snapshot['role'] == 'unknown':
        raise ManagementError('最新成员名单缺少登录账号的有效身份')
    if op in ('whole_on', 'whole_off'):
        if snapshot['group']['whole'] is (op == 'whole_on'):
            return '全员禁言已开启' if op == 'whole_on' else '全员禁言已解除'
    else:
        member = find_member(snapshot, user)
        if op == 'kick' and member is None:
            return '已核对成员离群' + ('，拒绝再次申请的设置需在 QQ 确认' if reject else '')
        if member and not member['mute_known']:
            raise ManagementError('最新成员名单缺少禁言状态，无法核实操作')
        if member and op == 'unmute' and member['muted_until'] <= now():
            return '已核对解除禁言'
        if member and op == 'mute':
            # 比对到期时间，避免已有禁言未改变却被误判为改时长成功。
            until = member['muted_until']
            if until > now() and started + duration - 5 <= until <= now() + duration + 5:
                return f'已核对禁言时长 {duration} 秒'
    raise ManagementError('协议端已确认，但群内状态尚未反映此次操作')
