# 第一次启动与配置

首次运行 `uv run bot.py` 会生成配置文件。填好 API Key 后，再运行一次相同的命令启动月璃。

<span id="第一趟同意协议" class="yl-anchor"></span>

## 阅读用户协议

在项目目录里执行：

```bash
uv run bot.py
```

终端会打印用户协议。读完在终端输入**「同意」**两个字，回车。
只需要做这一次，之后不再询问。协议正文在
[AGREEMENT.md](https://github.com/YueLi-and-Me/YueLiBot/blob/main/AGREEMENT.md)。

输入之后，程序在 `config/` 下生成五份配置文件，然后退出。
如果终端提示还缺少配置，退出码为 1 是预期行为。按下面的步骤补全配置即可。

## 找到配置文件

配置文件在**项目目录下的 `config/` 文件夹**里。
项目装在 `D:\YueLiBot`，那它们就在 `D:\YueLiBot\config\`：

| 文件 | 管什么 |
| :--- | :--- |
| `providers.toml` | 厂商地址与 API Key |
| `models.toml` | 用哪些模型、任务怎么分档 |
| `bot.toml` | 名字、人设、群聊规则、桌宠开关 |
| `features.toml` | 语音、视觉、表情包等功能开关 |
| `adapter.toml` | 用哪个 QQ 适配器 |

这些文件可用任意纯文本编辑器打开。在 Windows 上，右键点击文件，选择「打开方式 → 记事本」。

## 填 API Key

使用默认厂商时，只需用文本编辑器打开 `providers.toml`，找到这一行：

```toml
api_key = ""
```

把 Key 填进引号里：

```toml
api_key = "sk-你的Key"
```

按 `Ctrl+S` 保存。模板已填好阿里云百炼的地址和六个模型。

还没有 Key 就到[百炼控制台](<https://bailian.console.aliyun.com/>)开通并创建一个，
形如 `sk-xxxxxxxx`。想换别的厂商见 [providers.toml](../configuration/providers.md)。

<span id="第二趟启动" class="yl-anchor"></span>

## 启动后端

再执行一次：

```bash
uv run bot.py
```

终端最后出现这个框，就成了：

```text
WebUI 已就绪
```

**这个窗口是月璃本体，不要关掉**，关了她就下线了。

## 打开管理面板

浏览器打开终端里打印的地址，默认是：

```text
http://127.0.0.1:7999
```

本机访问自动登录，不用输 token。面板里能看会话、改配置、管记忆，
但**没有对话输入框** —— 要跟她说话用下面三种方式之一。

## 说第一句话

=== "命令行"

    另开一个终端（Windows 用 Git Bash），把 token 换成终端里打印的那串：

    ```bash
    curl -X POST http://127.0.0.1:7999/chat/send \\
      -H "Authorization: Bearer <终端打印的 token>" \\
      -H "Content-Type: application/json" \\
      -d '{"text":"你好"}'
    ```

    回复不在这个响应里，显示在终端和面板的「会话观察」页。

=== "QQ"

    先装协议端并配好适配器，见[适配器接入](../adapters/index.md)，
    然后用你自己的 QQ 私聊机器人号。

=== "桌面"

    桌宠已独立并暂停维护。已有桌宠项目的用户可查看[桌面桌宠](windows.md)。

## 下一步

接入 QQ 时，先[选择协议端](../adapters/index.md)，再设置[群聊和私聊名单](../adapters/scope.md)。如果使用 [Windows 桌宠](windows.md)，可以继续设置[语音合成](../features/voice.md)。启动失败时请保留终端中的错误提示，对照[常见问题](../troubleshooting.md)排查。
