"""模拟当前登录账号的群管理协议，验证权限、请求参数、快照与回执核实。"""

from pathlib import Path
from typing import Any, Dict, List, Tuple
from uuid import uuid4

import asyncio
import httpx
import pytest

from src.core.api.app import create_app
from src.core.api.auth import token_manager
from src.core.services.qq.groups import Groups
from src.core.services.qq.service import Channel, Management, ManagementError
from src.core.services.qq.store import Store, now

ACCOUNT = '13579'
GROUP = '67890'
MEMBER = '34567'
ADMIN = '45678'
ROOT = '/api/qq/' + ACCOUNT + '/groups'
Row = Dict[str, Any]


class GroupProtocol:
    def __init__(self, directory: Path, role: str = 'owner') -> None:
        self.service = Management(Store(directory / 'groups.sqlite3'))
        self.groups = Groups(self.service)
        self.channel = Channel(ACCOUNT, 'qq', self.send)
        self.service.channels[ACCOUNT] = self.channel
        self.service.store.register(ACCOUNT, '月璃', 'qq')
        self.info = {'group_id': int(GROUP), 'group_name': '星空摄影社', 'group_remark': '摄影',
                     'group_description': '分享星空与夜景', 'max_member_count': 500, 'group_all_shut': 0}
        self.members = [
            {'group_id': int(GROUP), 'user_id': int(uid), 'nickname': name, 'role': rank,
             'card': card, 'join_time': 1700000000, 'last_sent_time': 1730000000,
             'shut_up_timestamp': 0, 'level': '20'}
            for uid, name, rank, card in [
                (ACCOUNT, '月璃', role, ''), (ADMIN, '海风', 'admin', '小海'),
                (MEMBER, '风铃', 'member', '摄影组 · 风铃'), ('56789', '晚星', 'member', ''),
            ]
        ]
        if role != 'owner':
            self.members.append({'group_id': int(GROUP), 'user_id': 22222, 'nickname': '星辰', 'role': 'owner'})
        self.writes: List[Tuple[str, Row]] = []
        self.permissions: Row = {'group_id': int(GROUP), 'user_id': int(ACCOUNT), 'kick_member': True,
                                 'kick_member_per_day': 5, 'recall_member_message': True, 'receive_verify': False}
        self.effect = 'ok'

    async def send(self, data: Row) -> None:
        action, params = data['action'], data['params']
        answer: Row = {'id': data['id'], 'status': 'ok'}
        self.info['member_count'] = len(self.members)
        if action == 'get_group_list':
            assert params == {'no_cache': True}
            answer['data'] = [self.info]
        elif action == 'get_group_admin_permissions':
            assert params == {'group_id': int(GROUP), 'user_id': int(ACCOUNT)}
            answer['data'] = self.permissions
            if self.effect == 'no_permissions':
                answer.update(status='failed', error='权限未返回')
        elif action in ('get_group_info', 'get_group_member_list'):
            assert params == {'group_id': int(GROUP), 'no_cache': True}
            answer['data'] = self.info if action == 'get_group_info' else self.members
            if self.effect == 'read_error' or (self.effect == 'verify_error' and self.writes):
                answer.update(status='failed', error='同步失败')
        else:
            self.writes.append((action, params))
            if self.effect in ('failed', 'unknown'):
                answer.update(status=self.effect, error='协议端错误')
            elif self.effect != 'stale':
                if action == 'set_group_whole_ban':
                    self.info['group_all_shut'] = -1 if params['enable'] else 0
                else:
                    member = next(m for m in self.members if m['user_id'] == params['user_id'])
                    if action == 'set_group_ban':
                        member['shut_up_timestamp'] = now() + params['duration'] if params['duration'] else 0
                    else:
                        assert action == 'set_group_kick'
                        self.members.remove(member)
        self.channel.reply(answer)

    async def load(self) -> Row:
        await self.groups.refresh(ACCOUNT)
        return await self.groups.refresh(ACCOUNT, GROUP)

    async def act(self, snapshot: Row, op: str, **kwargs: Any) -> Row:
        return await self.groups.moderate(ACCOUNT, '测试', GROUP, snapshot['version'], op, **kwargs)


