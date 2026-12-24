"""把回合动作空间翻译成 OpenAI 兼容的工具声明。

动作协议本身（动作枚举、理由码分域、目标范围、篇幅档位）由 ``action_protocol``
定义，本模块只负责换一种表达方式：同一套约束，从「XML 动作头 + 提示词文字」改写
成「函数签名 + JSON Schema」。两种表达必须同源，因此这里的枚举值全部引用
``action_protocol`` 的常量，不重新抄一份。

对外暴露 ``build_tool_definitions``（按回合帧生成工具列表）与
``decision_head_from_tool_call``（把模型选中的工具调用还原成 ``DecisionHead``），
被 ``ConversationAgent`` 在工具调用模式下使用。
"""

from __future__ import annotations

from typing import Any, Dict, List, Sequence, cast

import json

from .action_protocol import (
    COGNITIVE_ACTIONS,
    REPLY_REASON_CODES,
    SILENT_REASON_CODES,
    SPEAK_REASON_CODES,
    WAIT_REASON_CODES,
    ConversationAction,
    DecisionFrame,
    DecisionHead,
    IllegalActionError,
    ReplyLength,
)

# 官方私有插件在开启开发者模式与公告记忆时贡献的会话能力标识。
# 普通实例不包含该能力，其工具描述与提示词保持原样不变。
OFFICIAL_RELEASE_CAPABILITY = 'official_release_info'

# 每个动作的一句话说明。措辞与 XML 协议保持同一口径：说清什么时候用它，
# 而不是复述动作名。
_ACTION_DESCRIPTIONS: Dict[str, str] = {
    'reply': '回应某条消息。只在确实要发言时使用。',
    'silent': '本轮不回应。其他人正在聊自己的事、没有可补充的内容、话题已经结束时使用。',
    'wait': '对方的话还没说完，先不表态，等对方说完再决定。',
    'react': '某条消息值得回应、但你不想开口时使用：给它贴一个表情回应即可。',
    'poke': '有人戳了你、你想回应但不想开口时使用：戳回去即可，不必每次都发消息。',
    'speak': '没有人在与你对话，但你自己有想说的内容。没有需要表达的内容时不要使用。',
    'recall': '先查询长期记忆中与某件事相关的内容，再决定本轮做什么。',
    'inspect': '先查询某个人的画像与最近互动，再决定本轮做什么。',
    'consult': '先查询你知道的知识与资料（概念、定义、事实），再决定本轮做什么。',
}

# 官方开发者实例启用版本查询工具时，细化认知工具与结构化版本工具的分工边界。
_OFFICIAL_RELEASE_ACTION_DESCRIPTIONS: Dict[str, str] = {
    'recall': (
        '先查询长期记忆中关于人物的事实与过往共同经历，再决定本轮做什么。'
        '询问你自己的版本号、最近更新、更新公告或某项功能是否已发布时不要用它，优先调用 get_release_info。'
    ),
    'consult': (
        '先查询你知道的知识与资料（概念、定义、事实及版本背景知识），再决定本轮做什么。'
        '明确询问你自己的版本、最近更新、正式版与开发版区别或功能发布状态时，优先调用 get_release_info。'
    ),
}

# 等待的收尾语义随会话类型分化，正文与各自的超时/合并行为一一对应；
# 提示词里出现另一种会话的措辞会让现场误判当前回合的类型。
_WAIT_DESCRIPTIONS: Dict[str, str] = {
    'group': (
        '一句话常被拆成几条短消息连续发送。刚到的消息很短、语义不完整或明显'
        '还有后续时，使用它等后续消息合并进来后统一回应，不要逐条回复。'
        '等不到后续就视为不需要回应。'
    ),
    'direct': (
        '对方常把一句话拆成几条短消息连续发送。刚到的消息很短、语义不完整或明显'
        '还有后续时，使用它等后续消息合并进来后统一回应，不要逐条回复。'
        '等不到后续时，这批消息稍后会再次进入回合，届时必须表态，不会被搁置。'
    ),
}

