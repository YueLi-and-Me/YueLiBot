"""以实际管理通道和内存协议端验证群资料、规则与消息写入。"""

from io import BytesIO
from pathlib import Path
from PIL import Image
from typing import List
from uuid import uuid4

import base64
import httpx
import pytest

from .test_qq_groups import ACCOUNT, ADMIN, GROUP, MEMBER, ROOT, GroupProtocol, Row
from src.core.api.app import create_app
from src.core.api.auth import token_manager
from src.core.services.qq.group_actions import GroupActions
from src.core.services.qq.service import ManagementError


class ExtendedProtocol(GroupProtocol):
    def __init__(self, directory: Path, role: str = 'owner') -> None:
        super().__init__(directory, role)
        self.actions = GroupActions(self.service)
        self.rules = dict(group_id=int(GROUP), add_type=4, group_question='喜欢拍什么？', group_answer='银河',
                          member_invite_policy='require_approval', new_member_history_visible=True,
                          allow_member_upload_album=True, allow_member_temporary_session=False,
                          allow_member_create_group=False, no_finger_open=0, no_code_finger_open=1,
                          robot_member_switch=1, robot_member_examine=0)
        self.admin = dict(self.permissions, user_id=int(ADMIN))
        self.message = dict(group_id=int(GROUP), message_id=-125, message_type='group', time=1785701021,
                            user_id=int(MEMBER), sender={'nickname': '风铃'},
                            message=[{'type': 'text', 'data': {'text': '周六晚八点在观景台集合，记得带三脚架。'}}])
        self.messages = [self.message]
        self.essence: List[Row] = []
        self.notices = [dict(notice_id='first', sender_id=int(ADMIN), publish_time=1785701021,
                             message={'text': '本周主题 · 夏季银河\n请在周五前提交观测地点建议。'},
                             read_num=3, pinned=1, send_to_new_members=False)]

    async def send(self, data: Row) -> None:
        action, p = data['action'], data['params']
        if action in ('get_group_info', 'get_group_list', 'get_group_member_list'):
            return await super().send(data)
        if action == 'get_group_admin_permissions' and p['user_id'] == int(ACCOUNT):
            return await super().send(data)
        if 'group_id' in p:
            assert p['group_id'] == int(GROUP)
        if action == 'get_group_admin_permissions':
            assert p['user_id'] == int(ADMIN)
            result = self.admin
        elif action == 'get_group_admin_settings':
            result = self.rules
        elif action == 'get_group_msg_history':
            end = len(self.messages)
            if 'message_id' in p:
                end = next(i + 1 for i, m in enumerate(self.messages) if m['message_id'] == p['message_id'])
            result = {'messages': self.messages[max(0, end - p['count']):end]}
        elif action == 'get_msg':
            assert p == {'message_id': -125}
            result = self.message
        elif action == '_get_group_notice':
            result = self.notices
        elif action == 'get_essence_msg_list':
            result = self.essence
        else:
            self.writes.append((action, p))
            if self.effect != 'stale':
                self.apply(action, p)
            result = {}
        self.channel.reply({'status': 'ok', 'id': data['id'], 'data': result})

    def apply(self, action: str, p: Row) -> None:
        if action == 'set_group_name':
            self.info['group_name'] = p['group_name']
        elif action == 'set_group_remark':
            self.info['group_remark'] = p['remark']
        elif action in ('set_group_card', 'set_group_special_title', 'set_group_admin'):
            member = next(m for m in self.members if m['user_id'] == p['user_id'])
            if action == 'set_group_admin':
                member['role'] = 'admin' if p['enable'] else 'member'
            elif action == 'set_group_card':
                member['card'] = p['card']
            else:
                member['title'] = p['special_title']
        elif action == 'set_group_admin_permissions':
            self.admin.update(p)
        elif action == 'set_group_admin_receive_verify':
            self.admin['receive_verify'] = p['enable']
        elif action == 'set_group_member_invite_policy':
            self.rules['member_invite_policy'] = p['policy']
        elif action == 'set_group_new_member_history_visibility':
            self.rules['new_member_history_visible'] = p['visible']
        elif action in ('set_group_member_permissions', 'set_group_search', 'set_group_robot_add_option',
                        'set_group_add_option'):
            self.rules.update(p)
        elif action == '_send_group_notice':
            self.notices.insert(0, dict(notice_id=str(len(self.writes)), sender_id=int(ACCOUNT),
                                        message={'text': p['content'], 'images': [{}] if 'image' in p else []},
                                        pinned=p['pinned'], send_to_new_members=p['send_to_new_members']))
        elif action == '_del_group_notice':
            self.notices = [n for n in self.notices if n['notice_id'] != p['notice_id']]
        elif action == 'set_essence_msg':
            self.essence.append(dict(message_id=p['message_id'], sender_id=int(MEMBER), sender_time=1785701021,
                                     sender_nick='风铃', operator_nick='月璃', content=self.message['message']))
        elif action == 'delete_essence_msg':
            self.essence.clear()
        else:
            assert action in ('delete_msg', 'set_group_portrait')

    async def read(self, section: str, **kwargs) -> Row:
        return await self.actions.inspect(ACCOUNT, GROUP, self.channel.group_versions[GROUP], section, **kwargs)

    async def edit(self, op: str, **kwargs) -> Row:
        return await self.actions.edit(ACCOUNT, '测试', GROUP,
                                       dict(op=op, version=self.channel.group_versions[GROUP], **kwargs))


