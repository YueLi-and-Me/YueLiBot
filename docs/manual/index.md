# 用户手册

<span id="先选一条路" class="yl-anchor"></span><span id="不知道自己该选哪条" class="yl-anchor"></span>

月璃运行在你自己的电脑或服务器上，配置文件和聊天记录也保存在这台机器上。两种安装方式使用同一套后端。

- 在个人电脑上使用月璃，请按 [Windows 桌面版](#windows-桌面版) 安装。桌宠已移至独立项目 YueLiPet，暂停维护。主体的安装包和构建产物不包含桌宠。
- 想让月璃长期在线，可以在云服务器、旧笔记本或 NAS 上[部署后端](#服务器部署)，通过浏览器管理。下文的服务示例使用 Linux，Windows Server 也能运行后端。
- 使用能执行命令的编程助手时，可以把[安装说明](ai-install.md)交给它。

## Windows 桌面版

1. 对照[环境要求](deployment/requirements.md)检查系统版本和磁盘空间。
2. [下载月璃并安装依赖](deployment/install.md)。
3. [首次启动](deployment/first-run.md)时，阅读用户协议，按提示填写 API Key。
4. 打开终端提示的管理面板地址。已有独立桌宠的用户可以查看[兼容说明](deployment/windows.md)。
5. 如果还想在群里聊天，可以继续[接入 QQ](adapters/index.md)。

## 服务器部署

1. 核对[环境要求](deployment/requirements.md)。后端本身不需要图形界面。
2. [安装后端](deployment/install.md)。如果要使用管理面板，还需要准备前端构建产物。
3. 按[无头部署](deployment/headless.md)配置 systemd 服务、开机自启和面板访问。
4. [接入 QQ](adapters/index.md)，确认协议端与月璃之间的网络连接。

## 把安装交给 AI

[安装说明](ai-install.md)列出了环境检查、安装步骤和验收条件。请自行确认安装位置、阅读协议，并在本机填写密钥。

## 装完之后

- 只想在几个群里使用月璃，先设置[访问名单](adapters/scope.md)。收到消息但没有回复时，查[回复规则](features/replying.md)。
- 需要读取网页或搜索资料时，看看[常用插件](plugins.md)。接入外部服务前，可以先了解[哪些数据会发到外部](privacy.md)。

- 想改名字、人设或模型，先查[配置总览](configuration/index.md)。
- 月璃如何记住群友、挑选表情包、安排作息，见[功能说明](features/index.md)。
- 要在浏览器里查看对话记录和运行状态，请打开[管理面板](webui/index.md)。
- 启动、模型、QQ 或桌宠出现异常时，按[常见问题](troubleshooting.md)排查。