# 终局动作的心理活动参数说明。动作头把它当作必填字段校验（DecisionHead.validate），
# 这里只负责告诉模型写什么、写多长；长度要求与 MIND_MAX_CHARS 的关系见该常量注释。
_MIND_DESCRIPTION = (
    '用第一人称简记谁在跟谁说话、你准备怎么回应，不超过 60 字。'
    '同名时用本轮角色区分，不写账号、编号、理由码或台词。'
)

# 理由码按动作分域，与 _validate_reason_codes 同一套划分。react 与 poke
# 都是「做出了回应」，与回复同域。
_REASON_DOMAINS: Dict[str, frozenset[str]] = {
    'reply': REPLY_REASON_CODES,
    'react': REPLY_REASON_CODES,
    'poke': REPLY_REASON_CODES,
    'speak': SPEAK_REASON_CODES,
    'silent': SILENT_REASON_CODES,
    'wait': WAIT_REASON_CODES,
}


def build_tool_definitions(frame: DecisionFrame) -> List[Dict[str, Any]]:
    """按回合帧生成本轮可用的工具声明。

    只声明动作集里真实存在的动作：声明一个本回合非法的工具等于主动制造
    ``illegal_action``，与 XML 协议里「示例按动作空间逐条开关」是同一条理由。

    :param frame: 本回合固定快照，提供动作集、可选消息与平台能力。
    :return: OpenAI 兼容的工具声明列表，按动作名排序保证请求可复现。
    """
    return [
        _tool_for(action, frame)
        for action in sorted(frame.available_actions)
    ]


def _tool_for(action: str, frame: DecisionFrame) -> Dict[str, Any]:
    """生成单个动作的工具声明。

    :param action: 动作名，同时作为工具名。
    :param frame: 本回合固定快照。
    :return: 单个 OpenAI 工具声明。
    """
    properties: Dict[str, Any] = {}
    required: List[str] = []

    if action not in COGNITIVE_ACTIONS:
        # mind 放在 properties 的第一个：多数模型按声明顺序生成参数，先写想法再选
        # 目标，目标才是想清楚之后的结论，而不是先选了目标再补一句理由。
        properties['mind'] = {
            'type': 'string',
            'description': _MIND_DESCRIPTION,
        }
        required.append('mind')

    if action in COGNITIVE_ACTIONS:
        properties['query'] = {
            'type': 'string',
            'description': '要查什么，一句话；写具体内容，不要写空泛的字眼。',
        }
        required.append('query')
    else:
        domain = _REASON_DOMAINS[action]
        properties['reasons'] = {
            'type': 'array',
            'items': {'type': 'string', 'enum': sorted(domain)},
            'minItems': 1,
            'description': '为什么做这个动作，只能从给定取值里选，不允许自造。',
        }
        required.append('reasons')

    if action in ('reply', 'react', 'poke'):
        properties['target'] = _message_id_property(
            frame,
            '这一轮针对的那条消息编号，只填一个，必须来自给定取值。',
        )
        required.append('target')

    if action in ('reply', 'speak'):
        properties['length'] = {
            'type': 'string',
            'enum': ['brief', 'long'],
            'description': (
                '回复篇幅 length 参数：简单问答和日常接话选 brief，'
                '需要解释原因、提供步骤或回应多个要点时选 long。'
            ),
        }
        properties['reference'] = {
            'type': 'string',
            'description': (
                '交代发言缘由和必要背景。回复时写清接的是谁的哪句话，'
                '分清转述者和当事人。只保留理解当前消息必需的事实，话题转开后不沿用旧梗或临时称呼。'
                '不猜动机，不指定语气，不代写台词。'
            ),
        }
        required.extend(['length', 'reference'])

    if action == 'react':
        properties['reaction'] = {
            'type': 'string',
            'enum': list(frame.capabilities.available_reactions),
            'description': '要贴的表情，必须来自给定取值。',
        }
        required.append('reaction')

    if action == 'reply' and frame.capabilities.quote:
        properties['quote'] = _message_id_property(
            frame,
            '需要显式挂引用时填被引用的消息编号；不需要就不要填这个字段。',
        )

    if action == 'wait':
        description = _WAIT_DESCRIPTIONS.get(frame.stream_kind)
    elif OFFICIAL_RELEASE_CAPABILITY in frame.capabilities.plugin_capabilities:
        description = _OFFICIAL_RELEASE_ACTION_DESCRIPTIONS.get(
            action, _ACTION_DESCRIPTIONS[action],
        )
    else:
        description = _ACTION_DESCRIPTIONS[action]

    return {
        'type': 'function',
        'function': {
            'name': action,
            'description': description,
            'parameters': {
                'type': 'object',
                'properties': properties,
                'required': required,
                'additionalProperties': False,
            },
        },
    }


