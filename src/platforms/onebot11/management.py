"""复用当前账号的 OneBot 传输。独立的主体管理通道不占用聊天出站队列。"""

from __future__ import annotations

from collections import deque
from typing import Any, Deque, Dict, Mapping
from uuid import uuid4
from websockets.asyncio.client import ClientConnection, connect

import asyncio
import json

from .config import AdapterDocument
from .transport import ActionError, OneBot11Transport

from src.core.logging.logger import get_logger
from src.core.platform_io.qq_management import READ_ACTIONS, SOCIAL_ACTIONS, WRITE_ACTIONS

logger = get_logger(__name__)


class ManagementLink:
    """仅重送尚未确认入库的事件。写命令即使丢失回执也绝不重放。"""

    def __init__(self, port: int, token: str, transport: OneBot11Transport, adapter: str,
                 config: AdapterDocument | None = None) -> None:
        self.url = f'ws://127.0.0.1:{port}/ws/qq-management'
        self.token = token
        self.config = config
        self.transport = transport
        self.adapter = adapter
        self.events: Deque[Dict[str, Any]] = deque()
        self.ready = asyncio.Event()
        self.account = ''

    def publish(self, account: str, payload: Mapping[str, Any]) -> None:
        if str(payload.get('self_id', account)) != account:
            logger.warning('拒绝与当前账号不符的 QQ 管理事件')
            return
        if len(self.events) >= 2048:
            logger.error('QQ 管理事件缓冲已满，未能保存新事件', account=account)
            return
        self.events.append({'id': uuid4().hex, 'account': account, 'event': dict(payload)})
        if len(self.events) == 1:
            self.ready.set()

    async def run(self, account: str, name: str) -> None:
        if self.account != account:
            self.events = deque(item for item in self.events if item['account'] == account)
            self.account = account
        delay = 1
        while True:
            try:
                async with connect(
                    self.url, additional_headers={'Authorization': f'Bearer {self.token}'},
                    open_timeout=5, close_timeout=2,
                ) as ws:
                    hello: Dict[str, Any] = {'account': account, 'name': name, 'adapter': self.adapter}
                    if self.config:
                        hello['access'] = {
                            'owner': self.config.owner.qq, 'mode': self.config.private.mode,
                            'private': self.config.private.list, 'groups': self.config.group.list,
                        }
                    await ws.send(json.dumps(hello))
                    delay = 1
                    if self.events:
                        self.ready.set()
                    commands: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=1)
                    async with asyncio.TaskGroup() as tasks:
                        tasks.create_task(self._send_events(ws))
                        tasks.create_task(self._commands(ws, commands))
                        await self._receive(ws, commands)
            except Exception as exc:
                logger.warning('QQ 管理通道断开，将重新连接', error=str(exc), delay=delay)
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)

    async def _send_events(self, ws: ClientConnection) -> None:
        while True:
            await self.ready.wait()
            self.ready.clear()
            if self.events:
                await ws.send(json.dumps(self.events[0], ensure_ascii=False))

    async def _receive(self, ws: ClientConnection, commands: asyncio.Queue[Dict[str, Any]]) -> None:
        while True:
            data = json.loads(await ws.recv())
            if 'ack' in data:
                if self.events and self.events[0]['id'] == data['ack']:
                    self.events.popleft()
                    self.ready.set()
                continue
            action = data['action']
            if data['account'] != self.account or action not in READ_ACTIONS | WRITE_ACTIONS | SOCIAL_ACTIONS:
                raise ValueError('管理命令账号或操作无效')
            commands.put_nowait(data)

    async def _commands(self, ws: ClientConnection, commands: asyncio.Queue[Dict[str, Any]]) -> None:
        # 读回执与执行命令分离，慢查询期间申请仍可逐条确认入库。
        while True:
            data = await commands.get()
            action = data['action']
            result: Dict[str, Any] = {'id': data['id']}
            if action in SOCIAL_ACTIONS and not self._allows_social(action, data['params']):
                result.update(status='failed', error='当前账号的联系人或群聊访问策略不允许发送')
                await ws.send(json.dumps(result))
                continue
            try:
                async with asyncio.timeout(30):
                    response = await self.transport.call_action(action, data['params'])
                result.update(status='ok', data=response.get('data'))
            except ActionError as exc:
                result.update(status='failed', error=str(exc)[:400], code=exc.response.get('retcode'))
            except Exception as exc:
                # 断线和超时不能证明协议端没有执行命令。
                result.update(status='unknown', error=str(exc) or type(exc).__name__)
            await ws.send(json.dumps(result, ensure_ascii=False))

    def _allows_social(self, action: str, params: Dict[str, Any]) -> bool:
        """委托只允许单条纯文本。白名单外好友可收到主人明确委托的单向消息，不放开入站。"""
        if not self.config:
            return False
        private = action == 'send_private_msg'
        key = 'user_id' if private else 'group_id'
        if set(params) != {key, 'message'} or type(params[key]) is not int or params[key] <= 0:
            return False
        target = str(params[key])
        message = params['message']
        if not isinstance(message, list) or len(message) != 1 or not isinstance(message[0], dict):
            return False
        content = message[0].get('data')
        if (message[0].get('type') != 'text' or not isinstance(content, dict)
                or not isinstance(content.get('text'), str) or not 0 < len(content['text']) <= 2000):
            return False
        if not private:
            return self.config.group.allows(target)
        return (target != self.account and (self.config.private.mode == 'whitelist'
                or self.config.private.allows(target, self.config.owner.qq)))
