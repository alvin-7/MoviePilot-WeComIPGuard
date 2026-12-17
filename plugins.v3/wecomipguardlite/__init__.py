"""
企业微信应用可信 IP 自动维护插件。

设计目标（相对社区版 WeWorkIPCB 的改进）：
1. IP 获取：只使用稳定可用的 IPv4 专用源，并按 IPv4 严格校验，避免拿到 IPv6 或误匹配。
2. Cookie 保活：仅用 HTTP，登录或有待写入的 IP 时才按需打开浏览器。
3. IP 同步：cookie 失效不再无声跳过 IP 同步；改为记录待同步状态，cookie 恢复后立即补写。
4. 可观测：内存中保存最近一次 IP 检测/同步结果，插件页面直接展示，便于排查。
5. 可配置：cookie 保活间隔、IP 检测间隔、IP 源、超时时间均可配置。

扫码与写入通过 CDP 连接独立的 Obscura 服务。
"""

import os
import re
import time
from contextlib import ExitStack
from threading import Lock
import ipaddress
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import pytz
import requests
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from pydantic import BaseModel

from app import schemas
from app.sdk.events import eventmanager, Event
from app.schemas.types import EventType, NotificationChannel, MessageType
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from app.sdk.config import settings
from app.adapters.external.cookiecloud import CookieCloudHelper


class ObscuraTestResult(BaseModel):
    """连接测试结果，供详情页在按钮请求完成后刷新。"""

    success: bool
    message: str
    time: str


