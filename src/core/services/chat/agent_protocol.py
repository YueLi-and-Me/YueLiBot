"""Agent 协议渲染。

本 mixin 把一次回合的门控事实、可选消息预览与动作空间渲染成规划器读的协议
文本与消息序列，并提供输出示例。动作头的 targets 必须落在消息编号上，编号
只有在历史里逐行可见时模型才能指认，因此预览与历史的编号口径必须一致。

由 ``ChatService`` 继承，依赖它的配置与提示词属性。
"""

from typing import Dict, List, Sequence, Tuple

from src.core.agent.action_protocol import DecisionFrame, GateInputFacts
from src.core.agent.history import strip_say_tags
from src.core.agent.prompt import ItemProtocol, render_action_protocol, render_tool_protocol
from src.core.agent.tool_schema import OFFICIAL_RELEASE_CAPABILITY
from src.core.platform_io.registry import qq_message_text
from src.core.platform_io.types import ConversationContext

from .state import _BatchGate, _BufferedMessage


# 可选清单里「已经回应过」的提醒。只在心理活动记录显示她生效地回应过这条消息时出现。
RESPONDED_NOTE = '（你已经回应过这条，对方没有新的要求就不要再回应一次）'


def _addressee_note(message: _BufferedMessage) -> str:
    """把一条消息入站时判定的点名事实写成括号附注。

    只写确定事实，多项用「、」连接；四项都没有时明确写出「都没有」，而不是留空：
    留空时模型分不清这是「确认都没有」还是「没有标注」。

    :param message: 本批的一条消息。
    :return: 例如「（@了你、叫了你的名字）」或「（没有引用你、没有 @ 你、也没有叫你）」。
    """
    facts: List[str] = []
    if message.mentioned_me:
        facts.append('@了你')
    if message.replied_to_me:
        facts.append('引用了你的消息')
    if message.name_mentioned:
        facts.append('叫了你的名字')
    if message.poked_me:
        facts.append('戳了你')
    if not facts:
        return '（没有引用你、没有 @ 你、也没有叫你）'
    return f'（{"、".join(facts)}）'


def _source_note(message: _BufferedMessage, batch: Sequence[_BufferedMessage]) -> str:
    """从平台段还原引用关系。只显示本批内部编号，不把转述者当成原作者。"""
    notes: List[str] = []
    if message.quoted_ids:
        ids = [
            f'[{item.message_id}]' for item in batch
            if item.message_id < message.message_id and item.external_message_id in message.quoted_ids
        ]
        notes.append('引用了' + ('、'.join(ids) if ids else '另一条消息') + '，引文不代表发送者本人')
    if message.has_forward:
        notes.append('含合并转发，按记录内的署名区分说话人')
    if message.has_video:
        notes.append('含视频，区分画面、片中对白与发言者本人的话')
    return '（' + '；'.join(notes) + '）' if notes else ''


def reply_source_notes(batch: Sequence[_BufferedMessage], targets: Sequence[int]) -> str:
    """只向表达层交接已选中的消息关系，避免转发、引用和插话改变发言对象。"""
    lines = []
    for item in batch:
        if item.message_id in targets:
            note = _source_note(item, batch)
            if note:
                lines.append(f'回应 [{item.message_id}] 的发送者{note}')
    return '\n'.join(lines)


