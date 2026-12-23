"""按私聊提问即时核验共同群，选择一小段双方都能看到的群消息。"""

from typing import Any, List, Mapping, Sequence, Set, Tuple
import asyncio
import re

from src.core.logging.logger import get_logger
from src.core.platform_io.group_history import GroupLine, SharedGroupHistory
from src.core.runtime.clock import now

from .events import QqInboundEvent
from .segments import message_to_text
from .transport import ActionError, OneBot11Transport

logger = get_logger(__name__)
_GROUP_QUERY = re.compile(
    r'群里|群内|群中|群聊|群上|群消息|群号|群友|[个这咱本]群|在.{0,16}群|群.{0,5}说|群发言|'
    r'\d{5,12}群|群\s*\d{5,12}'
)
# 私聊接着谈某人，未明说群时要在群内实际发言者中命中称呼，不拿无关片段补题。
_RECENT_PERSON = re.compile(r'(?:刚才|刚刚|方才).{0,8}(?:对|跟|和|回|怼|凶|骂)(?!我|你|他|她)([\w]{2,12})')
_RECENT = re.compile(r'刚刚?|方才')
_NUMBER = re.compile(r'(?<!\d)\d{5,12}(?!\d)')
_NOISE = re.compile(r'群里|群聊|群中|群内|刚刚|刚才|怎么|什么|说了|对我|你们|我们|大家|有没有|是不是|记得')
_HOUR = 3_600_000
# 时间窗口只筛选命中点。相邻气泡超过两分钟视作另一次交谈，避免带入无关话题。
_MAX_GAP = 120_000
_MAX_SPAN = 10 * 60_000


def _milliseconds(value: Any) -> int:
    """只接受正整数秒或毫秒，缺失时间不能作为可见性依据。"""
    if not str(value).isdigit() or len(str(value)) > 13:
        return 0
    stamp = int(value)
    return stamp * 1000 if stamp < 10_000_000_000 else stamp


def _terms(text: str) -> Set[str]:
    """保留昵称前缀、连续双字和外文词，不用高频问句决定群归属。"""
    tokens = re.findall(r'[\u3400-\u9fff]+|[a-z0-9]+', _NOISE.sub(' ', text.lower()))
    return {word for word in tokens if word.isascii() and len(word) > 1} | {
        word[i:i + 2] for word in tokens if not word.isascii() for i in range(len(word) - 1)
    }


def _conversation_excerpt(lines: Sequence[GroupLine], anchor: int) -> Tuple[GroupLine, ...]:
    """从命中消息双向补齐连续对话，最多十条，不跨越长时间停顿。

    输入已过群归属、入群时间和提问水位过滤。先把连续的助手气泡与前一句
    群友发言放在一起，再按距离补两侧。不能用命中窗口截掉问题或回复上半句。
    """
    left = right = anchor
    while right - left < 9:
        earlier = left > 0 and lines[left].at - lines[left - 1].at <= _MAX_GAP
        later = right + 1 < len(lines) and lines[right + 1].at - lines[right].at <= _MAX_GAP
        if earlier and lines[right].at - lines[left - 1].at > _MAX_SPAN:
            earlier = False
        if later and lines[right + 1].at - lines[left].at > _MAX_SPAN:
            later = False
        if not earlier and not later:
            break
        if earlier and (not later or lines[left].speaker == 'bot' or (
            lines[right + 1].speaker != 'bot' and anchor - left < right - anchor
        )):
            left -= 1
        else:
            right += 1
    return tuple(lines[left:right + 1])


def _lines(
    entries: List[Any], group: str, reader: str, bot: str, start: int, end: int,
) -> Tuple[str, List[GroupLine]]:
    """只解析实际群消息，跳过撤回标记、越界记录和缺失发送者的记录，不展开转发树。"""
    group_name = ''
    lines: List[GroupLine] = []
    for entry in entries:
        if (not isinstance(entry, dict) or str(entry.get('group_id')) != group
                or entry.get('message_type') != 'group' or entry.get('is_recalled')
                or entry.get('recalled') or entry.get('sub_type') in ('recall', 'anonymous')):
            continue
        at = _milliseconds(entry.get('time'))
        sender = entry.get('sender')
        account = str(entry.get('user_id', ''))
        segments = entry.get('message')
        if (not start <= at < end or not isinstance(sender, Mapping) or not account.isdigit()
                or str(sender.get('user_id', account)) != account or not isinstance(segments, list)):
            continue
        # 限制历史里的数据类型。卡片、文件、引用与转发不递归读取，更不携带媒体地址。
        visible = [item for item in segments if isinstance(item, dict)
                   and item.get('type') in ('text', 'face', 'image', 'record', 'video', 'at')]
        try:
            text = message_to_text(visible).strip()
        except ValueError:
            logger.warning('共同群历史含格式异常的消息段，已排除该条', groupId=group)
            continue
        if not text:
            continue
        group_name = str(entry.get('group_name') or group_name)[:60]
        lines.append(GroupLine(
            at=at, speaker='bot' if account == bot else 'reader' if account == reader else 'member',
            name=_NUMBER.sub('…', str(sender.get('card') or sender.get('nickname') or '群友'))[:48],
            text=_NUMBER.sub('…', text)[:300],
        ))
    return group_name, sorted(lines, key=lambda line: line.at)


