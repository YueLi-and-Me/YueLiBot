"""把一条可见台词切成气泡，并给出每条气泡发出前的打字停顿。

模型按语义边界写 ``<say>``，一个 ``<say>`` 常常仍是完整的一长句；聊天窗口中
这样的句子需拆成多条陆续发出，条与条之间保留打字时间。切分决定发几条，
打字停顿决定间隔多久，二者共用同一套节奏参数。模块只做纯计算，不执行 I/O；
目标长度与打字时间由 ``src.core.config.schema.TypingConfig`` 提供。

整轮台词通过护栏后统一切分，保留模型给出的语义边界和语音顺序。
``typing_delay_seconds`` 由同一服务在组装出站消息
时逐条调用，结果随出站载荷下发给平台适配器执行，适配器不重算节奏。
"""

from __future__ import annotations

from math import ceil
from typing import List, Sequence, Tuple

from src.core.config.schema import TypingConfig

# 断句标点。命中后连同其后连续的同类标点一起归入前一片段，避免「？！」被拆散。
_BREAK_MARKS = frozenset('，,、；;。！!？?…～~\n')

# 气泡结尾不保留的延续性标点：消息不以逗号收尾。
_TRAILING_MARKS = '，,、；; \t'

# 中文聊天几乎不以句号收尾，而模型的书面语习惯会使每条消息都带句号。规则：
# 仅删除中文句号，保留 ？！…～（聊天中的正常语气标点）；
# 仅删除行尾句号，句中保留；
# 仅删除单个句号，「。。。」是习惯写法，保持原样。
# ASCII 句点完全不处理，「等等...」与 v4.0 这类内容不受影响。
_SENTENCE_PERIOD = '。'


def _drop_trailing_period(bubble: str) -> str:
    """删掉气泡末尾单个中文句号。

    :param bubble: 已去除延续性标点与首尾空白的气泡正文。
    :return: 末尾恰好一个句号时去掉它，其余情况原样返回。
    """
    if bubble.endswith(_SENTENCE_PERIOD * 2) or not bubble.endswith(_SENTENCE_PERIOD):
        return bubble
    return bubble[:-1]


# 中日韩统一表意文字区间，用于区分中文与拉丁字符的输入速度。
_CJK_FIRST = '一'
_CJK_LAST = '鿿'


def _is_ascii_word_char(char: str) -> bool:
    """判断字符是否属于英文单词内部字符，用于保护小数点与英文缩写。"""

    return char.isascii() and (char.isalnum() or char == '_')


def _split_fragments(text: str) -> List[str]:
    """按断句标点把整段文本切成最小片段，标点归入其左侧片段。

    ``.`` 只有在两侧都不是英文单词字符时才作为断点，否则 ``v4.0``、``3.5``
    这类内容会被切碎。

    :param text: 单条 ``<say>`` 的完整正文。
    :return: 顺序保持不变的片段列表；无断点时返回单元素列表。
    """
    fragments: List[str] = []
    buffer: List[str] = []
    index = 0
    length = len(text)
    # 引语、括号内的标点不作为外层断点，避免右引号掉到下一条消息。
    pairs = {'“': '”', '‘': '’', '「': '」', '『': '』', '（': '）', '(': ')', '《': '》', '【': '】'}
    closing: List[str] = []
    while index < length:
        char = text[index]
        buffer.append(char)
        index += 1
        if char in pairs:
            closing.append(pairs[char])
        elif closing and char == closing[-1]:
            closing.pop()
        if closing:
            continue
        if char == '.':
            previous = text[index - 2] if index >= 2 else ''
            following = text[index] if index < length else ''
            if _is_ascii_word_char(previous) and _is_ascii_word_char(following):
                continue
        elif char not in _BREAK_MARKS:
            continue
        # 连续标点属于同一个语气单位，一并归入前一片段再断开。
        while index < length and (text[index] in _BREAK_MARKS or text[index] == '.'):
            buffer.append(text[index])
            index += 1
        fragments.append(''.join(buffer))
        buffer = []
    if buffer:
        fragments.append(''.join(buffer))
    return fragments


