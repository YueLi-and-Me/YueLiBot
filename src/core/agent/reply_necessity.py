"""Conversation Agent 扩展触发模式的确定性评分与频率预算。

默认 ``signal`` 模式只把点名、@ 和自然回应窗口送入 DELIBERATE。为了让
用户在 bot 群等场景观察 Agent，本模块提供两种可选的确定性触发口径：

- ``frequency``：按 ``talk_value`` 把低频发言预算折算成候选消息阈值，
  攒够消息才允许一次无信号 DELIBERATE；
- ``reply_necessity``：内容驱动地为当前批次计算 0~100 的回复必要性评分，
  达到阈值才允许无信号 DELIBERATE；积压消息只作为辅助压力项。

两种模式都只决定「是否值得进入意识」，不决定「回不回」；进入
DELIBERATE 后仍由 Conversation Agent 自主选择 reply / silent / react。

``reply_necessity`` 只被群聊 ``attention_filtered`` 路径调用，因此本模块
不再保留 @、点名、私聊相关性等在该调用点永远为 False 的分支；评分由
内容信号、短反应惩罚与积压压力组成。
"""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil, log1p
from typing import Sequence

import re

# 频率阈值默认取倒数，例如 talk_value=0.6 时每 2 条消息唤醒一次。
DEFAULT_FREQUENCY_TALK_VALUE = 0.6
# 回复必要性默认触发线；内容驱动下一条「问题 + 请求 + 较长文本」正好达线。
DEFAULT_REPLY_NECESSITY_THRESHOLD = 80

# 存在感惩罚的统计窗口与曲线参数：最近 5 分钟里 Bot 发言占比越高，
# 普通群消息的回复必要性越低，形成撞线之前的平滑自我收敛。
PRESENCE_WINDOW_MS = 5 * 60_000
PRESENCE_FREE_RATIO = 0.25
PRESENCE_FULL_RATIO = 0.60
PRESENCE_PENALTY_MAX = 25

QUESTION_TERMS = ("怎么", "如何", "为什么", "有没有")
STRONG_REQUEST_TERMS = ("帮我", "帮忙", "能不能", "可以吗", "要不要")
SHORT_REACTIONS = frozenset({"哈哈", "哈哈哈", "草", "笑死", "好", "嗯", "啊", "哦", "6", "666", "？", "?"})

# 只在判断语气时摘掉末尾的符号括号，保留原文给模型理解自嘲、反转等用法。
_TONE_SUFFIX = re.compile(r'[（(][√✓xX×？?！!]+[）)]$')

# 内容信号权重按默认阈值 80 标定：问题 30 + 请求 30 + 两档长度共 20，
# 使一条真正值得回复且写清来意的无点名群消息无需积压即可达线。
QUESTION_SCORE = 30
STRONG_REQUEST_SCORE = 30
LONG_TEXT_SCORE = 10
LONGER_TEXT_SCORE = 10
SHORT_REACTION_PENALTY = 25


@dataclass(frozen=True)
class ReplyNecessityScore:
    """回复必要性评分结果，保留可审计的评分明细。"""

    score: int
    detail: str


def frequency_trigger_threshold(talk_value: float) -> int:
    """把发言频率预算折算为触发一轮候选所需的消息数。

    :param talk_value: 群聊主动发言频率预算，取值范围 ``(0, 1]``。
    :return: 至少为 1 的消息阈值；``0.6`` 折算为 2。
    :raises ValueError: ``talk_value`` 不在允许范围内。
    """
    if not 0.0 < talk_value <= 1.0:
        raise ValueError('发言频率预算必须大于 0 且不超过 1')
    return max(1, int(ceil(1.0 / talk_value)))


def _without_tone_suffix(text: str) -> str:
    return _TONE_SUFFIX.sub('', text).rstrip()


