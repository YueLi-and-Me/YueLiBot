"""处理在线账号、快照同步和受限的管理操作。"""

from __future__ import annotations

from time import time_ns
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set
from uuid import uuid4

import asyncio

from .store import Row, Store, number, text

from src.core.logging.logger import get_logger
from src.core.platform_io.qq_management import GROUP_NOTICES, READ_ACTIONS, SOCIAL_ACTIONS, WRITE_ACTIONS

logger = get_logger(__name__)


class ManagementError(Exception):
    def __init__(self, message: str, status: int = 409, uncertain: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.uncertain = uncertain


class Channel:
    """命令只发往绑定该登录账号的单个连接。回执必须同时匹配连接和随机命令 ID。"""

    def __init__(self, account: str, adapter: str, send: Callable[[Row], Awaitable[None]]) -> None:
        self.account = account
        self.owner = ''
        self.private_mode = 'whitelist'
        self.private_ids: Set[str] = set()
        self.group_ids: Set[str] = set()
        self.adapter = adapter
        self.send = send
        self.lock = asyncio.Lock()
        self.closed = False
        self.waiters: Dict[str, asyncio.Future[Row]] = {}
        self.errors: Dict[str, str] = {}
        self.syncing: Dict[str, asyncio.Task[None]] = {}
        self.group_lock = asyncio.Lock()
        self.group_versions: Dict[str, str] = {}
        self.refresh_again = False
        self.refreshed: Dict[str, int] = {}

    def close(self) -> None:
        self.closed = True
        for future in self.waiters.values():
            if not future.done():
                future.set_exception(ManagementError('QQ 连接已中断，请核实实际状态', 503, True))

    def reply(self, result: Row) -> None:
        future = self.waiters.get(result.get('id', ''))
        if future is not None and not future.done():
            future.set_result(result)

    async def call(self, action: str, params: Row,
                   before_send: Optional[Callable[[], None]] = None) -> Any:
        if action not in READ_ACTIONS | WRITE_ACTIONS | SOCIAL_ACTIONS:
            raise ManagementError('不允许的管理操作', 403)
        async with self.lock:
            if self.closed:
                raise ManagementError('账号已离线，请重新连接', 503)
            if before_send:
                before_send()
            key = uuid4().hex
            future = asyncio.get_running_loop().create_future()
            self.waiters[key] = future
            try:
                async with asyncio.timeout(35):
                    await self.send({'id': key, 'account': self.account, 'action': action, 'params': params})
                    result = await future
            except TimeoutError as exc:
                raise ManagementError('管理操作超时，请核实实际状态', 504, True) from exc
            except (OSError, RuntimeError) as exc:
                raise ManagementError('管理通道发送失败，请核实实际状态', 503, True) from exc
            finally:
                self.waiters.pop(key, None)
            if result.get('status') != 'ok':
                message = text(result.get('error'), 400) or '协议端未返回成功结果'
                if action in ('set_group_add_option', 'get_group_admin_settings'):
                    message = '协议端未确认群设置，请在 QQ 中检查权限与入群规则'
                elif action in ('_send_group_notice', 'set_group_portrait'):
                    # 部分协议错误会携带请求正文或编码后的图片，不能原样写入操作记录。
                    message = '协议端未确认公告或图片操作，请核对权限、内容与图片格式'
                flag = params.get('flag')
                if flag:
                    message = message.replace(str(flag), '〔申请标识〕')
                raise ManagementError(message, 502, result.get('status') != 'failed')
            return result.get('data')


def rows(value: Any) -> List[Row]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ManagementError('协议端返回的列表结构不正确，已保留上次快照', 502)
    return value


def friends_snapshot(data: Any, grouped: bool, single: bool = False) -> Row:
    """只保留展示需要的字段，分组为空时仍可作为移动好友的目的地。"""
    categories: List[Row] = []
    contacts: Dict[str, Row] = {}
    groups = rows(data) if grouped else [{'buddyList': rows(data)}]
    for group in groups:
        category = group.get('categoryId')
        if grouped:
            if type(category) is not int or category < 0:
                raise ManagementError('好友分组编号无效', 502)
            categories.append({'id': category, 'name': text(group.get('categoryName'))})
        for friend in rows(group.get('buddyList')):
            uid = number(friend.get('user_id'))
            if single and not uid:
                uid = number(friend.get('uin')) or number(friend.get('uint64_uin'))
            if not uid:
                raise ManagementError('协议端返回了无效的好友账号，无法更新列表', 502)
            contacts[uid] = {
                'user_id': uid, 'nickname': text(friend.get('nickname') or friend.get('nick')),
                'remark': text(friend.get('remark')), 'category': category,
            }
    return {'friends': list(contacts.values()), 'categories': categories, 'version': uuid4().hex}


class Management:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.channels: Dict[str, Channel] = {}
        self.busy: Set[str] = set()

    def online(self, account: str) -> Channel:
        channel = self.channels.get(account)
        if channel is None or channel.closed:
            raise ManagementError('此 QQ 账号未连接，离线时只能查看历史数据', 503)
        return channel

    def accounts(self) -> List[Row]:
        result = self.store.accounts()
        for row in result:
            channel = self.channels.get(row['account'])
            row.update(
                online=channel is not None and not channel.closed,
                errors=channel.errors if channel else {},
                syncing=sorted(channel.syncing) if channel else [],
                refreshed=channel.refreshed if channel else {},
                busy=row['account'] in self.busy,
            )
        return result

    def schedule(self, channel: Channel, *sections: str) -> None:
        """同一账号同一数据集只保留一次在途刷新，断开后丢弃旧连接的结果。"""
        for section in sections:
            if section in channel.syncing or channel.closed:
                continue
            channel.syncing[section] = asyncio.create_task(self._sync(channel, section))

    async def _sync(self, channel: Channel, section: str) -> None:
        account = channel.account
        try:
            if section in ('friends', 'single'):
                single = section == 'single'
                grouped = not single and 'napcat' not in channel.adapter.lower()
                action = 'get_unidirectional_friend_list' if single else (
                    'get_friends_with_category' if grouped else 'get_friend_list'
                )
                snapshot = friends_snapshot(await channel.call(action, {}), grouped, single)
                if not channel.closed:
                    self.store.save(account, section, snapshot)
            else:
                action = 'get_group_system_msg' if section == 'group' else 'get_doubt_friends_add_request'
                result = rows(await channel.call(action, {'count': 100}))
                if not channel.closed:
                    invalid = self.store.ingest(account, result, section)
                    if invalid:
                        raise ManagementError(f'{invalid} 条申请缺少可用标识，请在 QQ 中核实')
            channel.errors.pop(section, None)
            channel.refreshed[section] = time_ns() // 1000
        except ManagementError as exc:
            channel.errors[section] = str(exc)
        except Exception:
            channel.errors[section] = '同步发生异常，请检查后端日志'
            logger.exception('QQ 管理同步失败', account=account, section=section)
        finally:
            channel.syncing.pop(section, None)
            if section == 'friends' and channel.refresh_again:
                channel.refresh_again = False
                self.schedule(channel, 'friends')

    def _contacts_changed(self, channel: Channel) -> None:
        # 列表查询过程中收到好友变更通知时，当前回包可能还不含最新关系。
        if 'friends' in channel.syncing:
            channel.refresh_again = True
        else:
            self.schedule(channel, 'friends')

    def event(self, channel: Channel, event: Row) -> None:
        account = channel.account
        if str(event.get('self_id', account)) != account:
            raise ManagementError('事件所属账号不符', 400)
        if event.get('post_type') == 'request':
            if self.store.ingest(account, [event], 'event'):
                channel.errors['event'] = '收到缺少申请类型或标识的事件，请前往 QQ 核实'
        elif event.get('post_type') == 'notice' and event.get('notice_type') in GROUP_NOTICES:
            group = number(event.get('group_id'))
            if group:
                channel.group_versions.pop(group, None)
                channel.refreshed['group:' + group] = time_ns() // 1000
                if number(event.get('user_id')) == account:
                    channel.refreshed['groups'] = time_ns() // 1000
        elif event.get('notice_type') == 'friend_add':
            self.store.friend_added(account, number(event.get('user_id')))
            self._contacts_changed(channel)

    async def profile(self, account: str, user: str) -> Row:
        if not number(user):
            raise ManagementError('QQ 号无效', 400)
        info = await self.online(account).call('get_stranger_info', {'user_id': int(user)})
        if not isinstance(info, dict) or number(info.get('user_id')) != user:
            raise ManagementError('资料查询未返回对应账号', 502)
        return {k: info[k] for k in ('nickname', 'sex', 'age', 'level', 'long_nick', 'country',
                                    'province', 'city') if type(info.get(k)) in (int, str)}

    def begin_operation(self, account: str, actor: str, op: str, target: str, subject: str,
                        key: str = '', expected: str = 'pending') -> str:
        if account in self.busy:
            raise ManagementError('该账号有操作正在执行，稍后请刷新')
        try:
            identifier = self.store.begin(account, actor, op, target, subject, key, expected)
        except ValueError as exc:
            raise ManagementError(str(exc)) from exc
        self.busy.add(account)
        return identifier

    async def refresh_friends(self, account: str) -> Row:
        """同步并获取指定在线账号的最新好友快照。

        :param account: 当前登录的 QQ 账号。
        :return: 最新的好友列表快照字典（含 friends、categories、version）。
        :raises ManagementError: 账号离线、同步超时或同步失败时抛出。
        """
        channel = self.online(account)
        self._contacts_changed(channel)
        return await self._updated_friends(channel)

    async def _updated_friends(self, channel: Channel) -> Row:
        """等本次变更触发的刷新完成，禁止使用断线前或刷新失败的快照核对结果。"""
        try:
            async with asyncio.timeout(35):
                while 'friends' in channel.syncing:
                    await asyncio.shield(channel.syncing['friends'])
        except TimeoutError as exc:
            raise ManagementError('好友同步超时', 504, True) from exc
        snapshot = self.store.snapshot(channel.account, 'friends')
        if channel.closed or 'friends' in channel.errors or not snapshot:
            raise ManagementError('未能获取最新好友列表', 503, True)
        return snapshot

    async def _verify_friend_change(self, channel: Channel, action: str, params: Row) -> None:
        """仅核对目标字段。删除后列表可验证好友关系是否解除，无法验证黑名单。"""
        self._contacts_changed(channel)
        current = await self._updated_friends(channel)
        user = str(params['uin'] if action == 'set_friends_category' else params['user_id'])
        friend = next((f for f in current['friends'] if f['user_id'] == user), None)
        if action == 'delete_friend':
            matches = friend is None
        elif action == 'set_friend_remark':
            matches = friend is not None and friend['remark'] == params['remark']
        else:
            matches = friend is not None and friend['category'] == params['categoryId']
        if not matches:
            raise ManagementError('协议端已确认，但好友列表尚未反映此次变更', 409, True)

    async def _execute(self, channel: Channel, op_id: str, action: str, params: Row,
                       key: str = '', decision: str = '', snapshot: Optional[Row] = None) -> Row:
        account = channel.account

        # 命令可能在慢查询后排队，发送时必须再次核对申请或快照，防止操作错对象。
        def check_target() -> None:
            if key and self.store.has_newer(key):
                raise ManagementError('已有更新的申请，请刷新后重新核对')
            if snapshot is not None:
                current = self.store.snapshot(account, 'friends')
                if (not current or current['version'] != snapshot['version']
                        or 'friends' in channel.errors or 'friends' in channel.syncing):
                    raise ManagementError('好友列表已变化，请刷新后重试')

        try:
            try:
                await channel.call(action, params, check_target)
                if snapshot is not None:
                    await self._verify_friend_change(channel, action, params)
            except ManagementError as exc:
                if exc.uncertain and snapshot is not None:
                    channel.errors['friends'] = '上次操作结果待核实，请同步后检查好友状态'
                status = 'unknown' if exc.uncertain else 'failed'
                self.store.finish(op_id, status, str(exc), key, 'unknown' if exc.uncertain else 'pending')
                raise
            except BaseException:
                # 取消请求不能撤销已经送达 QQ 的写操作。
                if snapshot is not None:
                    channel.errors['friends'] = '操作中断，请先同步好友列表'
                self.store.finish(op_id, 'unknown', '连接中断，请核对 QQ 实际状态', key, 'unknown')
                raise
            detail = '协议端已确认'
            if snapshot is not None:
                detail = '已核对好友列表' + ('，拉黑状态需在 QQ 确认' if params.get('block') else '')
            self.store.finish(op_id, 'success', detail, key, decision)
            if key and action != 'set_group_add_request' and decision != 'rejected':
                self._contacts_changed(channel)
            return {'operation_id': op_id, 'status': 'success'}
        finally:
            self.busy.discard(account)

    async def decide(self, account: str, actor: str, key: str, approve: bool, reason: str,
                     remark: str = '') -> Row:
        channel = self.online(account)
        record = self.store.request(account, key)
        if not record or record['status'] != 'pending':
            raise ManagementError('该申请不存在或已处理，请刷新')
        kind = record['kind']
        if remark and (not approve or kind == 'group' or not record['user_id']):
            raise ManagementError('只能在同意已知 QQ 号的好友申请时设置备注', 400)
        action = {'friend': 'set_friend_add_request', 'doubt': 'set_doubt_friends_add_request',
                  'group': 'set_group_add_request'}[kind]
        params = {'flag': record['flag'], 'approve': approve}
        if approve and reason:
            raise ManagementError('仅拒绝群申请时可填写理由', 400)
        if kind == 'group':
            if record['sub_type']:
                params['sub_type'] = record['sub_type']
            if not approve:
                params['reason'] = reason
        elif reason:
            raise ManagementError('好友申请不支持拒绝理由', 400)
        decision = 'approved' if approve else 'rejected'
        target = record['user_id'] or record['nickname'] or '未知申请人'
        if kind == 'group':
            target = f"群 {record['group_id']} · {target}"
        op_id = self.begin_operation(account, actor, f'{kind}.{decision}', target, key, key)
        result = await self._execute(channel, op_id, action, params, key, decision)
        if not remark:
            return result

        # 先落账审批，再等好友关系可见。第二步失败不能把已同意的申请变回待办。
        try:
            snapshot = await self._updated_friends(channel)
            if not any(f['user_id'] == record['user_id'] for f in snapshot['friends']):
                raise ManagementError('好友关系尚未同步')
            edit = await self.edit(account, actor, record['user_id'], snapshot['version'], 'remark', remark)
            result['remark_operation_id'] = edit['operation_id']
        except ManagementError as exc:
            result['warning'] = f'申请已同意，备注未确认。{exc}。请在好友管理中核实。'
        return result

    def resolve(self, account: str, actor: str, key: str, resolved: bool) -> None:
        """仅在人工核实后归档或重新开放待办，不直接发出第二次审批。"""
        record = self.store.request(account, key)
        if not record or record['status'] != 'unknown':
            raise ManagementError('只有结果待核实的申请允许人工核实')
        op_id = self.begin_operation(account, actor, 'review', record['user_id'], key, key, 'unknown')
        try:
            self.store.finish(op_id, 'success', '人工确认已处理' if resolved else '人工确认未处理',
                              key, 'external' if resolved else 'pending')
        finally:
            self.busy.discard(account)

    async def edit(self, account: str, actor: str, user: str, version: str, op: str,
                   remark: str = '', category: Optional[int] = None, block: bool = False) -> Row:
        channel = self.online(account)
        snapshot = self.store.snapshot(account, 'friends')
        if (not snapshot or version != snapshot['version'] or 'friends' not in channel.refreshed
                or 'friends' in channel.errors or 'friends' in channel.syncing):
            raise ManagementError('好友列表已变化或尚未同步，请刷新后重试')
        friend = next((f for f in snapshot['friends'] if f['user_id'] == user), None)
        if not friend or user == account:
            raise ManagementError('目标不是当前账号的可管理好友')
        params: Row
        if op == 'remark':
            action, params = 'set_friend_remark', {'user_id': int(user), 'remark': remark}
        elif op == 'move':
            if category not in {group['id'] for group in snapshot['categories']}:
                raise ManagementError('目标分组不存在')
            action, params = 'set_friends_category', {'uin': int(user), 'categoryId': category}
        elif op == 'delete':
            action, params = 'delete_friend', {'user_id': int(user), 'block': block}
        else:
            raise ManagementError('未知好友操作', 400)
        op_id = self.begin_operation(account, actor, 'block' if block else op, user, user)
        return await self._execute(channel, op_id, action, params, snapshot=snapshot)