def photo() -> str:
    data = BytesIO()
    Image.new('RGB', (12, 12)).save(data, 'PNG')
    return base64.b64encode(data.getvalue()).decode()


async def test_profiles(tmp_path: Path) -> None:
    qq = ExtendedProtocol(tmp_path)
    await qq.load()
    await qq.edit('name', value='风光摄影')
    await qq.edit('remark', value='')
    await qq.edit('card', value='', user=MEMBER)
    await qq.edit('title', value='观星者', user=MEMBER)
    await qq.edit('promote', user=MEMBER, confirm=MEMBER)
    await qq.edit('demote', user=MEMBER, confirm=MEMBER)
    assert (await qq.edit('portrait', image=photo()))['status'] == 'acknowledged'
    assert qq.writes[-1][1]['file'] == 'base64://' + photo()
    assert len(qq.writes) == 7
    listed = qq.actions.cached(ACCOUNT)['groups'][0]
    assert listed['name'] == '风光摄影' and listed['remark'] == ''


async def test_admin_permissions(tmp_path: Path) -> None:
    qq = ExtendedProtocol(tmp_path)
    await qq.load()
    target = dict(user=ADMIN, confirm=ADMIN)
    rev = (await qq.read('permissions', user=ADMIN))['revision']
    with pytest.raises(ManagementError):
        await qq.edit('permissions', **target, revision=rev, daily=7, kick=True)
    await qq.edit('permissions', **target, revision=rev, kick=True, daily=20)
    assert 'recall_member_message' not in qq.writes[-1][1]
    with pytest.raises(ManagementError):
        await qq.edit('receive', **target, revision=rev, enable=True)
    for op, params in [('receive', {'enable': True}), ('permissions', {'recall': False})]:
        rev = (await qq.read('permissions', user=ADMIN))['revision']
        await qq.edit(op, **target, revision=rev, **params)
    assert len(qq.writes) == 3
    assert qq.admin['receive_verify'] and not qq.admin['recall_member_message']


