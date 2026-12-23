"""解析事件的消费与出站投递。

本 mixin 把解析器产出的事件落成实际动作：心情与承诺等副作用写库、台词按打字
节奏切成气泡逐条投递、引用目标解析、以及非桌面平台的出站发送与节奏延时。

切分放在整轮台词通过护栏之后，平台出站与控制台渲染共用同一份 segments。
历史保留原始台词边界，避免展示层的断句影响记忆。

由 ``ChatService`` 继承，依赖它的 ``_broker`` / ``_memory`` / ``_persona`` 等属性。
"""

from base64 import b64encode
from difflib import SequenceMatcher
from html import escape
from typing import List, Tuple
from uuid import uuid4

import asyncio
import inspect
import re

from src.core.agent.parser import (
    MoodEvent,
    ParseEvent,
    PromiseEvent,
    ResponseProtocolError,
    SayEndEvent,
    SayEvent,
    TextEvent,
)
from src.core.agent.segmentation import typing_delay_seconds
from src.core.logging.logger import get_logger
from src.core.observe import events as trace
from src.core.observe.stages import DISPATCHING, GATED
from src.core.observe.store import event_store
from src.core.persona.state import EventDelta
from src.core.platform_io.driver import DeliveryError
from src.core.platform_io.types import ConversationContext, OutboundMessage

from .helpers import _extract_lines, clean_say_text
from .state import _TurnSink

logger = get_logger(__name__)

# 最近 6 条完整台词覆盖通常每轮 1～3 条 say 的相邻几轮，不受用户刷屏影响。
DEEP_SLEEP_NOTICE = '（深度睡眠中zzz....有啥事等我醒了再说）'

REPLY_REPEAT_RECENT_SAYS = 6
# 真机两例均为 1.0；比统计口径 0.8 更严，取 0.9 给正常换说法留空间。
REPLY_REPEAT_SIMILARITY = 0.9


def _send_ref_content_hash(send_ref: str) -> str:
    """从 ``file://`` 发送引用还原内容哈希。

    库内文件以 ``<SHA-256>.<扩展名>`` 命名，文件名去扩展名即哈希；引用由
    ``EmojiLibrary.register`` 统一生成，形态受控，无需再做 URL 归一化。

    :param send_ref: emoji 表 ``send_ref`` 列的本地文件引用。
    :return: 64 位十六进制内容哈希；引用不含斜杠或扩展名时返回原样切分结果。
    """

    file_name = send_ref.rsplit('/', 1)[-1]
    return file_name.split('.', 1)[0]