def _is_question(text: str) -> bool:
    """判断当前文本是否像真实问题，而非单纯短符号。

    命中疑问词、疑问语气收尾或问号三种判据之一即算问题；长度上限用于
    排除整段贴问号的刷屏文本。

    :param text: 单条候选文本。
    :return: 像真实问题时为 ``True``。
    """
    if not text or len(text) < 4:
        return False
    if any(term in text for term in QUESTION_TERMS):
        return True
    if re.search(r"[吗呢](?:[？?。！!~～…]*$)", text) and len(text) <= 80:
        return True
    return bool(re.search(r"[？?](?:$|[。！!~～…])", text) and len(text) <= 120)


def _request_reason(text: str) -> str:
    """返回命中的请求类原因。

    群聊无直接上下文时，只有明确请人帮忙的措辞才计为请求；「可以吗 /
    要不要」等更偏商量语气，不在无信号群消息里单独计分。

    :param text: 候选文本（跨条批次为拼接后的整段）。
    :return: 命中的请求词以 ``/`` 连接；未命中时为空串。
    """
    hits = [term for term in STRONG_REQUEST_TERMS if term in text]
    if "能不能" in hits and not text.startswith("能不能"):
        hits.remove("能不能")
    for term in ("可以吗", "要不要"):
        if term in hits:
            hits.remove(term)
    return "/".join(hits)


def _short_reaction(texts: Sequence[str]) -> bool:
    """判断批次是否基本由短反应或表情占位组成。

    含任何超过 8 字符的文本即不算短反应，其余情况要求每条都在
    ``SHORT_REACTIONS`` 内或仅含句尾语气符号；批次没有有效文本时按短反应处理，避免空批次
    拿到内容分。

    :param texts: 本批清洗后的候选文本。
    :return: 基本为短反应时为 ``True``。
    """
    normalized = [_without_tone_suffix(" ".join(text.split())) for text in texts if text.strip()]
    if not normalized:
        return True
    if any(len(text) > 8 for text in normalized):
        return False
    return all(not body or body in SHORT_REACTIONS for body in normalized)


def invites_follow_up(text: str) -> bool:
    """最近的聊天对象提出问题或请求时，保留正常接话机会。"""
    return any(
        _is_question(line) or _request_reason(line)
        or re.fullmatch(r'[\u4e00-\u9fff]{1,3}[吗呢？?][？?]*', line)
        for line in map(_without_tone_suffix, text.strip().splitlines())
        if not line.startswith(('[回复 ', '[表情', '@'))
    )


def only_reaction(text: str) -> bool:
    """只含附和、问号或表情时，避免自动为上一轮再补一条。"""
    lines = text.strip().splitlines()
    return bool(lines) and all(
        _short_reaction([line]) or re.fullmatch(r'[？?！!]+|\[表情(?:包)?[^\]]*\]', line)
        for line in lines
    )


def closes_conversation(text: str) -> bool:
    """只识别句末明确的告别，避免把讨论睡眠、转述晚安当作结束。"""
    return bool(re.search(
        r'(?:晚安|回头聊|下次聊|先不聊了|我先睡了|我去睡了|拜拜|再见)[啦啊呀哦咯哈～~。！!…]*$',
        text.strip(),
    ))


def _pressure_score(pending_count: int, backlog_scale: int) -> int:
    """按待处理候选数计算压力分，分母使用消息条数尺度。

    ``backlog_scale`` 不是 0~100 的评分阈值，而是「多少条未处理消息算一份
    完整压力」的条数；调用方使用 frequency 预算折算出的消息阈值，避免评分
    阈值与消息条数量纲耦合。

    :param pending_count: 尚未触发 Agent 的候选累计条数。
    :param backlog_scale: 压力归一化的消息条数尺度，不足 1 时按 1 处理。
    :return: 0~100 的压力分：未满一份压力时按平方曲线升到 50，超出部分按
        对数曲线上升，累计满 5 份压力时封顶 100。
    """
    normalized_scale = max(1, backlog_scale)
    ratio = max(0.0, pending_count / normalized_scale)
    if ratio <= 1.0:
        return min(50, int(round(50 * ratio * ratio)))
    overflow_factor = min(1.0, log1p(ratio - 1.0) / log1p(4.0))
    return min(100, 50 + int(round(50 * overflow_factor)))