@pytest.mark.parametrize(('op', 'field', 'value'), [
    ('history', 'visible', False), ('album', 'allow_member_upload_album', False),
    ('temporary', 'allow_member_temporary_session', True), ('create', 'allow_member_create_group', True),
    ('keyword', 'no_finger_open', 1), ('code', 'no_code_finger_open', 0),
    ('robot', 'robot_member_switch', 0), ('examine', 'robot_member_examine', 1),
])
async def test_rules(tmp_path: Path, op: str, field: str, value: object) -> None:
    qq = ExtendedProtocol(tmp_path)
    await qq.load()
    rule = await qq.read('settings')
    assert '银河' not in str(rule)
    await qq.edit(op, confirm=GROUP, revision=rule['revision'], enable=not rule[op])
    assert qq.writes[-1][1] == {'group_id': 67890, field: value}
    assert type(qq.writes[-1][1][field]) is type(value)
    with pytest.raises(ManagementError):
        await qq.edit('invite', confirm=GROUP, revision=rule['revision'], policy='disabled')
    await qq.edit('invite', confirm=GROUP, revision=(await qq.read('settings'))['revision'], policy='disabled')


async def test_message_checks(tmp_path: Path) -> None:
    qq = ExtendedProtocol(tmp_path)
    await qq.load()
    msg = (await qq.read('messages'))['items'][0]
    target = dict(message_id=msg['id'], revision=msg['revision'])
    qq.message['group_id'] = 11111
    with pytest.raises(ManagementError):
        await qq.edit('recall', **target)
    assert not qq.writes
    qq.message['group_id'] = 67890
    await qq.edit('feature', **target)
    saved = (await qq.read('essence'))['items'][0]
    await qq.edit('unfeature', message_id=saved['id'], revision=saved['revision'])
    assert (await qq.edit('recall', **target))['status'] == 'acknowledged'
    assert qq.writes == [(a, {'message_id': -125}) for a in ('set_essence_msg', 'delete_essence_msg', 'delete_msg')]


async def test_notice(tmp_path: Path) -> None:
    qq = ExtendedProtocol(tmp_path)
    await qq.load()
    await qq.edit('publish', content='周末活动', image=photo(), pinned=True, popup=False, newcomers=True,
                  confirm_read=True, edit_card=False)
    assert qq.writes[-1][1] == dict(content='周末活动', group_id=67890, image='base64://' + photo(), pinned=1,
                                    tip_window_type=1, send_to_new_members=True, confirm_required=1, is_show_edit_card=0)
    notice = (await qq.read('notices'))['items'][0]
    args = dict(confirm=GROUP, notice_id=notice['id'], revision=notice['revision'])
    qq.notices[0]['message']['text'] = '更新'
    with pytest.raises(ManagementError):
        await qq.edit('remove_notice', **args)
    args['revision'] = (await qq.read('notices'))['items'][0]['revision']
    await qq.edit('remove_notice', **args)
    assert len(qq.writes) == 2


async def test_access(tmp_path: Path) -> None:
    qq = ExtendedProtocol(tmp_path, 'admin')
    await qq.load()
    with pytest.raises(ManagementError):
        await qq.edit('promote', user=MEMBER, confirm=MEMBER)
    with pytest.raises(ManagementError):
        await qq.read('permissions', user=ADMIN)
    qq.permissions['recall_member_message'] = False
    msg = (await qq.read('messages'))['items'][0]
    with pytest.raises(ManagementError):
        await qq.edit('recall', message_id=msg['id'], revision=msg['revision'])
    qq.members[0]['role'] = 'member'
    with pytest.raises(ManagementError):
        await qq.edit('name', value='新群名')
    assert not qq.writes
    await qq.load()
    await qq.edit('card', user=ACCOUNT, value='自己的名片')
    with pytest.raises(ManagementError):
        await qq.edit('card', user=MEMBER, value='其他人的名片')
    qq.effect = 'stale'
    with pytest.raises(ManagementError) as error:
        await qq.edit('remark', value='新备注')
    assert error.value.uncertain
    assert len(qq.writes) == 2


