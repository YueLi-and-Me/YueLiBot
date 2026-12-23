"""在本机临时端口运行真实管理通道，用模拟协议端验证读写边界。"""

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, List
from uuid import uuid4
from websockets.asyncio.server import ServerConnection, serve

import asyncio
import httpx
import json
import pytest
import uvicorn

from src.core.api.app import create_app
from src.core.api.auth import token_manager
from src.core.services.qq.service import Channel, Management, ManagementError, friends_snapshot
from src.core.services.qq.store import Store
from src.platforms.onebot11.config import AdapterDocument
from src.platforms.onebot11.runner import OneBot11Runner

ACCOUNT = '13579'
ROOT = '/api/qq/' + ACCOUNT
EVENT = {'post_type': 'request', 'self_id': 13579, 'request_type': 'friend',
         'time': 1700000000, 'user_id': 12345, 'flag': 'private-id', 'comment': '测试留言'}


async def wait_until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


class Protocol:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.peer: ServerConnection
        self.ready = asyncio.Event()
        self.data = {
            'get_login_info': {'user_id': 13579, 'nickname': '测试账号'},
            'get_friends_with_category': [
                {'categoryId': 1, 'categoryName': '同学', 'buddyList': [
                    {'user_id': 12345, 'nickname': '海风', 'remark': '小海'}]},
                {'categoryId': 0, 'categoryName': '我的好友', 'buddyList': []}],
            'get_doubt_friends_add_request': [
                {'uid': 'secret-uid', 'user_id': 54321, 'nick': '申请人', 'msg': '你好',
                 'reason': '风险提示', 'reqTime': 1700000001}],
            'get_group_admin_settings': {'new_member_history_visible': False},
            'get_group_list': [{'group_id': 67890, 'group_name': '测试群'}],
            'get_group_info': {'group_id': 67890, 'group_name': '测试群', 'group_all_shut': 0},
            'get_group_admin_permissions': {'group_id': 67890, 'user_id': 13579, 'kick_member': True},
            'get_group_member_list': [
                {'group_id': 67890, 'user_id': 13579, 'role': 'admin'},
                {'group_id': 67890, 'user_id': 34567, 'role': 'member'}],
            'get_group_system_msg': [
                {'group_id': 67890, 'flag': 'group-id', 'requester_uin': 33445, 'checked': False}],
            'get_unidirectional_friend_list': [{'uin': 65432, 'nick': '远方'}],
            'get_stranger_info': {'user_id': 12345, 'nickname': '海风', 'uid': 'private'},
        }

    async def send(self, event: Dict[str, Any]) -> None:
        await self.peer.send(json.dumps(event))

    async def serve(self, peer: ServerConnection) -> None:
        self.peer = peer
        async for raw in peer:
            request = json.loads(raw)
            self.calls.append(request)
            action = request['action']
            if action in ('set_friend_remark', 'set_friends_category', 'delete_friend'):
                groups = self.data['get_friends_with_category']
                params = request['params']
                target = params['uin'] if action == 'set_friends_category' else params['user_id']
                source, friend = next((g, f) for g in groups for f in g['buddyList'] if f['user_id'] == target)
                if action == 'set_friend_remark':
                    friend['remark'] = params['remark']
                else:
                    source['buddyList'].remove(friend)
                    if action == 'set_friends_category':
                        destination = next(g for g in groups if g['categoryId'] == params['categoryId'])
                        destination['buddyList'].append(friend)
            elif action == 'set_group_whole_ban':
                self.data['get_group_info']['group_all_shut'] = -1 if request['params']['enable'] else 0
            elif action == 'set_group_card':
                self.data['get_group_member_list'][1]['card'] = request['params']['card']
            elif action == 'set_group_new_member_history_visibility':
                self.data['get_group_admin_settings']['new_member_history_visible'] = request['params']['visible']
            elif action == 'get_friends_with_category':
                await self.ready.wait()
            await self.send({'echo': request['echo'], 'status': 'ok', 'retcode': 0,
                             'data': self.data.get(action)})