def _message_id_property(frame: DecisionFrame, description: str) -> Dict[str, Any]:
    """生成一个取值限定在本轮可选消息内的消息编号参数。

    [WORKAROUND] 消息编号声明为字符串而非整数
    - 现象：声明成 ``integer`` + 整数 ``enum`` 时，经网关转换为 Google 系
      function declaration 的候选模型固定返回 HTTP 400，报文形如
      ``Invalid value at '...properties[N]...enum[0]' (TYPE_STRING), 9674``，
      括号里那个数就是本轮唯一一条可选消息的编号。
    - 原因：Google 的 function declaration 只允许 ``STRING`` 类型带 ``enum``，
      整数枚举在它的 schema 里非法；OpenAI 兼容接口则两种都接受。
    - 后果：只要本轮有可选消息，这类候选必然 400，每轮白烧一个候选并多等一次
      失败。改回整数枚举就会复现。取值仍是封闭集合，解析时转回整数。

    :param frame: 本回合固定快照，可选消息编号取自其中。
    :param description: 该参数在工具声明里的中文说明。
    :return: 单个参数的 JSON Schema 片段。
    """
    return {
        'type': 'string',
        'enum': [str(message_id) for message_id in frame.selectable_message_ids],
        'description': description,
    }


def decision_head_from_tool_call(
    name: str,
    arguments: str,
    frame: DecisionFrame,
) -> DecisionHead:
    """把模型选中的工具调用还原成已通过校验的动作头。

    与 XML 路径共用 ``DecisionHead`` 与 ``validate``：动作空间、目标范围、引用
    能力这些硬边界只有一份实现，换表达方式不等于换判据。

    :param name: 工具名，即动作名。
    :param arguments: 工具参数的 JSON 文本；空串按空对象处理。
    :param frame: 本回合固定快照。
    :return: 已完成结构与帧校验的 DecisionHead。
    :raises IllegalActionError: 参数不是合法 JSON、字段类型不符或未通过帧校验。
    """
    try:
        payload = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError as exc:
        raise IllegalActionError(f'工具 {name} 的参数不是合法 JSON：{exc}') from exc
    if not isinstance(payload, dict):
        raise IllegalActionError(f'工具 {name} 的参数必须是对象')

    normalized_name = name.strip()
    if normalized_name not in _ACTION_DESCRIPTIONS:
        raise IllegalActionError(f'未知动作：{normalized_name}')
    action = cast(ConversationAction, normalized_name)
    _validate_payload_shape(action, payload, frame)
    head = DecisionHead(
        action=action,
        target_message_ids=_target_id(payload.get('target')),
        quote_message_id=_optional_int(payload.get('quote'), 'quote'),
        reason_codes=_reason_codes(payload.get('reasons')),
        length=_length(payload.get('length')),
        query=_optional_text(payload.get('query')),
        reaction=_optional_text(payload.get('reaction')),
        reference=_optional_text(payload.get('reference')),
        mind=_optional_text(payload.get('mind')),
    )
    head.validate(frame)
    return head


