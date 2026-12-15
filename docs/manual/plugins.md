# 常用插件

收到一个网址时，可以用内置工具读取指定网页。需要自己查找资料时，才需要安装搜索插件或接入提供搜索功能的 [MCP 服务](configuration/mcp.md)。

## 阅读链接和合并转发

| 内置工具 | 适用场景 | 使用条件 |
| --- | --- | --- |
| `read_link` | 读取聊天中出现的网页正文 | 工具实际读取时会访问目标网站。请勿分享包含登录凭据的链接 |
| `read_forward_message` | 按消息编号逐层查看合并转发 | 需要当前会话已缓存这份转发记录。读取其中的图片和视频还要开启[媒体识别](features/media.md) |

在管理面板的[工具与 MCP](webui/tools.md)中可以检查工具是否启用。保存修改后重启后端。

## 选择联网搜索服务

在[插件市场](webui/plugin-market.md)按插件 ID 搜索。根据你已有的服务选择其中一个即可。

- [DeepSeek 联网搜索](https://plugins.yuelibot.org/plugins/akari.deepseek-search/)（`akari.deepseek-search`）已配置接口格式，填写 DeepSeek API 密钥后即可使用。搜索结果可包含页面标题、来源、日期和摘要。
- [联网搜索](https://plugins.yuelibot.org/plugins/yueli.web-search/)（`yueli.web-search`）适合其他服务商或自建服务。需要配置接口地址、请求格式和结果字段，也可以选用已登记的 MCP 搜索工具。只填写密钥无法启用。

## 安装后如何检查

打开「工具与 MCP」，选择刚安装的插件，按配置表填写参数。保存并重启后，先看插件是否加载，再用一个不含个人信息的问题测试。若没有搜索结果，在[会话观察](webui/observe.md)中检查月璃是否调用了工具，以及服务返回了什么。

查询词会发送给配置的搜索服务，可能产生费用。分享日志前请检查密钥和查询内容，详见[隐私与数据](privacy.md)。升级、卸载和恢复旧版的步骤见[插件市场](webui/plugin-market.md)。
