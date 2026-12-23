# QQ 接入总览

接入 QQ 要先登录协议端，再让月璃连接它。协议端负责收发 QQ 消息，需要单独安装。月璃自带的适配器负责转交消息和回复。

两者通过**正向 WebSocket** 通信。协议端监听端口，月璃主动连接。它们可以装在同一台机器上，也可以分开部署。

连接后可到面板的 [QQ 管理](../webui/qq-management.md) 处理申请、修改好友备注和分组、管理群成员与禁言或查看操作记录。

## 选哪个协议端

按你的系统和对稳定性的偏好选，两者都能收发文字、图片、引用、@、合并转发。

**NapCat** —— 支持 Windows、Linux 和 Docker。
出自 [NapNeko/NapCatQQ](https://github.com/NapNeko/NapCatQQ)。
**不确定选哪个就选它。**

**SnowLuma** —— 面向 QQ 客户端的新一代互操作运行时，功能特性更新得快。
出自 [SnowLuma/SnowLuma](https://github.com/SnowLuma/SnowLuma)。
Windows 上体验最完整；Linux 需要可见的远程桌面来完成扫码登录。

**两个不能同时启用。** 先选定一个走通，想换另一个时改
`config/adapter.toml` 里的插件名与连接配置即可。

## 先去哪儿下载

Windows 用户有一个省事的办法：用同一批维护者做的桌面控制台，把 QQ、协议端、
依赖组件都装在一个窗口里管。

<div class="grid cards" markdown>

-   :octicons-device-desktop-24:{ .lg .middle } **NapCatQQ Desktop**

    ---

    Windows 桌面控制台，同时管 NapCat 与 SnowLuma：本机与远端部署、起停、看日志、
    一键装组件。**新手推荐从这里开始。**

    [:octicons-arrow-right-24: 下载安装包](https://github.com/NapNeko/NapCatQQ-Desktop/releases)

-   :octicons-server-24:{ .lg .middle } **NapCatQQ**

    ---

    NapCat 协议端本体，提供 Shell 包与 Docker 镜像。Linux 服务器走这里。

    [:octicons-arrow-right-24: 打开仓库](https://github.com/NapNeko/NapCatQQ)

-   :octicons-rocket-24:{ .lg .middle } **SnowLuma**

    ---

    SnowLuma 协议端本体，按平台下载完整发行包解压即用。

    [:octicons-arrow-right-24: 打开仓库](https://github.com/SnowLuma/SnowLuma)

</div>

详细的安装与配置见对应篇章：[NapCat 接入](napcat.md)、[SnowLuma 接入](snowluma.md)。

## 两个 QQ 号的职责

**机器人号**（`self_qq`）——协议端登录的那个号，也就是「月璃的号」。
建议用小号：接入 QQ 有账号风险，协议正文见
[AGREEMENT.md](https://github.com/YueLi-and-Me/YueLiBot/blob/main/AGREEMENT.md)。

**你的号**（`owner.qq`）——你自己的聊天账号，用来私聊她、在群里点名。
这个号在私聊名单里**自动放行**，不用再写进名单。

两个号必须是不同的数字 QQ 号；配置里写错、或和协议端实际登录的不一致，
连接后会直接报身份不匹配。

## 谁能跟她说话

适配器在消息进门时就按名单挡掉，**名单外的消息不会到达月璃**：
不会创建人物、不会存进会话、也不会消耗模型额度。

**私聊**默认白名单——只回名单里的人。想把范围放开，改成黑名单模式。
**群聊**固定白名单——只回名单里的群，而且即使你本人在名单外的群里说话也不豁免。

配置片段（改的是适配器插件目录下的 `config.toml`，段名要与所选插件一致）：

```toml
[private]
mode = "whitelist"    # whitelist 只处理名单内，blacklist 名单内不处理
list = [10001]        # 每行一个数字 QQ 号；owner.qq 自动放行，不用写

[group]
mode = "whitelist"    # 群聊固定白名单，没有别的模式
list = [123456789]    # 每行一个数字群号；空列表表示不接入任何群
```

测试阶段只想让自己那个群能用，就**只往 `list` 里写那一个群号**。
名单外群的消息在适配器侧被挡下，日志里能看到，不会走到模型。

## 什么时候她会开口

群里不是每句话都回。三个层次的信号：

**协议 @** —— QQ 原生的 @ 提醒，是最明确的信号。默认配置下被 @ 必回，
优先级高于睡眠与回复次数窗口。

**名字提及** —— 正文里出现 `bot.toml` 中 `[bot]` 的名字或别名，
按包含匹配、不区分大小写。注意正文里的 `@` 字符不构成协议提及。

**自然接话** —— 没人点名时，她会综合发言频率、话题延续性和当前气氛判断要不要插话。
这是「有机会」，不是「一定回」，而且受回复次数窗口限制。
她刚说完话的那一会儿，只有她刚接过话的人（上一回合她回复、贴表情或戳过的那个人；
她主动开话题时是全群）接着说，才算在接她的话；其他人要 @ 她、叫她名字或引用她的消息。
重启后这份记录是空的，第一句话要靠这些点名信号叫到她。

```toml
[bot]
name = "月璃"
aliases = ["小璃"]

[group_chat]
at_mention_must_reply = true      # 被 @ 必回
name_mention_probability = 1.0    # 名字被提及时的基础概率，实际还要看发言占比衰减
reply_window_minutes = 10         # 回复次数窗口长度
max_replies_in_window = 3         # 窗口内最多回几条；必须是正数
```

这段改的是 `bot.toml` 里已有的字段，**保留模板中的其他群聊选项**。
减少她主动插话，应该调窗口与行动模式，而不是清掉会话上下文。

## 验收顺序

四层依次确认，每一步都依赖上一步的结果。连接还没建立时，先排查连接参数。

1. 启动后端，确认配置通过校验，适配器插件已加载。
2. 查看后端终端中的握手记录，核对登录号与 `self_qq` 是否一致。
3. 用自己的 QQ 私聊机器人，确认 QQ 客户端能收到回复。
4. 将测试群加入白名单，在群里用 QQ 的 @ 功能提及月璃，检查群里是否也能收到回复。

私聊和群聊要分别测试。管理面板能显示模型生成的内容，但只有在 QQ 中看到回复，才能确认消息已送达。

完整的名单示例和空名单的处理方式见[群聊和私聊名单](scope.md)。要区分未收到消息、没有生成回复和发送失败，见[回复规则](../features/replying.md)。

## 常见误判

| 现象 | 检查方法 |
| --- | --- |
| 私聊正常，群里没有回复 | 检查群号是否在白名单内、是否正确 @ 月璃，以及她是否在睡眠状态 |
| 月璃在多个群里回复 | 查看群白名单。测试时可只保留目标群 |
| 陌生人也能私聊月璃 | 检查私聊是否改成了黑名单模式。默认的白名单模式只允许指定账号使用 |

无法建立连接时，按协议端查看 [NapCat 排查步骤](napcat.md#连不上的常见原因) 或 [SnowLuma 排查步骤](snowluma.md#连不上的常见原因)。

消息归属、插件协议和投递接口见[开发手册：平台与适配器](../../dev/architecture/platform-io.md)。
