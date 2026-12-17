# 企业微信可信 IP 助手 · MoviePilot V3

此仓库维护 [workroom2008 的 WeComIPGuard](https://github.com/jxxghp/MoviePilot-Plugins/tree/main/plugins.v3/wecomipguard) 的独立修订版。基于 1.3.0，保留原插件 ID 和配置字段。

在 MoviePilot V3 的插件市场添加以下仓库，选择本仓库的企业微信可信IP助手 1.3.2。

```text
https://github.com/alvin-7/MoviePilot-WeComIPGuard
```

定时保活仅使用 HTTP。登录失效时保留待同步 IP，恢复后补写。浏览器按需启动，写入失败后同一 IP 的自动重试间隔为 30 分钟。

启用飞书机器人交互和插件通知后，私聊发送 `/wecomipguard` 检测 IP，登录失效时发送 `/wecomlogin` 发起扫码。若希望飞书接收失效提醒，在插件内填写飞书渠道名称。Obscura CDP 是实验选项，默认使用内置浏览器。

[配置与使用说明](plugins.v3/wecomipguard/README.md)
