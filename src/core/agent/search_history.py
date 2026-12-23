"""同一回合的检索去重。只复用成功的观察，不跨会话、回合或工具共享。"""

from typing import Dict, Set, Tuple
import re
import unicodedata

from .action_protocol import ConversationAction

# 只忽略询问记录的套话，保留人名、日期、否定词及查询对象。
_CONTEXT = re.compile(
    r'(?:我|你)?在(?:群里|群聊中|群内|私聊里)(?:对|跟|和)?|(?<!\w)(?:群里|群内)(?!\w)|'
    r'(?:我|你)?(?:说|聊|发)过?的话|(?:群聊|聊天)记录|帮我查(?:一下|查)'
)
_DIRECTION = re.compile(r'借|给|告诉|向|对|跟|和|比|不|没|别|之前|之后|先|后')


def query_key(query: str) -> str:
    """归一化全半角、大小写和空白。仅无方向的多关键词列表允许调换顺序。"""
    text = unicodedata.normalize('NFKC', query).casefold().strip()
    cleaned = _CONTEXT.sub(' ', text)
    words = re.findall(r'[\w+#.-]+', cleaned.strip('.'))
    if not words:
        return text
    if len(words) >= 3 and not _DIRECTION.search(''.join(words)):
        words.sort()
    return ' '.join(words)


class SearchHistory:
    """每次对话回合独占。跨轮重复后只收起对应工具，其他检索能力保持可用。"""

    def __init__(self) -> None:
        self._observations: Dict[Tuple[ConversationAction, str], Tuple[int, str]] = {}
        self.closed: Set[ConversationAction] = set()

    def lookup(self, action: ConversationAction, query: str, index: int) -> str | None:
        """同轮纠错保留原观察。此前轮次的结果已在上下文中，不再塞入全文。"""
        previous = self._observations.get((action, query_key(query)))
        if previous is None:
            return None
        earlier, observation = previous
        if earlier == index:
            return observation
        self.closed.add(action)
        return '本回合已查过相同内容，没有再次执行。请参考前面的结果作答，缺少依据就说明不确定。'

    def remember(self, action: ConversationAction, query: str, index: int, observation: str) -> None:
        """空结果也是本回合固定水位下的有效观察。执行失败不写入。"""
        self._observations[action, query_key(query)] = (index, observation)