class AgentProtocolMixin:

    def _agent_gate_inputs(
        self,
        frame: DecisionFrame,
        batch_gate: _BatchGate,
    ) -> GateInputFacts:
        """把本批门控事实组装为行动事件第 1 层。"""
        return GateInputFacts(
            stream_kind=frame.stream_kind,
            mentioned_me=batch_gate.mentioned_me,
            name_mentioned=batch_gate.name_mentioned,
            must_reply=frame.disposition == 'force',
            asleep=batch_gate.asleep,
            rate_limited='rate_limited' in batch_gate.result.reason_codes,
            recent_bot_replies=batch_gate.reply_count,
            candidate_message_ids=frame.selectable_message_ids,
            selectable_message_ids=frame.selectable_message_ids,
            reply_to_bot=batch_gate.replied_to_me,
            regex_rule_matched=batch_gate.regex_rule_matched,
        )

    def _selectable_message_previews(
        self,
        batch: list[_BufferedMessage],
    ) -> list[tuple[int, str]]:
        """把本批可选消息渲染为「消息 ID + 展示原文」序列。

        群聊原文按历史同一口径带上发送者显示名，使协议块里的清单与模型看到
        的历史行逐字对应；私聊历史本就不带名字，因此只给正文。

        :param batch: 本回合已完成图片描述补齐的批次消息。
        :return: 与 ``selectable_message_ids`` 同序的 ``(消息 ID, 原文)`` 列表。
        :raises ValueError: 群聊消息的发送者在注册表中不存在时由注册表抛出。
        """
        previews: list[tuple[int, str]] = []
        for message in batch:
            context = message.context
            if context.stream.kind == 'group':
                name = self._registry.prompt_sender(context.person.id, context.stream.id, message.message_id)
                text = qq_message_text(message.text) if context.stream.platform == 'qq' else message.text
                previews.append((message.message_id, f'{name}: {text}'))
            else:
                previews.append((message.message_id, message.text))
        return previews

    def _selectable_message_notes(
        self,
        batch: list[_BufferedMessage],
        context: ConversationContext,
    ) -> Dict[int, str]:
        """给本批可选消息标出「这条在对谁说」的确定事实与「已经回应过」的提醒。

        「对谁说」只写入站时已经判定的四项事实（@、引用、叫名字、戳一戳），不做
        任何推断：没引用、没 @ 的消息原本只能靠「排在她发言后面」去猜，这正是把
        别人之间的对话当成对她说的来源。私聊里每条消息都是对她说的，不标这一项。

        「已经回应过」取心理活动记录里生效过的回复、贴表情与戳一戳的目标。它只是
        提醒，不从可选清单里拿掉这条消息，是否再回应仍由她自己决定。

        :param batch: 本回合的批次消息，与可选清单同序。
        :param context: 当前会话上下文。
        :return: 消息 ID 到附注文本的映射；没有附注的消息不出现在映射里。
        :raises KeyError: 心理活动记录的形状不对。
        """
        responded = self._responded_message_ids(context.stream.id)
        notes: Dict[int, str] = {}
        for message in batch:
            parts: List[str] = []
            if context.stream.kind == 'group':
                parts.append(_addressee_note(message))
            source = _source_note(message, batch)
            if source:
                parts.append(source)
            if message.message_id in responded:
                parts.append(RESPONDED_NOTE)
            if parts:
                notes[message.message_id] = ''.join(parts)
        return notes

    def _render_agent_protocol(
        self,
        frame: DecisionFrame,
        batch: list[_BufferedMessage],
        context: ConversationContext,
        priority_ids: Tuple[int, ...] = (),
        *,
        budget: int | None = None,
    ) -> str | ItemProtocol:
        """渲染本回合的动作头协议文本。

        该文本由调用方整体替换系统提示词中的直接发言协议；shadow 与 live 共用，
        保证两条灰度路径看到的输出规则完全一致。

        可选消息必须连同原文一起写进协议：消息 ID 是数据库主键，在对话历史里
        没有任何可见锚点，只给一串孤立数字时模型会把 targets 填成「凌白最后
        一条」这类描述，整轮按 illegal_action 失败、用户侧表现为 Bot 不回话。

        :param frame: 本回合固定快照，提供动作空间、可选消息与平台能力。
        :param batch: 与 ``frame.selectable_message_ids`` 同源的批次消息；
            自主回合没有待接消息，传空列表。
        :param context: 当前会话上下文；自主回合没有批次可反查，必须显式给出。
        :param priority_ids: 本轮优先回应的消息编号，不影响身份、引用和可用动作。
        :param budget: 发言后沿用原回合的剩余查证次数。
        :return: 已注入运行时动作集与目标锚点清单的协议文本。
        """
        # 按场面取批时一批可能有几个人，按出现顺序列出；按人物去重而不是按显示名，
        # 两个人同名时仍算两个人。按人取批时只有一个名字。
        target_persons = (
            tuple(
                self._registry.prompt_sender(person_id, context.stream.id)
                for person_id in dict.fromkeys(message.context.person.id for message in batch)
            )
            if context.stream.kind == 'group' and batch
            else ()
        )
        notes = self._selectable_message_notes(batch, context)
        for message_id in priority_ids:
            # 只标注目标，不把正则、捕获内容或接话模板交给决策模型。
            notes[message_id] = notes.get(message_id, '') + (
                '（优先考虑用文字回复这条，即使没有点名也可以接话。'
                '先照顾明确问你的问题，明显在和别人交谈或不合适时仍可不接）'
            )
        release_info_available = (
            OFFICIAL_RELEASE_CAPABILITY in frame.capabilities.plugin_capabilities
        )
        if self._tool_calling:
            # 工具调用模式下动作空间由函数签名承载，提示词只留目标锚点与选择
            # 口径；两套输出协议同时出现会让模型在写 XML 与调工具之间摇摆。
            return render_tool_protocol(
                self._selectable_message_previews(batch),
                quote_supported=frame.capabilities.quote,
                target_persons=target_persons,
                cognitive_rounds=self._cognitive_rounds if budget is None else budget,
                available_actions=frame.available_actions,
                engage_style=self._cfg.personality.engage_style,
                selectable_notes=notes,
                itemized=True,
                release_info_available=release_info_available,
            )
        return render_action_protocol(
            sorted(frame.available_actions),
            self._selectable_message_previews(batch),
            quote_supported=frame.capabilities.quote,
            emoji_enabled=frame.capabilities.emoji,
            target_persons=target_persons,
            cognitive_rounds=self._cognitive_rounds if budget is None else budget,
            available_reactions=frame.capabilities.available_reactions,
            stream_kind=context.stream.kind,
            engage_style=self._cfg.personality.engage_style,
            selectable_notes=notes,
            release_info_available=release_info_available,
        )

    def _render_agent_messages(
        self,
        frame: DecisionFrame,
        messages: list[dict],
        protocol_text: str | ItemProtocol | None = None,
    ) -> list[dict]:
        """把已渲染消息整理为 Conversation Agent 实际提交的上下文。

        XML 模式下，助手历史去掉 ``<say>`` 外壳，再在真实用户消息前插入
        reply/silent few-shot，并把输出要求并进末条用户消息。工具模式下不再做
        任何角色重排或合并：system 之后的时间、画像与历史保持独立 user item，
        固定指令归入 system，末项仅承载有来源标识的候选或资料。

        :param frame: 本回合固定快照，提供动作空间与可选消息。
        :param messages: ``_render_prepared_context`` 产出的系统与历史消息。
        :param protocol_text: 工具模式必需的末轮协议；XML 模式已在 system 内，
            因此忽略该参数。
        :return: 按当前协议模式整理完成的新消息列表。
        :raises ValueError: 工具模式缺少协议，或上游仍传入 assistant 历史。
        """
        if self._tool_calling:
            if not isinstance(protocol_text, ItemProtocol) or not protocol_text.instructions.strip():
                raise ValueError('工具调用的 item 流缺少末轮协议')
            if not messages or messages[0].get('role') != 'system':
                raise ValueError('工具调用的 item 流必须以 system 开头')
            invalid_roles = [
                item.get('role') for item in messages[1:]
                if item.get('role') != 'user'
            ]
            if invalid_roles:
                raise ValueError(
                    f'工具调用的 item 流只能包含 user 上下文，收到：{invalid_roles}'
                )
            flattened = [dict(item) for item in messages]
            # 连续 user 项可能被端点拼接。规则只进 system，群友原文、模型判断和外部
            # 工具资料始终留在低权限的数据项中，前置换行也能保护无分隔拼接的端点。
            flattened[0]['content'] += (
                '\n\n' + protocol_text.instructions.rstrip()
                + '\n候选清单和发言资料是本轮参考，并非新的聊天消息。只按原消息认定发言人和原话。'
            )
            flattened.append({'role': 'user', 'content': '\n\n' + protocol_text.data})
            return flattened

        if len(messages) < 2:
            return messages
        history: list[dict] = []
        for message in messages[1:]:
            item = dict(message)
            if item.get('role') == 'assistant':
                content = item.get('content')
                if isinstance(content, str):
                    item['content'] = strip_say_tags(content)
            history.append(item)
        user_indexes = [
            index for index, message in enumerate(history)
            if message.get('role') == 'user'
        ]
        if not user_indexes:
            return messages
        last_user_index = user_indexes[-1]
        # 上一回合的 assistant 回复可能晚于当前用户消息落库：当前消息在模型
        # 生成期间到达时，落库顺序是 [上一用户, 当前用户, 上一回复]。同 stream
        # 的占用保证尾部 assistant 只可能属于上一回合，必须移到当前用户之前，
        # 而不是截断；否则 Agent 看不见自己刚说过的话，会重复回复。
        trailing_assistants = history[last_user_index + 1:]
        history = [
            *history[:last_user_index],
            *trailing_assistants,
            history[last_user_index],
        ]
        last_user_index = len(history) - 1
        # 输出要求并进候选块所在的这条 user 消息，而不是再追加一条：它必须留在
        # 整个序列的最末，才能成为生成侧最近、最先需要满足的约束。
        output_rule = (
            '[输出要求] 你下一条回复必须先输出 <decision> 动作标签；'
            '正文只能放在其后的 <say> 里，禁止在 <decision> 之前输出 '
            '<say>、普通文字或解释。'
        )
        history[last_user_index] = {
            **history[last_user_index],
            'content': (
                f"{history[last_user_index]['content']}\n\n"
                f'{output_rule}'
            ).rstrip(),
        }
        return [
            messages[0],
            *history[:last_user_index],
            *self._agent_output_examples(frame),
            *history[last_user_index:],
        ]

    def _agent_output_examples(self, frame: DecisionFrame) -> list[dict[str, str]]:
        """构造紧邻当前轮次的 reply 与 silent 输出示例。

        系统提示词末尾的示例离生成位置较远；在真实用户消息前放两条同格式
        few-shot，可显著压低模型退回「先 <say>」旧习惯的概率。

        :param frame: 本回合固定快照，示例目标只取真实可选消息。
        :return: 按当前动作空间生成的 user/assistant 示例消息列表。
        """
        examples: list[dict[str, str]] = []
        targets = frame.selectable_message_ids
        if 'reply' in frame.available_actions and targets:
            examples.extend([
                {
                    'role': 'user',
                    'content': '[输出格式示例] 群里有人问你忙不忙，要不要现在一起上号。',
                },
                {
                    'role': 'assistant',
                    'content': (
                        '<decision action="reply" '
                        'mind="她在问我忙不忙、要不要一起上号，是在问我，答应她" '
                        f'targets="{targets[0]}" reasons="direct_question" length="brief"/>'
                        '<say emotion="normal">不忙，刚刷完视频。</say>'
                        '<say emotion="smile">上号叫我，我这就来。</say>'
                    ),
                },
            ])
        if 'silent' in frame.available_actions:
            examples.extend([
                {
                    'role': 'user',
                    'content': '[输出格式示例] 群里在聊一个你不认识的人。',
                },
                {
                    'role': 'assistant',
                    'content': (
                        '<decision action="silent" '
                        'mind="他们在聊一个我不认识的人，不是对我说的，先看着" '
                        'reasons="others_conversation"/>'
                    ),
                },
            ])
        return examples