@asynccontextmanager
async def backend(tmp_path: Path) -> AsyncIterator[str]:
    server = uvicorn.Server(uvicorn.Config(create_app(tmp_path), host='127.0.0.1', port=0,
                                           log_level='error', lifespan='off', log_config=None))
    task = asyncio.create_task(server.serve())
    try:
        await wait_until(lambda: server.started or task.done())
        if task.done():
            await task
        yield str(server.servers[0].sockets[0].getsockname()[1])
    finally:
        server.should_exit = True
        await task


async def test_management_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token = uuid4().hex
    monkeypatch.setattr(token_manager, '_token', token)
    protocol = Protocol()
    async with backend(tmp_path) as port, serve(protocol.serve, '127.0.0.1', 0) as server:
        config = AdapterDocument(inner={'version': '0.1.0'}, owner={'qq': '24680'},
                                 napcat={'host': '127.0.0.1', 'port': server.sockets[0].getsockname()[1],
                                         'self_qq': ACCOUNT, 'enabled': True, 'token': token,
                                         'reconnect_interval_sec': 1, 'action_timeout_sec': 8})
        runner = OneBot11Runner(config, int(port), token, adapter_id='qq')
        assert await runner._transport.connect() == ACCOUNT
        tasks = [asyncio.create_task(runner._management.run(ACCOUNT, '测试账号')),
                 asyncio.create_task(runner._consume_protocol_events(ACCOUNT, '测试账号'))]
        try:
            async with httpx.AsyncClient(base_url='http://127.0.0.1:' + port, trust_env=False) as client:
                assert (await client.get('/api/qq/accounts')).status_code == 401
                client.headers['Authorization'] = 'Bearer ' + token
                await wait_until(lambda: len(protocol.calls) > 1)
                # 首次好友同步仍在等待时，事件应被逐个持久化并确认。
                await protocol.send(EVENT)
                await protocol.send(EVENT)
                await protocol.send({**EVENT, 'request_type': 'group', 'group_id': 67890,
                                     'sub_type': 'invite', 'flag': 'group-id'})
                async with asyncio.timeout(3):
                    while (await client.get(ROOT + '/requests')).json()['total'] != 2:
                        await asyncio.sleep(0.02)
                await wait_until(lambda: not runner._management.events)
                protocol.ready.set()

                async def synced() -> Dict[str, Any]:
                    async with asyncio.timeout(4):
                        while True:
                            account = (await client.get('/api/qq/accounts')).json()['accounts'][0]
                            assert not account['errors']
                            if not account['syncing']:
                                return (await client.get(ROOT + '/contacts/friends')).json()['snapshot']
                            await asyncio.sleep(0.02)

                snapshot = await synced()
                response = await client.get(ROOT + '/requests?status=pending')
                assert 'private-id' not in response.text and 'secret-uid' not in response.text
                assert response.json()['total'] == 3
                records = {row['kind']: row for row in response.json()['items']}
                assert records['group']['sub_type'] == 'invite'
                for kind in ('group', 'doubt', 'friend'):
                    path = ROOT + '/requests/' + records[kind]['id'] + '/decision'
                    body = {'approve': kind == 'friend', 'reason': '满员' if kind == 'group' else ''}
                    assert (await client.post(path.replace(ACCOUNT, '99887', 1), json=body)).status_code == 503
                    assert (await client.post(path, json=body)).status_code == 200
                    assert (await client.post(path, json=body)).status_code == 409
                    snapshot = await synced()
                assert (await client.get(ROOT + '/requests?status=history')).json()['total'] == 3
                assert (await client.get(ROOT + '/profile/12345')).json() == {'nickname': '海风'}
                assert (await client.post(ROOT + '/sync/single', json={})).status_code == 200
                await synced()
                single = (await client.get(ROOT + '/contacts/single')).json()['snapshot']
                assert single['friends'][0]['user_id'] == '65432'
                path = ROOT + '/friends/12345'
                delete = {'op': 'delete', 'block': True, 'confirm': '12345'}
                old = snapshot['version']
                for body in ({**delete, 'confirm': '99999'}, {'op': 'move', 'category': 44},
                             {'op': 'remark', 'remark': '小风'}, {'op': 'move', 'category': 0}, delete):
                    r = await client.post(path, json={**body, 'version': snapshot['version']})
                    assert r.status_code == (400 if body.get('confirm') == '99999' else
                                             409 if body.get('category') == 44 else 200), r.text
                    snapshot = await synced()
                assert (await client.post(path, json={**delete, 'version': old})).status_code == 409
                # 通过真实的事件消费与管理连接使旧版本失效，再读取最新角色执行操作。
                group = ROOT + '/groups/67890'
                assert (await client.post(ROOT + '/groups/sync', json={})).status_code == 200
                detail = (await client.post(group + '/sync', json={})).json()['snapshot']
                await protocol.send({'self_id': 13579, 'post_type': 'notice', 'notice_type': 'group_admin',
                                     'group_id': 67890, 'user_id': 34567, 'sub_type': 'set'})
                async with asyncio.timeout(4):
                    while True:
                        account = (await client.get('/api/qq/accounts')).json()['accounts'][0]
                        if 'group:67890' in account['refreshed']:
                            break
                        await asyncio.sleep(0.02)
                command = {'op': 'whole_on', 'confirm': '67890', 'version': detail['version']}
                assert (await client.post(group + '/moderate', json=command)).status_code == 409
                command['version'] = (await client.post(group + '/sync', json={})).json()['snapshot']['version']
                detail = (await client.post(group + '/moderate', json=command)).json()['snapshot']
                assert detail['group']['whole']
                # 经过管理连接及真实 OneBot 传输，验证群资料写入、按需查询与开关核实。
                card = dict(version=detail['version'], op='card', user='34567', value='外拍组')
                detail = (await client.post(group + '/edit', json=card)).json()['snapshot']
                assert detail['members'][1]['card'] == '外拍组'
                section = dict(version=detail['version'], section='settings')
                rules = (await client.post(group + '/inspect', json=section)).json()
                assert rules['history'] is False
                change = dict(version=detail['version'], op='history', enable=True, confirm='67890',
                              revision=rules['revision'])
                assert (await client.post(group + '/edit', json=change)).json()['status'] == 'success'
                assert (await client.get(ROOT + '/operations')).json()['total'] == 9
                assert [(r['action'], r['params']) for r in protocol.calls if not r['action'].startswith('get_')] == [
                    ('set_group_add_request', {'flag': 'group-id', 'approve': False, 'sub_type': 'invite', 'reason': '满员'}),
                    ('set_doubt_friends_add_request', {'flag': 'secret-uid', 'approve': False}),
                    ('set_friend_add_request', {'flag': 'private-id', 'approve': True}),
                    ('set_friend_remark', {'user_id': 12345, 'remark': '小风'}),
                    ('set_friends_category', {'uin': 12345, 'categoryId': 0}),
                    ('delete_friend', {'user_id': 12345, 'block': True}),
                    ('set_group_whole_ban', {'group_id': 67890, 'enable': True}),
                    ('set_group_card', {'group_id': 67890, 'user_id': 34567, 'card': '外拍组'}),
                    ('set_group_new_member_history_visibility', {'group_id': 67890, 'visible': True}),
                ]
        finally:
            protocol.ready.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await runner._transport.close()