class WeComIPGuardLite(_PluginBase):
    # ---- 插件元数据 ----
    plugin_name = "企业微信可信IP助手 Lite"
    plugin_desc = (
        "自动检测动态公网 IP 并同步到企业微信（WeCom / 企微）应用的可信IP白名单，"
        "解决企业微信应用「not allow to access from your ip」报错。"
        "支持 IPv4 严格校验、CookieCloud、扫码登录、手机验证码、Cookie 保活与待同步自动补写。"
    )
    plugin_icon = "https://raw.githubusercontent.com/alvin-7/MoviePilot-WeComIPGuard/main/icons/wecomipguard.png"
    plugin_version = "1.4.5"
    plugin_author = "workroom2008"
    author_url = "https://github.com/workroom2008"
    plugin_config_prefix = "wecomipguardlite_"
    plugin_order = 20
    auth_level = 1

    # ---- 常量 ----
    # 只匹配 IPv4，且做范围校验，避免把版本号、时间戳误判成 IP
    _ipv4_pattern = re.compile(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3})(?![\d.])")
    # 默认 IP 源：全部为实测可用的 IPv4 专用/优先接口
    _default_ip_urls = [
        "https://ddns.oray.com/checkip",
        "https://ipv4.icanhazip.com",
        "https://v4.ipip.net",
        "https://ipinfo.io/ip",
    ]
    # 企微管理页登录态特征：未登录时页面会包含该选择器对应节点
    _need_obscura = "请先在插件设置中配置 Obscura CDP 地址"
    _login_marker = "login_stage_title_text"
    _qr_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "QR.png")

    def __init__(self):
        super().__init__()
        self._work_lock = Lock()
        self._login_route = None
        self._waiting_code = False
        self._auto_attempted = False
        self._retry_at = 0.0
        # ---- 配置项 ----
        self._enabled = False
        self._onlyonce = False
        self._notify = True
        self._debug = False
        self._check_cron = "*/11 * * * *"
        self._keepalive_cron = "*/5 * * * *"
        self._status_cron = "0 * * * *"
        self._wechat_url = ""
        self._cookie_header = ""
        self._qr_send_users = ""
        self._overwrite = True
        self._use_cookiecloud = True
        self._schedule_login = False
        self._ip_urls_text = ""
        self._http_timeout = 15
        self._browser_timeout = 180
        self._obscura_test_result = None
        self._obscura_url = ""
        self._obscura_token = ""
        self._feishu_source = ""

        # ---- 运行时状态（不持久化）----
        self._urls: List[str] = []
        self._current_ip = ""
        self._cookie_valid = False
        self._cookie_from_cloud: Any = ""
        self._pending_sync = False
        self._code = 0
        self._scheduler: Optional[BackgroundScheduler] = None
        self._cookiecloud = CookieCloudHelper()

        # ---- 最近一次执行结果，用于页面展示 ----
        self._ip_source = ""
        self._ip_checked_at = ""
        self._ip_error = ""
        self._sync_at = ""
        self._sync_result = ""
        self._sync_detail: List[str] = []
        self._last_probe_mode = ""

    # ------------------------------------------------------------------ 生命周期
    def init_plugin(self, config: dict = None):
        """加载配置并启动调度器。"""
        self.stop_service()
        with self._work_lock:
            self._initialize(config)

    def _initialize(self, config):
        self._reset_config()
        self._auto_attempted = False
        self._retry_at = 0.0
        if config:
            self._load_config(config)

        self._urls = [u.strip() for u in (self._wechat_url or "").split(",") if u.strip()]

        if not (self._enabled or self._onlyonce):
            self.__save_config()
            return

        self._scheduler = BackgroundScheduler(timezone=settings.TZ)

        if self._onlyonce:
            self._scheduler.add_job(
                func=self.check_ip,
                trigger="date",
                run_date=datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=3),
                name="立即检测公网IP",
            )
            self._onlyonce = False
        elif self._enabled:
            # 启用后自动跑一次检测：否则首次启动页面上 IP 与同步状态都会停在上次的空值，
            # 显示为「未知 / 未同步」，看起来像插件没工作。
            self._scheduler.add_job(
                func=self.check_ip,
                trigger="date",
                run_date=datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=5),
                name="启动后自动检测公网IP",
            )

        # 保活任务：首次启动若 cookie 未标记有效，先跑一次探活
        self.create_keepalive_job()
        if not self._cookie_valid:
            self._scheduler.add_job(
                func=self.keepalive_cookie,
                trigger="date",
                run_date=datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=2),
                name="初始化探活Cookie",
            )

        if not self._schedule_login or self._feishu_source or not self._obscura_url:
            self._scheduler.add_job(
                func=self.send_cookie_status,
                trigger=CronTrigger.from_crontab(self._status_cron),
                name="Cookie失效通知",
                id="send_status",
            )
            if not self._cookie_valid:
                self._scheduler.add_job(
                    func=self.send_cookie_status,
                    trigger="date",
                    run_date=datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=5),
                    name="初始化失效通知",
                )

        if self._scheduler.get_jobs():
            self._scheduler.start()

        self.__save_config()

    def _reset_config(self):
        self._enabled = False
        self._onlyonce = False
        self._notify = True
        self._debug = False
        self._check_cron = "*/11 * * * *"
        self._keepalive_cron = "*/5 * * * *"
        self._status_cron = "0 * * * *"
        self._wechat_url = ""
        self._cookie_header = ""
        self._qr_send_users = ""
        self._overwrite = True
        self._use_cookiecloud = True
        self._schedule_login = False
        self._ip_urls_text = ""
        self._http_timeout = 15
        self._browser_timeout = 180
        self._obscura_test_result = None
        self._obscura_url = ""
        self._obscura_token = ""
        self._feishu_source = ""
        self._cookie_valid = False
        self._pending_sync = False
        self._urls = []
        self._cookie_from_cloud = ""
        # 调度器交由 init_plugin/stop_service 管理，这里显式置空便于重复初始化
        self._scheduler = None
        # 运行态字段一并重置，避免复用实例时残留上一轮的展示状态
        self._current_ip = ""
        self._ip_source = ""
        self._ip_checked_at = ""
        self._ip_error = ""
        self._sync_at = ""
        self._sync_result = ""
        self._sync_detail = []
        self._last_probe_mode = ""

    def _load_config(self, config: dict):
        """从持久化配置恢复字段，缺省值保持默认。"""
        self._enabled = bool(config.get("enabled", False))
        self._onlyonce = bool(config.get("onlyonce", False))
        self._notify = bool(config.get("notify", True))
        self._debug = bool(config.get("debug", False))
        self._check_cron = config.get("check_cron") or "*/11 * * * *"
        self._keepalive_cron = config.get("keepalive_cron") or "*/5 * * * *"
        self._status_cron = config.get("status_cron") or "0 * * * *"
        self._wechat_url = config.get("wechat_url") or ""
        self._cookie_header = config.get("cookie_header") or ""
        self._qr_send_users = config.get("qr_send_users") or ""
        self._overwrite = bool(config.get("overwrite", True))
        self._use_cookiecloud = bool(config.get("use_cookiecloud", True))
        self._schedule_login = bool(config.get("schedule_login", False))
        self._ip_urls_text = config.get("ip_urls") or ""
        self._http_timeout = self._as_int(config.get("http_timeout"), 15)
        self._feishu_source = (config.get("feishu_source") or "").strip()
        self._obscura_url = (config.get("obscura_url") or "").strip()
        self._obscura_token = (config.get("obscura_token") or "").strip()
        self._browser_timeout = self._as_int(config.get("browser_timeout"), 180)
        self._cookie_valid = bool(config.get("cookie_valid", False))
        self._pending_sync = bool(config.get("pending_sync", False))
        self._cookie_from_cloud = config.get("cookie_list") or ""
        # 上次检测/同步结果，重启后仍可展示，避免页面回到「未知」
        self._current_ip = config.get("last_ip") or ""
        self._ip_source = config.get("last_ip_source") or ""
        self._ip_checked_at = config.get("last_checked_at") or ""
        self._sync_at = config.get("last_sync_at") or ""
        self._sync_result = config.get("last_sync_result") or ""
        detail = config.get("last_sync_detail")
        self._sync_detail = detail if isinstance(detail, list) else []
        self._ip_error = ""

    @staticmethod
    def _as_int(value: Any, default: int) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError):
            return default
        return number if number > 0 else default

    def stop_service(self):
        """退出插件，释放调度器与浏览器。"""
        try:
            if self._scheduler:
                if self._scheduler.running:
                    self._scheduler.shutdown(wait=False)
                self._scheduler = None
        except Exception as err:
            logger.error(f"停止企业微信可信IP守护调度器失败：{err}")

    # ------------------------------------------------------------------ IP 获取
    @property
    def _ip_sources(self) -> List[str]:
        """优先使用用户配置的 IP 源，未配置时用内置可用源。"""
        if self._ip_urls_text.strip():
            return [u.strip() for u in self._ip_urls_text.split(",") if u.strip()]
        return list(self._default_ip_urls)

    @staticmethod
    def _parse_ipv4(text: str) -> Optional[str]:
        """从文本中提取第一个合法 IPv4；不做正则就直接相信结果。"""
        if not text:
            return None
        for match in WeComIPGuardLite._ipv4_pattern.finditer(text):
            candidate = match.group(1)
            try:
                addr = ipaddress.IPv4Address(candidate)
            except ipaddress.AddressValueError:
                continue
            # 过滤保留地址，避免拿到内网/回环/文档地址
            if addr.is_private or addr.is_loopback or addr.is_link_local:
                continue
            if addr.is_multicast or addr.is_reserved or addr.is_unspecified:
                continue
            return str(addr)
        return None

    def fetch_public_ip(self) -> Optional[str]:
        """依次尝试各 IP 源，返回第一个有效 IPv4。"""
        for url in self._ip_sources:
            try:
                response = requests.get(url, timeout=self._http_timeout)
                if response.status_code != 200:
                    if self._debug:
                        logger.warning(f"IP源 {url} 返回状态码 {response.status_code}")
                    continue
                ip = self._parse_ipv4(response.text)
                if ip:
                    self._ip_source = url
                    return ip
                if self._debug:
                    logger.warning(f"IP源 {url} 未解析出IPv4：{response.text[:80]!r}")
            except Exception as err:
                if self._debug:
                    logger.warning(f"IP源 {url} 请求失败：{err}")
                continue
        return None

    def check_ip(self, event: Event = None):
        """IP 检测入口：解析公网 IP，变化则触发同步。"""
        if not self._enabled:
            logger.warning("插件未启用，跳过IP检测")
            return

        if not self._work_lock.acquire(blocking=False):
            if event and self._notify:
                self.post_message(**self._reply_route(event), mtype=MessageType.Plugin, title="正在检测或登录，请稍后再试")
            return
        try:
            self._check_ip(event)
        finally:
            self._work_lock.release()

    def _check_ip(self, event):
        self._ip_checked_at = self._now()
        ip = self.fetch_public_ip()
        if not ip:
            self._ip_error = "所有IP源均不可用"
            logger.error("获取公网IP失败：所有IP源均不可用")
            if event and self._notify:
                self.post_message(
                    **self._reply_route(event),
                    mtype=MessageType.Plugin,
                    title="公网IP获取失败",
                    text="所有IP源均不可用，请检查网络或在插件配置中更换IP源。",
                )
            return

        self._ip_error = ""
        logger.info(f"当前公网IP：{ip}（来源 {self._ip_source}）")

        if ip == self._current_ip and not self._pending_sync:
            if event and self._notify:
                self.post_message(
                    **self._reply_route(event),
                    mtype=MessageType.Plugin,
                    title=f"公网IP未变化：{ip}",
                )
            return

        changed = ip != self._current_ip
        self._current_ip = ip
        if changed:
            logger.info("检测到公网IP变化，准备同步到企业微信")
        elif self._pending_sync:
            logger.info("存在待同步IP，继续尝试同步")

        self._pending_sync = True
        self.__save_config()
        # 只有 IP 真的变化或存在待同步时才写企微，避免无意义地启动浏览器
        if changed or event:
            self._retry_at = 0.0
        self._probe_and_sync()

        if event and self._notify:
            self.post_message(
                **self._reply_route(event),
                mtype=MessageType.Plugin,
                title="IP检测完成",
                text=f"当前IP：{ip}\n同步结果：{self._sync_result or '未执行'}",
            )

    # ------------------------------------------------------------------ Cookie
    def _cookie_pairs(self) -> Dict[str, str]:
        """
        汇总当前可用的 cookie。

        优先级：浏览器/CookieCloud 已保存的列表 > 手动填写的 HeaderString。
        两者都没有时，若开启 CookieCloud 则实时拉取一次。
        """
        raw = self._cookie_from_cloud
        pairs: Dict[str, str] = {}
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict) and item.get("name"):
                    pairs[str(item["name"])] = str(item.get("value", ""))
        if pairs:
            return pairs

        if self._cookie_header:
            return self._parse_cookie_header(self._cookie_header)

        if self._use_cookiecloud:
            fetched = self._fetch_cookiecloud()
            if fetched:
                self._cookie_from_cloud = [
                    {
                        "name": name,
                        "value": value,
                        "domain": ".work.weixin.qq.com",
                        "path": "/",
                    }
                    for name, value in fetched.items()
                ]
                self.__save_config()
                return fetched
        return {}

    @staticmethod
    def _parse_cookie_header(header: str) -> Dict[str, str]:
        """把 `a=1; b=2` 形式的 HeaderString 解析成字典。"""
        pairs: Dict[str, str] = {}
        for chunk in (header or "").split(";"):
            chunk = chunk.strip()
            if not chunk or "=" not in chunk:
                continue
            name, value = chunk.split("=", 1)
            name = name.strip()
            if name:
                pairs[name] = value.strip()
        return pairs

    def _fetch_cookiecloud(self) -> Optional[Dict[str, str]]:
        """从 CookieCloud 拉取企业微信域名的 cookie。"""
        try:
            logger.info("尝试从CookieCloud同步企业微信cookie")
            cookies, message = self._cookiecloud.download()
        except Exception as err:
            logger.error(f"CookieCloud请求异常：{err}")
            return None
        if not cookies:
            logger.warning(f"CookieCloud未返回数据：{message}")
            return None
        for domain, value in cookies.items():
            if "work.weixin.qq.com" not in str(domain):
                continue
            if isinstance(value, str):
                return self._parse_cookie_header(value)
            if isinstance(value, list):
                return {
                    str(item.get("name")): str(item.get("value", ""))
                    for item in value
                    if isinstance(item, dict) and item.get("name")
                }
        logger.warning("CookieCloud中没有企业微信域名的cookie")
        return None

    def probe_cookie_http(self) -> Optional[bool]:
        """
        纯 HTTP 探活：用 cookie 请求管理页，按登录标记判断有效性。

        返回 True=有效，False=失效，None=无法判定（网络异常等）。
        有效时顺手把响应里的 Set-Cookie 合并回本地，实现无需浏览器的 cookie 续期，
        把常态保活成本从一次 Chromium 启动降到一次普通 HTTP 请求。
        """
        pairs = self._cookie_pairs()
        if not pairs:
            return False
        if not self._urls:
            return None
        try:
            with requests.Session() as session:
                session.cookies.update(pairs)
                response = session.get(self._urls[0], timeout=self._http_timeout)
        except Exception as err:
            if self._debug:
                logger.warning(f"HTTP探活失败：{err}")
            return None
        if response.status_code != 200:
            return None

        if self._login_marker in response.text or "login_qrcode" in response.text:
            return False
        if not response.text.strip():
            return None
        self._merge_response_cookies(response, pairs)
        return True

    def _merge_response_cookies(self, response, pairs: Dict[str, str]):
        """把响应 Set-Cookie 中的续期值合并进持久化 cookie。"""
        try:
            refreshed = dict(pairs)
            changed = False
            for name, value in response.cookies.items():
                if not name:
                    continue
                if refreshed.get(name) != value:
                    refreshed[name] = value
                    changed = True
            if not changed:
                return
            self._cookie_from_cloud = [
                {
                    "name": name,
                    "value": value,
                    "domain": ".work.weixin.qq.com",
                    "path": "/",
                }
                for name, value in refreshed.items()
            ]
            self.__save_config()
            if self._debug:
                logger.info(f"HTTP保活已续期cookie，共{len(refreshed)}项")
        except Exception as err:
            if self._debug:
                logger.warning(f"合并响应cookie失败：{err}")

    def keepalive_cookie(self):
        """保活与检测、登录互斥，网络故障保留上次登录态。"""
        if not self._enabled or not self._work_lock.acquire(blocking=False):
            return
        try:
            self._probe_and_sync()
        finally:
            self._work_lock.release()

    def _probe_and_sync(self):
        if not self._urls:
            self._sync_result = "未配置应用网址"
            return
        self._last_probe_mode = "HTTP"
        verdict = self.probe_cookie_http()
        if verdict is None:
            logger.warning("HTTP 探活暂时无法判定，等待下次检测")
            if self._pending_sync:
                self._sync_result = "网络异常，等待重试"
            return
        self._set_cookie_valid(verdict)
        if not verdict:
            self._retry_at = 0.0
            if self._pending_sync:
                self._sync_result = "等待重新登录后补写" if self._obscura_url else self._need_obscura
            self._handle_cookie_invalid()
            return
        if self._pending_sync and not self._obscura_url:
            self._sync_result = self._need_obscura
            return
        if self._pending_sync and self._current_ip and time.monotonic() >= self._retry_at:
            self._retry_at = time.monotonic() + 1800
            self.sync_trusted_ip(notify=False)
        if self._cookie_valid and not self._pending_sync:
            self._auto_attempted = False

    def _capture_cookies(self, context):
        """把浏览器上下文里的 cookie 转成持久化列表。"""
        try:
            cookies = context.cookies()
            self._cookie_from_cloud = [
                {
                    "name": item.get("name"),
                    "value": item.get("value"),
                    "domain": item.get("domain", ".work.weixin.qq.com"),
                    "path": item.get("path", "/"),
                }
                for item in cookies
                if item.get("name")
            ]
            self.__save_config()
        except Exception as err:
            logger.error(f"保存浏览器cookie失败：{err}")

    def _set_cookie_valid(self, valid: bool):
        changed = self._cookie_valid != valid
        self._cookie_valid = valid
        if changed:
            self.__save_config()

    def _handle_cookie_invalid(self):
        """同一次失效只自动请求一次扫码，避免无人扫码时反复拉起。"""
        if self._obscura_url and self._schedule_login and not self._auto_attempted and not self._feishu_source:
            self._auto_attempted = self.create_login_job()

    # ------------------------------------------------------------------ IP 同步
    def sync_trusted_ip(self, notify: bool = False):
        """把当前 IP 写入所有配置的应用可信列表。"""
        if not self._urls:
            self._sync_result = "未配置应用网址"
            self._pending_sync = True
            logger.error("未配置企业微信应用网址，无法同步可信IP")
            return

        if not self._current_ip:
            self._sync_result = "当前IP未知"
            self._pending_sync = True
            logger.error("当前公网IP未知，跳过同步")
            return

        def _do():
            stack = ExitStack()
            try:
                context = self._browser_context(stack)
                self._apply_cookies(context)
                page = context.new_page()
                page.goto(self._urls[0], wait_until="domcontentloaded", timeout=60000)
                time.sleep(2)
                if page.locator(f".{self._login_marker}").count() > 0:
                    logger.warning("Cookie失效，无法同步可信IP，已标记待同步")
                    self._set_cookie_valid(False)
                    self._sync_result = "Cookie失效，等待恢复后自动补写"
                    self._pending_sync = True
                    self.__save_config()
                    self._handle_cookie_invalid()
                    return
                self._set_cookie_valid(True)
                self._capture_cookies(context)
                # 成功路径下由 _sync_with_page 设置 pending_sync 与结果
                self._sync_with_page(page, notify=notify)
            except Exception as err:
                self._sync_result = f"同步失败：{err}"
                self._pending_sync = True
                logger.error(f"同步可信IP失败：{err}")
            finally:
                stack.close()
                self.__save_config()

        self._run_browser_op(_do)

    def _apply_cookies(self, context):
        """把持久化 cookie 注入浏览器上下文。"""
        pairs = self._cookie_pairs()
        if pairs:
            context.add_cookies(
                [
                    {
                        "name": name,
                        "value": value,
                        "domain": ".work.weixin.qq.com",
                        "path": "/",
                    }
                    for name, value in pairs.items()
                ]
            )

    def _sync_with_page(self, page, notify: bool = False):
        """在已登录的页面上逐个应用写入可信 IP。"""
        detail: List[str] = []
        target = self._current_ip
        try:
            for index, url in enumerate(self._urls, start=1):
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_selector(
                    "div.app_card_operate.js_show_ipConfig_dialog", timeout=20000
                )
                page.locator("div.app_card_operate.js_show_ipConfig_dialog").first.click()
                page.wait_for_selector("textarea.js_ipConfig_textarea", timeout=20000)
                area = page.locator("textarea.js_ipConfig_textarea")
                before = area.input_value() or ""
                if self._overwrite:
                    value = target
                else:
                    existing = [x.strip() for x in before.split(";") if x.strip()]
                    value = ";".join(existing) if target in existing else ";".join(existing + [target])
                    value = value or target
                area.fill(value)
                page.locator(".js_ipConfig_confirmBtn").first.click()
                time.sleep(1)

                # 回读校验，避免静默失败
                after = self._readback_ip(page, url)
                entries = [item.strip() for item in (after or "").split(";") if item.strip()]
                ok = entries == [target] if self._overwrite else target in entries
                detail.append(
                    f"应用{index}: {before or '空'} -> {after or '读取失败'} "
                    f"({'成功' if ok else '校验不一致'})"
                )
                logger.info(f"第{index}个应用可信IP写入：{before} -> {after}")
        except Exception as err:
            self._sync_result = f"同步失败：{err}"
            self._sync_detail = detail
            self._pending_sync = True
            logger.error(f"同步可信IP失败：{err}")
            return

        self._sync_at = self._now()
        self._sync_detail = detail
        all_ok = bool(detail) and all("成功" in item for item in detail)
        self._sync_result = "成功" if all_ok else "部分应用校验不一致"
        self._pending_sync = not all_ok
        logger.info(f"可信IP同步完成：{self._sync_result}，明细 {detail}")

        if notify and self._notify:
            self.post_message(
                **self._default_route(),
                mtype=MessageType.Plugin,
                title="企业微信可信IP已更新",
                text=f"当前IP：{target}\n" + "\n".join(detail),
            )

    def _readback_ip(self, page, url: str) -> Optional[str]:
        """重新打开配置弹窗，读回已保存的可信 IP。"""
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_selector(
                "div.app_card_operate.js_show_ipConfig_dialog", timeout=20000
            )
            page.locator("div.app_card_operate.js_show_ipConfig_dialog").first.click()
            page.wait_for_selector("textarea.js_ipConfig_textarea", timeout=20000)
            value = page.locator("textarea.js_ipConfig_textarea").input_value() or ""
            try:
                page.locator(".js_ipConfig_confirmBtn").first.click()
            except Exception:
                pass
            return value
        except Exception as err:
            logger.warning(f"回读可信IP失败：{err}")
            return None

    # ------------------------------------------------------------------ 浏览器
    def _cdp_token(self) -> str:
        return self._obscura_token or os.environ.get("OBSCURA_CDP_TOKEN", "").strip()

    # 企微脚本直接读取 HTMLAnchorElement 自有的 href 描述符。Obscura 0.2.9
    # 把它放在 Element 上，仅在企微文档缺少该描述符时沿用原生读写方法。
    _anchor_compat = """
    (() => {
        if (location.origin !== 'https://work.weixin.qq.com') return;
        const anchor = window.HTMLAnchorElement?.prototype;
        if (!anchor || Object.getOwnPropertyDescriptor(anchor, 'href')) return;
        const href = Object.getOwnPropertyDescriptor(Element.prototype, 'href');
        if (typeof href?.get === 'function' && typeof href.set === 'function') {
            Object.defineProperty(anchor, 'href', {
                get: href.get, set: href.set, enumerable: href.enumerable, configurable: true
            });
        }
    })();
    """

    def _browser_context(self, stack):
        """仅连接配置的 Obscura 服务。每次操作独占一个上下文。"""
        if not self._obscura_url:
            raise RuntimeError(self._need_obscura)
        from playwright.sync_api import sync_playwright

        playwright = stack.enter_context(sync_playwright())
        # 仅在连接时回退到环境变量，避免将宿主密钥写入插件配置。
        token = self._cdp_token()
        headers = {"Authorization": f"Bearer {token}"} if token else None
        try:
            # Playwright 的 CDP 客户端入口名为 chromium，此处只连接外部服务。
            browser = playwright.chromium.connect_over_cdp(
                self._obscura_url, headers=headers, timeout=min(self._browser_timeout, 15) * 1000
            )
            stack.callback(browser.close)
            context = browser.new_context()
        except Exception as err:
            raise ConnectionError("Obscura 连接或上下文创建失败，请检查服务、地址和令牌") from err
        stack.callback(context.close)
        context.add_init_script(script=self._anchor_compat)
        return context

    def _run_browser_op(self, operation):
        """
        在独立线程中执行浏览器操作。

        Playwright 同步 API 与 MoviePilot 的 asyncio 事件循环冲突，
        因此有运行中的事件循环时必须丢到线程池里跑。
        """
        import asyncio
        from concurrent.futures import ThreadPoolExecutor

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return operation()

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(operation)
            try:
                return future.result(timeout=self._browser_timeout)
            except Exception as err:
                logger.error(f"浏览器操作超时或异常：{err}")
                return None

    # ------------------------------------------------------------------ 登录
    def login(self, route=None):
        """扫码登录企业微信，成功后保存 cookie。"""
        if not self._enabled or not self._urls or self._cookie_valid:
            return
        if not self._work_lock.acquire(blocking=False):
            self.create_login_job(route)
            return
        try:
            self._login_route = route or self._default_route()
            self._login()
        finally:
            self._waiting_code = False
            self._login_route = None
            self._code = 0
            self._work_lock.release()

    def _login(self):
        logger.info("开始登录企业微信")
        if self._notify:
            self.post_message(
                **self._login_route,
                mtype=MessageType.Plugin,
                title="开始登录企业微信",
            )

        def _do():
            stack = ExitStack()
            try:
                context = self._browser_context(stack)
                page = context.new_page()
                page_errors = set()

                def record_error(error):
                    # 仅保留异常类别，避免把登录地址和页面内容写入日志。
                    message = str(error)
                    if "Blocked cross-origin Window access" in message:
                        page_errors.add("跨域窗口访问受限")
                    elif "Cannot read properties of undefined (reading 'set')" in message:
                        page_errors.add("页面脚本属性异常")

                page.on("pageerror", record_error)
                page.on("console", lambda msg: record_error(msg.text) if msg.type == "error" else None)
                page.goto(self._urls[0], wait_until="domcontentloaded", timeout=60000)

                frame = page.frame_locator('iframe[src*="login_qrcode"]')
                qr = frame.locator(".qrcode_login_img")
                qr.wait_for(state="visible", timeout=10000)
                qr_url = qr.get_attribute("src")
                absolute = urljoin(page.url, qr_url)

                if self._notify:
                    self.post_message(
                        **self._login_route,
                        mtype=MessageType.Plugin,
                        title="点击扫描二维码登录企业微信",
                        native_image=self._login_route["channel"] == NotificationChannel.Feishu,
                        image=absolute,
                        link=absolute,
                    )
                self._save_qr_image(absolute)

                if not self._wait_for_login(page):
                    reason = "未确认进入企微管理后台，请检查手机端是否已确认登录。"
                    if page_errors:
                        reason = "企微页面出现异常（" + "、".join(sorted(page_errors)) + "），未确认登录成功。"
                    logger.warning(reason)
                    self.login_fail(reason)
                    return

                self._capture_cookies(context)
                self._set_cookie_valid(True)
                self._auto_attempted = False
                logger.info("登录企业微信成功")
                if self._notify:
                    self.post_message(
                        **self._login_route,
                        mtype=MessageType.Plugin,
                        title="登录企业微信成功",
                    )
                if self._scheduler:
                    job = self._scheduler.get_job("wwlogin")
                    if job:
                        self._scheduler.remove_job("wwlogin")
                if self._pending_sync and self._current_ip:
                    logger.info("登录成功后补同步待写入IP")
                    self._sync_with_page(page, notify=False)
            except ConnectionError as err:
                logger.error(str(err))
                self.login_fail(str(err))
            except Exception as err:
                logger.error(f"登录失败：{err}")
                self.login_fail()
            finally:
                stack.close()
                if os.path.exists(self._qr_path):
                    os.remove(self._qr_path)

        self._run_browser_op(_do)
        self.__save_config()

    def _save_qr_image(self, url: str):
        """下载二维码到插件目录，供页面兜底展示。"""
        try:
            response = requests.get(url, timeout=self._http_timeout)
            if response.status_code == 200:
                with open(self._qr_path, "wb") as file:
                    file.write(response.content)
                logger.info("二维码已保存，可在插件详情页扫描")
        except Exception as err:
            logger.warning(f"下载二维码失败：{err}")

    def _wait_for_login(self, page) -> bool:
        """
        等待扫码完成。

        二维码登录后可能进入手机验证码流程，此时通过 MP 应用回复 #123456 继续。
        """
        # 通知和保存图片期间可能已经完成跳转。首次立即检查，之后由浏览器事件循环驱动。
        deadline = time.monotonic() + 120
        opened_app = False
        while time.monotonic() < deadline:
            current = urlsplit(page.url)
            if current.scheme == "https" and current.hostname == "work.weixin.qq.com":
                if "mobile_confirm" in current.path or "mobile_confirm" in current.fragment:
                    break
                if self._admin_ready(page):
                    return True
                # 扫码后可能先到管理首页。在主框架内只需打开配置过的应用一次。
                if (not opened_app and current.path.rstrip("/") == "/wework_admin/frame"
                        and current.fragment != urlsplit(self._urls[0]).fragment):
                    opened_app = True
                    page.goto(self._urls[0], wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(1000)
        else:
            logger.error("等待扫码超时，未检测到企微管理后台")
            return False

        self._code = 0
        self._waiting_code = True

        if self._notify:
            self.post_message(
                **self._login_route,
                mtype=MessageType.Plugin,
                title="检测到登录验证，请以 #123456 格式回复验证码，两分钟内有效",
            )
        waited = 0
        while "mobile_confirm" in page.url:
            code_waited = 0
            while self._code == 0:
                time.sleep(2)
                code_waited += 2
                if code_waited > 120:
                    logger.error("等待验证码超时")
                    return False
            page.locator(".inner_input").type(str(self._code))
            self._code = 0
            page.wait_for_timeout(3000)
            if "mobile_confirm" in page.url:
                if self._notify:
                    self.post_message(
                        **self._login_route,
                        mtype=MessageType.Plugin,
                        title="验证码可能错误，请重新回复 #123456",
                    )
            waited += 3
            if waited > 180:
                return False
        # 验证后打开目标应用，避免把重定向回登录页当成成功。
        self._waiting_code = False
        page.goto(self._urls[0], wait_until="domcontentloaded", timeout=15000)
        for _ in range(20):
            if self._admin_ready(page):
                return True
            page.wait_for_timeout(1000)
        return False

    @staticmethod
    def _admin_ready(page) -> bool:
        current = urlsplit(page.url)
        if current.scheme != "https" or current.hostname != "work.weixin.qq.com":
            return False
        if not current.path.startswith("/wework_admin/"):
            return False
        try:
            return page.locator("div.app_card_operate.js_show_ipConfig_dialog").first.is_visible()
        except Exception as err:
            # 页面切换时旧执行上下文可能已失效，下一轮从新文档重新定位。
            if any(marker in str(err) for marker in ("Execution context was destroyed", "different execution context")):
                return False
            raise

    def create_login_job(self, route=None) -> bool:
        if not self._scheduler or not self._urls or self._login_route:
            return False
        try:
            self._scheduler.add_job(
                func=self.login,
                kwargs={"route": route},
                trigger="date",
                run_date=datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=5),
                name="登录企业微信",
                id="wwlogin",
            )
            return True
        except Exception as err:
            logger.warning(f"未安排登录任务：{err}")
            return False

    def login_fail(self, reason: str = ""):
        self._set_cookie_valid(False)
        self._auto_attempted = True
        if self._notify:
            self.post_message(
                **self._login_route,
                mtype=MessageType.Plugin,
                title="登录失败",
                text=reason or "如需再次登录，请回复 /wecomlogin",
            )

    # ------------------------------------------------------------------ 调度任务
    def create_keepalive_job(self):
        """注册 cookie 保活定时任务（幂等）。"""
        if not self._scheduler:
            return
        if self._scheduler.get_job("keepalive_cookie"):
            return
        try:
            self._scheduler.add_job(
                func=self.keepalive_cookie,
                trigger=CronTrigger.from_crontab(self._keepalive_cron),
                name="Cookie保活",
                id="keepalive_cookie",
            )
            logger.info(f"已注册Cookie保活任务：{self._keepalive_cron}")
        except Exception as err:
            logger.error(f"注册Cookie保活任务失败：{err}")

    def send_cookie_status(self):
        """周期性通知 cookie 失效状态。"""
        if self._cookie_valid or not self._notify:
            return
        route = self._default_route()
        if self._feishu_source:
            route = {"channel": NotificationChannel.Feishu, "source": self._feishu_source}
        self.post_message(
            **route,
            mtype=MessageType.Plugin,
            title="企业微信Cookie失效",
            text="回复 /wecomlogin 发起扫码登录" if self._obscura_url else self._need_obscura,
        )

    # ------------------------------------------------------------------ 消息与 API
    @eventmanager.register(EventType.PluginAction)
    def on_plugin_action(self, event: Event):
        """在宿主命令路由中处理检测和登录，保留来源与会话。"""
        if not self._enabled or not event or not event.event_data:
            return
        action = event.event_data.get("action")
        if action == "wecomipguard":
            self.check_ip(event=event)
        elif action == "wecomlogin":
            self._request_login(self._reply_route(event))

    @eventmanager.register(EventType.UserMessage)
    def receive_message(self, event: Event):
        """仅在已发起的手机验证步骤接收回复。"""
        if not self._enabled or not self._waiting_code or not self._login_route:
            return
        if not event or not event.event_data:
            return
        text = (event.event_data.get("text") or "").strip()
        if re.fullmatch(r"#[0-9]{6}", text) and self._same_sender(self._reply_route(event)):
            self._code = text[1:]

    def _request_login(self, route):
        if route["channel"] == NotificationChannel.Feishu:
            if not route.get("userid"):
                return
            route["private_delivery"] = True
        if self._cookie_valid:
            title = "缓存有效，无需登录"
        elif not self._urls:
            title = "请先配置企业微信应用管理网址"
        elif not self._obscura_url:
            title = self._need_obscura
        elif self.create_login_job(route):
            title = "已安排企业微信登录，请稍候"
        else:
            title = "登录任务正在进行或暂时无法安排"
        if self._notify:
            self.post_message(**route, mtype=MessageType.Plugin, title=title)

    def _same_sender(self, route):
        active = self._login_route
        if not active:
            return False
        if active == self._default_route():
            return (route["channel"] == NotificationChannel.Wechat and
                    (not self._qr_send_users or route.get("userid") in self._qr_send_users.split(",")))
        return all(active.get(key) == route.get(key) for key in ("channel", "source", "userid"))

    def _default_route(self):
        return {"channel": NotificationChannel.Wechat, "userid": self._qr_send_users}

    def _reply_route(self, event):
        data = event.event_data or {}
        channel = data.get("channel") or NotificationChannel.Wechat
        if isinstance(channel, str):
            channel = NotificationChannel.__members__.get(channel) or NotificationChannel(channel)
        user = data.get("userid") or data.get("user")
        return {
            "channel": channel,
            "source": data.get("source"),
            "userid": str(user) if user else None,
            "original_chat_id": data.get("chat_id") or data.get("original_chat_id"),
        }

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return [
            {
                "cmd": "/wecomipguard",
                "event": EventType.PluginAction,
                "desc": "检测并同步企业微信可信IP",
                "category": "",
                "data": {"action": "wecomipguard"},
            },
            {
                "cmd": "/wecomlogin",
                "event": EventType.PluginAction,
                "desc": "发起企业微信扫码登录",
                "category": "",
                "data": {"action": "wecomlogin"},
            }
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        """注册 IP 检测定时服务。"""
        if self._enabled and self._check_cron:
            try:
                trigger = CronTrigger.from_crontab(self._check_cron)
            except Exception as err:
                logger.error(f"IP检测周期配置错误：{err}")
                return []
            return [
                {
                    "id": "WeComIPGuardLite",
                    "name": "企业微信可信IP自动同步",
                    "trigger": trigger,
                    "func": self.check_ip,
                    "kwargs": {},
                }
            ]
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {
                "path": "/status",
                "endpoint": self.api_status,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "查询当前状态",
                "description": "返回 cookie 状态、当前 IP、最近一次同步结果",
            },
            {
                "path": "/test-obscura",
                "endpoint": self.api_test_obscura,
                "response_model": schemas.Response[ObscuraTestResult],
                "methods": ["POST"],
                "auth": "bear",
                "summary": "测试 Obscura 连接",
                "description": "使用已保存的配置创建并关闭独立空白页",
            },
            {
                "path": "/check",
                "endpoint": self.api_check,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "立即检测IP并同步",
                "description": "手动触发一次检测与同步",
            },
        ]

    def api_status(self) -> dict:
        return {
            "code": 0,
            "data": {
                "enabled": self._enabled,
                "cookie_valid": self._cookie_valid,
                "current_ip": self._current_ip,
                "ip_source": self._ip_source,
                "ip_checked_at": self._ip_checked_at,
                "ip_error": self._ip_error,
                "pending_sync": self._pending_sync,
                "sync_at": self._sync_at,
                "sync_result": self._sync_result,
                "sync_detail": self._sync_detail,
                "probe_mode": self._last_probe_mode,
            },
        }

    def api_test_obscura(self) -> schemas.Response[ObscuraTestResult]:
        """详情页在请求完成后重新加载，测试结果仅保存在当前实例。"""
        acquired = self._work_lock.acquire(blocking=False)
        try:
            if not acquired:
                success, message = False, "插件正在执行任务，请稍后重试"
            elif not self._obscura_url:
                success, message = False, self._need_obscura
            else:
                success, message = self._run_browser_op(self._test_obscura) or (False, "连接测试超时，请稍后重试")
            result = ObscuraTestResult(success=success, message=message, time=self._now())
            self._obscura_test_result = result
            # PageRender 仅在请求成功时刷新详情页，实际连接结果由 data.success 表示。
            return schemas.Response[ObscuraTestResult](success=True, message="", data=result)
        finally:
            if acquired:
                self._work_lock.release()

    def _test_obscura(self):
        """只访问新建的空白页，退出上下文后才报告成功。"""
        start = time.monotonic()
        stage = "连接"
        try:
            with ExitStack() as stack:
                context = self._browser_context(stack)
                stage = "创建并检查空白页"
                page = context.new_page()
                if page.evaluate("document.readyState") not in ("interactive", "complete"):
                    return False, "空白页未就绪"
                stage = "释放测试资源"
                page.close()
                if not page.is_closed():
                    return False, "测试页面未关闭"
        except Exception as err:
            # 底层异常可能带有连接地址和认证信息，只展示预设提示。
            detail = str(err.__cause__ or err).lower()
            if stage != "连接":
                return False, f"{stage}失败，请检查 Obscura 服务"
            if "401" in detail or "unauthorized" in detail:
                return False, "认证失败（401），请核对 Obscura Token"
            if "403" in detail or "forbidden" in detail:
                return False, "连接被拒绝（403），请核对令牌、主机名和端口"
            if "enotfound" in detail or "eai_again" in detail:
                return False, "无法解析 Obscura 主机名，请检查地址或使用局域网 IP"
            if "econnrefused" in detail:
                return False, "连接被拒绝，请检查 Obscura 服务和端口"
            if "timeout" in detail or "timed out" in detail:
                return False, "连接超时，请检查网络和端口"
            return False, "连接或创建上下文失败，请检查 Obscura 地址和服务"
        elapsed = round((time.monotonic() - start) * 1000)
        mode = "已携带 Token" if self._cdp_token() else "无 Token"
        return True, f"连接成功（{mode}），测试页已创建并释放，用时 {elapsed} ms"

    def api_check(self) -> dict:
        if not self._enabled:
            return {"code": 1, "message": "插件未启用"}
        self.check_ip()
        return {"code": 0, "data": {"current_ip": self._current_ip, "sync_result": self._sync_result}}

    # ------------------------------------------------------------------ 配置持久化
    def __save_config(self):
        self.update_config(
            {
                "enabled": self._enabled,
                "onlyonce": self._onlyonce,
                "notify": self._notify,
                "debug": self._debug,
                "check_cron": self._check_cron,
                "keepalive_cron": self._keepalive_cron,
                "status_cron": self._status_cron,
                "wechat_url": self._wechat_url,
                "cookie_header": self._cookie_header,
                "qr_send_users": self._qr_send_users,
                "overwrite": self._overwrite,
                "use_cookiecloud": self._use_cookiecloud,
                "schedule_login": self._schedule_login,
                "ip_urls": self._ip_urls_text,
                "http_timeout": self._http_timeout,
                "feishu_source": self._feishu_source,
                "obscura_url": self._obscura_url,
                "obscura_token": self._obscura_token,
                "browser_timeout": self._browser_timeout,
                "cookie_valid": self._cookie_valid,
                "pending_sync": self._pending_sync,
                "cookie_list": self._cookie_from_cloud,
                # 上次执行结果，供插件重载后继续展示
                "last_ip": self._current_ip,
                "last_ip_source": self._ip_source,
                "last_checked_at": self._ip_checked_at,
                "last_sync_at": self._sync_at,
                "last_sync_result": self._sync_result,
                "last_sync_detail": self._sync_detail,
            }
        )

    @staticmethod
    def _now() -> str:
        return datetime.now(tz=pytz.timezone(settings.TZ)).strftime("%Y-%m-%d %H:%M:%S")

    # ------------------------------------------------------------------ 页面
    # ------------------------------------------------------------------ 页面
    def get_page(self) -> List[dict]:
        """
        详情页：状态仪表盘。

        布局：顶部状态环 + 当前IP 主视觉，中部四格指标，底部仅在异常时展开明细。
        全部使用 rgb(var(--v-theme-*)) 令牌，自动跟随明暗主题。
        """
        danger = "rgb(var(--v-theme-error))"
        ok = "rgb(var(--v-theme-success))"
        warn = "rgb(var(--v-theme-warning))"
        primary = "rgb(var(--v-theme-primary))"
        on_surface = "rgb(var(--v-theme-on-surface))"
        surface = "rgb(var(--v-theme-surface))"
        surface_variant = "rgb(var(--v-theme-surface-variant))"

        muted = f"color: {on_surface}; opacity: .62;"
        card_style = (
            f"background-color: {surface}; color: {on_surface}; "
            f"border: 1px solid rgba(var(--v-theme-on-surface), .12); "
            f"border-radius: 14px;"
        )

        # ---- 主状态判定 ----
        if not self._enabled:
            ring_color, ring_text, headline, sub = "#9E9E9E", "—", "插件未启用", "启用后开始守护可信IP"
        elif not self._obscura_url:
            ring_color, ring_text, headline, sub = "#FB8C00", "!", "等待配置 Obscura", self._need_obscura
        elif not self._cookie_valid:
            ring_color, ring_text, headline, sub = "#E53935", "!", "登录态失效", "回复 /wecomlogin 重新扫码"
        elif self._pending_sync:
            ring_color, ring_text, headline, sub = "#FB8C00", "…", "等待同步", "Cookie 恢复后会自动补写"
        elif (self._sync_result or "").startswith("成功"):
            ring_color, ring_text, headline, sub = "#43A047", "✓", "一切正常", "可信IP已与企业微信同步"
        else:
            ring_color, ring_text, headline, sub = "#1E88E5", "•", "运行中", "尚未执行过同步"

        app_count = sum(1 for u in self._urls if u.strip())

        # ---- 状态环（纯 CSS 圆环）----
        ring = {
            "component": "div",
            "props": {
                "style": (
                    f"width: 76px; height: 76px; border-radius: 50%; flex: 0 0 76px; "
                    f"border: 4px solid {ring_color}; "
                    f"display: flex; align-items: center; justify-content: center; "
                    f"font-size: 34px; font-weight: 700; line-height: 1; "
                    f"color: {ring_color};"
                )
            },
            "text": ring_text,
        }

        ip_display = self._current_ip or "未知"
        header = {
            "component": "div",
            "props": {
                "style": (
                    f"{card_style} padding: 18px 20px; "
                    f"display: flex; align-items: center; gap: 18px;"
                )
            },
            "content": [
                ring,
                {
                    "component": "div",
                    "props": {"style": "min-width: 0; flex: 1 1 auto;"},
                    "content": [
                        {
                            "component": "div",
                            "props": {
                                "style": (
                                    f"font-family: ui-monospace, SFMono-Regular, Menlo, monospace; "
                                    f"font-size: 26px; font-weight: 700; letter-spacing: .5px; "
                                    f"color: {primary}; line-height: 1.2; word-break: break-all;"
                                )
                            },
                            "text": ip_display,
                        },
                        {
                            "component": "div",
                            "props": {"style": f"margin-top: 6px; font-size: 14px; font-weight: 600; color: {on_surface};"},
                            "text": headline,
                        },
                        {
                            "component": "div",
                            "props": {"style": f"margin-top: 2px; font-size: 12px; {muted}"},
                            "text": sub,
                        },
                    ],
                },
                {
                    "component": "div",
                    "props": {
                        "style": (
                            f"flex: 0 0 auto; text-align: right; font-size: 12px; {muted} "
                            f"display: flex; flex-direction: column; gap: 4px;"
                        )
                    },
                    "content": [
                        {"component": "div", "text": f"应用 {app_count} 个"},
                        {
                            "component": "div",
                            "text": f"检测 {self._ip_checked_at[11:16] if self._ip_checked_at else '—'}",
                        },
                    ],
                },
            ],
        }

        # ---- 四格指标 ----
        def metric(icon: str, value: str, label: str, color: str) -> dict:
            return {
                "component": "div",
                "props": {
                    "style": (
                        f"{card_style} padding: 12px 14px; "
                        f"display: flex; align-items: center; gap: 10px; min-width: 0;"
                    )
                },
                "content": [
                    {
                        "component": "VIcon",
                        "props": {"size": 22, "style": f"color: {color}; flex: 0 0 auto;"},
                        "text": icon,
                    },
                    {
                        "component": "div",
                        "props": {"style": "min-width: 0;"},
                        "content": [
                            {
                                "component": "div",
                                "props": {
                                    "style": (
                                        f"font-size: 15px; font-weight: 600; color: {on_surface}; "
                                        f"line-height: 1.3; white-space: nowrap; overflow: hidden; "
                                        f"text-overflow: ellipsis;"
                                    )
                                },
                                "text": value,
                            },
                            {
                                "component": "div",
                                "props": {"style": f"font-size: 11px; {muted}"},
                                "text": label,
                            },
                        ],
                    },
                ],
            }

        sync_ok = (self._sync_result or "").startswith("成功")
        metrics = {
            "component": "div",
            "props": {
                "style": (
                    "display: grid; gap: 10px; margin-top: 12px; "
                    "grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));"
                )
            },
            "content": [
                metric(
                    "mdi-check-circle-outline" if sync_ok else "mdi-alert-circle-outline",
                    self._sync_result or "未同步",
                    "同步状态",
                    ok if sync_ok else warn,
                ),
                metric(
                    "mdi-shield-check-outline" if self._cookie_valid else "mdi-shield-alert-outline",
                    "有效" if self._cookie_valid else "失效",
                    "登录态",
                    ok if self._cookie_valid else danger,
                ),
                metric(
                    "mdi-sync" if self._pending_sync else "mdi-sync-off",
                    "待补写" if self._pending_sync else "无",
                    "待同步",
                    warn if self._pending_sync else ok,
                ),
                metric(
                    "mdi-flash-outline",
                    self._last_probe_mode or "—",
                    "保活方式",
                    primary,
                ),
            ],
        }

        blocks: List[dict] = [
            {"component": "div", "props": {"style": "padding: 4px 0;"}, "content": [header, metrics]}
        ]

        blocks.append({
            "component": "VBtn",
            "props": {"color": "primary", "variant": "tonal", "class": "mt-3"},
            "text": "测试 Obscura 连接",
            "events": {"click": {"api": f"plugin/{self.__class__.__name__}/test-obscura", "method": "POST"}},
        })
        result = self._obscura_test_result
        if result:
            blocks.append({
                "component": "VAlert",
                "props": {
                    "type": "success" if result.success else "warning",
                    "variant": "tonal", "density": "compact", "class": "mt-2",
                },
                "text": f"{result.time} · {result.message}",
            })

        # ---- 异常提示（仅异常时出现）----
        if self._ip_error:
            blocks.append(
                {
                    "component": "div",
                    "props": {
                        "style": (
                            f"margin-top: 12px; padding: 12px 14px; border-radius: 10px; "
                            f"background-color: rgba(var(--v-theme-error), .12); "
                            f"border: 1px solid rgba(var(--v-theme-error), .30); "
                            f"color: {danger}; font-size: 13px;"
                        )
                    },
                    "content": [
                        {
                            "component": "div",
                            "text": f"IP 获取异常：{self._ip_error}",
                        }
                    ],
                }
            )

        # ---- 扫码登录区（仅失效时）----
        if self._enabled and not self._cookie_valid and os.path.exists(self._qr_path):
            try:
                import base64

                with open(self._qr_path, "rb") as file:
                    encoded = base64.b64encode(file.read()).decode("utf-8")
                blocks.append(
                    {
                        "component": "div",
                        "props": {"style": "margin-top: 14px; text-align: center;"},
                        "content": [
                            {
                                "component": "div",
                                "props": {"style": f"font-size: 13px; {muted} margin-bottom: 8px;"},
                                "text": "扫描二维码登录企业微信",
                            },
                            {
                                "component": "img",
                                "props": {
                                    "src": f"data:image/png;base64,{encoded}",
                                    "style": (
                                        "max-width: 220px; width: 100%; border-radius: 10px; "
                                        "display: block; margin: 0 auto;"
                                    ),
                                },
                            },
                        ],
                    }
                )
            except Exception:
                pass

        # ---- 明细（可折叠；无明细时隐藏）----
        if self._sync_detail:
            detail_rows = []
            for item in self._sync_detail:
                good = "成功" in item
                detail_rows.append(
                    {
                        "component": "div",
                        "props": {
                            "style": (
                                "display: flex; align-items: flex-start; gap: 8px; "
                                "padding: 7px 0; "
                                "border-bottom: 1px solid rgba(var(--v-theme-on-surface), .07);"
                            )
                        },
                        "content": [
                            {
                                "component": "VIcon",
                                "props": {
                                    "size": 16,
                                    "style": f"color: {ok if good else warn}; margin-top: 2px; flex: 0 0 auto;",
                                },
                                "text": "mdi-check" if good else "mdi-alert",
                            },
                            {
                                "component": "div",
                                "props": {"style": f"font-size: 12.5px; color: {on_surface}; line-height: 1.5;"},
                                "text": item,
                            },
                        ],
                    }
                )
            blocks.append(
                {
                    "component": "div",
                    "props": {
                        "style": (
                            f"margin-top: 14px; padding: 4px 14px 12px; border-radius: 12px; "
                            f"background-color: rgba(var(--v-theme-on-surface), .03); "
                            f"border: 1px solid rgba(var(--v-theme-on-surface), .08);"
                        )
                    },
                    "content": [
                        {
                            "component": "div",
                            "props": {
                                "style": (
                                    f"font-size: 12px; font-weight: 600; {muted} "
                                    f"padding: 8px 0 4px; letter-spacing: .3px;"
                                )
                            },
                            "text": f"同步明细 · {self._sync_at or '—'}",
                        },
                        *detail_rows,
                    ],
                }
            )

        # ---- 来源脚注 ----
        blocks.append(
            {
                "component": "div",
                "props": {"style": f"margin-top: 12px; font-size: 11px; {muted} line-height: 1.7;"},
                "content": [
                    {"component": "div", "text": f"IP 来源：{self._ip_source or '未检测'}"},
                    {
                        "component": "div",
                        "text": f"检测时间：{self._ip_checked_at or '—'}　同步时间：{self._sync_at or '—'}",
                    },
                ],
            }
        )

        return blocks

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """插件配置页：分组卡片 + 折叠次要项。"""
        return [
            {
                "component": "VForm",
                "content": [
                    # ---- 总开关区 ----
                    {
                        "component": "VCard",
                        "props": {"variant": "tonal", "color": "primary", "class": "mb-3"},
                        "content": [
                            {
                                "component": "VCardText",
                                "props": {"class": "d-flex align-center flex-wrap ga-4 py-3"},
                                "content": [
                                    {
                                        "component": "VIcon",
                                        "props": {"size": 30},
                                        "text": "mdi-shield-check-outline",
                                    },
                                    {
                                        "component": "div",
                                        "props": {"class": "min-w-0"},
                                        "content": [
                                            {
                                                "component": "div",
                                                "props": {"class": "text-subtitle-1 font-weight-bold"},
                                                "text": "企业微信可信IP助手 Lite",
                                            },
                                            {
                                                "component": "div",
                                                "props": {"class": "text-caption"},
                                                "text": "IP 变化时自动写入企业微信应用的可信IP白名单",
                                            },
                                        ],
                                    },
                                ],
                            }
                        ],
                    },
                    # ---- 基础开关 ----
                    self._section(
                        "mdi-cog-outline",
                        "基础设置",
                        [
                            self._switch_col("enabled", "启用插件", 3),
                            self._switch_col("onlyonce", "立即检测一次", 3),
                            self._switch_col("notify", "发送通知", 3),
                            self._switch_col("debug", "调试日志", 3),
                        ],
                    ),
                    # ---- 同步行为 ----
                    self._section(
                        "mdi-swap-vertical",
                        "同步行为",
                        [
                            self._switch_col("overwrite", "覆盖已有IP（关闭则追加）", 6),
                            self._switch_col("use_cookiecloud", "从 CookieCloud 获取 Cookie", 6),
                        ],
                    ),
                    # ---- 必填 ----
                    self._section(
                        "mdi-link-variant",
                        "应用地址（必填）",
                        [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "wechat_url",
                                            "label": "企业微信应用管理网址",
                                            "rows": 2,
                                            "variant": "outlined",
                                            "density": "comfortable",
                                            "placeholder": "多个地址用英文逗号分隔\nhttps://work.weixin.qq.com/wework_admin/frame#/apps/modApiApp/00000000000",
                                            "hint": "在企业微信管理后台 → 应用管理 → 打开任一应用的「网页授权及JS-SDK」页面，复制地址栏",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            }
                        ],
                    ),
                    # ---- 折叠：高级 ----
                    {
                        "component": "VExpansionPanels",
                        "props": {"variant": "accordion", "class": "mb-3"},
                        "content": [
                            {
                                "component": "VExpansionPanel",
                                "props": {"title": "定时与超时", "elevation": 0},
                                "content": [
                                    {
                                        "component": "VExpansionPanelText",
                                        "content": [
                                            {
                                                "component": "VRow",
                                                "content": [
                                                    self._text_col("check_cron", "IP 检测周期", "*/11 * * * *", 6),
                                                    self._text_col("keepalive_cron", "Cookie 保活周期", "*/5 * * * *", 6),
                                                ],
                                            },
                                            {
                                                "component": "VRow",
                                                "content": [
                                                    self._text_col("status_cron", "失效通知周期", "0 * * * *", 4),
                                                    self._text_col("http_timeout", "HTTP 超时（秒）", "15", 4),
                                                    self._text_col("browser_timeout", "浏览器超时（秒）", "180", 4),
                                                    self._text_col("obscura_url", "Obscura CDP 地址（扫码和写入必填）", "ws://127.0.0.1:9222", 12),
                                                    self._text_col(
                                                        "obscura_token", "Obscura Token（可选）",
                                                        "仅填令牌值，免认证时留空", 12,
                                                        type="password", autocomplete="new-password",
                                                    ),
                                                ],
                                            },
                                        ],
                                    }
                                ],
                            },
                            {
                                "component": "VExpansionPanel",
                                "props": {"title": "Cookie 与登录", "elevation": 0},
                                "content": [
                                    {
                                        "component": "VExpansionPanelText",
                                        "content": [
                                            {
                                                "component": "VRow",
                                                "content": [
                                                    {
                                                        "component": "VCol",
                                                        "props": {"cols": 12},
                                                        "content": [
                                                            {
                                                                "component": "VTextarea",
                                                                "props": {
                                                                    "model": "cookie_header",
                                                                    "label": "手动 Cookie（非必填）",
                                                                    "rows": 2,
                                                                    "variant": "outlined",
                                                                    "placeholder": "HeaderString 格式，如 a=1; b=2",
                                                                    "hint": "仅在 CookieCloud 与自动登录都不方便时填写",
                                                                    "persistent-hint": True,
                                                                },
                                                            }
                                                        ],
                                                    },
                                                ],
                                            },
                                            {
                                                "component": "VRow",
                                                "content": [
                                                    self._text_col("feishu_source", "失效提醒的飞书渠道名（留空使用企业微信）", "MP", 12),
                                                    self._switch_col("schedule_login", "Cookie 失效后自动登录", 12),
                                                ],
                                            },
                                            {
                                                "component": "VRow",
                                                "content": [
                                                    {
                                                        "component": "VCol",
                                                        "props": {"cols": 12},
                                                        "content": [
                                                            {
                                                                "component": "VTextarea",
                                                                "props": {
                                                                    "model": "qr_send_users",
                                                                    "label": "接收登录二维码的成员ID（非必填）",
                                                                    "rows": 1,
                                                                    "variant": "outlined",
                                                                    "placeholder": "留空则发送给全部成员",
                                                                    "hint": "企业微信 → 管理企业 → 成员与部门管理 → 成员详情 → 账号",
                                                                    "persistent-hint": True,
                                                                },
                                                            }
                                                        ],
                                                    }
                                                ],
                                            },
                                        ],
                                    }
                                ],
                            },
                            {
                                "component": "VExpansionPanel",
                                "props": {"title": "高级：自定义 IP 源", "elevation": 0},
                                "content": [
                                    {
                                        "component": "VExpansionPanelText",
                                        "content": [
                                            {
                                                "component": "VRow",
                                                "content": [
                                                    {
                                                        "component": "VCol",
                                                        "props": {"cols": 12},
                                                        "content": [
                                                            {
                                                                "component": "VTextarea",
                                                                "props": {
                                                                    "model": "ip_urls",
                                                                    "label": "自定义 IP 源",
                                                                    "rows": 2,
                                                                    "variant": "outlined",
                                                                    "placeholder": "ddns.oray.com/checkip、ipv4.icanhazip.com、v4.ipip.net、ipinfo.io/ip",
                                                                    "hint": "留空使用内置 IPv4 专用源；多个用英文逗号分隔",
                                                                    "persistent-hint": True,
                                                                },
                                                            }
                                                        ],
                                                    }
                                                ],
                                            },
                                        ],
                                    }
                                ],
                            },
                        ],
                    },
                    # ---- 使用提示 ----
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "variant": "tonal",
                            "class": "mb-2",
                            "text": "登录态失效后，向 MoviePilot 应用回复 /wecomlogin 重新扫码；若需手机验证，按 #123456 格式回复验证码。",
                        },
                    },
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "variant": "tonal",
                            "text": "HTTP 保活。扫码和写入 IP 时连接 Obscura，地址留空时保留待同步任务。",
                        },
                    },
                ],
            }
        ], {
            "enabled": False,
            "onlyonce": False,
            "notify": True,
            "debug": False,
            "check_cron": "*/11 * * * *",
            "keepalive_cron": "*/5 * * * *",
            "status_cron": "0 * * * *",
            "wechat_url": "",
            "cookie_header": "",
            "qr_send_users": "",
            "overwrite": True,
            "use_cookiecloud": True,
            "schedule_login": False,
            "ip_urls": "",
            "http_timeout": 15,
            "feishu_source": "",
            "obscura_url": "",
            "obscura_token": "",
            "browser_timeout": 180,
        }

    @staticmethod
    def _section(icon: str, title: str, items: List[dict]) -> dict:
        """生成一个带标题图标的分区卡片。"""
        return {
            "component": "VCard",
            "props": {"variant": "outlined", "class": "mb-3"},
            "content": [
                {
                    "component": "VCardText",
                    "props": {"class": "pa-4"},
                    "content": [
                        {
                            "component": "div",
                            "props": {
                                "class": "d-flex align-center ga-2 mb-3",
                            },
                            "content": [
                                {"component": "VIcon", "props": {"size": 18, "color": "primary"}, "text": icon},
                                {
                                    "component": "div",
                                    "props": {"class": "text-subtitle-2 font-weight-bold"},
                                    "text": title,
                                },
                            ],
                        },
                        {"component": "VRow", "content": items},
                    ],
                }
            ],
        }

    @staticmethod
    def _switch_col(model: str, label: str, md: int = 3) -> dict:
        return {
            "component": "VCol",
            "props": {"cols": 12, "md": md},
            "content": [
                {"component": "VSwitch", "props": {"model": model, "label": label, "density": "comfortable"}}
            ],
        }

    @staticmethod
    def _text_col(model: str, label: str, placeholder: str, md: int, **props) -> dict:
        return {
            "component": "VCol",
            "props": {"cols": 12, "md": md},
            "content": [
                {
                    "component": "VTextField",
                    "props": {
                        "model": model,
                        "label": label,
                        "placeholder": placeholder,
                        **props,
                        "variant": "outlined",
                        "density": "comfortable",
                    },
                }
            ],
        }
