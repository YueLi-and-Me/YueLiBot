"""主人私聊委托。独立于通用模型工具，目标复核和实际发送始终在已认证的账号连接上完成。"""

from __future__ import annotations

from dataclasses import asdict
from typing import Coroutine, Dict, Iterable, List, Optional, Set, Tuple

import asyncio
import json
import re

from .service import Channel, Management, ManagementError
from .social_contacts import SocialContacts, can_chat, check_access, target_key
from .social_intent import Intent, SocialLanguage, parse
from .social_tasks import LABELS, SocialTasks
from .store import Row, now, number

from src.core.logging.logger import get_logger
from src.core.memory.store import MemoryStore
from src.core.platform_io.registry import StreamRegistry
from src.core.platform_io.types import InboundMessage

logger = get_logger(__name__)
ACTOR = '主人私聊委托'
ACTIONS = {'ask': '代问', 'greet': '问候', 'chat': '搭话', 'relay': '转述', 'literal': '原话',
           'approve': '同意申请', 'reject': '拒绝申请', 'remark': '修改备注', 'interpret': '联系'}


class SocialService:
    def __init__(self, service: Management, registry: StreamRegistry, memory: MemoryStore,
                 language: SocialLanguage, bot_name: str, bot_aliases: Iterable[str] = ()) -> None:
        self.service = service
        self.registry = registry
        self.memory = memory
        self.language = language
        self.bot_name = bot_name
        self.bot_aliases: Tuple[str, ...] = tuple(bot_aliases)
        self.tasks = SocialTasks(service.store)
        self.contacts = SocialContacts(service, registry)
        self.locks: Dict[str, asyncio.Lock] = {}
        self.jobs: Set[asyncio.Task[None]] = set()

    def _start(self, job: Coroutine) -> None:
        task = asyncio.create_task(job)
        self.jobs.add(task)
        task.add_done_callback(self.jobs.discard)

    async def shutdown(self) -> None:
        jobs = list(self.jobs)
        for task in jobs:
            task.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    def accept(self, inbound: InboundMessage, message_id: int) -> bool:
        """只截获主人明确委托。好友的回答仍走正常聊天，旁路核对不能阻塞协议事件消费。"""
        ctx = inbound.context
        channel = self.service.channels.get(inbound.bot_account)
        if (not channel or channel.closed or not channel.owner or not inbound.external_message_id
                or ctx.stream.kind != 'direct' or ctx.stream.platform != 'qq' or not ctx.identity
                or ctx.identity.platform != 'qq' or ctx.identity.external_id != ctx.stream.external_id
                or not inbound.authored_text or inbound.forward_messages or inbound.shared_group_history
                or inbound.poked_me or inbound.image_sources or inbound.video_sources):
            return False
        uid = ctx.identity.external_id
        source = inbound.authored_text.strip()
        if not source:
            return False
        if uid != channel.owner:
            if can_chat(channel, uid) and self.tasks.list(channel, 'waiting', uid):
                self._start(self._observe(channel, inbound, message_id))
            return False
        if ctx.person.kind != 'owner' or ctx.person.id != self.registry.owner_person().id or inbound.quoted_ids:
            return False
        intent = parse(source, self.bot_name, self.bot_aliases)
        if not intent or (intent.action == 'select' and not self.tasks.list(channel, 'choice')):
            return False
        identifier = self.tasks.reserve(channel, inbound.external_message_id, ctx.stream.id, intent)
        if identifier:
            self._start(self._handle(channel, identifier, intent))
        return True

    def _verify(self, channel: Channel) -> None:
        owner = self.registry.find_person_by_identity('qq', channel.owner)
        if (self.service.online(channel.account) is not channel or not owner
                or owner.kind != 'owner' or owner.id != self.registry.owner_person().id):
            raise ManagementError('账号连接或主人身份发生变化。')

    async def _send(self, channel: Channel, target: str, group: bool, message: str,
                    operation: str) -> Tuple[str, int]:
        """一条委托只下发一个纯文本段。只有收到消息编号才写入目标会话的助手历史。"""
        self._verify(channel)
        if not number(target) or not message.strip() or len(message) > 2000:
            raise ManagementError('发送对象或正文不符合要求。')
        if operation == 'report' and (group or target != channel.owner):
            raise ManagementError('回报对象不符。')
        action = 'send_group_msg' if group else 'send_private_msg'
        params = {'group_id' if group else 'user_id': int(target),
                  'message': [{'type': 'text', 'data': {'text': message}}]}
        store = self.service.store
        audit = store.begin(channel.account, ACTOR, 'social.' + operation,
                            ('群 ' if group else 'QQ ') + target, target)
        try:
            data = await channel.call(action, params, lambda: self._verify(channel))
            receipt = str(data.get('message_id', '')) if isinstance(data, dict) else ''
            if not re.fullmatch(r'-?[1-9][0-9]*', receipt):
                raise ManagementError('发送回执缺少消息编号。', 502, True)
            stream = self.registry.get_or_create_stream('qq', 'group' if group else 'direct', target)
            row = self.memory.append_message(stream.id, None, 'assistant', message, external_message_id=receipt)
            store.finish(audit, 'success', '已取得消息编号 ' + receipt)
            return receipt, row
        except ManagementError as exc:
            store.finish(audit, 'unknown' if exc.uncertain else 'failed', '未取得有效发送回执')
            reason = '未取得有效发送回执，请先在 QQ 中核实。' if exc.uncertain else '发送失败，请核对账号、对象和访问权限。'
            raise ManagementError(reason, exc.status, exc.uncertain) from exc
        except BaseException:
            store.finish(audit, 'unknown', '操作中断，需核对 QQ 实际状态')
            raise

    async def _handle(self, channel: Channel, identifier: str, intent: Intent) -> None:
        async with self.locks.setdefault(channel.account, asyncio.Lock()):
            try:
                self._verify(channel)
                if intent.action == 'select':
                    choice = self.tasks.find_choice(channel, target_key(intent.target))
                    self.tasks.change(identifier, 'done')
                    if not choice:
                        return
                    self.tasks.claim(channel, choice['id'], 'choice', 'running')
                    identifier = choice['id']
                    intent = Intent(**json.loads(choice['intent']))
                    result = await self._execute(channel, identifier, intent, choice['chosen'])
                else:
                    result = await self._execute(channel, identifier, intent)
            except ManagementError as exc:
                self.tasks.change(identifier, 'unknown' if exc.uncertain else 'failed')
                result = str(exc)
            except asyncio.CancelledError:
                self.tasks.change(identifier, 'unknown')
                raise
            except Exception:
                self.tasks.change(identifier, 'unknown')
                logger.exception('QQ 委托执行异常', task=identifier)
                result = '这次委托中断了，请先核实 QQ 里的实际情况。'
            try:
                await self._send(channel, channel.owner, False, result, 'report')
            except Exception:
                logger.exception('QQ 委托反馈未确认，未重发', task=identifier)

    def _status(self, channel: Channel) -> str:
        lines = []
        for row in self.tasks.list(channel):
            intent = Intent(**json.loads(row['intent']))
            target = row['target'] or intent.target
            answer = ' · ' + row['answer'] if row['answer'] else ''
            lines.append(f"#{row['id']} {ACTIONS.get(intent.action, '委托')} {target} · {LABELS[row['state']]}{answer}")
        return '\n'.join(lines)[:1900] or '还没有社交委托。'

    @staticmethod
    def _display(items: List[Row]) -> str:
        lines = []
        for item in items[:10]:
            kind = '（可疑申请）' if item.get('doubt') else ''
            comment = ' · 留言「' + item['comment'] + '」' if item.get('comment') else ''
            lines.append(f"{item['name'] or '未提供昵称'}（{item['id'] or '无可核实号码'}）{kind}{comment}")
        return '\n'.join(lines)[:1600]

    async def _execute(self, channel: Channel, identifier: str, intent: Intent,
                       chosen: Optional[Row] = None) -> str:
        if intent.action == 'interpret':
            intent = await self.language.interpret(intent.content)
            self.tasks.change(identifier, 'running', intent=json.dumps(asdict(intent), ensure_ascii=False))
        op = intent.action
        if op == 'unsupported':
            raise ManagementError('目前我可以处理收到的好友申请，还不能主动申请加陌生人为好友。')
        if op == 'status':
            self.tasks.change(identifier, 'done')
            return self._status(channel)
        if op == 'cancel':
            for state in ('choice', 'waiting'):
                if any(r['id'] == intent.target for r in self.tasks.list(channel, state)):
                    self.tasks.claim(channel, intent.target, state, 'cancelled')
                    self.tasks.change(identifier, 'done')
                    return '已取消委托 #' + intent.target + '，已发送的消息不会撤回。'
            raise ManagementError('没有找到可取消的委托。')
        if op in ('requests', 'find'):
            if op == 'requests':
                items = await self.contacts.requests(channel)
                if len(items) <= 10:
                    await self.contacts.lookup_requests(channel, items)
            else:
                items = await self.contacts.candidates(channel, intent)
            self.tasks.change(identifier, 'done')
            title = '待处理好友申请' if op == 'requests' else '匹配的群聊' if intent.group else '匹配的好友'
            return f'{title}共 {len(items)} 条。' + ('仅列前 10 条。' if len(items) > 10 else '') + '\n' + self._display(items)

        candidates = await self.contacts.candidates(channel, intent)
        if chosen:
            candidates = [c for c in candidates if c['id'] == chosen['id'] and c.get('request') == chosen.get('request')]
        if not candidates:
            if op in ('approve', 'reject'):
                raise ManagementError('没找到匹配的待处理好友申请，请核对申请人 QQ 号。')
            raise ManagementError('找不到匹配的群聊。' if intent.group else '没有找到这位好友，请核对备注、昵称或 QQ 号。')
        if len(candidates) > 1:
            if len(candidates) > 10 or len({c['id'] for c in candidates}) != len(candidates):
                raise ManagementError('候选过多或同一账号有多条申请，请指定完整号码或在管理面板核实。')
            for previous in self.tasks.list(channel, 'choice'):
                self.tasks.change(previous['id'], 'cancelled')
            options = [{'id': c['id'], 'request': c.get('request')} for c in candidates]
            self.tasks.change(identifier, 'choice', choices=json.dumps(options), expires=now() + 300)
            return f'委托 #{identifier} 有多个匹配，请在五分钟内回复「选择 号码」。\n' + self._display(candidates)
        selected = candidates[0]
        uid = selected['id']
        self.tasks.change(identifier, 'running', target=uid)
        self._verify(channel)
        if op in ('approve', 'reject'):
            return await self._approve(channel, identifier, intent, selected)
        if op == 'remark':
            return await self._remark(channel, identifier, intent, selected)
        check_access(channel, intent, uid)
        if op == 'ask' and self.tasks.list(channel, 'waiting', uid):
            raise ManagementError('这位好友还有一条代问没答复，请先查看委托进度或取消原任务。')
        message = await self.language.compose(intent)
        if op != 'literal':
            # 生成期间备注、群成员关系或好友关系都可能发生变化，再核对一次。
            latest = await self.contacts.candidates(channel, intent)
            if chosen:
                latest = [c for c in latest if c['id'] == uid]
            if len(latest) != 1 or latest[0]['id'] != uid:
                raise ManagementError('目标身份发生变化，请重新核对。')
        receipt, row = await self._send(channel, uid, intent.group, message, op)
        waiting = op == 'ask'
        self.tasks.change(identifier, 'waiting' if waiting else 'done', receipt=receipt, sent_row=row)
        result = f"已发给{selected['name']}（{uid}）。"
        if waiting:
            result += f'委托 #{identifier}，我会在 24 小时内等对方的答复。'
        elif not intent.group and not can_chat(channel, uid):
            result += '对方不在私聊白名单，当前无法接收回复。'
        return result

    async def _approve(self, channel: Channel, identifier: str, intent: Intent, selected: Row) -> str:
        uid = selected['id']
        if selected['doubt'] and target_key(intent.target) != uid:
            raise ManagementError('可疑好友申请需要你明确给出完整 QQ 号。')
        approve = intent.action == 'approve'
        result = await self.service.decide(
            channel.account, ACTOR, selected['request'], approve, '', intent.remark)
        if not approve:
            self.tasks.change(identifier, 'done')
            return f'已拒绝 {uid} 的好友申请。'
        # 同意与备注已在 decide 内按顺序完成；备注失败只返回 warning，绝不能再次审批。
        warning = str(result.get('warning', '')) if intent.remark else ''
        remark_note = ''
        if intent.remark:
            remark_note = warning or f'备注已设置为「{intent.remark}」。'
        # 审批已提交后任何下游错误都不能导致重新审批。
        try:
            greeting = Intent('greet', uid)
            if not await self.contacts.candidates(channel, greeting):
                self.tasks.change(identifier, 'partial' if (intent.greet or intent.remark) else 'unknown')
                return '已提交同意，但好友列表尚未确认，后续步骤未确认。请先在 QQ 核实。' + remark_note
            if intent.greet:
                check_access(channel, greeting, uid)
                message = await self.language.compose(greeting)
                if not await self.contacts.candidates(channel, greeting):
                    raise ManagementError('好友关系发生变化。')
                await self._send(channel, uid, False, message, 'greet')
        except ManagementError as exc:
            self.tasks.change(identifier, 'partial' if (intent.greet or intent.remark) else 'unknown')
            return f'已提交同意 {uid} 的申请，后续步骤未确认。{exc}' + remark_note
        self.tasks.change(identifier, 'partial' if warning else 'done')
        answer = f'已确认 {uid} 成为好友。' + remark_note
        if intent.greet:
            answer += '我也发了问候。'
        return answer

    async def _remark(self, channel: Channel, identifier: str, intent: Intent, selected: Row) -> str:
        """修改或清除已有好友备注，并在同步回读核对后返回执行结果。

        :param channel: 当前已认证的 QQ 账号连接。
        :param identifier: 本次委托任务编号。
        :param intent: 解析后的修改备注意图，remark 为空表示清除备注。
        :param selected: 唯一匹配的好友候选记录。
        :return: 发送给主人的结果说明文本。
        :raises ManagementError: 备注格式不符、目标不可管理、协议端拒绝或回读未确认时抛出。
        """
        uid = selected['id']
        remark = intent.remark.strip()
        if len(remark) > 60 or '\n' in remark or '\r' in remark:
            raise ManagementError('备注不能包含换行，且长度不能超过 60 个字。')
        snapshot = await self.service.refresh_friends(channel.account)
        friend = next((f for f in snapshot['friends'] if f['user_id'] == uid), None)
        if not friend or uid == channel.account:
            raise ManagementError('目标不是当前账号的可管理好友。')
        await self.service.edit(channel.account, ACTOR, uid, snapshot['version'], 'remark', remark)
        self.tasks.change(identifier, 'done')
        display = friend['nickname'] or selected['name'] or uid
        if remark:
            return f'已将好友 {display}（{uid}）的备注修改为「{remark}」。'
        return f'已清除好友 {display}（{uid}）的备注。'

    async def _observe(self, channel: Channel, inbound: InboundMessage, message_id: int) -> None:
        """仅匹配同账号同好友的直接答复。引用必须命中回执，普通回复须紧接代问。"""
        ctx = inbound.context
        uid = ctx.stream.external_id
        try:
            waiting = self.tasks.list(channel, 'waiting', uid)
            if len(waiting) != 1:
                return
            task = waiting[0]
            if task['sent_row'] >= message_id:
                return
            if self.memory.external_message_id(ctx.stream.id, task['sent_row']) != task['receipt']:
                return
            if inbound.quoted_ids:
                if tuple(inbound.quoted_ids) != (task['receipt'],):
                    return
            else:
                before = self.memory.messages_before(ctx.stream.id, message_id, 1)
                if not before or before[0].message_id != task['sent_row']:
                    return
            reply = inbound.authored_text.strip()
            if not reply or len(reply) > 2000 or re.search('别告诉|不要告诉|保密|别转|不要转|不许转|不能说|别说|别跟|不要跟|不要说', reply):
                return
            question = json.loads(task['intent'])['content']
            excerpt = await self.language.answer(question, reply)
            if not excerpt:
                return
            async with self.locks.setdefault(channel.account, asyncio.Lock()):
                self._verify(channel)
                origin = self.registry.stream(task['origin'])
                if origin.kind != 'direct' or origin.platform != 'qq' or origin.external_id != channel.owner:
                    return
                self.tasks.claim(channel, task['id'], 'waiting', 'reporting')
                self.tasks.change(task['id'], 'reporting', answer=excerpt)
                try:
                    await self._send(channel, channel.owner, False,
                                     f"委托 #{task['id']}，{uid} 的答复是「{excerpt}」。", 'report')
                except BaseException:
                    self.tasks.change(task['id'], 'unreported')
                    raise
                self.tasks.change(task['id'], 'done')
        except ManagementError as exc:
            logger.warning('代问答复未回报', reason=str(exc))
        except Exception:
            logger.exception('代问答复处理异常')