@pytest.mark.parametrize(('role', 'target', 'allowed'), [
    ('owner', ADMIN, True), ('owner', MEMBER, True), ('owner', ACCOUNT, False),
    ('admin', MEMBER, True), ('admin', ADMIN, False), ('admin', '22222', False),
    ('member', MEMBER, False), ('unknown', MEMBER, False),
])
async def test_hierarchy(tmp_path: Path, role: str, target: str, allowed: bool) -> None:
    protocol = GroupProtocol(tmp_path, role)
    group = await protocol.load()
    assert group['role'] == role
    member = next(m for m in group['members'] if m['user_id'] == target)
    assert member['manageable'] is allowed
    if allowed:
        await protocol.act(group, 'mute', user=target, duration=600)
        assert protocol.writes == [('set_group_ban', {'group_id': 67890, 'user_id': int(target), 'duration': 600})]
    else:
        with pytest.raises(ManagementError) as exc:
            await protocol.act(group, 'kick', user=target)
        assert exc.value.status == 403
        assert not protocol.writes
    assert not protocol.service.busy


@pytest.mark.parametrize('change', ['demoted', 'promoted', 'left', 'rejoined', 'missing', 'notice', 'reconnected'])
async def test_role_or_membership_changed(tmp_path: Path, change: str) -> None:
    protocol = GroupProtocol(tmp_path, 'admin')
    snapshot = await protocol.load()
    if change == 'demoted':
        protocol.members[0]['role'] = 'member'
    elif change == 'promoted':
        protocol.members[2]['role'] = 'admin'
    elif change == 'left':
        protocol.members.pop(2)
    elif change == 'rejoined':
        protocol.members[2]['join_time'] += 10
    elif change == 'missing':
        protocol.members.pop(0)
    elif change == 'notice':
        protocol.service.event(protocol.channel, {'post_type': 'notice', 'notice_type': 'group_admin',
                                                  'group_id': int(GROUP), 'user_id': 34567})
    else:
        protocol.service.channels[ACCOUNT] = Channel(ACCOUNT, 'qq', protocol.send)
    with pytest.raises(ManagementError):
        await protocol.act(snapshot, 'kick', user=MEMBER)
    assert not protocol.writes


@pytest.mark.parametrize(('effect', 'status'), [
    ('read_error', 'failed'), ('failed', 'failed'), ('unknown', 'unknown'),
    ('stale', 'unknown'), ('verify_error', 'unknown'),
])
async def test_inconclusive_write_is_not_retried(tmp_path: Path, effect: str, status: str) -> None:
    protocol = GroupProtocol(tmp_path)
    snapshot = await protocol.load()
    protocol.effect = effect
    with pytest.raises(ManagementError) as exc:
        await protocol.act(snapshot, 'kick', user=MEMBER)
    assert exc.value.uncertain == (status == 'unknown')
    assert protocol.service.store.history(ACCOUNT, True, 0, 1)['items'][0]['status'] == status
    if status == 'unknown':
        with pytest.raises(ManagementError):
            await protocol.act(snapshot, 'kick', user=MEMBER)
    assert len(protocol.writes) == (0 if effect == 'read_error' else 1)
    assert not protocol.service.busy


