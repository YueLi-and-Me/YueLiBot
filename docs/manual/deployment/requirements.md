# 环境要求

| 项目 | 要求 |
| --- | --- |
| 操作系统 | Windows 10 / 11 或 Linux |
| Python | 3.11 以上，由 uv 自动准备 |
| Node.js | 22.12 以上，用于构建管理面板 |
| 磁盘 | 至少 3 GB 可用空间 |
| 内存 | 至少 4 GB |

桌宠已移至独立项目 YueLiPet，暂停维护。主体的安装包和构建产物不包含桌宠。

## 账号和密钥

接入 QQ 需要两个不同的账号。协议端登录机器人账号，必须和配置中的号码一致。另一个是你自己的账号。使用第三方协议端存在账号风险，建议给机器人准备单独的小号。

模型服务默认使用阿里云百炼。在[百炼控制台](<https://bailian.console.aliyun.com/>)创建 API Key，格式类似 `sk-xxxxxxxx`。其他厂商的设置见 [providers.toml](../configuration/providers.md)。

## 下一步

[下载与安装](install.md)。