def test_distinct_accounts_new_attempts_and_recovery(tmp_path: Path) -> None:
    path = tmp_path / 'test.sqlite3'
    store = Store(path)
    later = {**EVENT, 'time': EVENT['time'] + 10, 'comment': '新留言'}
    assert store.ingest(ACCOUNT, [later, EVENT, later, {**EVENT, 'flag': ''}], 'event') == 1
    store.ingest('22222', [EVENT], 'event')
    row = store.history(ACCOUNT, False, 0, 10, 'pending', 'friend', '新留言')['items'][0]
    assert store.history(ACCOUNT, False, 0, 10, 'history')['items'][0]['status'] == 'superseded'
    assert store.request('22222', row['id']) is None
    store.begin(ACCOUNT, '测试', 'friend.approved', '12345', row['id'], row['id'])
    with pytest.raises(ValueError):
        store.begin(ACCOUNT, '测试', 'friend.approved', '12345', row['id'], row['id'])
    store = Store(path)
    assert store.request(ACCOUNT, row['id'])['status'] == 'unknown'
    assert store.history(ACCOUNT, True, 0, 10)['items'][0]['status'] == 'unknown'
    store.friend_added('22222', '12345')
    assert store.history('22222', False, 0, 10)['items'][0]['status'] == 'external'
    assert store.history(ACCOUNT, False, 0, 10, 'pending')['total'] == 1


