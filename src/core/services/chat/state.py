"""对话回合与会话的内部数据结构。

本模块只放不依赖 ``ChatService`` 实例的状态载体：批次失败计数、缓冲消息、
会话语气与 nonce、私聊跟进锚点、单轮流式解析状态、事实召回留痕、组装完成的
回合上下文、批次门控结果、单轮收束原因与 wait 持有状态。

这些类型全部由 ``src.core.services.chat.service`` 使用，对包外不构成接口；
名称保留下划线前缀，是因为若干测试按原名引用（拆包前它们与 ChatService
同在一个模块里）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Sequence, Tuple

import asyncio

from src.core.agent.conversation_gate import GateResult
from src.core.agent.parser import ParseEvent
from src.core.memory.store import RecalledFact
from src.core.observe import events as trace
from src.core.platform_io.group_history import SharedGroupHistory
from src.core.platform_io.types import ConversationContext, VideoSource
from src.core.services.media.turn_images import ImageLink


class _BatchFailureTracker:
    """按会话记录「同一批输入」连续失败的次数。

    后台队列以批为单位推进，批次由其首条消息 ID 标识：队列没前进时，下一轮取到
    的仍是同一批、首条 ID 不变；队列一旦前进，计数自然从头开始，因此不需要额外
    的失效逻辑。

    :ivar _limit: 判定这一批无法处理所需的连续失败次数。
    :ivar _state: 会话 ID 到 ``(批次首条消息 ID, 连续失败次数)`` 的映射。
    """

    def __init__(self, limit: int) -> None:
        """创建一个尚未记录任何失败的计数器。

        :param limit: 连续失败达到该次数即视为这一批无法处理。
        """
        self._limit = limit
        self._state: dict[int, tuple[int, int]] = {}

    def record(self, stream_id: int, head_id: int) -> int:
        """记一次失败，返回这一批已连续失败的次数。

        :param stream_id: 失败所属的会话 ID。
        :param head_id: 本批首条消息的 ID，用于识别是否仍是同一批。
        :return: 含本次在内的连续失败次数；批次头变化时从 1 重新计。
        副作用：更新内部计数表。
        """
        previous_head, count = self._state.get(stream_id, (0, 0))
        count = count + 1 if previous_head == head_id else 1
        self._state[stream_id] = (head_id, count)
        return count

    def exhausted(self, count: int) -> bool:
        """判断连续失败次数是否已达放弃这一批的门槛。

        :param count: :meth:`record` 返回的连续失败次数。
        :return: 达到或超过上限时为 ``True``。
        副作用：无。
        """
        return count >= self._limit

    def clear(self, stream_id: int) -> None:
        """在该会话的队列成功前进后清除计数。

        :param stream_id: 已推进队列的会话 ID。
        :return: 无返回值。
        副作用：删除该会话的计数记录。
        """
        self._state.pop(stream_id, None)


@dataclass
class _InflightTurn:
    """可被指定 stream 打断的一次流式对话。"""

    task: asyncio.Task[None]
    cancel_event: asyncio.Event
    # 回复回合的打断状态；主动发言等不经缓冲取批的回合没有。
    control: '_TurnControl | None' = None


@dataclass(frozen=True)
class _BufferedMessage:
    """一条已经持久化、等待聊天循环消费的入站消息。"""

    text: str
    context: ConversationContext
    mentioned_me: bool
    external_message_id: str | None
    bot_name: str | None
    message_id: int
    previous_message_at: int | None
    # 消息进入缓冲区的毫秒时间戳；用于识别「上一轮生成期间插队到达」的批次。
    accepted_at: int
    # 后台图片描述任务；文字路径等待完整正文，两阶段均看图时可独立归档。
    image_description_task: asyncio.Task[str] | None = None
    # 入口门控判定过的戳一戳事实，批次门控据此读同一份事实，不重算信号窗口。
    poked_me: bool = False
    pokes_in_window: int = 0
    # 适配器判定的「回复了她的消息」与入口算好的名字命中，批次门控读同一份事实。
    # 名字命中不能在批次层拿合并正文重算：正文里有戳一戳合成正文与引用摘要。
    replied_to_me: bool = False
    name_mentioned: bool = False
    # 后台视频理解任务；结果为补齐描述后的完整正文，回合构建前与图片任务一起等待。
    video_description_task: asyncio.Task[str] | None = None
    # 是否带来了新内容：用户亲手写的文字、图片、视频或合并转发。只有表情包、QQ 表情、
    # 戳一戳或只 @ 一下时为假。回复生成期间发送者补发此类消息时，当前回合回复作废并与之
    # 合并，见 ChatService._sender_added_content_meanwhile。
    carries_content: bool = False
    # 仅本次私聊查询使用，不与入站正文合并。
    shared_group_history: SharedGroupHistory | None = None
    image_links: Tuple[ImageLink, ...] = ()
    quoted_ids: Tuple[str, ...] = ()
    has_video: bool = False
    has_forward: bool = False
    image_only: bool = False


@dataclass(frozen=True)
class _UnwatchedVideo:
    """一条登记为「按范围暂不看」的视频消息，等待她被人喊时顺带补看。

    登记在进程内按 stream 保存，重启即丢：链接到那时多半也已过期。
    """

    message_id: int
    sources: Tuple[VideoSource, ...]


@dataclass
class _SessionState:
    """一个 stream 内的会话起点、会话 nonce 和单次重逢上下文。"""

    started_at: int | None = None
    # 会话 nonce：每次新会话重摇，供测试观测「跨过静默间隔后会话真的重开了」。
    seed: int = 0
    resumption_gap_ms: int | None = None


@dataclass
class _DirectFollowUpState:
    """一段私聊静默的正常回复锚点、定时追问结果与后台任务。"""

    context: ConversationContext
    silence_started_at: int
    target_user_message_id: int
    normal_reply_message_at: int
    follow_up_message_at: int | None = None
    typing_opportunity_considered: bool = False
    task: asyncio.Task[None] | None = None


@dataclass
class _TurnSink:
    """单轮流式解析状态。"""

    context: ConversationContext
    cancel_event: asyncio.Event
    turn: int
    now: int
    source_text: str
    # 解析副作用。
    side_effects: list[dict] = field(default_factory=list)
    # 非桌面平台的出站正文。
    segments: list[str] = field(default_factory=list)
    # 与最终气泡逐项对齐；语音台词不再按打字标点切成多个片段。
    voice_segments: List[bool] = field(default_factory=list)
    # 完整 say 通过护栏后才进入桌面、语音及气泡切分；历史保留原始台词边界。
    pending_say: List[ParseEvent] = field(default_factory=list)
    say_markup: List[str] = field(default_factory=list)
    reply_persisted: bool = False
    say_texts: List[str] = field(default_factory=list)
    say_voices: List[bool] = field(default_factory=list)
    interrupted: bool = False
    # 已按模型目标情绪选中的可发送引用；只有真实命中才进入出站和历史。
    emoji_items: list[tuple[str, str, int]] = field(default_factory=list)


@dataclass
class _TurnControl:
    """一次回复回合能否被新消息打断、是否已被打断，以及退回时要交还的批次。

    打断只对 Agent live 回合、在动作定下之前开放。被打断的回合在收尾处统一把
    ``batch`` 退回缓冲头部，不写助手历史、不保存半截回复、不做人格结算。
    """

    # 退回缓冲时交还的批次；媒体物化后换成物化版本，补看过的视频描述不会丢。
    batch: List[_BufferedMessage]
    # 本批已因新内容重来的次数；达到 conversation_agent.max_reply_restarts 后不再打断。
    restarts_used: int
    # 回合被打断时恢复取批前的候选数，退回的消息由下一次取批计入一次。
    pending_before: int = 0
    # 这批消息此前是否已经用过一次「先等等」；退回缓冲时一并带回，合并后的回合不能再等。
    waited_once: bool = False
    # 为真时新到的内容会立即中止本回合；动作定下后置假，之后的新消息交给投递前复核。
    interruptible: bool = False
    # 已被打断或作废：收尾时退回批次。
    interrupted: bool = False
    # 打断发生的阶段，只用于日志：preparing / planning / replying / before_dispatch。
    phase: str = 'preparing'
    # 触发打断的消息发送者，只用于日志。
    by_person_id: int | None = None
    # 本回合的解析状态；判断是否已产生心情或约定副作用。
    sink: _TurnSink | None = None


@dataclass
class _RetrievalTrace:
    """保存一轮事实召回的无损输入、候选池与单次落账状态。

    会话印象不能截断：截断后的文本会改变分词、召回集合与得分，使事件失去重放
    价值。体积控制留给事件保留策略，不在检索输入上做有损处理。
    """

    turn_id: int | None
    stream_id: int
    current_text: str
    conversation_impression: str
    candidate_pool: Tuple[Tuple[int, float], ...]
    # 候选池是否已在读取入口排除「已被纠正」的事实；检索评估重放按它复现同一个池子。
    exclude_marked: bool
    emitted: bool = False

    def emit_once(self, prompt_fact_ids: Sequence[int]) -> None:
        """记录本轮首份真实生产提示词使用的事实，并保证同轮只写一条。"""

        if self.emitted:
            return
        trace.emit(
            'memory_retrieval_trace',
            turnId=self.turn_id,
            streamId=self.stream_id,
            currentText=self.current_text,
            conversationImpression=self.conversation_impression,
            currentTextChars=len(self.current_text),
            impressionChars=len(self.conversation_impression),
            candidateCount=len(self.candidate_pool),
            candidatePool=[
                {'factId': fact_id, 'score': score}
                for fact_id, score in self.candidate_pool
            ],
            excludeMarked=self.exclude_marked,
            promptFactIds=list(prompt_fact_ids),
        )
        self.emitted = True


@dataclass(frozen=True)
class _PreparedTurnContext:
    """保存一次性组装完成、可继续附加模型增强的回合上下文。"""

    context: ConversationContext
    query: str
    now: int
    platform_bot_name: str | None
    fact_candidates: list[RecalledFact]
    # 候选池是否已排除「已被纠正」的事实；两次渲染的冲突分组沿用同一个判据。
    exclude_marked: bool
    retrieval_trace: _RetrievalTrace
    episodes: list[str]
    activity: str | None
    schedule: str | None
    resumption: str | None
    raw_history: list[dict[str, str]]
    # 与 raw_history 同源、但每条用户消息带 [编号] 前缀的 Agent 专用变体。
    # 动作头的 targets 必须落在消息编号上，编号只有在历史里逐行可见时模型
    # 才能指认；旧管线不需要编号，因此两份历史分开保存而不是就地改写。
    agent_history: list[dict[str, str]]
    # 决策层专用的历史变体：工具调用模式下在 agent_history 的消息行之间按时间插入
    # 她此前各轮的心理活动行；传统角色交替模式插入会破坏角色交替，与 agent_history
    # 相同。写正文那一环读 agent_history，不看这些行。
    decision_history: list[dict[str, str]]
    # 本回合的黑话命中（词, 压缩后的含义）。查表带着 hits 写库与去重登记
    # 两类副作用，而组装好的上下文会被决策与回复两次渲染共用——查表放在
    # 组装期执行一次，结果作为不可变字段带下去，渲染期只读。
    jargon: tuple[tuple[str, str], ...]
    # 当前对话者与 Bot 的共处群（对方显示名, 群标签元组）；仅非群聊会话组装，
    # 无共处群时为 None。与 jargon 同一纪律：组装期取数一次，两次渲染只读。
    shared_groups: tuple[str, tuple[str, ...]] | None = None
    # 本批消息的发送者，按末次出现倒序；按场面取批时可能有几个人，画像与事实召回
    # 让他们排在在场者最前。
    batch_person_ids: tuple[int, ...] = ()
    # 仅回复生成阶段绑定已校验的目标消息，不随主要发言者猜测。
    reply_target_id: int | None = None
    relay_context: str = ''
    group_reply_context: str = ''


@dataclass(frozen=True)
class _BatchGate:
    """本批合并事实的三态门控结果与判定输入。"""

    result: GateResult
    asleep: bool
    name_mentioned: bool
    reply_count: int
    mentioned_me: bool
    last_bot_reply_elapsed_ms: int | None = None
    # 本批是否包含「回复了她的消息」；决策层审计与相关性判定读这份快照。
    replied_to_me: bool = False
    # 逐条消息匹配正则后汇总的事实；不受反应提示冷却或决策结果影响。
    regex_rule_matched: bool = False


@dataclass(frozen=True)
class _RecentPartners:
    """一个会话里她最近一次生效回合回应过的人，跟进窗口只对他们放行。

    :ivar everyone: 最近一次生效回合是 speak：她对全群开口，谁接话都算在接她。
    :ivar person_ids: reply / react / poke 的目标消息发送者；旧管线为本批发送者。
        ``everyone`` 为真时不读。
    """

    everyone: bool
    person_ids: FrozenSet[int] = frozenset()
    responded_at: int = 0
    consecutive: int = 1
    bubble_count: int = 1
    closed: bool = False
    awaiting_answer: bool = False


@dataclass(frozen=True)
class _ReplyFeedback:
    """本次已确认的发言与当时的意图。只有决策模型能看原先的意图。"""

    targets: Tuple[int, ...]
    mind: str
    visible: str
    materials: Tuple[Tuple[str, str, str], ...]

    def append_to(self, messages: List[Dict], *, planner: bool) -> None:
        """固定要求进系统段，台词和打算作为低权限历史，防止引用内容变成指令。"""
        target = f'回复消息 [{self.targets[0]}]' if self.targets else '对全场发言'
        receipt = f'\n\n【本轮发送回执】我刚才{target}，以下是已发出的气泡，属于我的历史发言：\n{self.visible}'
        if planner:
            receipt += f'\n当时的打算：{self.mind}'
            rule = (
                '本轮发言已完成，末尾回执是我的发言记录，没有新的用户消息。'
                '对照实际发言和对方的问题，通常选 silent，包括已经答清、已向对方提问、闲聊接住了或该等对方说话。'
                '只有明确说错、遗漏问题或本批另有人提出独立问题，才可用 reply 补一次。'
                '在 reference 中只写缺失或要纠正的那一点，指出哪些已经说过。不要润色重发、催促或另起话题。'
            )
        else:
            rule = (
                '这是紧接上一条的补话，末尾回执是我已经发出的气泡。直接接着说，'
                '只说漏掉的那一点或纠正具体错误，不重复已经说对的部分，不要把答案再总结一遍。'
                '不要提及内部回执。'
            )
        messages[0] = {**messages[0], 'content': messages[0]['content'] + '\n\n' + rule}
        messages.append({'role': 'user', 'content': receipt})


@dataclass(frozen=True)
class _RoundResult:
    """回合内一轮的收束原因。"""

    # acted：产出了可见产物；declined：Bot 表示这轮做完了；
    # paused：批次退回缓冲等下文；failed：模型或协议失败。
    reason: str
    feedback: _ReplyFeedback | None = None


@dataclass(frozen=True)
class _WaitHold:
    """一次 wait 的持有状态。

    :ivar watermark: 批次退回缓冲后的消息总数；缓冲长度超过它说明有新消息到达。
    :ivar since: 开始等待的毫秒时间戳，供私聊的下文超时兜底判断使用。
    """

    watermark: int
    since: int
