"""管理端只能提交明确的业务意图。账号注册与协议回执只接受主体签发的 Bearer 凭据。"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from ipaddress import ip_address
from pydantic import BaseModel, ConfigDict, Field
from typing import Any, Awaitable, Callable, Dict, Literal, Union

import asyncio

from .auth import extract_bearer, verify_token
from .model_config import _auth
from .qq_group_commands import GroupEdit, Inspect

from src.core.services.qq.group_actions import GroupActions
from src.core.services.qq.groups import MAX_MUTE_SECONDS, Groups
from src.core.services.qq.service import Channel, Management, ManagementError
from src.core.services.qq.store import Store, number, text

Json = Dict[str, Any]


class ManagementRoute(APIRoute):
    """参数校验失败时不回显整份表单，其中可能包含入群答案、图片或申请留言。"""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                fields = [str(error['loc'][-1]) for error in exc.errors() if error.get('loc')]
                names = '、'.join(dict.fromkeys(fields))[:100]
                raise HTTPException(422, f'QQ 管理请求参数有误，请检查输入（{names}）') from exc

        return handle


router = APIRouter(route_class=ManagementRoute)


async def _service(request: Request, response: Response, _: None = Depends(_auth)) -> Management:
    response.headers['Cache-Control'] = 'no-store'
    return management_for(request.app.state)


def management_for(state: Any) -> Management:
    if state.qq_directory is None:
        raise HTTPException(503, 'QQ 管理数据目录尚未初始化')
    if state.qq_management is None:
        state.qq_management = Management(Store(state.qq_directory / 'qq_management.sqlite3'))
    return state.qq_management


def _local(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _actor(request: Request) -> str:
    if not request.client or not _local(request.client.host):
        raise HTTPException(403, 'QQ 管理操作仅允许从本机回环地址访问')
    if request.headers.get('sec-fetch-site') == 'cross-site':
        raise HTTPException(403, '不允许跨站操作')
    if request.headers.get('content-type', '').split(';')[0].lower() != 'application/json':
        raise HTTPException(415, '管理操作需要 JSON 请求')
    return '本机 API' if verify_token(extract_bearer(request.headers.get('authorization'))) else '管理面板'


async def management_error(request: Request, exc: ManagementError) -> JSONResponse:
    detail = str(exc)
    if exc.uncertain:
        detail = f'结果待核实，请先检查 QQ，避免重复操作。{detail}'
    return JSONResponse({'detail': detail, 'uncertain': exc.uncertain}, status_code=exc.status)


@router.websocket('/ws/qq-management')
async def attach(websocket: WebSocket) -> None:
    if not (websocket.client and _local(websocket.client.host)
            and verify_token(extract_bearer(websocket.headers.get('authorization')))):
        await websocket.close(code=1008)
        return
    service = management_for(websocket.app.state)
    await websocket.accept()
    try:
        hello = await asyncio.wait_for(websocket.receive_json(), 8)
    except (ValueError, TimeoutError, WebSocketDisconnect):
        return
    account = number(hello.get('account')) if isinstance(hello, dict) else ''
    if not account or account in service.channels:
        await websocket.close(code=1008)
        return
    adapter = text(hello.get('adapter'), 128)
    channel = Channel(account, adapter, websocket.send_json)
    # 登录账号和访问策略只取自已认证的适配器连接，旧版本未上报时不开放社交委托。
    access = hello.get('access')
    if (isinstance(access, dict) and access.get('mode') in ('whitelist', 'blacklist')
            and isinstance(access.get('private'), list) and isinstance(access.get('groups'), list)
            and all(number(i) for i in access['private'] + access['groups'])):
        channel.owner = number(access.get('owner'))
        channel.private_mode = access['mode']
        channel.private_ids = {number(uid) for uid in access['private']}
        channel.group_ids = {number(gid) for gid in access['groups']}
    service.store.register(account, text(hello.get('name'), 100), adapter)
    service.channels[account] = channel
    try:
        service.schedule(channel, 'friends', 'group', 'doubt')
        while True:
            result = await websocket.receive_json()
            if not isinstance(result, dict) or not isinstance(result.get('id'), str):
                await websocket.close(code=1008)
                return
            if isinstance(result.get('event'), dict):
                service.event(channel, result['event'])
                await websocket.send_json({'ack': result['id']})
            else:
                channel.reply(result)
    except WebSocketDisconnect:
        pass
    finally:
        channel.close()
        service.channels.pop(account, None)


class Command(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')


class Decision(Command):
    approve: bool
    remark: str = Field(default='', max_length=60)
    reason: str = Field(default='', max_length=100)


class Review(Command):
    resolved: bool


class VersionedCommand(Command):
    version: str = Field(pattern='^[0-9a-f]{32}$')


class Remark(VersionedCommand):
    op: Literal['remark']
    remark: str = Field(max_length=60)


class Move(VersionedCommand):
    op: Literal['move']
    category: int = Field(ge=0)


class Delete(VersionedCommand):
    op: Literal['delete']
    block: bool
    confirm: str


@router.get('/api/qq/accounts')
async def accounts(service: Management = Depends(_service)) -> Json:
    return {'accounts': service.accounts()}


@router.get('/api/qq/{account}/requests')
async def requests(account: str, status: Literal['pending', 'history', ''] = '',
                   kind: Literal['friend', 'doubt', 'group', ''] = '',
                   search: str = Query('', max_length=100), offset: int = Query(0, ge=0),
                   limit: int = Query(40, ge=1, le=100), service: Management = Depends(_service)) -> Json:
    return service.store.history(account, False, offset, limit, status, kind, search)


@router.get('/api/qq/{account}/operations')
async def operations(account: str, offset: int = Query(0, ge=0), limit: int = Query(40, ge=1, le=100),
                     service: Management = Depends(_service)) -> Json:
    return service.store.history(account, True, offset, limit)


@router.get('/api/qq/{account}/contacts/{section}')
async def contacts(account: str, section: Literal['friends', 'single'],
                   service: Management = Depends(_service)) -> Json:
    return {'snapshot': service.store.snapshot(account, section)}


@router.get('/api/qq/{account}/profile/{user}')
async def profile(account: str, user: str, service: Management = Depends(_service)) -> Json:
    return await service.profile(account, user)


@router.post('/api/qq/{account}/sync/{section}')
async def sync(account: str, section: Literal['friends', 'single', 'requests'],
               service: Management = Depends(_service), _: str = Depends(_actor)) -> Json:
    sections = ('group', 'doubt') if section == 'requests' else (section,)
    service.schedule(service.online(account), *sections)
    return {'accepted': True}


@router.post('/api/qq/{account}/requests/{key}/decision')
async def decide(account: str, key: str, payload: Decision, service: Management = Depends(_service),
                 actor: str = Depends(_actor)) -> Json:
    return await service.decide(account, actor, key, payload.approve, payload.reason, payload.remark.strip())


@router.post('/api/qq/{account}/requests/{key}/review')
async def review(account: str, key: str, payload: Review, service: Management = Depends(_service),
                 actor: str = Depends(_actor)) -> Json:
    service.resolve(account, actor, key, payload.resolved)
    return {'ok': True}


@router.post('/api/qq/{account}/friends/{user}')
async def edit(account: str, user: str, payload: Union[Remark, Move, Delete],
               service: Management = Depends(_service), actor: str = Depends(_actor)) -> Json:
    if isinstance(payload, Delete) and payload.confirm != user:
        raise HTTPException(400, '确认输入的 QQ 号与操作目标不一致')
    return await service.edit(account, actor, user, **payload.model_dump(exclude={'confirm'}))


class Mute(VersionedCommand):
    op: Literal['mute']
    user: str = Field(pattern='^[1-9][0-9]{0,15}$')
    duration: int = Field(ge=1, le=MAX_MUTE_SECONDS)


class Unmute(VersionedCommand):
    op: Literal['unmute']
    user: str = Field(pattern='^[1-9][0-9]{0,15}$')


class Kick(VersionedCommand):
    op: Literal['kick']
    user: str = Field(pattern='^[1-9][0-9]{0,15}$')
    reject: bool
    confirm: str


class WholeMute(VersionedCommand):
    op: Literal['whole_on', 'whole_off']
    confirm: str


@router.get('/api/qq/{account}/groups')
async def group_list(account: str, service: Management = Depends(_service)) -> Json:
    return {'snapshot': Groups(service).cached(account)}


@router.post('/api/qq/{account}/groups/sync')
async def sync_groups(account: str, service: Management = Depends(_service),
                      _: str = Depends(_actor)) -> Json:
    return {'snapshot': await Groups(service).refresh(account)}


@router.get('/api/qq/{account}/groups/{group}')
async def group_info(account: str, group: str, service: Management = Depends(_service)) -> Json:
    return {'snapshot': Groups(service).cached(account, group)}


@router.post('/api/qq/{account}/groups/{group}/sync')
async def sync_group(account: str, group: str, service: Management = Depends(_service),
                     _: str = Depends(_actor)) -> Json:
    return {'snapshot': await Groups(service).refresh(account, group)}


@router.post('/api/qq/{account}/groups/{group}/moderate')
async def moderate(account: str, group: str, payload: Union[Mute, Unmute, Kick, WholeMute],
                   service: Management = Depends(_service), actor: str = Depends(_actor)) -> Json:
    if isinstance(payload, Kick) and payload.confirm != payload.user:
        raise HTTPException(400, '确认输入的 QQ 号与移出目标不一致')
    if isinstance(payload, WholeMute) and payload.confirm != group:
        raise HTTPException(400, '确认输入的群号与当前群不一致')
    return await Groups(service).moderate(account, actor, group, **payload.model_dump(exclude={'confirm'}))


@router.post('/api/qq/{account}/groups/{group}/inspect')
async def inspect_group(account: str, group: str, payload: Inspect, service: Management = Depends(_service),
                        _: str = Depends(_actor)) -> Json:
    return await GroupActions(service).inspect(account, group, **payload.model_dump())


@router.post('/api/qq/{account}/groups/{group}/edit')
async def edit_group(account: str, group: str, payload: GroupEdit = Body(discriminator='op'),
                     service: Management = Depends(_service), actor: str = Depends(_actor)) -> Json:
    return await GroupActions(service).edit(account, actor, group, payload.model_dump(exclude_none=True))