async def _read_group(
    transport: OneBot11Transport, group: str, reader: str, bot: str, query: str, end: int,
) -> Tuple[int, SharedGroupHistory] | None:
    """先独立核实当前成员和入群时间，再读该群最近一页。缺证据时不向私聊提供正文。"""
    member = (await transport.call_action('get_group_member_info', {
        'group_id': int(group), 'user_id': int(reader), 'no_cache': True,
    })).get('data')
    if (not isinstance(member, Mapping) or str(member.get('user_id')) != reader
            or str(member.get('group_id')) != group):
        return None
    joined = _milliseconds(member.get('join_time'))
    if not 0 < joined < end:
        return None
    data = (await transport.call_action('get_group_msg_history', {
        'group_id': int(group), 'count': 30, 'reverse_order': True,
    })).get('data')
    entries = data.get('messages') if isinstance(data, Mapping) else data
    if not isinstance(entries, list):
        return None
    # 同一秒的先后无法确认，保守排除入群当秒和私聊提问当秒。
    window = _HOUR if _RECENT.search(query) else 24 * _HOUR
    # 先按硬边界过滤，再在原来的一小时或一天窗口内挑选命中点。
    # 补齐上下文只能使用同一页中已核验的消息，不追加跨群或向前翻页的请求。
    start = max(joined + 1000, end - 24 * _HOUR, end - window - _MAX_SPAN)
    name, lines = _lines(entries, group, reader, bot, start, end)
    candidates = [i for i, line in enumerate(lines) if line.at >= end - window]
    if not candidates:
        return None
    terms = _terms(query)

    def score(line: GroupLine) -> int:
        # 先找发言者，再找正文里的称呼和话题。重名只用来排序，不用来授权。
        by_name = line.speaker == 'member' and bool(terms & _terms(line.name))
        by_self = line.speaker == 'reader' and bool(re.search('回我|对我|跟我|我说了', query))
        return 8 * int(by_name or by_self) + min(7, len(terms & _terms(line.text)))

    weight, anchor = max((score(lines[i]), i) for i in candidates)
    if not _GROUP_QUERY.search(query):
        match = _RECENT_PERSON.search(query)
        if not match:
            return None
        prefix = match[1][:2]
        matches = [i for i in candidates if (
            (lines[i].speaker == 'member' and prefix in lines[i].name)
            or (lines[i].speaker == 'bot' and prefix in lines[i].text)
        )]
        if not matches:
            return None
        anchor = matches[-1]
        weight = 8
    if name and name in query:
        weight += 20
    excerpt = _conversation_excerpt(lines, anchor)
    return weight, SharedGroupHistory(
        reader=reader, group=group, name=_NUMBER.sub('…', name), joined_at=joined, lines=excerpt,
    )


async def shared_group_history(
    transport: OneBot11Transport, event: QqInboundEvent, allowed: Sequence[str], bot: str, sent_at: Any,
) -> SharedGroupHistory | None:
    """仅本人输入群聊问题时查询白名单群。并发与总等待有界，失败不会阻断原私聊。"""
    query = event.authored_text if event.authored_text is not None else event.text
    reader = event.sender_external_id
    if (event.stream_kind != 'direct' or event.stream_external_id != reader
            or not reader.isascii() or not reader.isdigit()
            or not (_GROUP_QUERY.search(query) or _RECENT_PERSON.search(query))):
        return None
    empty = SharedGroupHistory(reader=reader)
    timestamp = _milliseconds(sent_at)
    if not timestamp:
        return empty
    end = min(timestamp, now()) // 1000 * 1000
    numbers = set(_NUMBER.findall(query))
    groups = [g for g in dict.fromkeys(allowed) if not numbers or g in numbers]
    if not groups:
        return empty
    limit = asyncio.Semaphore(4)

    async def read(group: str) -> Tuple[int, SharedGroupHistory] | None:
        async with limit:
            try:
                return await _read_group(transport, group, reader, bot, query, end)
            except (ActionError, ConnectionError, TimeoutError, ValueError, TypeError) as exc:
                logger.warning('共同群核验或历史读取失败', groupId=group, errorType=type(exc).__name__)
                return None

    try:
        async with asyncio.timeout(3.5):
            results = await asyncio.gather(*(read(g) for g in groups))
    except TimeoutError:
        logger.warning('共同群历史查询超时，本次不提供群聊引文')
        return empty
    ranked = sorted((item for item in results if item), key=lambda item: item[0], reverse=True)
    if not ranked or (len(ranked) > 1 and ranked[0][0] == ranked[1][0]):
        return empty if _GROUP_QUERY.search(query) else None
    return ranked[0][1]