async def test_failed_unknown_and_concurrent_decision(tmp_path: Path) -> None:
    store = Store(tmp_path / 'test.sqlite3')
    store.ingest(ACCOUNT, [EVENT], 'event')
    key = store.history(ACCOUNT, False, 0, 1)['items'][0]['id']
    service = Management(store)
    sent: List[Dict[str, Any]] = []

    async def send(data: Dict[str, Any]) -> None:
        sent.append(data)

    channel = Channel(ACCOUNT, 'qq', send)
    service.channels[ACCOUNT] = channel
    with pytest.raises(ManagementError, match='不允许'):
        await channel.call('send_msg', {})
    with pytest.raises(ManagementError, match='账号不符'):
        service.event(channel, {**EVENT, 'self_id': '22222'})
    task = asyncio.create_task(service.decide(ACCOUNT, '测试', key, True, ''))
    await wait_until(lambda: bool(sent))
    channel.reply({'id': 'unrelated', 'status': 'ok'})
    with pytest.raises(ManagementError, match='已处理'):
        await service.decide(ACCOUNT, '测试', key, False, '')
    channel.reply({'id': sent[0]['id'], 'status': 'failed', 'error': '拒绝 private-id'})
    with pytest.raises(ManagementError, match='拒绝 〔申请标识〕'):
        await task
    assert store.request(ACCOUNT, key)['status'] == 'pending'
    task = asyncio.create_task(service.decide(ACCOUNT, '测试', key, False, ''))
    await wait_until(lambda: len(sent) == 2)
    channel.close()
    with pytest.raises(ManagementError, match='中断'):
        await task
    assert store.request(ACCOUNT, key)['status'] == 'unknown'
    service.resolve(ACCOUNT, '测试', key, False)
    assert store.request(ACCOUNT, key)['status'] == 'pending'
    with pytest.raises(ManagementError, match='离线'):
        await service.decide(ACCOUNT, '测试', key, True, '')
    assert len(sent) == 2


async def test_management_write_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token = uuid4().hex
    monkeypatch.setattr(token_manager, '_token', token)
    app = create_app(tmp_path)
    for host, site, expected in [('192.0.2.1', 'same-origin', 403), ('127.0.0.1', 'cross-site', 403),
                                 ('::1', 'same-origin', 503)]:
        transport = httpx.ASGITransport(app=app, client=(host, 5000))
        async with httpx.AsyncClient(transport=transport, base_url='http://localhost',
                                     headers={'Authorization': 'Bearer ' + token, 'sec-fetch-site': site}) as client:
            assert (await client.post(ROOT + '/sync/friends', json={})).status_code == expected
            if expected == 503:
                path = ROOT + '/requests/test/decision'
                for body in [{'approve': 'false'}, {'approve': True, 'flag': 'private-id'}]:
                    assert (await client.post(path, json=body)).status_code == 422
                assert (await client.post(ROOT + '/sync/friends')).status_code == 415


