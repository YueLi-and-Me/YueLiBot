# 语音合成

桌宠用语音合成（TTS）把月璃写好的回复读出来。测试时先在桌宠里发一句简短的问候，分别确认文字和声音是否正常。

## 设置桌宠音色

1. 在 [providers.toml](../configuration/providers.md) 配置语音服务。兼容 OpenAI 的服务使用 `client_type = "openai"`。使用豆包专用语音接口时，选择 `volcengine`，填写 `app_id` 和 `api_key`。这类连接只用于语音合成。
2. 在 [models.toml](../configuration/models.md) 中添加服务商提供的语音模型，把模型分配给 `tts` 任务。
3. 在 `config/features.toml` 的 `[tts]` 段中填入音色 ID，再启用语音。以下是默认值，直接使用空音色无法开启合成。

```toml
[tts]
enabled = false
voice = ""
format = "mp3"
speed = 0.95
```

`voice` 填服务商接受的音色标识，例如音色详情页列出的 ID。`format` 支持 `mp3`、`wav` 和 `opus`，`speed` 允许 0.25 到 4.0。修改开关或模型后请重启后端。

## 在 QQ 里发语音

在同一个 `[tts]` 段设置 `qq_enabled = true`，再重启后端。`enabled` 控制桌宠播放，`qq_enabled` 控制 QQ 发送。两者共用模型和音色，可以只开其中一项。

月璃可以在同一轮中分别发送文字和语音，每条语音单独投递。合成失败时整轮不会投递。单轮音频原始数据合计不能超过 5 MiB。合成成功但 QQ 没有收到时，查看对应回合的协议端发送记录。

如果遇到的问题是月璃无法听懂收到的语音，请检查[协议端的转写能力](media.md#qq-语音转写)。

## 有文字却没有声音

先检查 `enabled` 是否开启、`tts` 任务是否有可用模型。若日志里有合成请求，核对模型、账号权限与音色是否匹配。合成已经成功时，再检查桌宠所在设备的音频输出。

[会话观察](../webui/observe.md)可以查看这次调用的记录。更多参数见[功能配置](../configuration/features.md)，媒体识别见[聊天中的图片和视频](media.md)。
