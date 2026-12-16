"""定义四份 TOML 对应的 Pydantic 配置模型和运行时组合视图。

持久化层由 providers/models/bot/features 四份 TOML 组成；加载器会把它们
组合为本文件末尾的 Config 运行时视图，业务服务不需要知道磁盘布局。

启动时一次性校验，字段缺失/类型错在进入任何业务逻辑之前就报错。
每个字段在 TOML 中的写入模板由两个写入器各自维护——Electron 主进程的
``electron/main/config.ts`` 与管理面板的 ``settings_webui``（由 ``settings_schema.json``
驱动）；两者与本模块的字段集合是否仍然一致，由 ``scripts/check/config_parity.py``
守着。本模块只负责类型、范围、
字段关系和废弃字段校验。
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Literal, Tuple

import re

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator


# 配置格式版本的唯一定义处。loader 从这里导入，不再各写一份——两处必须始终
# 相等却分开写，改一个漏一个不会报错，只会让校验口径和写入口径悄悄分家。
CONFIG_VERSION = '1.7.0'


class InnerConfig(BaseModel):
    """表示一份配置文件的版本信息。

    :ivar version: 当前配置格式版本，取值恒为 :data:`CONFIG_VERSION`。
    """

    # 1.1.0 起 model_tasks 从「一个任务一个模型名」改成候选列表 + 轮询策略。
    # 1.2.0 移除日程时刻表遗留字段，它们已被活动时间线取代。
    # 1.3.0 新增 [emoji] 与 [emoji.cleanup] 两段表情包库管理配置。
    # 1.4.0 新增 conversation.private_facts_in_group，控制私聊来源事实能否进群聊。
    # 1.6.0 将 schedule.sleep_enabled 改为 energy_enabled，关闭时冻结精力。
    # 1.5.0 新增 [memory_feedback] 段：反馈纠错链路，15 项默认全关。
    # 1.7.0 新增 personality.regex_rules：对方那句话命中正则时给她一种接法，默认没有规则。
    #
    # [developer] 段（开发者命令通道）**有意不 bump 版本号**：它整段可选、缺失即关闭，
    # 而且 bootstrap 生成初始配置时会显式剔除它——用户文件里永远不会出现这一段，
    # 因此没有任何内容变化需要迁移。反过来，bump 了才是问题：升级器对「整段缺失」
    # 有意不自动补（见 upgrade._diff_section 的注释），于是「只新增一个段」的版本跳升
    # 拿不到任何升级路径，存量配置会在 read_versioned_toml 处直接失败、Bot 起不来。
    #
    # 旧配置有两条升级路径：无头启动由 upgrade_config_directory 就地对账字段，
    # 并在成功后把 [inner].version 补到当前值；Electron 侧仍在读取目录时按当前
    # 模板整份重写。两者以 CONFIG_VERSION 为共同契约，所以删除或重命名配置字段
    # 时必须同步修改这里与 electron/main/config.ts 并 bump 版本：Python 对账虽然
    # 能按当前模型删掉不认识的字段，版本号才是 Electron 重写路径与「这份文件已
    # 按新结构解释过」的共同判据，不 bump 会让整份重写路径不触发。
    version: Literal['1.7.0'] = CONFIG_VERSION


class BotConfig(BaseModel):
    """保存 Bot 名称、别名以及与用户的称呼和关系。

    :ivar name: 非空主名称。
    :ivar aliases: 非空、不重复且不等于主名称的别名列表。
    :ivar user_nickname: 用户希望使用的称呼，可为空。
    :ivar relationship: 关系描述，可为空。
    :raises pydantic.ValidationError: 名称或别名不满足非空、唯一性约束。
    """

    # Bot 的显示名和提示词身份名
    name: str
    # 群聊和私聊中可用于匹配 Bot 的其他称呼。
    aliases: List[str] = Field(default_factory=list)
    # Bot 对用户的称呼偏好；留空表示不在提示词中要求使用特定称呼。
    user_nickname: str = ''
    # Bot 和用户的关系：哥哥/姐姐/朋友/自定义文本，留空则不设定这层关系
    relationship: str = ''

    @model_validator(mode='after')
    def _validate_names(self) -> 'BotConfig':
        """规范化 Bot 名称与别名并验证非空和唯一性。

        :return: 当前完成校验的模型实例。
        :raises ValueError: 主名称为空，或别名为空、重复、等于主名称。
        副作用：更新当前模型中的 `name` 和 `aliases` 为去空白后的值。
        """
        self.name = self.name.strip()
        if not self.name:
            raise ValueError('bot.name 不能为空')
        normalized = [alias.strip() for alias in self.aliases]
        if any(not alias for alias in normalized):
            raise ValueError('bot.aliases 不能包含空字符串')
        if self.name in normalized:
            raise ValueError('bot.aliases 不要重复 bot.name')
        if len(set(normalized)) != len(normalized):
            raise ValueError('bot.aliases 不能包含重复别名')
        self.aliases = normalized
        return self


class GroupChatConfig(BaseModel):
    """白名单群进入主体后的回复策略；群准入仍由 QQ 适配器负责。"""

    at_mention_must_reply: StrictBool = True
    name_mention_probability: float = Field(default=1.0, ge=0.0, le=1.0)
    presence_decay_strength: float = Field(
        default=3.0,
        ge=0.0,
        le=20.0,
        description='群里说话占比越高，被叫到名字时越倾向于让别人先说',
    )
    # 群里一句一答的消耗远小于面对面长聊；同一倍率作用于全部人格增量。
    persona_weight: float = Field(default=0.05, ge=0.0, le=1.0)
    reply_window_minutes: int = Field(default=10, ge=1)
    max_replies_in_window: int = Field(default=3, ge=0)
    # 是否允许 Bot 给别人的消息贴 QQ 表情回应（react 动作）。
    #
    # 默认开启：语义反应名到 QQ 表情编号的映射（napcat/segments.py 的
    # REACTION_EMOJI_IDS）左列逐字取自 QQ 自己的表情名，已按协议端表情编号表逐条
    # 核对，「名字对了编号错了」这类不报错的错已经排除。剩余未知只有「某个编号是否
    # 被 set_msg_emoji_like 接受」，而那条路失败是响亮的（协议端报错并落日志）。
    #
    # 不额外给表情回应设频率预算：Bot 要能贴表情，先得拿到这一轮候选机会，而那已经
    # 受门控与 max_replies_in_window 约束；再加一个互相牵制的窗口常量只会让行为
    # 更难推理。
    reactions_enabled: bool = True
    # 是否允许 Bot 戳一戳群里的某个人（poke 动作）。
    #
    # 与表情回应分开且默认关闭：表情回应无推送，戳一戳会给对方推送提醒，
    # 扰动量级完全不同。合成一个开关就没法只开安静的那个。
    pokes_enabled: bool = False
    # 是否允许 Bot 主动发起一个不回应任何人的话题（speak 动作）。
    #
    # 它与 reply 的区别只在有没有目标：reply 是回应某条消息，speak 是 Bot 自己想说点
    # 什么。不需要独立的触发机制：扩展触发口径（frequency / reply_necessity）
    # 本来就会在「群里热闹但没人理 Bot」时给出候选，speak 只是让那个候选里多一个
    # 选项，因此它天然受同一条频率闸门约束，不会另外增加 Bot 开口的次数。
    self_started_topics: bool = True
    # 群里每积累这么多条新消息，就在后台重算一次场景画像（在聊什么、什么气氛）。
    #
    # 观察跑在对话之外，不占 Bot 开口前的等待；这个数只决定画像有多新。给 0 关闭观察，
    # 系统提示词里就没有场景块，行为与引入观察 Agent 之前一致。
    #
    # 不再给它配第二个「最小间隔」常量：条数本身已经是节流器——消息来得慢就自然
    # 算得少，来得快才算得勤，这正是我们想要的。
    scene_refresh_messages: int = Field(default=15, ge=0)


class ConversationAgentConfig(BaseModel):
    """Conversation 行动核心的灰度开关、触发口径与测试流清单。

    mode 为四段灰度：off 保留旧管线；shadow 对 DELIBERATE 候选调用
    Conversation Agent 只记录决策、不改可见行为；selected_streams 只对
    清单内的 stream 启用真实决策；enabled 把全部真实候选交给 Agent。

    trigger_mode 决定无点名/无 @ 的普通群消息何时进入 DELIBERATE：
    ``signal`` 沿用原口径，无信号直接 DROP；``frequency`` 按发言频率预算
    攒够候选消息后给一次 DELIBERATE；``reply_necessity`` 按回复必要性
    评分是否达到阈值决定，内容信号为主、积压压力为辅。
    ``frequency_talk_value`` 同时为 reply_necessity 提供压力归一化的
    消息条数尺度。两种扩展模式都不会让纯沉默自动触发，也不会绕过休眠、
    频率硬上限等确定性边界。

    ``max_cognitive_rounds`` 控制 ReAct 回环：一个回合内 Bot 最多可以先做几次
    认知动作（recall / inspect）再给出终局动作。每一次都是一次完整的模型
    往返，直接加在首字延迟上，因此上界很小；置 0 即关闭回环、退回单轮，
    与引入 ReAct 之前的行为逐字相同，是零风险回退开关。
    """

    mode: Literal['off', 'shadow', 'selected_streams', 'enabled'] = 'off'
    selected_streams: List[str] = Field(default_factory=list)
    trigger_mode: Literal['signal', 'frequency', 'reply_necessity'] = 'signal'
    frequency_talk_value: float = Field(default=0.6, gt=0.0, le=1.0)
    reply_necessity_threshold: int = Field(default=80, ge=0, le=100)
    max_cognitive_rounds: int = Field(default=2, ge=0, le=4)
    # 决策与表达是否分成两次模型调用：第一次只出动作头，第二次才写正文。
    #
    # 代价是发言动作多一次往返，首字延迟明显上升；换来的是两级各配各的模型，
    # 决策那一级换快模型才是压延迟的正路（model_tasks.planner，留空继承 chat）。
    # 两处抵消了一部分代价：决策流在动作头解析完就断，决策模型不会把正文生成完；
    # 表达选择挪到了回复生成那一侧，Bot 选择 silent 时那次模型调用根本不会发生。
    # silent / wait / react / poke 都在决策那一次就结束，不付第二次往返。
    split_replyer: bool = True
    # 决策层是否改用工具调用表达动作，而不是 XML 动作头。动作枚举、目标取值与
    # 理由码分域改由函数签名承载，模型侧的格式自由度更小、illegal_action 更少；
    # 代价是候选模型必须支持 function calling。依赖 split_replyer：工具调用只
    # 产出决策，正文必须由回复生成那一级写。默认开启。
    tool_calling: bool = True
    # 对方发完最后一条消息后安静多久才开始回复，单位为秒，取值 0～10。
    #
    # QQ 里图片、视频常与「@她 看这个」分两条发，间隔一秒左右；等发送者停一下再开始，
    # 连发的几条合成一批一起回。每次回复因此最多推迟这么久；桌面端不等。
    # 0 表示消息一到就开始回复，老配置缺这一项时按 0 处理，行为与引入前一致。
    reply_quiet_seconds: float = Field(default=0.0, ge=0.0, le=10.0)
    # 回复生成期间同一个人补发了文字、图片、视频或聊天记录时，这一轮回复作废、与补发
    # 内容合并重来，最多重来几次，取值 0～5。只补表情包、QQ 表情、戳一戳或只 @ 她不算。
    # 上限使对方连发时她不会一直重来、迟迟不回；0 表示从不作废。
    max_reply_restarts: int = Field(default=1, ge=0, le=5)
    # 群聊按场面回复：一批取出缓冲区里所有人的待回消息，而不是按人逐个回；她准备或写
    # 回复途中进来任何人的新内容（私聊即对方），立即停下合并重来，受 max_reply_restarts
    # 约束。静默等待与投递前复核随之对群里任何人生效。只对由 Conversation Agent 真实决策
    # 的会话生效（mode 为 enabled，或 selected_streams 清单内）；旧管线与 shadow 保持按人
    # 取批。关闭后回到按人取批、只认同一个人补发的行为。
    scene_batching: bool = True


class TypingNudgeConfig(BaseModel):
    """久等之后看见对方打字时的可选跟进决策开关与阈值。

    只在私聊生效：协议端只为私聊推送输入状态，群聊中持续关注某个成员的输入状态并不合适。
    时间与输入状态只负责创建机会，Conversation Agent 仍会结合历史在 ``reply``
    与 ``silent`` 之间选择，因此不会把所有达到阈值的会话都变成追问。
    """

    # 是否允许据输入状态催促；关闭后输入状态通知只被记录后丢弃。
    enabled: bool = True
    # Bot 上次发言后对方至少静默这么久才考虑催，单位为分钟。取值需大于 0。
    peer_silence_minutes: float = Field(default=3.0, gt=0.0)
    # 同一段静默里最多催几次；次数过多会从提醒演变为打扰。0 等同于关闭。
    max_per_silence: int = Field(default=2, ge=0)


class SilenceFollowUpConfig(BaseModel):
    """私聊中对方长时间未回复时的一次定时主动决策机会。

    仅 Conversation Agent 已启用或被 ``selected_streams`` 选中的私聊会创建任务；
    到达阈值后先由情景分析 Agent 观察，再由 Conversation Agent 决定是否回复。
    """

    # 是否在 Bot 正常回复后启动一次静默决策计时；关闭后不创建后台定时任务。
    enabled: bool = True
    # 对方持续不回复多久后交给行动核心判断是否追问，单位为分钟。取值需大于 0。
    peer_silence_minutes: float = Field(default=1.0, gt=0.0)


class TypingConfig(BaseModel):
    """Bot 把一段话打出来的节奏：分几条气泡、每条之间隔多久。

    模型按语义写 ``<say>``，一个 ``<say>`` 常常仍是完整的一长句；这里的参数决定
    它再被切成几条、以及每条发出前停顿多久，使多条消息呈现真人的打字节奏而不是
    脚本连发。切分与停顿共用同一套假设，因此收在同一段配置里。
    """

    # 单条气泡的目标字数：先按标点切成最小片段，再贪心合并到接近该长度为止。
    bubble_target_chars: int = Field(default=18, gt=0)
    # 一条台词最多切成几条气泡；话越长每条也越长，条数不随长度无限增长。
    max_bubbles_per_say: int = Field(default=3, ge=1)
    # 是否模拟打字停顿；关闭后多条气泡会连续发出，等同于所有延迟为 0。
    delay_enabled: bool = True
    # 中文按整字输入的秒数；拉丁字母与数字连打明显更快，因此分开计价。
    chinese_char_seconds: float = Field(default=0.28, ge=0.0)
    latin_char_seconds: float = Field(default=0.12, ge=0.0)
    # 打完到按下回车之间的固定停顿，单位为秒。
    send_gap_seconds: float = Field(default=0.4, ge=0.0)
    # 单条气泡的等待上限，单位为秒；长气泡按字数线性算会让对方干等。
    max_delay_seconds: float = Field(default=8.0, ge=0.0)
    # 挑一张表情包所需的时间，单位为秒；表情包不逐字打，不走字数公式。
    emoji_pick_seconds: float = Field(default=1.5, ge=0.0)
    follow_up: SilenceFollowUpConfig = Field(default_factory=SilenceFollowUpConfig)
    nudge: TypingNudgeConfig = Field(default_factory=TypingNudgeConfig)


class ScheduleConfig(BaseModel):
    """每日方向与精力系统的用户配置。"""

    # 关闭后冻结精力并停用精力对行为的影响；活动时间线继续运行。
    energy_enabled: bool = True
    fallback_theme: str = Field(
        default='按自己的节奏度过今天。',
        min_length=1,
        max_length=72,
    )
    generation_retry_interval_minutes: int = Field(default=10, ge=1, le=1440)

    @field_validator('fallback_theme')
    @classmethod
    def _strip_fallback_theme(cls, value: str) -> str:
        """去除备用主题首尾空白并拒绝空内容。

        :param value: 每日方向生成失败时显示的主题。
        :return: 去除首尾空白后的主题。
        :raises ValueError: 文本为空或只包含空白。
        副作用：不修改原字符串。
        """
        normalized = value.strip()
        if not normalized:
            raise ValueError('schedule.fallback_theme 不能为空')
        return normalized


# 正则规则的长度上限。正则由管理员自己填，标准库 re 没有超时，灾难性回溯只靠
# 长度上限压住；反应提示会原样进写正文的提示词，过长会挤占提示词预算。
REGEX_RULE_PATTERN_MAX_CHARS = 200
REGEX_RULE_REACTION_MAX_CHARS = 500
# 反应提示里引用命名组的写法：只认 {名字}，名字为英文字母、数字与下划线且不以
# 数字开头。不用 str.format：反应提示里的其他花括号要原样保留。
REACTION_GROUP_REFERENCE = re.compile(r'\{([A-Za-z_][A-Za-z0-9_]*)\}')


class RegexRuleConfig(BaseModel):
    """一条正则规则：对方那句话命中时，给她看一种接法。

    字段之间的校验（能否编译、长度、命名组引用）放在 :class:`PersonalityConfig`
    上逐条做，这样报错能指明是第几条。

    :ivar pattern: 用 ``re.search`` 匹配她要回的那句话的正则表达式。
    :ivar reaction: 命中后进写正文提示词的句式提示，不会直接当消息发出去；
        ``{名字}`` 换成命名组捕获到的文字，〈〉由她按当下对话现编。
    :ivar streams: 生效会话的外部 ID；留空表示所有会话都生效。
    """

    pattern: str
    reaction: str
    streams: List[str] = Field(default_factory=list)
    # 旧规则保持原先的自由决策。只有显式配置的规则才改变目标优先级。
    mode: Literal['normal', 'priority', 'force'] = 'normal'
    probability: float = Field(default=1.0, ge=0.0, le=1.0)
    cooldown_hours: float = Field(default=6.0, ge=0.0, allow_inf_nan=False)


class PersonalityConfig(BaseModel):
    """用户可以在 bot.toml 完整改写的人设与说话风格。"""

    birthday: str
    personality: str
    reply_style: str
    # 接话方式：什么时候开口、回应谁、哪些情况不接话。只进动作决策的协议段，
    # 不进写正文的那次调用；缺键时为空，由升级器补进老配置。
    engage_style: str = ''
    tone_probability: float = Field(ge=0.0, le=1.0)
    tone_variants: List[str]
    # 正则规则：她要回的那句话命中时，把一种接法放进写正文的提示词。只进写正文，
    # 决策层看不到；老配置缺这一项时等于没有规则，由升级器补进老配置。
    regex_rules: List[RegexRuleConfig] = Field(default_factory=list)

    @model_validator(mode='before')
    @classmethod
    def _reject_retired_fields(cls, value: Any) -> Any:
        """拒绝已删除的人格字段，避免旧配置被静默解释。

        :param value: Pydantic before 校验阶段的原始人格映射。
        :return: 不含废弃字段的原始值。
        :raises ValueError: 发现 `identity`、`behavior`、`attention`、`boundaries`
            或已退休的表达方式字段。
        副作用：不修改输入映射。
        """
        if not isinstance(value, dict):
            return value
        migration_errors = (
            ('identity', 'personality.identity 已改名为 personality.personality，请把内容挪过去。'),
            ('behavior', 'personality.behavior 已取消：接话方式改写在 personality.engage_style。'),
            ('attention', 'personality.attention 已取消：接话方式改写在 personality.engage_style。'),
            ('boundaries', 'personality.boundaries 已取消：边界与事实纪律现在由固定提示词资源维护，不再可配。'),
            ('expression_habits', 'personality.expression_habits 已取消：表达方式改由 expressions 表学习提供，不再可配。'),
            ('proactive_expression_habits', 'personality.proactive_expression_habits 已取消：表达方式改由 expressions 表学习提供，不再可配。'),
        )
        for field_name, message in migration_errors:
            if field_name in value:
                raise ValueError(message)
        return value

    @field_validator('birthday')
    @classmethod
    def _validate_birthday(cls, value: str) -> str:
        """校验生日为空或合法的过去日期。

        :param value: `YYYY-MM-DD` 格式的生日文本，可以为空字符串。
        :return: 原始生日文本；空值保持为空。
        :raises ValueError: 格式错误、日期不存在或日期晚于当前日期。
        副作用：读取本地当前日期，不修改模型外状态。
        """
        if not value:
            return value
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', value) is None:
            raise ValueError('personality.birthday 必须使用 YYYY-MM-DD 格式')
        try:
            birthday = date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError('personality.birthday 必须是合法日期') from exc
        if birthday > date.today():
            raise ValueError('personality.birthday 不能晚于今天')
        return value

    @field_validator('tone_variants')
    @classmethod
    def _validate_text_lists(cls, value: List[str]) -> List[str]:
        """规范化人格文本列表并拒绝空条目。

        :param value: 临时语调列表。
        :return: 每项去除首尾空白后的新列表。
        :raises ValueError: 任一条目为空或只包含空白。
        副作用：不修改输入列表。
        """
        normalized = [variant.strip() for variant in value]
        if any(not variant for variant in normalized):
            raise ValueError('personality 的文本列表不能包含空字符串')
        return normalized

    @model_validator(mode='after')
    def _validate_regex_rules(self) -> 'PersonalityConfig':
        """逐条校验正则规则，并规范化反应提示与生效会话。

        加载与 WebUI 保存都经过这里，报错写明第几条、什么问题：WebUI 保存失败时
        页面直接显示这段文字。正则本身不去空白，空白在正则里是有意义的字符。

        :return: 当前完成校验的模型实例。
        :raises ValueError: 正则为空、超长或无法编译；反应提示为空、超长或引用了
            正则里没有的命名组；生效会话含空字符串。
        副作用：把每条规则的 ``reaction`` 与 ``streams`` 条目去除首尾空白。
        """
        for index, rule in enumerate(self.regex_rules):
            label = f'personality.regex_rules 第 {index + 1} 条'
            if not rule.pattern.strip():
                raise ValueError(f'{label}的 pattern 不能为空')
            if len(rule.pattern) > REGEX_RULE_PATTERN_MAX_CHARS:
                raise ValueError(
                    f'{label}的 pattern 有 {len(rule.pattern)} 个字符，'
                    f'不能超过 {REGEX_RULE_PATTERN_MAX_CHARS} 个'
                )
            try:
                compiled = re.compile(rule.pattern)
            except (OverflowError, re.error) as exc:
                raise ValueError(f'{label}的 pattern 无法编译：{exc}') from exc
            rule.reaction = rule.reaction.strip()
            if not rule.reaction:
                raise ValueError(f'{label}的 reaction 不能为空')
            if len(rule.reaction) > REGEX_RULE_REACTION_MAX_CHARS:
                raise ValueError(
                    f'{label}的 reaction 有 {len(rule.reaction)} 个字符，'
                    f'不能超过 {REGEX_RULE_REACTION_MAX_CHARS} 个'
                )
            unknown = sorted(
                set(REACTION_GROUP_REFERENCE.findall(rule.reaction)) - set(compiled.groupindex)
            )
            if unknown:
                raise ValueError(
                    f'{label}的 reaction 引用了 pattern 里没有的命名组：'
                    + '、'.join(f'{{{name}}}' for name in unknown)
                )
            rule.streams = [stream.strip() for stream in rule.streams]
            if any(not stream for stream in rule.streams):
                raise ValueError(f'{label}的 streams 不能包含空字符串')
        return self


class ConversationConfig(BaseModel):
    """对话窗口、摘要节奏和记忆召回数量。"""

    working_memory_messages: int = Field(default=40, ge=8, le=200)
    summarize_trigger_messages: int = Field(default=48, ge=12, le=500)
    summarize_batch_messages: int = Field(default=16, ge=4, le=200)
    session_gap_minutes: int = Field(default=30, ge=1, le=1440)
    fact_recall_limit: int = Field(default=6, ge=0, le=50)
    recalled_episode_limit: int = Field(default=2, ge=0, le=20)
    recent_episode_limit: int = Field(default=2, ge=0, le=20)
    episode_context_limit: int = Field(default=3, ge=0, le=30)
    # 事实抽取的节奏，口径与 summarize_* 完全一致：累计到触发阈值就取最旧的一批
    # 交给抽取任务。默认比摘要更密（32/12），因为事实的时效性比情节摘要强——
    # 一条「他下周要考试」隔两小时才入库就已经错过了可用的窗口。
    fact_extract_trigger_messages: int = Field(default=32, ge=8, le=500)
    fact_extract_batch_messages: int = Field(default=12, ge=4, le=200)
    # 私聊（含桌面端）听到的事实能否出现在群聊提示词里。事实的可见范围默认
    # 由它被听见的场合决定：关着时私聊来源被挡下，打开是显式放宽。
    private_facts_in_group: bool = Field(default=False)

    @model_validator(mode='after')
    def _validate_summary_window(self) -> 'ConversationConfig':
        """确保摘要批次、触发阈值和工作记忆窗口之间存在可用余量。

        :return: 当前完成校验的对话配置。
        :raises ValueError: 批次不小于触发阈值，或触发后剩余窗口超出工作记忆容量。
        副作用：不修改配置字段。
        """
        if self.summarize_batch_messages >= self.summarize_trigger_messages:
            raise ValueError('summarize_batch_messages 必须小于 summarize_trigger_messages')
        if self.fact_extract_batch_messages >= self.fact_extract_trigger_messages:
            raise ValueError(
                'fact_extract_batch_messages 必须小于 fact_extract_trigger_messages'
            )
        remaining = self.summarize_trigger_messages - self.summarize_batch_messages
        if remaining > self.working_memory_messages:
            raise ValueError(
                'summarize_trigger_messages - summarize_batch_messages '
                '不能大于 working_memory_messages'
            )
        return self


class EmojiCleanupConfig(BaseModel):
    """表情包库孤儿文件清理任务的节奏与保留期。

    孤儿文件是「目录里有文件、emoji 表里毫无记录」的内容：启动校验只查
    「库→文件」方向时它完全不可见，会无限期占着磁盘。本配置只控制后台清理
    任务的检查节奏与保留期，不参与任何一次性的存量清理。
    """

    # 是否定期清理孤儿文件；关闭后孤儿文件只会被巡检报告，不会被删除。
    enabled: bool = True
    # 两次孤儿清理检查之间的最小间隔，单位为小时；必须大于 0。
    check_interval_hours: float = Field(default=6.0, gt=0.0)
    # 孤儿文件至少保留多少天才会被清理，单位为天；必须大于等于 0，0 表示
    # 下次检查时立即清理。
    orphan_retention_days: int = Field(default=30, ge=0)


class EmojiConfig(BaseModel):
    """表情包库的容量、收集与淘汰参数。

    淘汰在后台维护任务里执行，不进入收表情的入站热路径；淘汰顺序是
    ``(use_count 升序, last_used_at 升序)``——最少用、且最久没用的先走，
    一条确定性 SQL，可解释、可回放，不调用模型。
    """

    # 可发送表情的最大条数；0 表示不限。超过后由后台维护任务按淘汰顺序
    # 收回到该值为止。默认 1000：真机实测每张平均约 325 KB，1000 张对应
    # 约 320 MB 磁盘占用，是「够 Bot 挑」与「不吃满磁盘」之间的取值。
    max_count: int = Field(default=1000, ge=0)
    # 库满后是否自动淘汰最冷的条目；关闭时只记录超限告警，不删除任何记录。
    auto_evict: bool = True
    # 两次库容量检查之间的最小间隔，单位为分钟；必须大于 0。
    check_interval_minutes: int = Field(default=5, ge=1)
    # 收集时的单文件大小上限，单位为 MB；0 表示不限。
    max_file_size_mb: float = Field(default=5.0, ge=0.0)
    # 入库前是否调用视觉模型审查内容；关闭时零模型调用，开启但视觉模型
    # 不可用时拒绝入库并告警，不静默放行。
    content_filtration: bool = False
    # 是否从聊天里自动收集表情包；关闭后入站图片只识别不入库。
    collect_enabled: bool = True
    # 孤儿文件清理任务的独立节奏配置。
    cleanup: EmojiCleanupConfig = Field(default_factory=EmojiCleanupConfig)


class DesktopPetConfig(BaseModel):
    """桌宠外壳的总开关：桌面窗口、前台感知与桌面主动搭话的入口。

    **实验性功能，默认关闭，开启后可能遇到未知问题。** 它串联 Electron 外壳、
    前台感知与桌面主动搭话三层，是当前最容易出问题的一块。

    关闭时 Electron 不创建桌宠窗口、不采集前台窗口与键鼠活动，只保留托盘
    与 Python 后端（QQ 适配器与 WebUI 不受影响）；Python 侧的桌面主动搭话
    因唯一出口消失而一并停用。开关在启动时读取，改动需重启应用生效。
    """

    # 是否启用桌宠外壳。默认关闭：它是实验性功能，而且纯后端部署不该为不存在的
    # 窗口跑感知。
    enabled: bool = False


class GenerationTaskConfig(BaseModel):
    """单类模型调用的采样参数；max_tokens=0 表示交给厂商决定。"""

    temperature: float = Field(default=0.85, ge=0.0, le=2.0)
    max_tokens: int = Field(default=0, ge=0, le=1_000_000)

    @model_validator(mode='before')
    @classmethod
    def _reject_thinking(cls, value: Any) -> Any:
        """拒绝已从任务级配置移除的 `thinking` 字段。

        :param value: 原始 generation 配置映射。
        :return: 未含废弃字段的原始值。
        :raises ValueError: 显式提供 `thinking` 字段。
        副作用：不修改输入映射。
        """
        if isinstance(value, dict) and 'thinking' in value:
            raise ValueError(
                'generation.<任务>.thinking 已经取消。思考模式现在是模型属性：'
                '请在 models.toml 里为该任务注册一个 extra_body 关掉思考的模型条目，'
                '再把 model_tasks.<任务>.model_list 指向它。'
            )
        return value

    @property
    def token_limit(self) -> int | None:
        """把零值最大 token 配置转换为 provider 使用的可选值。

        :return: `max_tokens` 大于零时返回原值，否则返回 `None`。
        副作用：不修改配置。
        """
        return self.max_tokens or None


class ProactiveGenerationTaskConfig(GenerationTaskConfig):
    """主动搭话的采样参数和总开关；关闭时不生成桌面主动发言，Electron 也不装键鼠钩子（钩子要重启后端才跟着变）。"""

    enabled: bool = True


class GenerationConfig(BaseModel):
    """按任务拆分参数，避免改视觉模型时意外改变普通聊天。

    这里的任务集合与 ``ModelTaskConfig`` 里需要采样参数的那些一一对应；tts 与
    embedding 不在其中，它们没有温度与输出上限可言。WebUI 的任务清单从本类的
    字段派生，新增一档参数只改这里即可。
    """

    chat: GenerationTaskConfig = Field(default_factory=GenerationTaskConfig)
    # 决策层与表达层各自一档。默认与 chat 一致，因此拆分本身不改变任何现有行为；
    # 决策不产出正文，温度对「像不像人」没有贡献，想让动作选择更稳可以单独调低。
    planner: GenerationTaskConfig = Field(default_factory=GenerationTaskConfig)
    replyer: GenerationTaskConfig = Field(default_factory=GenerationTaskConfig)
    # 情景分析要的是稳定概括而不是发挥，默认沿用摘要那一档的低温度——这也正是
    # 它此前借用摘要配置时的实际取值，单开槽不改变任何现有行为。
    scene: GenerationTaskConfig = Field(
        default_factory=lambda: GenerationTaskConfig(temperature=0.3, max_tokens=0)
    )
    proactive: ProactiveGenerationTaskConfig = Field(
        default_factory=lambda: ProactiveGenerationTaskConfig(temperature=0.9, max_tokens=200)
    )
    summary: GenerationTaskConfig = Field(
        default_factory=lambda: GenerationTaskConfig(temperature=0.3, max_tokens=0)
    )
    schedule: GenerationTaskConfig = Field(
        default_factory=lambda: GenerationTaskConfig(
            temperature=0.95,
            max_tokens=4096,
        )
    )
    expression: GenerationTaskConfig = Field(
        default_factory=lambda: GenerationTaskConfig(
            temperature=0.1,
            max_tokens=4096,
        )
    )
    vision: GenerationTaskConfig = Field(
        default_factory=lambda: GenerationTaskConfig(temperature=0.3, max_tokens=120)
    )
    # 视频理解要的是如实转述而不是发挥，取与视觉描述同档的低温度；输出上限
    # 交给厂商（0 表示请求里不带）：推理模型的 max_tokens 是否计入思考 token
    # 未核，设值可能截断描述，长度由提示词约束。
    video: GenerationTaskConfig = Field(
        default_factory=lambda: GenerationTaskConfig(temperature=0.3, max_tokens=0)
    )
    # 记忆抽取要的是稳定的结构化输出，温度取全局最低一档；上限给足是因为一批
    # 消息可能同时产出多条事实，截断会让 JSON 直接不可解析而整批丢弃。
    memory: GenerationTaskConfig = Field(
        default_factory=lambda: GenerationTaskConfig(temperature=0.1, max_tokens=1024)
    )


class TtsConfig(BaseModel):
    """语音合成的功能参数。地址、密钥、协议都在它的候选模型里，不在这里。"""

    # 桌面播放与 QQ 发送独立启用，共用下面的音色和模型路由。
    enabled: bool = False
    qq_enabled: bool = False
    voice: str = ''
    format: Literal['mp3', 'wav', 'opus'] = 'mp3'
    # 陪伴场景略慢一点更自然，太快像播报
    speed: float = Field(default=0.95, ge=0.25, le=4.0)
    # 仅 volcengine 协议使用：豆包语音的集群名
    cluster: str = 'volcano_tts'


class VisionConfig(BaseModel):
    """定义视觉功能开关和截图范围。

    :ivar enabled: 是否允许桌面屏幕视觉调用。
    :ivar chat_image_enabled: 是否允许 QQ 聊天图片视觉描述。
    :ivar chat_video_enabled: 是否允许 QQ 聊天视频全模态理解。
    :ivar chat_video_scope: 看哪些视频（`related` 跟她有关的 / `all` 全都看）。
    :ivar chat_video_max_seconds: 交给模型的视频时长上限（秒）。
    :ivar fullscreen_silent: 疑似全屏时是否静默，默认值为 `True`。
    :ivar capture_mode: 截取前台窗口或整个主屏，默认值为 `window`。
    """

    # 视觉请求可能包含屏幕中的敏感信息；服务不落盘并将图片缩放到 768px 宽，
    # 但远程 base_url 仍会接收图像内容。使用本地推理地址时，图像不会离开本机。
    enabled: bool = False
    # 聊天图片是否调用视觉模型描述；与桌面屏幕视觉独立开关。
    chat_image_enabled: bool = False
    # QQ 私聊与群聊视频是否交给全模态模型理解（画面和声音）；关闭后视频只
    # 显示为 [视频]，不影响聊天。需要在模型配置页把全模态模型分配给 video 任务。
    chat_video_enabled: bool = False
    # 看哪些视频：related 只看跟她有关的（私聊里的，以及群里 @ 她、叫她名字、
    # 回复她的消息里的；有人这样喊她时，她上下文里还没看过的视频会一起补看）；
    # all 则名单内的视频到了就看，费用随视频数量增长。
    chat_video_scope: Literal['related', 'all'] = 'related'
    # 最长看多久（秒，10–1200）：超过这个时长的视频不交给模型，她只知道有个
    # 多长的视频没看。上限取 1200 是因为约 600 token/s 时 20 分钟约 72 万 token，
    # 仍在全模态模型约 99 万上下文之内。
    chat_video_max_seconds: int = Field(default=180, ge=10, le=1200)
    # 疑似全屏时保持静默，避免直播或录屏场景输出桌宠声音。
    fullscreen_silent: bool = True
    # 截图范围：window 仅捕获前台窗口（默认）；screen 捕获整个主屏，包含当时可见的
    # 桌面、任务栏和其他窗口。整屏模式会扩大上传范围，使用远程模型时应明确评估隐私边界。
    capture_mode: Literal['window', 'screen'] = 'window'

    @property
    def ready(self) -> bool:
        """返回视觉功能是否已启用。

        :return: `enabled` 的布尔值。
        副作用：不读取截图或模型连接状态。
        """
        return self.enabled


class PerceptionConfig(BaseModel):
    """屏幕情境获准出现的出口；群聊在配置形状上永久排除。"""

    surfaces: List[Literal['desktop', 'direct']] = Field(
        default_factory=lambda: ['desktop']
    )

    @field_validator('surfaces', mode='before')
    @classmethod
    def _validate_surfaces(cls, value: object) -> object:
        """校验屏幕情境允许出现的会话表面。

        :param value: 原始 surfaces 配置，必须为列表。
        :return: 原始合法列表，供 Pydantic 继续转换。
        :raises ValueError: 值不是列表、含未知表面或尝试启用群聊。
        副作用：不修改输入列表。
        """
        if not isinstance(value, list):
            raise ValueError('perception.surfaces 必须是列表，可填 desktop 或 direct')
        invalid = [item for item in value if item not in ('desktop', 'direct')]
        if 'group' in invalid:
            raise ValueError(
                '群聊不能启用屏幕情境：群消息会被多人看见，屏幕内容一旦发出无法撤回'
            )
        if invalid:
            raise ValueError(
                f'perception.surfaces 只能填写 desktop 或 direct，收到：{invalid}'
            )
        return value


class VectorConfig(BaseModel):
    """定义向量混合召回功能的开关。

    :ivar enabled: 是否启用向量召回；具体 embedding 模型由任务路由配置。
    """

    # 向量混合召回。schema 默认关（配置缺该键时的兜底），模板种子里是开的
    # 用哪个 embedding 模型由 model_tasks.embedding 决定，不在这里重复。
    enabled: bool = False


class MemoryFeedbackConfig(BaseModel):
    """反馈纠错链路的开关与节拍。

    整条链路默认关闭，开启是显式动作；关闭时对 facts 及相关表零写入。
    锚点是「这条记忆真的进了提示词」，纠正信号先过关键词预筛再调模型判定，
    判定成立按事实账本的 superseded_by 应用纠正。
    """

    # 总开关；关闭时整条链路零写入
    enabled: bool = False
    # 从记忆进提示词起算的反馈观察窗口（小时）
    window_hours: float = Field(default=12.0, gt=0)
    # 纠错轮询间隔（分钟）
    check_interval_minutes: int = Field(default=30, ge=1)
    # 每轮最多处理的待观察项
    batch_size: int = Field(default=20, ge=1)
    # 自动应用取代的最低置信度
    auto_apply_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    # 每个待观察项最多读取的窗口内用户消息数
    max_feedback_messages: int = Field(default=30, ge=1)
    # 关键词预筛开关；关闭会显著增加模型调用
    prefilter_enabled: bool = True
    # 是否给受影响事实写「已被纠正」标记
    mark_enabled: bool = True
    # 是否把带标记的事实硬过滤出召回
    hard_filter_enabled: bool = True
    # 纠错后是否把相关人物画像置脏
    profile_refresh_enabled: bool = True
    # 画像脏时读取是否强制刷新而非复用旧快照
    profile_force_refresh_on_read: bool = True
    # 纠错后是否把受影响情节排进重建
    episode_rebuild_enabled: bool = True
    # 情节待重建期间是否屏蔽它的召回
    episode_query_block_enabled: bool = True
    # 二阶段一致性协调任务的轮询间隔（分钟）
    reconcile_interval_minutes: int = Field(default=5, ge=1)
    # 协调任务每轮的批大小
    reconcile_batch_size: int = Field(default=20, ge=1)


class LogConfig(BaseModel):
    """日志等级、落盘与控制台样式。"""

    # 全局兜底等级
    level: str = 'INFO'
    # 终端和文件各自的等级，留空跟随 level
    console_level: str = ''
    file_level: str = ''
    # 控制台等级列：lite 只体现在时间戳颜色上，compact 显示单字母，full 显示全称
    level_style: Literal['lite', 'compact', 'full'] = 'lite'
    # 着色范围：none 不着色，title 只染时间戳与模块名，full 连正文一起染
    color_scope: Literal['none', 'title', 'full'] = 'full'
    date_format: str = '%m-%d %H:%M:%S'
    # 关掉则只剩控制台和 WebUI 推流
    to_file: bool = True
    # 单个日志文件上限，超过就换新文件
    file_max_bytes: int = Field(default=5 * 1024 * 1024, ge=64 * 1024)
    # 最多保留几个文件，超出的从最旧的删起
    max_files: int = Field(default=30, ge=1, le=1000)
    # 超过这些天的文件直接清掉，0 表示只按数量
    cleanup_days: int = Field(default=14, ge=0, le=3650)
    # 按库名压噪音，没列出的库跟随 level
    library_levels: Dict[str, str] = Field(
        default_factory=lambda: {'httpx': 'WARNING', 'httpcore': 'WARNING', 'PIL': 'WARNING'}
    )
    # 完全不要的库，一行都不输出
    suppress_libraries: List[str] = Field(default_factory=lambda: ['urllib3'])
    # 模型调用失败时，把实际发出的请求体存进 logs/llm_request/（密钥已隐去）
    request_snapshots: bool = True
    max_snapshot_files: int = Field(default=50, ge=1, le=1000)
    # 每次模型调用（成功也算）按任务分目录存进 logs/prompt/<任务>/，密钥已隐去。
    # 多级 Agent 下同一回合会有多次调用，只看控制台无法还原是哪一级的问题。
    prompt_records: bool = True
    # 每个任务子目录保留的记录份数；按任务分别计数，高频任务不挤掉低频任务
    max_prompt_records_per_task: int = Field(default=200, ge=1, le=5000)
    # 事件账本保留上限
    event_retention_count: int = Field(default=20_000, ge=1)
    event_retention_hours: int = Field(default=72, ge=0)


class AdvancedConfig(BaseModel):
    """保存全局高级运行参数。

    :ivar https_proxy: 可选的 HTTP(S) 代理地址，默认值为空字符串。
    :ivar force_compatibility: 应急跳过插件与 MCP 协议版本区间校验，默认关闭。
    """

    # 全局 HTTP(S) 代理，例如 http://127.0.0.1:7890
    https_proxy: str = ''
    # 仅用于应急；每个被放行的插件或服务都会在控制台提示，不跳过 SDK 包版本检查。
    force_compatibility: bool = False


class DeveloperConfig(BaseModel):
    """开发者命令通道开关；缺失配置段时保持关闭。"""

    enabled: StrictBool = False


class ApiProviderConfig(BaseModel):
    """providers.toml 中的一条可复用连接定义。"""

    name: str
    kind: str
    base_url: str = ''
    api_key: str = ''
    auth_type: Literal['bearer', 'header', 'query', 'none'] = 'bearer'
    auth_name: str = ''
    # openai = OpenAI 兼容协议，支持对话、视觉、向量和 TTS 任务。
    # volcengine = 豆包语音私有协议，仅允许绑定 TTS 任务。
    client_type: Literal['openai', 'volcengine'] = 'openai'
    # 豆包语音要 App ID + Access Token 两个凭证，api_key 放 Access Token
    app_id: str = ''
    # 模型列表端点，用于 WebUI 连通性测试与模型拉取；OpenAI 兼容默认 /models
    model_list_endpoint: str = '/models'
    # 中转头等需要额外 HTTP 头的厂商在这里写键值；认证头仍由 auth_* 负责
    default_headers: Dict[str, str] = Field(default_factory=dict)
    # 中转头等需要固定查询参数的厂商在这里写键值
    default_query: Dict[str, str] = Field(default_factory=dict)
    # 单次 HTTP 连接与流式读取超时；首字阶段的内部重试仍受任务级首字超时整体截断。
    timeout_ms: int = Field(default=120_000, ge=1_000, le=3_600_000)
    # 同一连接内的重试次数；需要让重试跑满时，应调大任务级首字超时。
    max_retries: int = Field(default=2, ge=0, le=10)
    retry_interval_ms: int = Field(default=800, ge=0, le=60_000)

    @model_validator(mode='after')
    def _validate_auth(self) -> 'ApiProviderConfig':
        """根据客户端协议和鉴权类型验证厂商连接凭据。

        :return: 当前完成校验的厂商配置。
        :raises ValueError: 鉴权名称、API key 与鉴权类型组合不合法。
        副作用：规范化 `auth_name`，不发起网络请求。
        """
        if self.client_type != 'openai':
            return self
        self.auth_name = self.auth_name.strip()
        has_key = bool(self.api_key.strip())
        if self.auth_type in ('header', 'query') and not self.auth_name:
            raise ValueError(f'auth_type={self.auth_type} 时 auth_name 不能为空')
        if self.auth_type in ('bearer', 'none') and self.auth_name:
            raise ValueError(f'auth_type={self.auth_type} 时 auth_name 必须留空')
        if self.auth_type == 'none' and has_key:
            raise ValueError('auth_type=none 时 api_key 必须留空')
        if self.auth_type != 'none' and not has_key:
            raise ValueError(f'auth_type={self.auth_type} 时 api_key 不能为空')
        return self


class ProviderCatalog(BaseModel):
    """表示 providers.toml 的顶层结构。"""

    inner: InnerConfig
    api_providers: List[ApiProviderConfig]


# 分时段单价的时刻写法：24 小时制两位小时与两位分钟，不接受 24:00 与单位数小时。
_CLOCK_PATTERN = re.compile(r'^([01]\d|2[0-3]):([0-5]\d)$')
# 一天的分钟数，分时段单价把时刻换算成 [0, 1440) 内的分钟序号比较。
MINUTES_PER_DAY = 24 * 60


def parse_clock_minutes(text: str) -> int:
    """把 ``HH:MM`` 时刻换算成当天的分钟序号。

    :param text: 24 小时制时刻，如 ``"07:30"``。
    :return: 0 到 1439 的分钟序号。
    :raises ValueError: 文本不是两位小时、两位分钟的合法时刻。
    副作用：无。
    """
    match = _CLOCK_PATTERN.match(text)
    if match is None:
        raise ValueError(f'{text!r} 不是合法的 HH:MM 时刻')
    return int(match.group(1)) * 60 + int(match.group(2))


class PricePeriodConfig(BaseModel):
    """一个模型在某个时段内整组替换的单价，用于服务商的峰谷价。

    时刻按进程所在时区的本地时间解释，与作息、日程一致；区间含开始、不含结束，
    结束早于开始表示跨午夜。格式、开始等于结束与时段重叠由所属模型的校验器
    检查，这样报错能指出是哪个模型。

    :ivar start: 时段开始，``HH:MM``，包含该时刻。
    :ivar end: 时段结束，``HH:MM``，不包含该时刻。
    :ivar price_in: 该时段的输入单价，元／百万 token。
    :ivar price_out: 该时段的输出单价（含思考），元／百万 token。
    :ivar cache_price_in: 该时段缓存命中部分的输入单价；``None`` 表示与该时段的
        ``price_in`` 相同，0 表示缓存命中免费。
    """

    start: str
    end: str
    price_in: float = Field(ge=0.0)
    price_out: float = Field(ge=0.0)
    cache_price_in: float | None = Field(default=None, ge=0.0)

    def segments(self) -> List[Tuple[int, int]]:
        """把时段展开成不跨午夜的半开分钟区间。

        :return: 一到两个 ``(开始分钟, 结束分钟)``；跨午夜的时段拆成到 1440 与从 0
            开始的两段，结束为 0 的跨午夜时段只剩前一段。
        :raises ValueError: 时刻格式不合法（加载期已校验，运行期不会出现）。
        副作用：无。
        """
        start = parse_clock_minutes(self.start)
        end = parse_clock_minutes(self.end)
        if start < end:
            return [(start, end)]
        return [(start, MINUTES_PER_DAY)] + ([(0, end)] if end else [])

    def covers(self, minute_of_day: int) -> bool:
        """判断一天中的某一分钟是否落在本时段内。

        :param minute_of_day: 0 到 1439 的本地分钟序号。
        :return: 落在任一半开区间内时为 ``True``；开始时刻命中、结束时刻不命中。
        副作用：无。
        """
        return any(start <= minute_of_day < end for start, end in self.segments())


class ModelDefinitionConfig(BaseModel):
    """models.toml 中的具体模型，借助 api_provider 引用厂商连接。"""

    name: str
    model_identifier: str = ''
    api_provider: str
    extra_body: Dict[str, Any] = Field(default_factory=dict)
    # 模型请求使用的接口协议：
    # - openai：OpenAI 兼容，按任务使用 /chat/completions、/embeddings 或 /audio/speech；
    #   重排任务沿用这个取值，走通用重排协议（/rerank，见 llm_models/rerank.py）；
    # - responses：OpenAI Responses（/responses），仅用于对话类任务；
    # - dashscope_multimodal、ark_multimodal：百炼、方舟多模态向量，仅用于向量任务。
    # 任务与协议的合法组合由 loader 在加载期校验。
    api_format: Literal['openai', 'responses', 'dashscope_multimodal', 'ark_multimodal'] = 'openai'
    reasoning_parse_mode: Literal['field', 'tag', 'none'] = 'field'
    # WebUI 模型能力标记：视觉模型才应进入 vision / 图片描述任务
    visual: bool = False
    # WebUI 模型能力标记：全模态（能同时看画面、听声音）才应进入 video 视频
    # 理解任务；只能看图的视觉模型听不到视频里的人声和配乐。
    omni: bool = False
    # 可选模型级温度与最大输出覆盖；留空时使用任务 generation 配置
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1)
    # 单价，单位元/百万 token；用于用量统计计算费用，0 表示未填写或免费。
    # price_out 按服务商口径包含思考 token。
    price_in: float = Field(default=0.0, ge=0.0)
    price_out: float = Field(default=0.0, ge=0.0)
    # 缓存命中部分的输入单价，单位元/百万 token。TOML 里不写（None）表示与 price_in
    # 相同、不打折；写 0 表示缓存命中免费。
    cache_price_in: float | None = Field(default=None, ge=0.0)
    # 按时段整组换价（峰谷价），写成 [[models.price_periods]]；空列表表示全天用基础单价。
    price_periods: List[PricePeriodConfig] = Field(default_factory=list)
    embedding_dim: int = 0

    @model_validator(mode='after')
    def _validate_price_periods(self) -> 'ModelDefinitionConfig':
        """校验分时段单价的时刻格式、空时段与时段重叠。

        三种错误都在加载期报出并带上模型名：运行期才发现只会让费用按错误单价静默
        累加，而小时汇总里存不下请求时刻，事后无法重算。

        :return: 当前完成校验的模型定义。
        :raises ValueError: 时刻不是 ``HH:MM``、开始等于结束或两个时段有重叠。
        副作用：不修改字段。
        """
        spans: List[Tuple[int, int, int]] = []
        for index, period in enumerate(self.price_periods):
            label = f'模型 {self.name} 的 price_periods 第 {index + 1} 段'
            for field_name, value in (('start', period.start), ('end', period.end)):
                try:
                    parse_clock_minutes(value)
                except ValueError as exc:
                    raise ValueError(f'{label}的 {field_name} {exc}') from exc
            if period.start == period.end:
                raise ValueError(f'{label}的开始与结束相同（{period.start}），时段长度不能为 0')
            spans.extend((index, start, end) for start, end in period.segments())
        for position, (index, start, end) in enumerate(spans):
            for other_index, other_start, other_end in spans[position + 1:]:
                if other_index != index and start < other_end and other_start < end:
                    first = self.price_periods[index]
                    second = self.price_periods[other_index]
                    raise ValueError(
                        f'模型 {self.name} 的 price_periods 第 {index + 1} 段'
                        f'（{first.start}～{first.end}）与第 {other_index + 1} 段'
                        f'（{second.start}～{second.end}）时间重叠'
                    )
        return self

    @model_validator(mode='before')
    @classmethod
    def _reject_thinking(cls, value: Any) -> Any:
        """拒绝已从模型定义移除的顶层 `thinking` 字段。

        :param value: 原始模型定义映射。
        :return: 未含废弃字段的原始值。
        :raises ValueError: 发现 `thinking` 字段。
        副作用：不修改输入映射。
        """
        if isinstance(value, dict) and 'thinking' in value:
            raise ValueError(
                'models.*.thinking 已经取消，请把厂商参数原样写入 extra_body。'
            )
        return value


class TaskRoutingConfig(BaseModel):
    """一个任务的候选模型与轮询策略。

    model_list 是这个任务可用的模型候选，彼此平级；列表顺序只在 sequential
    策略下决定尝试先后，另外两种策略下顺序不参与挑选。
    sequential = 从上往下试，失败才顶下一个；random = 每次随机起点，把流量摊到多家。
    balance = 在健康候选之间逐轮轮询，稳定地分摊请求。
    """

    model_config = ConfigDict(protected_namespaces=())

    model_list: List[str] = Field(default_factory=list)
    selection_strategy: Literal['sequential', 'random', 'balance'] = 'sequential'
    # provider 管网络读，first_token 管切换，slow 只记账。
    first_token_timeout_ms: int = Field(default=30_000, ge=1_000)
    slow_threshold_ms: int = Field(default=8_000, ge=0)

    @field_validator('model_list')
    @classmethod
    def _reject_duplicates(cls, v: List[str]) -> List[str]:
        """拒绝任务候选列表中的重复模型名。

        :param v: 模型名称列表。
        :return: 原列表对象。
        :raises ValueError: 同一个模型名出现多次。
        副作用：不修改列表。
        """
        # 重复候选会改变轮询顺序并增加无效尝试，因此在配置加载期直接拒绝。
        if len(set(v)) != len(v):
            raise ValueError(f'model_list 存在重复模型：{v}')
        return v

    @model_validator(mode='after')
    def _validate_timing(self) -> 'TaskRoutingConfig':
        """验证慢响应阈值严格早于首 token 超时。

        :return: 当前完成校验的任务路由配置。
        :raises ValueError: 慢响应阈值非零且大于等于首 token 超时。
        副作用：不修改字段。
        """
        if self.slow_threshold_ms and self.slow_threshold_ms >= self.first_token_timeout_ms:
            raise ValueError('slow_threshold_ms 必须小于 first_token_timeout_ms，或设为 0')
        return self


class ModelTaskConfig(BaseModel):
    """保存各类任务各自的模型候选和选择策略。

    `extra='forbid'` 确保拼写错误的任务段在加载期直接失败，不会意外继承 chat 配置。
    """

    # 段名写错必须在加载期报错。留空继承 chat 是合法语义，段名打错不是——
    # 没有这一条，[model_tasks.summry] 会静默变成「跟 chat 一样」。
    model_config = ConfigDict(extra='forbid')

    chat: TaskRoutingConfig = Field(default_factory=TaskRoutingConfig)
    proactive: TaskRoutingConfig = Field(default_factory=TaskRoutingConfig)
    summary: TaskRoutingConfig = Field(default_factory=TaskRoutingConfig)
    schedule: TaskRoutingConfig = Field(default_factory=TaskRoutingConfig)
    vision: TaskRoutingConfig = Field(default_factory=TaskRoutingConfig)
    # 聊天视频理解：同时看画面、听声音的全模态模型，留空即不可用（不继承 chat——
    # chat 是文本类模型，接不了视频块）。首字窗口默认 60 秒：两分钟量级的视频
    # 首字要 20–30 秒，沿用其它任务的 30 秒会在正常视频上误切。
    video: TaskRoutingConfig = Field(
        default_factory=lambda: TaskRoutingConfig(first_token_timeout_ms=60_000)
    )
    expression: TaskRoutingConfig = Field(default_factory=TaskRoutingConfig)
    # 决策与表达各自独立的槽。留空即继承 chat，因此拆分本身不要求先配模型；
    # 首字延迟主要由 planner 这一档决定，想压延迟就在这里单独指一个快模型。
    planner: TaskRoutingConfig = Field(default_factory=TaskRoutingConfig)
    replyer: TaskRoutingConfig = Field(default_factory=TaskRoutingConfig)
    # 情景分析：把一段历史概括成「此刻是什么情况」。它原来借用摘要那一档，
    # 但这件事已经从群聊后台画像扩展到私聊即时决策，在关键路径上，值得单开。
    # 因此它同时要求低延迟与判断质量：输出直接进入决策层，读错当前局面，
    # 整个回合的走向就跟着错，而它又卡在 Bot 开口之前。
    scene: TaskRoutingConfig = Field(default_factory=TaskRoutingConfig)
    # 记忆抽取：回合结束后回看一段对话，判断有没有值得长期记住的事实。
    #
    # 不在回复关键路径上，对延迟没有要求；但模型判断力不能降低——
    # 原注释写的「配便宜快的模型即可」把「不需要发挥」误当成了「不需要判断力」，
    # 已按下述理由更正：
    # - 它要判断哪条算稳定事实、这条属于谁、哪些是与人无关的知识，全是判断题；
    # - 归属判断错了的后果是永久且无人察觉的：错事实会被反复召回、进提示词、
    #   进入画像层并生成联想边（错误归属的事实会被反复召回且难以察觉）。
    # 对比回复生成——那里的错误当场可见且转瞬即逝。按错误代价排序，
    # 这一档的判断质量要求不低于回复生成，成本应从其他维度节省。
    memory: TaskRoutingConfig = Field(default_factory=TaskRoutingConfig)
    tts: TaskRoutingConfig = Field(default_factory=TaskRoutingConfig)
    embedding: TaskRoutingConfig = Field(default_factory=TaskRoutingConfig)
    # 表情包的图片与标签融合向量。留空时表情包使用 embedding 任务的标签文字向量；
    # 本任务不继承 chat，候选仅接受多模态向量协议。
    multimodal_embedding: TaskRoutingConfig = Field(default_factory=TaskRoutingConfig)
    # 重排：给回想与查知识的候选逐条打相关度分，分数不到检索调优的
    # rerank_min_score 的不返回。留空即不重排，两个动作按原有融合分排序、不设下限；
    # 不继承 chat，对话模型不提供重排接口。
    rerank: TaskRoutingConfig = Field(default_factory=TaskRoutingConfig)


class ModelCandidate(BaseModel):
    """把「模型定义 + 它引用的厂商连接」合成一条，是轮询的最小单位。

    运行时视图：由 loader 组装，不直接对应任何一段 TOML。
    """

    # 配置内部模型名，出现在日志里，方便对照 models.toml
    name: str
    # 引用的厂商名。熔断按厂商记——一个厂商故障时，其下所有模型不再尝试。
    provider: str
    kind: str = ''
    base_url: str = ''
    api_key: str = ''
    auth_type: Literal['bearer', 'header', 'query', 'none'] = 'bearer'
    auth_name: str = ''
    # 发给厂商接口的真实模型 ID
    identifier: str = ''
    extra_body: Dict[str, Any] = Field(default_factory=dict)
    # 模型请求使用的接口协议，取值与语义同 ModelDefinitionConfig.api_format。
    api_format: Literal['openai', 'responses', 'dashscope_multimodal', 'ark_multimodal'] = 'openai'
    reasoning_parse_mode: Literal['field', 'tag', 'none'] = 'field'
    visual: bool = False
    omni: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    default_headers: Dict[str, Any] = Field(default_factory=dict)
    default_query: Dict[str, Any] = Field(default_factory=dict)
    client_type: Literal['openai', 'volcengine'] = 'openai'
    app_id: str = ''
    embedding_dim: int = 0
    # 计费单价随候选交给路由层，语义同 ModelDefinitionConfig 的同名字段。路由在每次
    # 尝试落账时按当时的单价算好费用；配置重载后新请求用新单价，已落账的不变。
    price_in: float = 0.0
    price_out: float = 0.0
    cache_price_in: float | None = None
    price_periods: List[PricePeriodConfig] = Field(default_factory=list)
    timeout_ms: int = Field(default=120_000, ge=1_000, le=3_600_000)
    max_retries: int = Field(default=0, ge=0, le=10)
    retry_interval_ms: int = Field(default=0, ge=0, le=60_000)


class TaskRouting(BaseModel):
    """一个任务解析完成后的候选序列。candidates 为空表示这个任务没有模型。"""

    task: str
    candidates: List[ModelCandidate] = Field(default_factory=list)
    strategy: Literal['sequential', 'random', 'balance'] = 'sequential'
    first_token_timeout_ms: int = Field(default=30_000, ge=1_000)
    slow_threshold_ms: int = Field(default=8_000, ge=0)

    @model_validator(mode='after')
    def _validate_timing(self) -> 'TaskRouting':
        """验证运行时路由的慢响应阈值和首 token 超时关系。

        :return: 当前完成校验的运行时路由。
        :raises ValueError: 慢响应阈值非零且不小于首 token 超时。
        副作用：不修改路由字段。
        """
        if self.slow_threshold_ms and self.slow_threshold_ms >= self.first_token_timeout_ms:
            raise ValueError('slow_threshold_ms 必须小于 first_token_timeout_ms，或设为 0')
        return self

    @property
    def ready(self) -> bool:
        """判断该任务是否至少有一个可用模型候选。

        :return: `candidates` 非空时返回 `True`。
        副作用：不修改候选列表。
        """
        return bool(self.candidates)


class RoutingConfig(BaseModel):
    """各类任务各自的候选序列。业务侧只跟这里打交道，不再关心厂商怎么配。"""

    chat: TaskRouting = Field(default_factory=lambda: TaskRouting(task='chat'))
    proactive: TaskRouting = Field(default_factory=lambda: TaskRouting(task='proactive'))
    summary: TaskRouting = Field(default_factory=lambda: TaskRouting(task='summary'))
    schedule: TaskRouting = Field(default_factory=lambda: TaskRouting(task='schedule'))
    vision: TaskRouting = Field(default_factory=lambda: TaskRouting(task='vision'))
    video: TaskRouting = Field(default_factory=lambda: TaskRouting(task='video'))
    expression: TaskRouting = Field(default_factory=lambda: TaskRouting(task='expression'))
    planner: TaskRouting = Field(default_factory=lambda: TaskRouting(task='planner'))
    replyer: TaskRouting = Field(default_factory=lambda: TaskRouting(task='replyer'))
    scene: TaskRouting = Field(default_factory=lambda: TaskRouting(task='scene'))
    memory: TaskRouting = Field(default_factory=lambda: TaskRouting(task='memory'))
    tts: TaskRouting = Field(default_factory=lambda: TaskRouting(task='tts'))
    embedding: TaskRouting = Field(default_factory=lambda: TaskRouting(task='embedding'))
    multimodal_embedding: TaskRouting = Field(default_factory=lambda: TaskRouting(task='multimodal_embedding'))
    rerank: TaskRouting = Field(default_factory=lambda: TaskRouting(task='rerank'))


class ModelCatalog(BaseModel):
    """表示 models.toml 的顶层结构。"""

    inner: InnerConfig
    model_tasks: ModelTaskConfig
    generation: GenerationConfig = Field(default_factory=GenerationConfig)
    models: List[ModelDefinitionConfig]


class BotDocument(BaseModel):
    """表示 bot.toml 的顶层结构及默认业务配置段。"""

    inner: InnerConfig
    bot: BotConfig
    group_chat: GroupChatConfig = Field(default_factory=GroupChatConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    personality: PersonalityConfig
    conversation: ConversationConfig = Field(default_factory=ConversationConfig)
    conversation_agent: ConversationAgentConfig = Field(default_factory=ConversationAgentConfig)
    typing: TypingConfig = Field(default_factory=TypingConfig)
    emoji: EmojiConfig = Field(default_factory=EmojiConfig)
    desktop_pet: DesktopPetConfig = Field(default_factory=DesktopPetConfig)

    @model_validator(mode='before')
    @classmethod
    def _require_at_mention_switch(cls, value: Any) -> Any:
        """要求 bot.toml 显式声明协议 @ 必回开关。

        :param value: Bot 配置文档的原始映射。
        :return: 包含必填开关的原始映射。
        :raises ValueError: 缺少 ``group_chat.at_mention_must_reply``。
        副作用：不修改输入映射。
        """
        if not isinstance(value, dict):
            return value
        group_chat = value.get('group_chat')
        if not isinstance(group_chat, dict) or 'at_mention_must_reply' not in group_chat:
            raise ValueError(
                'group_chat.at_mention_must_reply 必须在 bot.toml 中显式设置；'
                'true 开启 @ 必回，false 关闭'
            )
        return value


class UpdateAnnounceConfig(BaseModel):
    """发布后向指定群公告新版本。

    默认关闭且群号默认为空：这一段是维护者自己那份分发专用的，别人的 bot 不改
    配置就永远不会往任何群发东西。

    ``group`` 要填数字 QQ 群号。该群还必须同时在 QQ 适配器的 ``[group] list`` 白名单里：
    出站投递走适配器订阅的 WebSocket 通道，白名单外的群没有订阅者，消息发不出去。

    与 ``[developer]`` 段同一处理：bootstrap 生成用户配置时整段剔除，用户文件里
    不会出现它，因此不需要 bump 配置版本号。
    """

    model_config = ConfigDict(extra='forbid')

    # 是否启用发布公告。默认关闭，开启是显式动作。
    enabled: StrictBool = False
    # 公告目标群号；留空表示不发任何群。
    group: str = ''

    @field_validator('group')
    @classmethod
    def _validate_group(cls, value: str) -> str:
        """群号留空或为数字串，挡掉把非数字内容当群号填进去。

        :param value: 原始配置值。
        :return: 去除首尾空白后的群号。
        :raises ValueError: 群号非空且含非数字字符。
        """
        group = value.strip()
        if group and not group.isdigit():
            raise ValueError('update_announce.group 必须是数字 QQ 群号，或留空')
        return group


class TelemetryConfig(BaseModel):
    """匿名安装量统计的开关。

    默认开启：载荷固定为应用版本、系统类型与 Python 版本三项，不含聊天内容、
    不含任何身份信息，也不采集 IP。首次启动会在控制台明说传什么、怎么关——
    默认开启的功能埋在文档里不算说过。

    服务端尚未立起时整条链路保持惰性：开关为真也不会发出任何请求。
    """

    model_config = ConfigDict(extra='forbid')

    # 是否上报匿名安装统计。关闭后不注册、不心跳，本机统计不受影响。
    enabled: bool = True


class FeatureDocument(BaseModel):
    """表示 features.toml 的顶层结构及各功能开关。"""

    inner: InnerConfig
    tts: TtsConfig
    vision: VisionConfig
    perception: PerceptionConfig = Field(default_factory=PerceptionConfig)
    vector: VectorConfig
    memory_feedback: MemoryFeedbackConfig = Field(default_factory=MemoryFeedbackConfig)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)
    log: LogConfig = Field(default_factory=LogConfig)
    advanced: AdvancedConfig
    developer: DeveloperConfig = Field(default_factory=DeveloperConfig)
    update_announce: UpdateAnnounceConfig = Field(default_factory=UpdateAnnounceConfig)


class Config(BaseModel):
    """表示加载器组合后的完整运行时配置。

    生产环境由四份 TOML 显式提供所有关键字段；字段工厂只为不经过磁盘加载器的
    纯单元测试构造空配置，不提供运行时人格或模型兜底。
    """

    # 生产加载器始终显式传入 BotDocument 的各段。这里的空 Bot 只服务于
    # 不经过磁盘加载器、且与角色内容无关的纯单元测试，不提供角色信息。
    bot: BotConfig = Field(default_factory=lambda: BotConfig.model_construct(
        name='',
        aliases=[],
        user_nickname='',
        relationship='',
    ))
    group_chat: GroupChatConfig = Field(default_factory=GroupChatConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    # 生产加载器始终显式传入 BotDocument.personality。空值工厂只让不经过
    # 磁盘加载器的纯单元测试能构造其余配置段，不提供任何运行时人设兜底。
    personality: PersonalityConfig = Field(default_factory=lambda: PersonalityConfig(
        birthday='',
        personality='',
        reply_style='',
        engage_style='',
        tone_probability=0.0,
        tone_variants=[],
    ))
    conversation: ConversationConfig = Field(default_factory=ConversationConfig)
    conversation_agent: ConversationAgentConfig = Field(default_factory=ConversationAgentConfig)
    typing: TypingConfig = Field(default_factory=TypingConfig)
    emoji: EmojiConfig = Field(default_factory=EmojiConfig)
    desktop_pet: DesktopPetConfig = Field(default_factory=DesktopPetConfig)
    generation: GenerationConfig = Field(default_factory=GenerationConfig)
    # 各任务的候选模型与挑选策略；连接细节都收在候选里
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    tts: TtsConfig = Field(default_factory=TtsConfig)
    vision: VisionConfig = Field(default_factory=VisionConfig)
    perception: PerceptionConfig = Field(default_factory=PerceptionConfig)
    vector: VectorConfig = Field(default_factory=VectorConfig)
    memory_feedback: MemoryFeedbackConfig = Field(default_factory=MemoryFeedbackConfig)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)
    log: LogConfig = Field(default_factory=LogConfig)
    advanced: AdvancedConfig = Field(default_factory=AdvancedConfig)
    developer: DeveloperConfig = Field(default_factory=DeveloperConfig)
    update_announce: UpdateAnnounceConfig = Field(default_factory=UpdateAnnounceConfig)
