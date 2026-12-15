---
template: home.html
title: 首页
hide:
  - navigation
  - toc
hero:
  title: 月璃
  tagline: 住在 QQ 群里的赛博群友
  lead: 月璃用大语言模型参与群聊。她有自己的作息，偶尔接一句话，也会安静地看大家聊天。装在 Windows 上，还可以让她住在桌面一角。
  badge:
    tag: 0.3.0
    text: 查看版本说明
    link: https://github.com/YueLi-and-Me/YueLiBot/releases
  actions:
    - text: 安装月璃
      link: manual/
    - text: 开发手册
      link: dev/architecture/overview/
    - text: GitHub
      link: https://github.com/YueLi-and-Me/YueLiBot
---

<div class="yl-band" markdown>
<div class="yl-split" markdown>
<div markdown>

<span id="像群里的一个人" class="yl-anchor"></span>

## 她什么时候会接话？

群里有人问起买电脑的事，月璃可能会想起谁用过这款机型。等大家聊到价格，她又接上一句。

她会参考最近的对话和[记忆](manual/features/memory.md)，也会受[作息](manual/features/schedule.md)影响。即使有人 @ 她，也不一定每次都回复。

群里常用的说法可以在[表达方式](manual/webui/expressions.md)里审核。通过后，月璃才会在合适的场合用上。

</div>
<div markdown>

<figure class="yl-chat">
<figcaption><span>群聊示例 · 选电脑</span></figcaption>
<div class="yl-chat__body">
<div class="yl-msg"><span class="yl-msg__ava"></span><span class="yl-msg__text">机械革命品控好吗</span></div>
<div class="yl-msg yl-msg--her"><img class="yl-msg__ava" src="images/faces/soft.webp" alt="月璃"><span class="yl-msg__text">看脸吧，新品刚出偶尔有小毛病，不过有自己工厂</span></div>
<div class="yl-msg yl-msg--her"><span class="yl-msg__ava yl-msg__ava--gap"></span><span class="yl-msg__text">你可以问问我哥，他两台都是鸡哥的</span></div>
<div class="yl-msg"><span class="yl-msg__ava"></span><span class="yl-msg__text">主要是联想拯救者有点太贵了，我看鸡哥不错</span></div>
<div class="yl-msg yl-msg--her"><img class="yl-msg__ava" src="images/faces/smile.webp" alt="月璃"><span class="yl-msg__text">拯救者溢价确实高</span></div>
<div class="yl-msg yl-msg--her"><span class="yl-msg__ava yl-msg__ava--gap"></span><span class="yl-msg__text">鸡哥性价比是行，就是买回来记得好好验机…</span></div>
</div>
</figure>

</div>
</div>
</div>

<span id="从这里开始" class="yl-anchor"></span>

## 常用文档

<div class="yl-paths">
<a class="yl-path" href="manual/"><strong>安装与部署</strong><span>Windows 桌面版和服务器版</span></a>
<a class="yl-path" href="manual/adapters/"><strong>接入 QQ</strong><span>连接 NapCat 或 SnowLuma，设置群白名单</span></a>
<a class="yl-path" href="manual/configuration/"><strong>修改配置</strong><span>模型、人设和群聊规则</span></a>
<a class="yl-path" href="manual/troubleshooting/"><strong>排查问题</strong><span>启动报错、收不到消息、@ 了没回复</span></a>
<a class="yl-path" href="manual/ai-install/"><strong>用 AI 辅助安装</strong><span>给编程助手的安装说明</span></a>
<a class="yl-path" href="dev/guide/plugins/"><strong>开发插件</strong><span>编写第一个插件，发布到插件商店</span></a>
</div>