async def test_group_edit_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    qq = ExtendedProtocol(tmp_path)
    version = (await qq.load())['version']
    token = uuid4().hex
    monkeypatch.setattr(token_manager, '_token', token)
    app = create_app(tmp_path)
    app.state.qq_management = qq.service
    transport = httpx.ASGITransport(app=app, client=('127.0.0.1', 59000))
    path = ROOT + '/' + GROUP
    async with httpx.AsyncClient(transport=transport, base_url='http://localhost') as client:
        for route in ('inspect', 'edit'):
            assert (await client.post(path + '/' + route, json={})).status_code == 401
        client.headers['Authorization'] = 'Bearer ' + token
        state = (await client.post(path + '/inspect', json=dict(version=version, section='settings'))).json()
        body = dict(op='join', version=version, revision=state['revision'], mode=4, confirm=GROUP,
                    question='活动地点', answer='测试答案')
        for invalid in [dict(mode=True), dict(mode=6), dict(op='other'), dict(extra=2)]:
            response = await client.post(path + '/edit', json={**body, **invalid})
            assert response.status_code == 422 and '测试答案' not in response.text
        response = await client.post(path + '/edit', json=body)
        assert response.status_code == 200
        assert '测试答案' not in response.text and '测试答案' not in str(qq.service.store.history(ACCOUNT, True, 0, 5))
        assert (await client.post(path + '/edit', json=body)).status_code == 409
        version = response.json()['snapshot']['version']
        assert (await client.post(path + '/edit', json=dict(version=version, op='portrait', image='file:///x'))).status_code == 400
        assert len(qq.writes) == 1


async def test_same_second_paging_and_sequence_change(tmp_path: Path) -> None:
    qq = ExtendedProtocol(tmp_path)
    await qq.load()
    qq.messages = [dict(qq.message, message_id=-seq, message_seq=seq) for seq in range(66, 126)]
    recent = await qq.read('messages')
    assert recent['older'] and len(recent['items']) == 30
    older = await qq.read('messages', anchor=recent['items'][-1]['id'])
    assert not older['older']
    assert [m['id'] for m in recent['items'] + older['items']] == list(range(-125, -65))
    qq.message['message_seq'] = 999
    with pytest.raises(ManagementError, match='已变化'):
        await qq.edit('recall', message_id=-125, revision=recent['items'][0]['revision'])
    assert not qq.writes


async def test_hidden_answer_change_invalidates_revision(tmp_path: Path) -> None:
    qq = ExtendedProtocol(tmp_path)
    await qq.load()
    before = await qq.read('settings')
    qq.rules['group_answer'] = '星图'
    current = await qq.read('settings')
    assert before['revision'] != current['revision']
    assert '星图' not in str(current)
    with pytest.raises(ManagementError, match='已变化'):
        await qq.edit('join', confirm=GROUP, revision=before['revision'], mode=2, question='', answer='')
    assert not qq.writes


@pytest.mark.parametrize('key', ['album', 'temporary', 'create'])
async def test_member_permissions_owner_only(tmp_path: Path, key: str) -> None:
    qq = ExtendedProtocol(tmp_path, 'admin')
    await qq.load()
    state = await qq.read('settings')
    with pytest.raises(ManagementError, match='只有群主'):
        await qq.edit(key, confirm=GROUP, revision=state['revision'], enable=not state[key])
    assert not qq.writes


async def test_invalid_settings_and_member_confirmation(tmp_path: Path) -> None:
    qq = ExtendedProtocol(tmp_path)
    await qq.load()
    for mode, question, answer in [(1, '问题', ''), (4, '问题', ''), (5, '问题', '答案')]:
        revision = (await qq.read('settings'))['revision']
        with pytest.raises(ManagementError, match='按所选入群方式'):
            await qq.edit('join', mode=mode, question=question, answer=answer, confirm=GROUP, revision=revision)
    with pytest.raises(ManagementError, match='QQ 号不符'):
        await qq.edit('promote', user=MEMBER, confirm=ADMIN)
    assert not qq.writes