async def test_failed_sync_invalidates_edits(tmp_path: Path) -> None:
    service = Management(Store(tmp_path / 'test.sqlite3'))
    snapshot = friends_snapshot([{'user_id': 12345, 'nickname': '雨'}], False)
    service.store.save(ACCOUNT, 'friends', snapshot)

    async def send(data: Dict[str, Any]) -> None:
        assert data['action'] == 'get_friends_with_category'
        channel.reply({'id': data['id'], 'status': 'ok', 'data': [{'categoryId': 1}]})

    channel = Channel(ACCOUNT, 'qq', send)
    service.channels[ACCOUNT] = channel
    channel.refreshed['friends'] = 1
    await service._sync(channel, 'friends')
    assert 'friends' in channel.errors
    assert service.store.snapshot(ACCOUNT, 'friends')['version'] == snapshot['version']
    with pytest.raises(ManagementError, match='请刷新'):
        await service.edit(ACCOUNT, '测试', '12345', snapshot['version'], 'delete')


@pytest.mark.parametrize('outcome', ['ok', 'missing', 'failed'])
async def test_approval_and_remark_are_independent(tmp_path: Path, outcome: str) -> None:
    store = Store(tmp_path / 'test.sqlite3')
    service = Management(store)
    store.ingest(ACCOUNT, [EVENT], 'event')
    key = store.history(ACCOUNT, False, 0, 1)['items'][0]['id']
    actions: List[str] = []

    async def send(data: Dict[str, Any]) -> None:
        actions.append(data['action'])
        remark = '同学' if 'set_friend_remark' in actions else ''
        friends = [] if outcome == 'missing' else [{'user_id': 12345, 'remark': remark}]
        if data['action'] == 'set_friend_remark':
            assert data['params'] == {'user_id': 12345, 'remark': '同学'}
            channel.reply({'id': data['id'], 'status': outcome, 'error': '无法修改备注'})
        else:
            channel.reply({'id': data['id'], 'status': 'ok',
                           'data': [{'categoryId': 0, 'buddyList': friends}]})

    channel = Channel(ACCOUNT, 'qq', send)
    service.channels[ACCOUNT] = channel
    result = await service.decide(ACCOUNT, '测试', key, True, '', '同学')
    await wait_until(lambda: not channel.syncing)
    assert store.request(ACCOUNT, key)['status'] == 'approved'
    assert ('warning' in result) == (outcome != 'ok')
    assert actions.count('set_friend_add_request') == 1
    assert actions.count('set_friend_remark') == (0 if outcome == 'missing' else 1)
    audit = store.history(ACCOUNT, True, 0, 10)['items']
    assert audit[-1]['status'] == 'success'
    assert audit[0]['status'] == ('failed' if outcome == 'failed' else 'success')


async def test_new_application_while_approval_queued(tmp_path: Path) -> None:
    """同一标识被再次使用时，排队中的旧审批不能发送到新申请上。"""
    store = Store(tmp_path / 'test.sqlite3')
    service = Management(store)
    store.ingest(ACCOUNT, [EVENT], 'event')
    key = store.history(ACCOUNT, False, 0, 1)['items'][0]['id']

    async def unexpected_send(data: Dict[str, Any]) -> None:
        pytest.fail(f"不应发出 {data['action']}")

    channel = Channel(ACCOUNT, 'qq', unexpected_send)
    service.channels[ACCOUNT] = channel
    async with channel.lock:
        task = asyncio.create_task(service.decide(ACCOUNT, '测试', key, True, ''))
        await wait_until(lambda: ACCOUNT in service.busy)
        service.event(channel, {**EVENT, 'time': EVENT['time'] + 60, 'comment': '第二次申请'})
    with pytest.raises(ManagementError, match='已有更新的申请'):
        await task
    assert store.request(ACCOUNT, key)['status'] == 'superseded'
    assert store.history(ACCOUNT, True, 0, 10)['items'][0]['status'] == 'failed'
    pending = store.history(ACCOUNT, False, 0, 10, 'pending')
    assert [item['comment'] for item in pending['items']] == ['第二次申请']