async def test_group_management_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    protocol = GroupProtocol(tmp_path)
    token = uuid4().hex
    monkeypatch.setattr(token_manager, '_token', token)
    app = create_app(tmp_path)
    app.state.qq_management = protocol.service
    transport = httpx.ASGITransport(app=app, client=('127.0.0.1', 59000))
    path = ROOT + '/' + GROUP
    async with httpx.AsyncClient(transport=transport, base_url='http://localhost') as client:
        assert (await client.get(ROOT)).status_code == 401
        client.headers['Authorization'] = 'Bearer ' + token
        assert (await client.post(path + '/sync', json={})).status_code == 404
        listing = (await client.post(ROOT + '/sync', json={})).json()['snapshot']
        assert listing['groups'][0]['name'] == '星空摄影社'
        snapshot = (await client.post(path + '/sync', json={})).json()['snapshot']
        assert snapshot['role'] == 'owner'
        assert (await client.get(path.replace(ACCOUNT, '99887'))).json()['snapshot'] is None
        for body, expected in [
            ({'op': 'mute', 'user': MEMBER, 'duration': 0}, 422),
            ({'op': 'mute', 'user': MEMBER, 'duration': 2592001}, 422),
            ({'op': 'mute', 'user': MEMBER, 'duration': True}, 422),
            ({'op': 'kick', 'user': MEMBER, 'confirm': ADMIN, 'reject': False}, 400),
            ({'op': 'whole_on', 'confirm': MEMBER}, 400),
            ({'op': 'mute', 'user': MEMBER, 'duration': 60, 'role': 'owner'}, 422),
            ({'op': 'mute', 'user': MEMBER, 'duration': 300}, 200),
            ({'op': 'unmute', 'user': MEMBER}, 200),
            ({'op': 'whole_on', 'confirm': GROUP}, 200),
            ({'op': 'whole_off', 'confirm': GROUP}, 200),
            ({'op': 'kick', 'user': MEMBER, 'confirm': MEMBER, 'reject': True}, 200),
        ]:
            request = {**body, 'version': snapshot['version']}
            result = await client.post(path + '/moderate', json=request)
            assert result.status_code == expected, result.text
            if expected == 200:
                snapshot = result.json()['snapshot']
                assert (await client.post(path + '/moderate', json=request)).status_code == 409
        assert protocol.writes == [
            ('set_group_ban', {'group_id': 67890, 'user_id': 34567, 'duration': 300}),
            ('set_group_ban', {'group_id': 67890, 'user_id': 34567, 'duration': 0}),
            ('set_group_whole_ban', {'group_id': 67890, 'enable': True}),
            ('set_group_whole_ban', {'group_id': 67890, 'enable': False}),
            ('set_group_kick', {'group_id': 67890, 'user_id': 34567, 'reject_add_request': True}),
        ]
        protocol.channel.close()
        assert len((await client.get(path)).json()['snapshot']['members']) == 3
        assert (await client.post(path + '/sync', json={})).status_code == 503


async def test_concurrent_commands(tmp_path: Path) -> None:
    protocol = GroupProtocol(tmp_path)
    snapshot = await protocol.load()
    results = await asyncio.gather(*(protocol.act(snapshot, 'whole_on') for _ in range(2)), return_exceptions=True)
    assert sum(isinstance(result, ManagementError) for result in results) == 1
    assert len(protocol.writes) == 1


@pytest.mark.parametrize('mode', ['revoke', 'unknown', 'wrong_group', 'wrong_account', 'quota', 'read_error'])
async def test_recheck_admin_permissions_before_kick(tmp_path: Path, mode: str) -> None:
    protocol = GroupProtocol(tmp_path, 'admin')
    snapshot = await protocol.load()
    assert snapshot['permissions'] == {'kick': True, 'daily': 5, 'recall': True, 'verify': False, 'error': ''}
    if mode == 'revoke':
        protocol.permissions['kick_member'] = False
    elif mode == 'unknown':
        protocol.permissions['kick_member'] = None
    elif mode == 'wrong_group':
        protocol.permissions['group_id'] = 12345
    elif mode == 'wrong_account':
        protocol.permissions['user_id'] = 12345
    elif mode == 'quota':
        protocol.permissions['kick_member_per_day'] = 0
    else:
        protocol.effect = 'no_permissions'
    with pytest.raises(ManagementError, match='权限|上限'):
        await protocol.act(snapshot, 'kick', user=MEMBER)
    assert not protocol.writes
    current = await protocol.load()
    if mode == 'quota':
        assert current['permissions']['daily'] == 0
        await protocol.act(current, 'kick', user=MEMBER)
    else:
        assert not current['permissions']['kick']
        await protocol.act(current, 'mute', user=MEMBER, duration=300)
        assert protocol.writes[0][0] == 'set_group_ban'


async def test_missing_mute_and_whole_fields_cannot_be_interpreted_as_off(tmp_path: Path) -> None:
    protocol = GroupProtocol(tmp_path)
    del protocol.members[2]['shut_up_timestamp']
    del protocol.info['group_all_shut']
    snapshot = await protocol.load()
    assert snapshot['group']['whole'] is None
    with pytest.raises(ManagementError, match='未提供'):
        await protocol.act(snapshot, 'whole_on')
    with pytest.raises(ManagementError, match='未提供'):
        await protocol.act(snapshot, 'mute', user=MEMBER, duration=30)
    assert not protocol.writes