def _presence_penalty(recent_self_replies: int, recent_window_messages: int) -> int:
    """按最近窗口内的发言占比计算存在感惩罚。

    Bot 自己发言占比不超过免罚线时不罚；超过后线性罚到上限，让「说得
    太多」连续压低后续普通群消息的触发分，而不是只在硬上限处突然闭嘴。

    :param recent_self_replies: 最近窗口内助手回复数。
    :param recent_window_messages: 最近窗口内全部消息数。
    :return: 0 到 ``PRESENCE_PENALTY_MAX`` 之间的惩罚分。
    :raises ValueError: 输入计数为负。
    """
    if recent_self_replies < 0:
        raise ValueError('最近助手回复数不能为负')
    if recent_window_messages < 0:
        raise ValueError('最近消息总数不能为负')
    if recent_self_replies <= 0 or recent_window_messages <= 0:
        return 0
    self_ratio = min(1.0, recent_self_replies / recent_window_messages)
    if self_ratio <= PRESENCE_FREE_RATIO:
        return 0
    progress = min(
        1.0,
        (self_ratio - PRESENCE_FREE_RATIO)
        / (PRESENCE_FULL_RATIO - PRESENCE_FREE_RATIO),
    )
    return int(round(PRESENCE_PENALTY_MAX * progress))


def score_reply_necessity(
    texts: Sequence[str],
    *,
    pending_count: int,
    backlog_scale: int,
    recent_self_replies: int = 0,
    recent_window_messages: int = 0,
) -> ReplyNecessityScore:
    """计算 0~100 的回复必要性评分。

    该函数只服务群聊 ``attention_filtered`` 路径：@、点名或最近 Bot 发言
    已在入口门控直接进入 DELIBERATE，不会到达这里；因此评分由内容信号、
    短反应惩罚、积压压力与存在感惩罚组成。存在感惩罚按最近窗口内 Bot
    发言占比线性递增，让连续发言在触达硬上限之前就逐渐降低触发概率。

    :param texts: 本批清洗后的候选文本。
    :param pending_count: 尚未触发 Agent 的候选累计条数，用于压力分。
    :param backlog_scale: 压力归一化的消息条数尺度；达到该条数时压力分记 50。
    :param recent_self_replies: 存在感窗口内助手回复数，默认 0。
    :param recent_window_messages: 存在感窗口内全部消息数，默认 0。
    :return: 包含最终得分与中文评分明细的不可变结果。
    :raises ValueError: 任一存在感输入为负时抛出。
    """
    cleaned = [" ".join((text or "").split()).strip() for text in texts]
    combined = "\n".join(text for text in cleaned if text)

    content_score = 0
    content_reasons: list[str] = []
    if any(_is_question(_without_tone_suffix(text)) for text in cleaned):
        content_score += QUESTION_SCORE
        content_reasons.append("问题")
    request_reason = _request_reason(combined)
    if request_reason:
        content_score += STRONG_REQUEST_SCORE
        content_reasons.append(f"请求:{request_reason}")
    if len(combined) >= 40:
        content_score += LONG_TEXT_SCORE
        content_reasons.append("长文本")
    if len(combined) >= 120:
        content_score += LONGER_TEXT_SCORE
        content_reasons.append("较长文本")
    if _short_reaction(cleaned):
        content_score -= SHORT_REACTION_PENALTY
        content_reasons.append("短反应")

    pressure_score = _pressure_score(pending_count, backlog_scale)
    presence_penalty = _presence_penalty(recent_self_replies, recent_window_messages)
    raw_score = content_score + pressure_score - presence_penalty
    final_score = max(0, min(100, raw_score))

    parts = [f"最终={final_score}", f"原始={raw_score}"]
    if content_score:
        parts.append(f"内容={content_score}({','.join(content_reasons)})")
    if pressure_score:
        parts.append(f"压力={pressure_score}")
    if presence_penalty:
        parts.append(
            f"存在感=-{presence_penalty}"
            f"(5分钟={recent_self_replies}/{recent_window_messages})"
        )
    return ReplyNecessityScore(score=final_score, detail=" ".join(parts))
