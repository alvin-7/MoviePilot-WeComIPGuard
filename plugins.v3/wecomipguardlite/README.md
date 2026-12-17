# 企业微信可信IP助手 Lite（WeComIPGuardLite）

自动把动态公网 IP 同步到企业微信（WeCom / 企微）应用的**可信IP白名单**，解决企业微信应用调用时出现的 `not allow to access from your ip` 报错。

家宽 / 移动网络的公网 IP 会不定期变动，每次变动都要手动去企业微信后台改一遍可信IP，很麻烦。本插件定时检测 IP，一旦变化就自动写入所有配置过的应用。

## 功能

- **IPv4 严格校验**：只用 IPv4 专用接口，并用 `ipaddress` 校验地址本身，过滤私网 / 回环 / 保留地址，不会把 IPv6 或版本号误当 IP。
- **低 CPU 保活**：先发一次普通 HTTP 请求判断登录态，并把响应里的 `Set-Cookie` 合并回本地实现续期。探活失败时等待下次 HTTP 检测。只有登录或写入待同步 IP 时按需创建浏览器上下文。
- **不漏同步**：登录态失效时不会静默跳过，而是记下待同步标记；登录态恢复后自动补写。
- **写入后回读校验**：每个应用写完后重新打开配置弹窗读回，确认真的写进去了。
- **状态仪表盘**：插件详情页直接展示当前 IP、登录态、同步结果、待同步状态与明细。
- **多种 Cookie 来源**：CookieCloud、手动 HeaderString、内置扫码登录（支持手机验证码）。

## 配置

| 配置项 | 说明 |
|--------|------|
| 启用插件 | 总开关；启用后自动检测一次 IP 并同步 |
| 立即检测一次 | 保存后立刻跑一次检测 |
| 发送通知 | 发送命令回执与失效提醒 |
| 调试日志 | 输出更详细的排查信息 |
| 覆盖已有IP（关闭则追加） | 开：直接覆写；关：按分号追加 |
| 从 CookieCloud 获取 Cookie | 从 CookieCloud 拉取企业微信 Cookie |
| 企业微信应用管理网址 | **必填**，多个用英文逗号分隔 |
| Cookie 失效后自动登录 | 每次失效最多主动请求一次扫码，填写飞书提醒渠道后改为提醒用户手动发起 |
| 失效提醒的飞书渠道名（留空使用企业微信） | 填写 MoviePilot 渠道实例名，例如 MP |
| Obscura CDP 地址（扫码和写入必填） | 同一网络命名空间示例 ws://127.0.0.1:9222 |
| Obscura Token（可选） | 仅填令牌值。留空时读取 OBSCURA_CDP_TOKEN，两者为空时省略认证头 |
| IP 检测周期 | 默认 `*/11 * * * *` |
| Cookie 保活周期 | 默认 `*/5 * * * *` |
| 失效通知周期 | 关闭自动登录时生效，默认 `0 * * * *` |
| HTTP 超时（秒） | 默认 15 |
| 浏览器超时（秒） | 默认 180 |
| 手动 Cookie（非必填） | HeaderString 格式 |
| 接收登录二维码的成员ID（非必填） | 留空发给全部成员 |
| 自定义 IP 源（非必填） | 留空用内置源 |

内置 IP 源：
- `https://ddns.oray.com/checkip`
- `https://ipv4.icanhazip.com`
- `https://v4.ipip.net`
- `https://ipinfo.io/ip`

## 在 MoviePilot V3 加载本地修订版 1.4.3

解压至 MoviePilot 容器可读的独立目录，例如 /config/local-wecom。确认该目录直接包含 package.v3.json 和 plugins.v3。将这个路径追加到 PLUGIN_LOCAL_REPO_PATHS，多个路径以英文逗号分隔。重新加载配置后，从本地仓库选择企业微信可信IP助手 Lite，确认版本为 1.4.3 再启用。回退时可重新选择官方仓库的 1.3.0。

开启发送通知，在已启用机器人交互的飞书渠道私聊发送 /wecomipguard 查看结果。登录过期后发送 /wecomlogin，扫码消息定向私发给发起人。填写飞书渠道名后，定时失效提醒走该渠道，扫码由用户发起。未填写时定时提醒仍使用企微。发生写入错误会保留待同步状态，同一 IP 自动重试间隔为 30 分钟，手动命令可立即重试。

## 配置 Obscura

已有独立 Obscura 服务时，直接在插件设置中填写 MoviePilot 可访问的 WebSocket 地址，例如 ws://host.docker.internal:9222/devtools/browser。若容器无法解析该主机名，可使用服务监听的宿主机局域网 IP 和对应端口。

需要认证时，在「Obscura Token（可选）」中只填令牌值，插件会添加 Bearer 前缀。留空时沿用 MoviePilot 已有的 OBSCURA_CDP_TOKEN 环境变量。两者都为空时直接连接免认证服务。密码框仅遮挡显示，填写的值会随插件配置保存。

从 1.3.x 升级时，先启动 Obscura，再在插件设置中填写 CDP 地址。旧配置中的空地址会暂停扫码和写入，待同步 IP 会保留。配置完成后使用 /wecomipguard 重试。

如果 MoviePilot 的 Compose 服务名为 `moviepilot`，可将以下服务合并到现有 Compose 文件的 `services` 下。请按实际服务名调整 `service:moviepilot`。此方式让两个容器共享网络命名空间，Obscura 仅监听回环地址。插件内填写 `ws://127.0.0.1:9222`。

```yaml
  obscura:
    image: h4ckf0r0day/obscura@sha256:75d13c945fd13596575cc26ac256944650834d7dea343a1a0b4f94d2098afe0d
    network_mode: "service:moviepilot"
    command: ["serve", "--host", "127.0.0.1", "--port", "9222"]
    restart: unless-stopped
```

官方镜像监听所有接口时需在 Obscura 服务端启用令牌认证。建议服务端和客户端使用相同端口，本地测试将 9222 改映射到 19384 时收到 HTTP 403。

[Obscura 官方连接文档](https://github.com/h4ckf0r0day/obscura/blob/main/docs/Use-with-Playwright.md)

保存设置后打开「我的插件」中的「企业微信可信IP助手 Lite」，点击「测试 Obscura 连接」。插件使用已保存的地址和认证配置创建并关闭临时空白页。结果显示在按钮下方，重新保存配置后清除。

## 使用提示

1. **首次使用**：填好企业微信应用管理网址和 Obscura CDP 地址并启用，插件会自动检测一次；也可以在详情页点「立即检测一次」。
2. **登录态失效**：向 MoviePilot 应用回复 `/wecomlogin` 重新扫码。
3. **需要手机验证**：按 `#123456` 格式回复验证码。

### 如何获取应用地址

企业微信管理后台 → 应用管理 → 点开任一自建应用 → 页面地址栏形如：

```
https://work.weixin.qq.com/wework_admin/frame#/apps/modApiApp/0000000000000000
```

有多个应用就用英文逗号分隔填进「企业微信应用管理网址」。

## 依赖

使用 MoviePilot V3 提供的 Playwright 客户端，浏览器由独立的 Obscura 服务提供。

## 许可

MIT
