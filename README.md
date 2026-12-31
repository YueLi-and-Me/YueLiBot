<div align="center">

  <h1>月璃 · YueLiBot</h1>

  <p>住在 QQ 群里的赛博群友</p>

  <p>
    <img src="https://img.shields.io/badge/Python-3.11+-blue" alt="Python">
    <img src="https://img.shields.io/badge/%E8%AE%B8%E5%8F%AF%E8%AF%81-AGPL--3.0-orange" alt="许可证">
  </p>

  <p>
    <a href="https://docs.yuelibot.org/">文档</a> ·
    <a href="https://docs.yuelibot.org/manual/">快速上手</a> ·
    官方群 <b>424949962</b>
  </p>

</div>

<img src="docs/images/hero.webp" align="right" width="28%" alt="月璃">

月璃是一个用大语言模型参与 QQ 群聊的开源项目。她会结合最近几条消息决定要不要接话，也能记住不同群友的喜好。群里常用的说法，经过你审核后，她也能学着用。

你可以在 Windows 或 Linux 上运行月璃，通过浏览器管理配置和查看对话记录。桌宠已移至独立项目 YueLiPet，暂停维护。主体的安装包和构建产物不包含桌宠。

从 0.3.1 升级到 0.3.2 前，请先关闭旧桌宠和后端，按[升级与回退](https://docs.yuelibot.org/manual/deployment/upgrade/)备份配置、插件与数据。QQ 协议实现统一在 [YueLi-Adapter](https://github.com/YueLi-and-Me/YueLi-Adapter) 维护。主体用 `adapter.lock.json` 固定配套版本，正式发布的源码包已包含相应文件。

## 快速开始

准备好 uv。构建管理面板还需要 Node.js 22.12 或更高版本。

在项目根目录执行以下命令。只运行后端且不使用管理面板时，可以跳过两条 npm 命令。

```bash
uv sync
uv run python scripts/adapter.py
npm ci
npm run build
uv run bot.py
```

首次运行时请阅读用户协议。确认同意后，程序会生成配置文件。如果终端提示缺少密钥，请在 `config/providers.toml` 中填好 API Key，再运行 `uv run bot.py`。

[安装与配置](https://docs.yuelibot.org/manual/deployment/first-run/) · [服务器部署](https://docs.yuelibot.org/manual/deployment/headless/) · [用编程助手安装](https://docs.yuelibot.org/manual/ai-install/)

## 接入 QQ

先安装 [NapCat](https://github.com/NapNeko/NapCatQQ) 或 [SnowLuma](https://github.com/SnowLuma/SnowLuma)，用单独的 QQ 账号登录。按[接入说明](https://docs.yuelibot.org/manual/adapters/)连接协议端，再设置[群聊和私聊名单](https://docs.yuelibot.org/manual/adapters/scope/)。

在协议端扫码登录，开启正向 WebSocket。月璃只需要协议端访问令牌和账号配置。使用适配器 0.2.1 及以上版本时，可在主体根目录执行 `uv run python -m src.platforms.onebot11.login` 核对连接、账号和在线状态。该命令不发送消息。

> [!WARNING]
> 使用第三方协议端有账号受限或封禁的风险。请阅读 [用户协议](AGREEMENT.md)，不要用自己的主号登录机器人。

## 数据与隐私

聊天记录保存在运行月璃的设备上。使用在线模型时，请求中的对话和相关上下文会发送给你配置的服务商。

匿名统计默认开启。客户端使用随机安装标识，上报应用版本、操作系统类型和 Python 版本。要关闭统计，在 `config/features.toml` 中将 `[telemetry]` 下的 `enabled` 改成 `false` 并重启后端。详情见[隐私与数据](https://docs.yuelibot.org/manual/privacy/)和[用户协议](AGREEMENT.md)。

## 参与开发

提交 PR 前，请在项目根目录完成以下检查。桌宠的构建和兼容性检查由独立项目管理。

```bash
uv run pytest
npm run typecheck
npm test
npm run build
```

架构和模块说明见[开发手册](https://docs.yuelibot.org/dev/architecture/overview/)。

## 许可

项目使用 [AGPL-3.0](LICENSE)。修改后通过网络向用户提供服务时，请按许可证要求提供相应版本的源代码。

> [!IMPORTANT]
> 仓库自带的立绘由本项目自行生成。制作其他角色素材时，请确认你有权使用参考图及相关角色设计。

## 致谢

| 项目 | 用途 |
| :--- | :--- |
| [NapCat](https://github.com/NapNeko/NapCatQQ) | QQ 协议端 |
| [SnowLuma](https://github.com/SnowLuma/SnowLuma) | QQ 协议端 |
| [NapCatQQ Desktop](https://github.com/NapNeko/NapCatQQ-Desktop) | 协议端的桌面控制台 |