def test_review_cannot_reopen_older_application(tmp_path: Path) -> None:
    store = Store(tmp_path / 'test.sqlite3')
    store.ingest(ACCOUNT, [EVENT], 'event')
    key = store.history(ACCOUNT, False, 0, 1)['items'][0]['id']
    op = store.begin(ACCOUNT, '测试', 'friend.approved', '12345', key, key)
    store.finish(op, 'unknown', '回执丢失', key, 'unknown')
    store.ingest(ACCOUNT, [{**EVENT, 'time': EVENT['time'] + 10}], 'event')
    store.friend_added(ACCOUNT, '12345')
    Management(store).resolve(ACCOUNT, '测试', key, False)
    assert store.request(ACCOUNT, key)['status'] == 'superseded'
    # 补拉一条晚到的早期记录时，较新申请即使已经处理，也不能再审批旧记录。
    store.ingest(ACCOUNT, [{**EVENT, 'time': EVENT['time'] - 10}], 'event')
    assert store.history(ACCOUNT, False, 0, 10, 'pending')['total'] == 0


async def test_cancel_queued_delete_if_snapshot_replaced(tmp_path: Path) -> None:
    store = Store(tmp_path / 'test.sqlite3')
    service = Management(store)
    snapshot = friends_snapshot([{'user_id': 12345}], False)
    store.save(ACCOUNT, 'friends', snapshot)

    async def unexpected_send(data: Dict[str, Any]) -> None:
        pytest.fail(f"不应发出 {data['action']}")

    channel = Channel(ACCOUNT, 'qq', unexpected_send)
    channel.refreshed['friends'] = 1
    service.channels[ACCOUNT] = channel
    async with channel.lock:
        task = asyncio.create_task(service.edit(ACCOUNT, '测试', '12345', snapshot['version'], 'delete'))
        await wait_until(lambda: ACCOUNT in service.busy)
        store.save(ACCOUNT, 'friends', friends_snapshot([], False))
    with pytest.raises(ManagementError, match='好友列表已变化'):
        await task
    assert not store.snapshot(ACCOUNT, 'friends')['friends']


async def test_delete_acknowledged_but_contact_still_present(tmp_path: Path) -> None:
    """协议端可能暂时返回缓存。不得伪造删除结果或重发删除命令。"""
    store = Store(tmp_path / 'test.sqlite3')
    service = Management(store)
    contacts = [{'user_id': 12345, 'nickname': '小雨'}]
    snapshot = friends_snapshot(contacts, False)
    store.save(ACCOUNT, 'friends', snapshot)
    calls: List[str] = []

    async def send(data: Dict[str, Any]) -> None:
        calls.append(data['action'])
        channel.reply({'id': data['id'], 'status': 'ok',
                       'data': [{'categoryId': 0, 'buddyList': contacts}]})

    channel = Channel(ACCOUNT, 'qq', send)
    channel.refreshed['friends'] = 1
    service.channels[ACCOUNT] = channel
    with pytest.raises(ManagementError, match='尚未反映') as error:
        await service.edit(ACCOUNT, '测试', '12345', snapshot['version'], 'delete')
    assert error.value.uncertain
    assert store.history(ACCOUNT, True, 0, 10)['items'][0]['status'] == 'unknown'
    current = store.snapshot(ACCOUNT, 'friends')
    assert current['friends'][0]['user_id'] == '12345'
    with pytest.raises(ManagementError, match='请刷新'):
        await service.edit(ACCOUNT, '测试', '12345', current['version'], 'delete')
    assert calls == ['delete_friend', 'get_friends_with_category']
