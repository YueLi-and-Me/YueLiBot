"""批次门控与触发口径。

本 mixin 决定「这一批合并消息该不该开口」：把睡眠状态、名字命中、@ 事实与
回复必要性打分汇成三态门控结果，并给出群聊扩展触发与触发模式的读取口径。

由 ``ChatService`` 继承，依赖它的配置与会话状态属性。
"""

from typing import Sequence

from src.core.agent.conversation_gate import (
    GateRequest,
    GateResult,
    decide_disposition,
)
from src.core.agent.reply_necessity import (
    PRESENCE_WINDOW_MS,
    frequency_trigger_threshold,
    invites_follow_up,
    only_reaction,
    score_reply_necessity,
)
from src.core.agent.regex_rule import has_matching_regex_rule
from src.core.platform_io.types import ConversationContext
from src.core.runtime.clock import now as current_time

from .state import _BatchGate


class BatchGateMixin:

    def regex_rule_matches(self, context: ConversationContext, text: str) -> bool:
        """检查群聊消息是否命中生效规则，只在已启用行动决策的范围内产生候选。

        :param context: 消息所属会话；会话范围同时服从行动核心灰度配置与规则 streams。
        :param text: 单条消息正文，不能传入多条消息拼接后的批次文本。
        :return: 可交给行动核心考虑、且至少命中一条规则时为真。
        副作用：无；不注入提示、不发使用事件、不消耗冷却。
        """
        if context.stream.kind != 'group' or not self.extended_trigger_enabled(context):
            return False
        return has_matching_regex_rule(
            self._cfg.personality.regex_rules, text, context.stream.external_id,
        )

    def group_follow_up_allowed(
        self, stream_id: int, text: str, reply_count: int, elapsed_ms: int | None,
    ) -> bool:
        """入口和批次共用接话节奏，只影响自然窗口和话题延续两种候选。"""
        previous = self._recent_partners.get(stream_id)
        if previous is None or elapsed_ms is None:
            return True
        if only_reaction(text):
            return previous.awaiting_answer and not previous.closed
        if invites_follow_up(text):
            return True
        if previous.closed:
            return False
        if previous.awaiting_answer:
            return True

        # 同一人越聊越密时逐渐拉开间隔。换人、间隔较久后重新起算。
        # 窗口进入最后三分之一时也开始留余量，避免一直抢答到硬上限。
        # 硬上限仍按轮统计，软间隔另计刚交给平台的多条气泡，给群友留出读完的时间。
        gap = min(60, 8 * (previous.consecutive - 1) + 4 * (previous.bubble_count - 1))
        limit = self._cfg.group_chat.max_replies_in_window
        if limit:
            pressure = max(0.0, 3 * reply_count / limit - 2)
            gap = max(gap, 90 * pressure)
        return elapsed_ms >= gap * 1000

    def _batch_gate(
        self,
        context: ConversationContext,
        batch_text: str,
        mentioned_me: bool,
        candidate_count: int = 1,
        *,
        poked_me: bool = False,
        pokes_in_window: int = 0,
        name_mentioned: bool = False,
        replied_to_me: bool = False,
        regex_rule_matched: bool = False,
        sender_person_ids: Sequence[int],
    ) -> _BatchGate:
        """按本批合并事实重算三态门控；只读取确定性输入，不调用模型。

        戳一戳的三项事实全部由入口门控算好后随消息传入，本方法不重算：窗口计数
        在入口按每次到达登记，重算等于重复记账。名字命中同口径：入口只拿用户亲手
        写的文字做匹配，合并正文里还有戳一戳合成正文与引用摘要，重算会让入口排除
        掉的合成点名在批次层复活。「回复了她的消息」由适配器查询被引用消息发送者
        后随消息传入。三者在批次合并时都取任一条为真。

        :param context: 本批消息的会话上下文。
        :param batch_text: 合并后的本批正文。
        :param mentioned_me: 本批是否包含协议 @。
        :param candidate_count: 本批候选消息数；扩展触发模式用它累计频率预算。
        :param poked_me: 本批是否包含入口判定为有效信号的戳一戳。
        :param pokes_in_window: 本批戳一戳在入口信号窗口内的到达序号；无戳一戳时为 0。
        :param name_mentioned: 本批是否有消息在用户亲手写的文字里叫了她的名字/别名。
        :param replied_to_me: 本批是否包含「回复了她的消息」。
        :param regex_rule_matched: 本批至少一条消息命中生效正则；逐条匹配后取任一为真。
        :param sender_person_ids: 本批消息的发送者。任一人是她最近一次生效回合回应过
            的人，跟进窗口即对本批放行；与入口门控读同一份事实。
        :return: 门控结果与全部判定输入事实。
        """
        sleep = self.current_sleep()
        asleep = sleep.asleep
        reply_count = 0
        last_bot_reply_elapsed_ms: int | None = None
        current_topic_available = False
        if context.stream.kind == 'group':
            now = current_time()
            reply_count = self.memory.assistant_reply_count_since(
                context.stream.id,
                now - self._cfg.group_chat.reply_window_minutes * 60_000,
            )
            last_bot_reply_at = self.memory.last_assistant_reply_at(context.stream.id)
            if last_bot_reply_at is not None:
                last_bot_reply_elapsed_ms = now - last_bot_reply_at
                current_topic_available = self.topic_still_hers(
                    context.stream.id, last_bot_reply_at,
                )
        # 名字只在群聊门控中有意义，与入口同口径。
        name_mentioned = name_mentioned and context.stream.kind == 'group'
        result = decide_disposition(GateRequest(
            stream_kind=context.stream.kind,
            mentioned_me=mentioned_me,
            name_mentioned=name_mentioned,
            sleep_level=sleep.level,
            at_mention_must_reply=self._at_mention_must_reply,
            replies_in_window=reply_count,
            max_replies_in_window=self._cfg.group_chat.max_replies_in_window,
            last_bot_reply_elapsed_ms=last_bot_reply_elapsed_ms,
            current_topic_available=current_topic_available,
            poked_me=poked_me,
            pokes_in_window=pokes_in_window,
            reply_to_bot=replied_to_me,
            follow_up_declined=self.follow_up_declined(context.stream.id),
            follow_up_allowed=self.group_follow_up_allowed(
                context.stream.id, batch_text, reply_count, last_bot_reply_elapsed_ms,
            ),
            from_recent_partner=any(
                self.is_recent_partner(context.stream.id, person_id)
                for person_id in sender_person_ids
            ),
            regex_rule_matched=regex_rule_matched,
        ))
        plain_group_drop = (
            context.stream.kind == 'group'
            and result.disposition == 'drop'
            and result.reason_codes == ('attention_filtered',)
        )
        if plain_group_drop:
            if self.extended_trigger_enabled(context) and self._trigger_mode != 'signal':
                result = self._extended_group_gate(context, batch_text, candidate_count)
            else:
                # 扩展模式未接管时不留历史残留，避免切回扩展模式后旧计数
                # 造成立即触发。
                self._extended_pending.pop(context.stream.id, None)
        elif (
            context.stream.kind == 'group'
            and result.disposition in ('deliberate', 'force')
        ):
            # 只有真正获得候选机会的批次才清零扩展累计；deep_sleep、light_sleep、rate_limited
            # 等硬边界 DROP 不消费候选机会，保留之前的累计。
            self._extended_pending.pop(context.stream.id, None)
        return _BatchGate(
            result=result,
            asleep=asleep,
            name_mentioned=name_mentioned,
            reply_count=reply_count,
            mentioned_me=mentioned_me,
            last_bot_reply_elapsed_ms=last_bot_reply_elapsed_ms,
            replied_to_me=replied_to_me,
            regex_rule_matched=regex_rule_matched,
        )

    def _extended_group_gate(
        self,
        context: ConversationContext,
        batch_text: str,
        candidate_count: int,
    ) -> GateResult:
        """按配置的扩展口径决定无信号群消息是否进入 DELIBERATE。

        frequency 使用发言频率预算累计候选数；reply_necessity 以内容信号
        为主，并把累计候选数作为辅助压力项。两种模式都保留休眠、频率硬上限
        等上游边界，且都只产生确定性候选，不替 Agent 决定回复与否。

        :param context: 当前会话上下文。
        :param batch_text: 本批合并正文。
        :param candidate_count: 本批候选消息数。
        :return: 扩展门控产生的 drop 或 deliberate 结果。
        """
        stream_id = context.stream.id
        pending = self._extended_pending.get(stream_id, 0) + candidate_count
        if self._trigger_mode == 'frequency':
            threshold = frequency_trigger_threshold(self._frequency_talk_value)
            if pending >= threshold:
                self._extended_pending.pop(stream_id, None)
                return GateResult('deliberate', ('frequency_budget',))
            self._extended_pending[stream_id] = pending
            return GateResult('drop', ('frequency_wait',))
        if self._trigger_mode == 'reply_necessity':
            threshold = max(1, self._reply_necessity_threshold)
            # 压力分母必须是消息条数尺度；复用 frequency 预算折算阈值，
            # 不再把 0~100 的评分阈值当成条数使用。
            backlog_scale = frequency_trigger_threshold(self._frequency_talk_value)
            presence_since = current_time() - PRESENCE_WINDOW_MS
            score = score_reply_necessity(
                [batch_text],
                pending_count=pending,
                backlog_scale=backlog_scale,
                recent_self_replies=self.memory.assistant_reply_count_since(
                    stream_id,
                    presence_since,
                ),
                recent_window_messages=self.memory.message_count_since(
                    stream_id,
                    presence_since,
                ),
            )
            if score.score >= threshold:
                self._extended_pending.pop(stream_id, None)
                return GateResult('deliberate', ('reply_necessity',))
            self._extended_pending[stream_id] = pending
            return GateResult('drop', ('low_necessity',))
        return GateResult('drop', ('attention_filtered',))

    def _has_legacy_attention_signal(self, batch_gate: _BatchGate) -> bool:
        """判断本批是否携带旧 signal 口径下的可见注意力信号。

        shadow 阶段扩展触发模式可能单独产生 frequency_budget /
        reply_necessity 候选；这些候选在旧口径下会被 attention_filtered
        DROP，因此不应顺手唤醒旧管线改变可见行为。

        :param batch_gate: 本批门控快照。
        :return: 存在 @、名字提及或自然回应窗口时返回 True。
        """
        return (
            batch_gate.mentioned_me
            or batch_gate.name_mentioned
            or 'natural_reply_window' in batch_gate.result.reason_codes
        )

    def extended_trigger_enabled(self, context: ConversationContext) -> bool:
        """判断当前 stream 是否启用 frequency / reply_necessity 扩展口径。

        off 与 selected_streams 清单外的 stream 保持原 signal 行为，避免
        灰度观察之外的群聊被新触发模式改变候选边界。

        :param context: 当前消息的会话上下文。
        :return: 该 stream 可应用扩展触发模式时返回 True。
        """
        if self._conversation_mode == 'off' or self._conversation_agent is None:
            return False
        if self._conversation_mode in ('shadow', 'enabled'):
            return True
        return (
            self._conversation_mode == 'selected_streams'
            and context.stream.external_id in self._conversation_selected_streams
        )

    @property
    def conversation_trigger_mode(self) -> str:
        """返回当前配置的候选触发口径；仅供入口门控读取。"""
        return self._trigger_mode
