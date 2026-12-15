# 群聊和私聊名单

如果只想让月璃加入一个群，先找到当前适配器目录下的 `config.toml`。`config/adapter.toml` 只负责选择插件，访问名单保存在插件自己的配置文件里。

| 协议端 | 名单所在文件 |
| --- | --- |
| NapCat | `adapters/yueli-napcat-adapter/config.toml` |
| SnowLuma | `adapters/yueli-snowluma-adapter/config.toml` |

## 只接入一个群

下面的例子只允许月璃接收一个群的消息，私聊只对主人开放。把示例群号换成实际群号，修改文件里已有的段落，保留连接参数和 `[owner]`。

```toml
[group]
mode = "whitelist"
list = [123456789]

[private]
mode = "whitelist"
list = []
```

群聊只支持白名单。`group.list` 填数字群号，不能填群名。要接入多个群，用逗号分隔群号。留空时不接收任何群的消息，即使主人在群里 @ 月璃也一样。

群进入白名单后，适配器可以转交群里其他人的发言。月璃是否回复，还要看[回复规则](../features/replying.md)。

## 谁能私聊月璃

`private.list` 填联系人的 QQ 号。`owner.qq` 填你本人的账号，`self_qq` 填协议端登录的机器人账号，两者必须不同。

| `private.mode` | 谁可以私聊 | 名单为空时 |
| --- | --- | --- |
| `whitelist` | 主人和名单内的账号 | 只有主人 |
| `blacklist` | 名单以外的账号，主人始终放行 | 所有人 |

刚开始使用时建议保留白名单。开放私聊后，陌生人发来的消息也可能产生模型费用。

## 保存后怎么验证

适配器在启动时读取名单。保存后重启后端，用自己的账号分别测试私聊和群聊。如果私聊正常但群里没反应，先核对当前选用的插件、群号和启动日志，再检查是否使用了 QQ 的 @ 功能。

连接参数和自检命令见[适配器配置](../configuration/adapter.md)。