def _validate_payload_shape(
    action: ConversationAction,
    payload: Dict[str, Any],
    frame: DecisionFrame,
) -> None:
    """按本轮工具声明拒绝未知字段与缺失的必填字段。

    工具服务商不一定替调用方执行 JSON Schema 校验，因此不能依赖 ``required``
    或 ``additionalProperties`` 自动生效。若字段名发生漂移，必须在这里直接指出
    未知字段或缺失字段，不能等动作头把它误报成「没有目标消息」。

    :param action: 已确认属于封闭动作集的工具名。
    :param payload: 已解析的工具参数对象。
    :param frame: 本回合固定快照，用于生成同源工具声明。
    :raises IllegalActionError: 动作不在本轮动作集、出现未知字段或缺少必填字段。
    """
    if action not in frame.available_actions:
        raise IllegalActionError(
            f'动作 {action} 不在本回合可用动作 {sorted(frame.available_actions)} 中'
        )
    parameters = _tool_for(action, frame)['function']['parameters']
    allowed = frozenset(parameters['properties'])
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise IllegalActionError(
            f'工具 {action} 收到未知字段：{", ".join(unknown)}'
        )
    missing = [field for field in parameters['required'] if field not in payload]
    if missing:
        raise IllegalActionError(
            f'工具 {action} 缺少必填字段：{", ".join(missing)}'
        )


def _target_id(raw: Any) -> tuple[int, ...]:
    """把单个 target 参数规范化为内部目标消息元组。

    工具协议只允许选择一条目标消息，因此数组属于形状错误。声明里消息编号是
    字符串（见 :func:`_message_id_property`），整数同样接受：部分服务会把
    枚举值按原始数字类型回传。取值范围仍由动作头的帧校验严格限制。

    :param raw: 工具参数里的 target 原值。
    :return: 消息编号元组；未提供时为空元组。
    :raises IllegalActionError: 取值不是可转成整数的单个标量。
    """
    if raw is None:
        return ()
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise IllegalActionError(f'target 必须是单个消息编号，收到 {raw!r}')
    try:
        return (int(raw),)
    except ValueError as exc:
        raise IllegalActionError(f'target 必须是单个消息编号，收到 {raw!r}') from exc


def _optional_int(raw: Any, field: str) -> int | None:
    """把可选整数字段规范化；缺省与空串都按未提供处理。

    :param raw: 工具参数原值。
    :param field: 字段名，用于错误消息。
    :return: 整数或 ``None``。
    :raises IllegalActionError: 取值不是可转成整数的标量。
    """
    if raw is None or raw == '':
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise IllegalActionError(f'{field} 必须是消息编号，收到 {raw!r}')
    try:
        return int(raw)
    except ValueError as exc:
        raise IllegalActionError(f'{field} 必须是消息编号，收到 {raw!r}') from exc


def _reason_codes(raw: Any) -> tuple[str, ...]:
    """把 reasons 参数规范化为字符串元组；分域校验交给动作头自检。

    :param raw: 工具参数里的 reasons 原值。
    :return: 理由码元组；未提供时为空元组。
    :raises IllegalActionError: 取值不是字符串。
    """
    if raw is None:
        return ()
    values: Sequence[Any] = raw if isinstance(raw, list) else [raw]
    codes: List[str] = []
    for value in values:
        if not isinstance(value, str):
            raise IllegalActionError(f'reasons 必须是字符串，收到 {value!r}')
        code = value.strip()
        if code:
            codes.append(code)
    return tuple(codes)


def _length(raw: Any) -> ReplyLength | None:
    """把 length 参数规范化；未知取值交由动作头自检拒绝。

    :param raw: 工具参数里的 length 原值。
    :return: 篇幅枚举值或 ``None``。
    :raises IllegalActionError: 取值不是字符串。
    """
    if raw is None or raw == '':
        return None
    if not isinstance(raw, str):
        raise IllegalActionError(f'length 必须是字符串，收到 {raw!r}')
    return cast(ReplyLength, raw.strip())


def _optional_text(raw: Any) -> str | None:
    """把可选文本字段规范化：空白按未提供处理。

    :param raw: 工具参数原值。
    :return: 去空白后的文本；为空时返回 ``None``。
    :raises IllegalActionError: 取值不是字符串。
    """
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise IllegalActionError(f'字段必须是字符串，收到 {raw!r}')
    text = raw.strip()
    return text or None
