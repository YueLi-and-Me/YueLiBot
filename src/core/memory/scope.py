"""群聊只读取来源明确的公开事实。转述授权单独核验，不改变事实权限。"""

from __future__ import annotations

from src.core.platform_io.types import StreamKind

# facts.origin_kind 的三个合法取值。
ORIGIN_LEGACY = 'legacy'
ORIGIN_DIRECT = 'direct'
ORIGIN_GROUP = 'group'

def origin_kind_for_stream(stream_kind: StreamKind) -> str:
    """把会话类型映射成事实写入时的来源标记。

    :param stream_kind: 写入发生时所在会话的类型。
    :return: 群聊返回 ``group``；私聊与桌面端统一返回 ``direct``。
    副作用：无。
    """

    return ORIGIN_GROUP if stream_kind == 'group' else ORIGIN_DIRECT


def fact_visible_in_stream(
    origin_kind: str,
    stream_kind: StreamKind,
    *,
    private_in_group: bool = False,
) -> bool:
    """判定一条事实在指定类型的会话里是否可见。

    保留旧调用参数 private_in_group 以兼容既有配置，它只控制独立的转述事件。
    旧数据和未知来源无法证明是群聊中说过的话，按私聊处理。
    """

    return stream_kind in ('direct', 'desktop') or origin_kind == ORIGIN_GROUP