def split_into_bubbles(text: str, typing: TypingConfig) -> List[str]:
    """把一条台词切成若干条可独立发送的气泡。

    切分不会把一个最小片段再切开：片段本身超长时保留为一条长气泡，不在
    句子中间断开。因此本函数只改善长句的呈现，不约束篇幅，
    篇幅由提示词的 length 规则负责。

    切分是确定性计算，不引入随机：同一条台词的切法可复现、可断言。

    每条气泡末尾的延续性标点与单个中文句号会被去掉，见两处常量的注释。

    :param text: 单条 ``<say>`` 的完整正文；调用方应已去除首尾空白。
    :param typing: 打字节奏配置，提供目标字数与条数上限。
    :return: 至少一条的气泡列表；输入为空白时返回空列表。
    """
    stripped = text.strip()
    if not stripped:
        return []
    # 目标长度是阅读参考。略长的一句话仍可一口气发完，短配置则尊重用户的断句偏好。
    target = typing.bubble_target_chars
    comfortable = target + target // 3 if target >= 10 else target
    limit = min(typing.max_bubbles_per_say, ceil(len(stripped) / comfortable))
    if limit == 1:
        whole = _drop_trailing_period(stripped.rstrip(_TRAILING_MARKS))
        return [whole] if whole else []
    fragments = _split_fragments(stripped)
    boundaries: List[int] = []
    offset = 0
    for fragment in fragments[:-1]:
        offset += len(fragment)
        boundaries.append(offset)

    # 各段尽量均衡，优先在完整句末断开。称呼和短尾巴贴着正文，避免单独发出。
    minimum = min(5, max(1, target // 3))
    trim = _TRAILING_MARKS + '。？！!?～…\n'
    bubbles: List[str] = []
    start = 0
    for remaining in range(limit, 1, -1):
        ideal = start + (len(stripped) - start) / remaining
        candidates = [
            pos for pos in boundaries
            if pos - start >= minimum and len(stripped) - pos >= minimum
            and len(stripped[start:pos].strip(trim)) >= minimum
            and len(stripped[pos:].strip(trim)) >= minimum
        ]
        if not candidates:
            break
        end = min(candidates, key=lambda pos: (
            abs(pos - ideal) + (0 if stripped[pos - 1] in '。！？!?\n' else target / 4)
        ))
        bubbles.append(stripped[start:end])
        start = end
    bubbles.append(stripped[start:])
    trimmed = [
        _drop_trailing_period(bubble.rstrip(_TRAILING_MARKS).strip())
        for bubble in bubbles
    ]
    return [bubble for bubble in trimmed if bubble]


def segment_turn(
    texts: Sequence[str], voices: Sequence[bool], typing: TypingConfig, *, group: bool,
) -> Tuple[List[str], List[bool]]:
    """整轮只切一次。群聊中已分段的台词不再逐句拆碎，语音绝不合并或拆分。"""
    parts = list(zip(texts, voices, strict=True))
    segments: List[str] = []
    flags: List[bool] = []
    for text, voice in parts:
        if voice:
            bubbles = [text]
        elif group and len(parts) > 1:
            bubbles = [_drop_trailing_period(text.rstrip(_TRAILING_MARKS))]
        else:
            bubbles = split_into_bubbles(text, typing)
        for bubble in bubbles:
            if bubble:
                segments.append(bubble)
                flags.append(voice)

    # 群聊通常保留两条，长解释或刻意调低目标字数时允许三条。
    # 只合并相邻文字，换行保留原有语义；语音穿插时优先保证顺序与完整性。
    if group:
        limit = 3 if sum(map(len, texts)) > 2 * typing.bubble_target_chars else 2
        while len(segments) > limit:
            adjacent = [
                i for i in range(len(segments) - 1) if not flags[i] and not flags[i + 1]
            ]
            if not adjacent:
                break
            i = min(adjacent, key=lambda j: len(segments[j]) + len(segments[j + 1]))
            segments[i:i + 2] = ['\n'.join(segments[i:i + 2])]
            flags.pop(i + 1)
    return segments, flags


def typing_delay_seconds(text: str, typing: TypingConfig) -> float:
    """估算把一条气泡打出来所需的时间。

    首条只用于估算跨轮阅读间隔，后续气泡按完整打字时间等待。

    :param text: 即将发送的气泡正文。
    :param typing: 打字节奏配置，提供中英文速度、发送间隙与等待上限。
    :return: 建议的等待秒数；停顿关闭或文本为空时返回 ``0.0``。
    """
    if not text or not typing.delay_enabled:
        return 0.0
    seconds = typing.send_gap_seconds
    for char in text:
        seconds += (
            typing.chinese_char_seconds
            if _CJK_FIRST <= char <= _CJK_LAST
            else typing.latin_char_seconds
        )
    return min(seconds, typing.max_delay_seconds)