class OutboundDispatchMixin:

    async def send_deep_sleep_notice(self, context: ConversationContext) -> None:
        """同一深睡活动只投递一次固定提示；跨 stream 并发也共享这份状态。

        固定文案直接交给既有桌面解析事件或平台出站管线，不经过模型与台词去重。
        只有投递成功才记已发；失败保留原异常，让后续入站仍有发送机会。
        """
        async with self._deep_sleep_notice_lock:
            sleep = self.current_sleep()
            if sleep.level != 'deep':
                return
            if sleep.activity_id is None:
                raise RuntimeError('深睡状态缺少活动段编号')
            if self._deep_sleep_notice_activity_id == sleep.activity_id:
                return
            turn = self._next_turn()
            if context.stream.platform == 'desktop':
                await self._emit(context.stream.id, 'chat.start', {'turnId': turn, 'kind': 'start'})
                await self._emit_parse_event(context, turn, SayEvent())
                await self._emit_parse_event(context, turn, TextEvent(value=DEEP_SLEEP_NOTICE))
                await self._emit_parse_event(context, turn, SayEndEvent())
                await self._emit(context.stream.id, 'chat.done', {'turnId': turn, 'kind': 'done'})
            else:
                await self._dispatch_outbound(context, turn, [DEEP_SLEEP_NOTICE], [])
            self._deep_sleep_notice_activity_id = sleep.activity_id
            self._record_assistant_reply(context, turn, f'<say>{DEEP_SLEEP_NOTICE}</say>')
            logger.info('深睡提示已投递', activityId=sleep.activity_id, streamId=context.stream.id, turnId=turn)


    def _recent_assistant_says(self, stream_id: int) -> List[Tuple[int, str]]:
        """从现有消息逐条提取最近 N 条完整台词，返回真实消息编号与正文。"""
        recent: List[Tuple[int, str]] = []
        for message in self.memory.iter_assistant_messages(stream_id):
            for line in reversed(_extract_lines(message.content) or []):
                # 动作记录、纯表情消息不是 say，不能因解析器的纯文本模式进入窗口。
                if '<say' not in message.content:
                    continue
                recent.append((message.message_id, line['text']))
                if len(recent) == REPLY_REPEAT_RECENT_SAYS:
                    return recent
        return recent

    def _is_repeated_say(self, context: ConversationContext, turn: int, text: str) -> bool:
        """命中即记录一条拦截事件；比较原文仅去两端空白，不扩展同义或标点规则。"""
        body = text.strip()
        for message_id, previous in self._recent_assistant_says(context.stream.id):
            similarity = SequenceMatcher(None, previous, body).ratio()
            if similarity >= REPLY_REPEAT_SIMILARITY:
                matched_turn = event_store.assistant_message_turn_id(context.stream.id, message_id)
                trace.emit(
                    'reply_say_blocked', streamId=context.stream.id, turnId=turn,
                    blockedText=body[:200], matchedText=previous[:200],
                    matchedMessageId=message_id, matchedTurnId=matched_turn,
                    matchedTurnStatus='未知' if matched_turn is None else '已关联',
                    similarity=similarity,
                )
                return True
        return False

    def _guard_say_event(self, event: ParseEvent, sink: _TurnSink) -> List[ParseEvent]:
        """缓存至 say 闭合再放行，保证重复正文不会先出现在桌面或进入 TTS。"""
        if sink.cancel_event.is_set():
            sink.interrupted = True
            return []
        if isinstance(event, SayEvent):
            if event.delivery == 'voice' and not self._voice_available(sink.context):
                raise ResponseProtocolError('当前会话未启用语音发送或缺少发送能力')
            sink.pending_say = [event]
            return []
        if isinstance(event, TextEvent):
            # 在完整台词判重前统一处理，保证分片输出、语音、记忆和 QQ 使用同一份正文。
            value = clean_say_text(event.value)
            if value:
                sink.pending_say.append(TextEvent(value=value))
            return []
        if not isinstance(event, SayEndEvent):
            return [event]
        pending = sink.pending_say
        sink.pending_say = []
        text = ''.join(item.value for item in pending if isinstance(item, TextEvent)).strip()
        # 来源标签仅供模型判断身份。完整气泡组装后再检查，防止标签跨流式分片泄露。
        if sink.context.stream.platform == 'qq' and sink.context.stream.kind == 'group':
            if re.search(r'\[QQ=[^\]]+ 身份=(?:主人|群成员)\]', text) or any(
                self._registry.find_person_by_identity('qq', number) is not None
                for number in re.findall(r'(?<!\d)[0-9]{5,12}(?!\d)', text)
            ):
                logger.warning('群聊回复包含内部身份标签或已知 QQ 号，已拦截该气泡', turnId=sink.turn)
                return []
        if not text or self._is_repeated_say(sink.context, sink.turn, text):
            return []
        head = next(item for item in pending if isinstance(item, SayEvent))
        attrs = ''.join(
            f' {name}="{escape(value, quote=True)}"'
            for name, value in (('emotion', head.emotion), ('gesture', head.gesture))
            if value is not None
        )
        if head.delivery == 'voice':
            attrs += ' delivery="voice"'
        sink.say_markup.append(f'<say{attrs}>{text}</say>')
        sink.say_texts.append(text)
        sink.say_voices.append(head.delivery == 'voice')
        return [*pending, event]

    def _record_assistant_reply(self, context: ConversationContext, turn: int, markup: str) -> int | None:
        """保存通过护栏的正文，并在现有账本建立消息与回合的明确关联。"""
        if not markup:
            return None
        message_id = self.memory.append_message(context.stream.id, None, 'assistant', markup)
        trace.emit(
            'assistant_reply_recorded', streamId=context.stream.id,
            turnId=turn, messageId=message_id,
        )
        return message_id

    async def _finish_empty_reply(self, context: ConversationContext, turn: int) -> None:
        """没有可投递正文或表情时正常收束，不补台词，也不打开已回复的追问窗口。"""
        self._mark_stage(context, GATED, '本轮无可投递正文或表情', turn_id=turn)
        if context.stream.platform == 'desktop':
            await self._emit(context.stream.id, 'chat.done', {'turnId': turn, 'kind': 'done'})

    def _handle_side_effects(
        self, context: ConversationContext, event: ParseEvent, now: int, turn: int,
        sink: list[dict] | None = None,
        source_text: str | None = None,
    ) -> None:
        """应用单个解析事件携带的事实、情绪或约定副作用。

        :param context: 当前会话上下文。
        :param event: 解析器产生的事件。
        :param now: 当前回合的毫秒时间戳。
        :param turn: 当前对话回合 ID。
        :param sink: 可选的面板副作用列表。
        :param source_text: 当前用户原话；promise 事件必须提供。

        :raises ValueError: promise 事件缺少用户原话。
        :raises Exception: 记忆、人格或 promise 回调写入失败时直接传播。

        副作用：
            可能写入事实、人格状态或待投放 promise，并发出对应观察事件。
        """

        if isinstance(event, MoodEvent):
            # 群聊关系增量由上下文决定权重，Persona 本身不感知平台会话。
            self.persona.apply_event(
                context.person.id,
                EventDelta(favor=event.favor, energy=event.energy),
                now,
                weight=self._persona_weight(context),
            )
            trace.emit('mood_delta', turnId=turn, favor=event.favor, energy=event.energy)
            if sink is not None:
                sink.append({'kind': 'mood_delta', 'favor': event.favor, 'energy': event.energy})
        elif isinstance(event, PromiseEvent):
            # promise 只允许 owner 关系信号进入主动调度，联系人消息不能改变主体计划。
            if not context.relationship_signals_enabled:
                logger.warning(
                    'promise_rejected_for_person',
                    turnId=turn,
                    personKind=context.person.kind,
                )
                return
            if self._promise_handler is None:
                logger.warning('promise_handler_missing', turnId=turn)
                return
            if source_text is None:
                raise ValueError('约定事件必须关联本轮用户原话')
            self._promise_handler(event.at, source_text)
            trace.emit('promise_stashed', turnId=turn, at=event.at, subject=source_text)
            if sink is not None:
                sink.append({'kind': 'promise_stashed', 'at': event.at, 'subject': source_text})

    def _dispatch_speech(self, context: ConversationContext, text: str, turn: int) -> None:
        """将一条桌面 ``<say>`` 分句交给语音回调。

        :param context: 当前会话上下文。
        :param text: 待合成的分句文本。
        :param turn: 关联的对话回合 ID。

        副作用：
            可能调用同步或异步语音回调；回调异常只记录警告，不影响文本消息流程。
        """
        if context.stream.kind != 'desktop' or not self._speak_audio:
            return
        line = text.strip()
        if not line:
            return
        try:
            result = self._speak_audio(line, turn)
            # TtsService.speak 已自行创建任务，其他注入实现可能返回协程，因此分别处理两种返回形式。
            if inspect.isawaitable(result):
                asyncio.create_task(result)
        except Exception as exc:
            logger.warning('speak_audio_failed', turnId=turn, error=str(exc))

    def _track_speech(self, context: ConversationContext, event: ParseEvent, turn: int) -> None:
        """在流式解析过程中聚合一条完整 ``<say>`` 分句并触发合成。

        :param context: 当前会话上下文。
        :param event: 当前解析事件。
        :param turn: 关联的对话回合 ID。

        副作用：
            更新指定 stream 的台词缓冲；收到 ``SayEndEvent`` 时调用语音回调。
            每个分句独立发送，以便音频与桌面解析事件保持顺序。
        """
        if not self._speak_audio:
            return
        stream_id = context.stream.id
        if isinstance(event, SayEvent):
            self._speech_buffer[stream_id] = []
        elif isinstance(event, TextEvent):
            self._speech_buffer.setdefault(stream_id, []).append(event.value)
        elif isinstance(event, SayEndEvent):
            line = ''.join(self._speech_buffer.pop(stream_id, []))
            self._dispatch_speech(context, line, turn)

    async def _emit_parse_event(
        self,
        context: ConversationContext,
        turn: int,
        event: ParseEvent,
    ) -> None:
        """将解析事件转换为桌面端 ``chat.event`` 载荷。

        :param context: 当前会话上下文。
        :param turn: 对话回合 ID。
        :param event: 解析器产生的事件。

        副作用：
            仅在 desktop stream 上通过 ``_emit`` 推送一个解析事件；未知事件类型
            不产生输出。
        """

        if context.stream.platform != 'desktop':
            return
        # 仅传输前端可渲染的事件字段，内部对象和未定义事件不越过平台边界。
        if isinstance(event, SayEvent):
            ev = {'turnId': turn, 'kind': 'parse',
                  'event': {'type': 'say', **({'emotion': event.emotion} if event.emotion else {}),
                             **({'gesture': event.gesture} if event.gesture else {})}}
        elif isinstance(event, TextEvent):
            ev = {'turnId': turn, 'kind': 'parse', 'event': {'type': 'text', 'value': event.value}}
        elif isinstance(event, SayEndEvent):
            ev = {'turnId': turn, 'kind': 'parse', 'event': {'type': 'sayEnd'}}
        elif isinstance(event, MoodEvent):
            ev = {'turnId': turn, 'kind': 'parse',
                  'event': {'type': 'mood',
                             **({'favor': event.favor} if event.favor is not None else {}),
                             **({'energy': event.energy} if event.energy is not None else {})}}
        else:
            return
        await self._emit(context.stream.id, 'chat.event', ev)

    def _quote_target(
        self,
        context: ConversationContext,
        target_message_ids: tuple[int, ...],
    ) -> str | None:
        """判断这一轮回复是否需要挂引用，并给出被引用消息的平台编号。

        群聊消息滚动快，一轮生成期间会有新消息落在目标之后，回复落地时旁观者
        无法确定回应对象。因此判据只有一条：目标消息之后本 stream 已经出现
        更新的消息，就挂引用。私聊只有两方，不存在指认歧义，一律不引用。

        引用与否不进模型的动作头：目标由模型选定，引用是该选择在平台上的呈现
        方式，由代码强制；增加模型可见字段会增加出错面。

        :param context: 目标会话上下文。
        :param target_message_ids: 决策选中的目标消息内部 ID；为空表示无目标。
        :return: 被引用消息的平台编号；不需要或无法引用时返回 ``None``。
        """
        if context.stream.kind != 'group' or not target_message_ids:
            return None
        target_id = target_message_ids[0]
        if not self.memory.has_user_messages_after(context.stream.id, target_id):
            return None
        # 平台编号缺失说明这条消息早于编号落库改动，或来自不带编号的通道，
        # 此时只能不引用；不得以内部 ID 冒充平台编号投递。
        return self.memory.external_message_id(context.stream.id, target_id)

    def confirm_send(self, stream_id: int, turn: int, receipt_id: str, sent: int, error: str) -> bool:
        """仅接受当前投递的一次终态回报，成功数须与总数及错误状态一致。"""
        pending = self._pending_sends.get((stream_id, turn, receipt_id))
        if pending is None:
            return False
        total, result = pending
        if result.done() or not 0 <= sent <= total or bool(error) != (sent < total):
            return False
        result.set_result((sent, error))
        return True

    async def _dispatch_outbound(
        self,
        context: ConversationContext,
        turn: int,
        segments: list[str],
        emoji_items: list[tuple[str, str, int]],
        quote_external_message_id: str | None = None,
        voice_segments: List[bool] | None = None,
        cancel_event: asyncio.Event | None = None,
        confirm: bool = False,
        watermark: int | None = None,
    ) -> int:
        """将非桌面整轮回复交给平台 broker。

        :param context: 目标会话上下文。
        :param turn: 对话回合 ID。
        :param segments: 已按 ``<say>`` 边界切分的正文列表。
        :param emoji_items: 已按目标情绪命中的可发送表情包引用。
        :param quote_external_message_id: 第一条气泡要引用的平台消息编号；
            ``None`` 表示不引用。
        :param voice_segments: 与台词对齐的语音选择；缺省表示全部为文字。
        :param cancel_event: 回合取消信号；合成完成后仍需检查，避免中断后补发语音。
        :param confirm: 等待协议端按本次标识确认实际发送的气泡。
        :param watermark: 补充发言依据的消息水位，过期则不投递。
        :return: 已确认的连续气泡数，未要求确认时按提交数量计算。

        副作用：
            可能调用平台驱动并写入投递观察事件；空列表只记录警告并返回。
            投递成功后逐张回写使用记录，未命中库行的引用记警告，命中则发
            ``emoji_use_recorded`` 观察事件。

        :raises RuntimeError: 桌面 stream 误走 broker，或非桌面 stream 未配置 broker。
        :raises DeliveryError: 平台驱动未注册或投递失败时由 broker 传播。
        """

        self._mark_stage(context, DISPATCHING, turn_id=turn)
        if context.stream.platform == 'desktop':
            raise RuntimeError('desktop stream 不能经由非桌面 broker 投递')
        if self._broker is None:
            raise RuntimeError('非桌面 stream 未配置 PlatformBroker')
        if not segments and not emoji_items:
            logger.warning('outbound_reply_empty', streamId=context.stream.id, turnId=turn)
            return 0
        # Broker 负责平台驱动选择和失败归一化；图片引用由 QQ 驱动透传给适配器。
        emoji_refs = tuple(reference for _emotion, reference, _sub_type in emoji_items)
        voice_data: List[str] = []
        if voice_segments is not None:
            if len(voice_segments) != len(segments):
                raise ValueError('语音选择必须与回复台词逐项对齐')
            if any(voice_segments):
                if not self._voice_available(context):
                    raise DeliveryError('当前会话的 QQ 语音发送不可用')
                assert self._synthesize_audio is not None
                # 全部合成成功后才提交整轮，避免前半句已经发出才发现后半句合成失败。
                for text, use_voice in zip(segments, voice_segments, strict=True):
                    if cancel_event is not None and cancel_event.is_set():
                        raise asyncio.CancelledError()
                    if not use_voice:
                        voice_data.append('')
                        continue
                    try:
                        data = await self._synthesize_audio(text)
                        if not data:
                            raise ValueError('语音合成返回空音频')
                        voice_data.append(b64encode(data).decode('ascii'))
                    except Exception as exc:
                        logger.error('QQ 语音合成失败', streamId=context.stream.id, turnId=turn, error=str(exc))
                        raise DeliveryError(f'QQ 语音合成失败：{exc}') from exc
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
        if watermark is not None and self.memory.has_user_messages_after(context.stream.id, watermark):
            return 0
        receipt_id = uuid4().hex if confirm else ''
        message = OutboundMessage(
            receipt_id=receipt_id,
            stream=context.stream,
            segments=segments,
            emoji_refs=emoji_refs,
            emoji_sub_types=tuple(sub_type for _emotion, _reference, sub_type in emoji_items),
            batch_delays_ms=self._batch_delays_ms(segments, len(emoji_items)),
            quote_external_message_id=quote_external_message_id,
            turn_id=turn,
            voice_data=tuple(voice_data),
        )
        total = len(segments) + len(emoji_items)
        sent = total
        key = (context.stream.id, turn, receipt_id)
        if confirm:
            # 先登记再推送，允许本机适配器在 dispatch 返回之前就报回结果。
            result = asyncio.get_running_loop().create_future()
            self._pending_sends[key] = (total, result)
        try:
            receipt = await self._broker.dispatch(message)
            if confirm:
                try:
                    sent, error = await asyncio.wait_for(result, 30 + sum(message.batch_delays_ms) / 1000)
                except asyncio.TimeoutError as exc:
                    raise DeliveryError('QQ 发送结果超时，状态未知，不重发') from exc
                trace.emit('reply_send_result', turnId=turn, streamId=context.stream.id,
                           sent=sent, total=total, success=not error)
                if not sent:
                    raise DeliveryError(f'QQ 发送未获成功回执：{error}')
                if error:
                    logger.error('QQ 仅部分气泡发送成功', turnId=turn, sent=sent, total=total, error=error)
                    trace.emit('delivery_failed', turnId=turn, streamId=context.stream.id,
                               platform='qq', action='send', detail=error, sent=sent, total=total)
        finally:
            if confirm:
                self._pending_sends.pop(key, None)
        # 只有拿到投递回执（发送成功）才回写使用记录；发送失败不动两列，
        # 淘汰判据不允许把「没发出去」记成「用过」。引用刚被 select 选中却又
        # 回写不到一行，说明库在选中与投递之间被并发改写（淘汰或删除），
        # 属于缺陷而非正常竞态，必须留警告而不是静默丢账。
        if self._emoji_library is not None:
            for emotion, reference, _sub_type in emoji_items[:max(0, sent - len(segments))]:
                content_hash = _send_ref_content_hash(reference)
                if not self._emoji_library.record_use(reference):
                    logger.warning(
                        'emoji_use_record_missed',
                        turnId=turn,
                        sendRef=reference,
                        hash=content_hash[:8],
                    )
                else:
                    trace.emit(
                        'emoji_use_recorded',
                        turnId=turn,
                        hash=content_hash[:8],
                        emotion=emotion,
                    )
        if sent == total:
            trace.emit(
                'outbound_delivered',
                platform=receipt.platform,
                streamId=receipt.stream_id,
                turnId=turn,
            )
        return sent

    def _batch_delays_ms(self, segments: list[str], emoji_count: int) -> tuple[int, ...]:
        """按人格配置算出每个发送批次发出前的停顿。

        节奏在主体侧算好随出站载荷下发，适配器只负责照做：打字速度是角色行为
        参数，不该散落到各平台适配器里各算一套。

        :param segments: 已按打字习惯切分的气泡文本。
        :param emoji_count: 排在文字之后的表情包张数。
        :return: 每条文字、每张表情各一项。首项是跨轮最短间隔，适配器扣除
            上次成功发送后已经过去的时间，空闲会话立即发送。
        """
        typing = self._cfg.typing
        delays = [int(typing_delay_seconds(segment, typing) * 1000) for segment in segments]
        # 表情包不逐字打，用固定的挑图时间。跨轮只留阅读停顿，避免重等整句打字时间。
        emoji_delay = int(typing.emoji_pick_seconds * 1000) if typing.delay_enabled else 0
        delays.extend([emoji_delay] * emoji_count)
        if delays and typing.delay_enabled:
            delays[0] = min(int(typing.max_delay_seconds * 1000), max(1200, min(2500, delays[0])))
        return tuple(delays)
