# 企业微信可信 IP 助手 · MoviePilot V3

此仓库维护 [workroom2008 的 WeComIPGuard](https://github.com/jxxghp/MoviePilot-Plugins/tree/main/plugins.v3/wecomipguard) 的独立修订版。基于 1.3.0，使用独立插件 ID WeComIPGuardLite。

在 MoviePilot V3 的插件市场添加以下仓库，选择企业微信可信IP助手 Lite 1.4.1。首次使用请单独配置应用地址，并停用旧版以避免重复执行 /wecomipguard。

```text
https://github.com/alvin-7/MoviePilot-WeComIPGuard
```

定时保活仅使用 HTTP。登录失效时保留待同步 IP，恢复后补写。按需连接 Obscura，写入失败后同一 IP 的自动重试间隔为 30 分钟。

启用飞书机器人交互和插件通知后，私聊发送 `/wecomipguard` 检测 IP，登录失效时发送 `/wecomlogin` 发起扫码。若希望飞书接收失效提醒，在插件内填写飞书渠道名称。扫码登录和写入可信 IP 需要先配置 Obscura CDP 地址。启用认证时，在插件的「Obscura Token（可选）」中填写令牌值。地址为空时，插件继续 HTTP 保活、检测 IP 并保留待同步任务。

[配置与使用说明](plugins.v3/wecomipguardlite/README.md)
