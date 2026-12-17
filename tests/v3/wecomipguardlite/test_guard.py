import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest
from app.plugins.wecomipguardlite import WeComIPGuardLite, NotificationChannel


@pytest.fixture
def guard(monkeypatch, tmp_path):
    plugin = WeComIPGuardLite()
    plugin._qr_path = str(tmp_path / "QR.png")
    plugin._enabled = True
    plugin._urls = ['https://work.weixin.qq.com/wework_admin/frame#/apps/test']
    plugin._current_ip = '8.8.8.8'
    plugin._use_cookiecloud = False
    monkeypatch.setattr(plugin, 'update_config', MagicMock())
    monkeypatch.setattr(plugin, 'post_message', MagicMock())
    plugin._obscura_url = 'ws://obscura:9222'
    playwright = ModuleType('playwright.sync_api')
    playwright.sync_playwright = MagicMock()
    monkeypatch.setitem(sys.modules, 'playwright.sync_api', playwright)
    client = playwright.sync_playwright.return_value.__enter__.return_value.chromium
    client.launch.side_effect = AssertionError('unexpected local browser launch')
    plugin.connector = client.connect_over_cdp
    monkeypatch.delenv('OBSCURA_CDP_TOKEN', raising=False)
    monkeypatch.setattr(plugin, 'fetch_public_ip', lambda: '8.8.8.8')
    return plugin


def test_expired_with_ip_pending(guard):
    guard._pending_sync = True
    for _ in range(18):
        guard.keepalive_cookie()
        guard.check_ip()
    assert guard._pending_sync
    guard.connector.assert_not_called()


def test_network_loss_keeps_last_state(guard):
    guard._cookie_valid = True
    guard._pending_sync = True
    guard.probe_cookie_http = lambda: None
    guard.keepalive_cookie()
    assert guard._cookie_valid and guard._pending_sync
    guard.connector.assert_not_called()


def test_failed_auto_login_does_not_loop(guard):
    guard._schedule_login = True
    guard._scheduler = MagicMock()
    guard._wait_for_login = lambda page: False
    guard._save_qr_image = MagicMock()
    guard.connector.side_effect = RuntimeError('offline')
    guard.keepalive_cookie()
    guard.login()
    for _ in range(18):
        guard.keepalive_cookie()
    guard._scheduler.add_job.assert_called_once()
    guard.connector.assert_called_once()


def test_single_write_and_close_on_error(guard):
    guard._pending_sync = True
    guard.probe_cookie_http = lambda: True
    browser = guard.connector.return_value
    context = browser.new_context.return_value
    context.new_page.side_effect = RuntimeError('offline')
    for _ in range(3):
        guard.keepalive_cookie()
        guard.check_ip()
    assert guard._pending_sync
    guard.connector.assert_called_once()
    context.close.assert_called_once()
    browser.close.assert_called_once()


def test_recovery_writes_once(guard, monkeypatch):
    guard._pending_sync = True
    guard.probe_cookie_http = lambda: True
    monkeypatch.setattr('time.sleep', lambda seconds: None)
    page = guard.connector.return_value.new_context.return_value.new_page.return_value
    page.locator.return_value.count.return_value = 0
    guard._overwrite = False
    page.locator.return_value.input_value.side_effect = ['1.1.1.1', '1.1.1.1;8.8.8.8']
    guard.keepalive_cookie()
    guard.keepalive_cookie()
    assert not guard._pending_sync
    guard.connector.assert_called_once()


def test_feishu_action_and_login(guard):
    guard._qr_send_users = 'wechat-only'
    guard._scheduler = MagicMock()
    data = dict(channel='飞书', source='MP', user='caller', action='wecomipguard')
    guard.on_plugin_action(SimpleNamespace(event_data=data))
    reply = guard.post_message.call_args.kwargs
    assert reply['channel'] == NotificationChannel.Feishu
    assert reply['source'] == 'MP' and reply['userid'] == 'caller'
    data.update(action='wecomlogin', original_chat_id='conversation')
    guard.on_plugin_action(SimpleNamespace(event_data=data))
    job = guard._scheduler.add_job.call_args.kwargs
    route = job['kwargs']['route']
    assert route['original_chat_id'] == 'conversation'
    assert route['userid'] == 'caller' and route['source'] == 'MP'
    guard.connector.side_effect = RuntimeError('offline')
    job['func'](**job['kwargs'])
    assert guard.post_message.call_args.kwargs['channel'] == NotificationChannel.Feishu
    assert guard._login_route is None



def test_concurrent_keepalive(guard):
    guard._pending_sync = True
    guard.probe_cookie_http = MagicMock(return_value=True)
    with guard._work_lock:
        guard.keepalive_cookie()
        guard.check_ip()
    guard.probe_cookie_http.assert_not_called()
    guard.connector.assert_not_called()


def test_feishu_expiration_notice(guard):
    guard._feishu_source = 'MP'
    guard._qr_send_users = 'wechat-only'
    guard.send_cookie_status()
    sent = guard.post_message.call_args.kwargs
    assert sent['source'] == 'MP' and sent['channel'] == NotificationChannel.Feishu
    assert not sent.get('userid')


def test_unconfigured_upgrade_retains_pending_ip(guard):
    guard._obscura_url = ''
    guard._pending_sync = True
    guard._scheduler = MagicMock()
    guard._schedule_login = True
    guard.keepalive_cookie()
    guard.on_plugin_action(SimpleNamespace(event_data=dict(
        channel='飞书', source='MP', user='caller', action='wecomlogin'
    )))
    assert 'Obscura' in guard.post_message.call_args.kwargs['title']
    guard._scheduler.add_job.assert_not_called()
    guard.probe_cookie_http = lambda: True
    guard.check_ip()
    assert guard._pending_sync and 'Obscura' in guard._sync_result
    guard.connector.assert_not_called()


def test_cdp_failure_preserves_pending_and_limits_retries(guard, monkeypatch):
    monkeypatch.setenv('OBSCURA_CDP_TOKEN', 'test-only')
    guard.connector.side_effect = RuntimeError('disconnected')
    guard._pending_sync = True
    guard.probe_cookie_http = lambda: True
    guard.check_ip()
    guard.keepalive_cookie()
    guard.connector.assert_called_once_with(
        guard._obscura_url, headers={'Authorization': 'Bearer test-only'}, timeout=15000
    )
    assert guard._pending_sync and 'Obscura' in guard._sync_result
    assert 'test-only' not in guard._sync_result


def test_qr_timeout_returns_to_feishu(guard):
    guard._scheduler = MagicMock()
    guard._save_qr_image = MagicMock()
    guard._wait_for_login = lambda page: False
    browser = guard.connector.return_value
    page = browser.new_context.return_value.new_page.return_value
    page.url = 'https://example.invalid/'
    page.frame_locator.return_value.locator.return_value.get_attribute.return_value = '/test.png'
    guard.on_plugin_action(SimpleNamespace(event_data=dict(
        channel='飞书', source='MP', user='caller', original_chat_id='chat', action='wecomlogin'
    )))
    job = guard._scheduler.add_job.call_args.kwargs
    job['func'](**job['kwargs'])
    messages = [call.kwargs for call in guard.post_message.call_args_list]
    assert any(msg.get('native_image') and msg.get('private_delivery') for msg in messages)
    assert all(msg['source'] == 'MP' and msg['userid'] == 'caller' for msg in messages)
    assert messages[-1]['title'] == '登录失败'
    browser.close.assert_called_once()
    guard._scheduler.add_job.assert_called_once()


def test_http_login_page_never_launches_browser(guard, monkeypatch):
    guard._pending_sync = True
    guard._cookie_valid = True
    guard._cookie_pairs = lambda: {'test': 'test'}
    session = MagicMock()
    monkeypatch.setattr('requests.Session', session)
    resp = session.return_value.__enter__.return_value.get.return_value
    resp.status_code = 200
    resp.text = '<div class="login_stage_title_text">login</div>'
    for _ in range(18):
        guard.keepalive_cookie()
    assert not guard._cookie_valid and guard._pending_sync
    assert session.return_value.__exit__.call_count == 18
    guard.connector.assert_not_called()


def test_login_command_dispatches_once(guard):
    guard._scheduler = MagicMock()
    commands = {item['cmd']: item for item in guard.get_command()}
    login = commands['/wecomlogin']
    event = SimpleNamespace(event_data=dict(login['data'], channel='飞书', source='MP', user='caller'))
    guard.on_plugin_action(event)
    guard.receive_message(SimpleNamespace(event_data={'text': '/wecomlogin'}))
    guard._scheduler.add_job.assert_called_once()
    assert guard._scheduler.add_job.call_args.kwargs['kwargs']['route']['userid'] == 'caller'


@pytest.mark.parametrize(
    'configured, environment, expected',
    [
        (' plugin-test ', 'env-test', 'plugin-test'),
        (None, 'env-test', 'env-test'),
        ('', None, None),
        ('   ', '  ', None),
    ],
)
def test_cdp_optional_auth_after_reload(guard, monkeypatch, configured, environment, expected):
    if environment is not None:
        monkeypatch.setenv('OBSCURA_CDP_TOKEN', environment)
    config = dict(enabled=True, obscura_url=guard._obscura_url, last_ip=guard._current_ip,
                  pending_sync=True, wechat_url=guard._urls[0])
    if configured is not None:
        config['obscura_token'] = configured
    guard._load_config(config)
    guard.probe_cookie_http = lambda: True
    guard.connector.side_effect = RuntimeError('test connection closed')
    guard.check_ip()
    guard.connector.assert_called_once()
    headers = guard.connector.call_args.kwargs.get('headers')
    assert headers == ({'Authorization': 'Bearer ' + expected} if expected else None)
    saved = guard.update_config.call_args.args[0]
    assert saved['obscura_token'] == (configured or '').strip()
    assert 'obscura_token' not in guard.api_status()


def test_detail_button_checks_saved_connection_only(guard):
    guard._pending_sync = True
    button = next(item for item in guard.get_page() if item.get('text') == '测试 Obscura 连接')
    click = button['events']['click']
    route = next(r for r in guard.get_api() if 'plugin/WeComIPGuardLite' + r['path'] == click['api'])
    assert click['method'] in route['methods'] and route['auth'] == 'bear'
    browser = guard.connector.return_value
    context = browser.new_context.return_value
    page = context.new_page.return_value
    page.evaluate.return_value = 'complete'
    page.is_closed.return_value = True
    response = route['endpoint']()
    assert isinstance(response, route['response_model'])
    payload = response.model_dump(mode='json')
    assert set(payload) == {'success', 'message', 'data'}
    assert payload['success'] is True and isinstance(payload['message'], str)
    assert payload['data']['success'] is True
    assert '连接成功' in str(guard.get_page())
    page.goto.assert_not_called()
    context.add_cookies.assert_not_called()
    page.close.assert_called_once()
    context.close.assert_called_once()
    browser.close.assert_called_once()
    guard.update_config.assert_not_called()
    guard.post_message.assert_not_called()
    assert guard._pending_sync


def test_connection_test_handles_missing_address_and_busy_plugin(guard):
    with guard._work_lock:
        assert not guard.api_test_obscura().data.success
    guard._obscura_url = ''
    assert not guard.api_test_obscura().data.success
    guard.connector.assert_not_called()


def test_connection_test_redacts_rejections(guard):
    guard.connector.side_effect = RuntimeError('403 Forbidden secret-test-value')
    response = guard.api_test_obscura()
    assert response.success is True
    result = response.data.model_dump()
    assert not result['success'] and '403' in result['message']
    assert 'secret-test-value' not in str(guard.get_page())
    guard._reset_config()
    assert '403' not in str(guard._obscura_test_result)


def test_cleanup_failure_is_not_reported_as_success(guard):
    browser = guard.connector.return_value
    context = browser.new_context.return_value
    context.new_page.return_value.evaluate.return_value = 'complete'
    context.close.side_effect = RuntimeError('cleanup failed')
    response = guard.api_test_obscura()
    assert response.success is True
    result = response.data.model_dump()
    assert not result['success'] and '释放' in result['message']
    browser.close.assert_called_once()


def test_login_detects_already_rendered_app_without_navigation_event(guard):
    page = MagicMock()
    page.url = guard._urls[0]
    page.locator.return_value.first.is_visible.return_value = True
    assert guard._wait_for_login(page)
    page.wait_for_timeout.assert_not_called()


def test_login_waits_for_app_after_document_switch(guard):
    page = MagicMock()
    page.url = guard._urls[0]
    page.locator.return_value.first.is_visible.side_effect = [
        RuntimeError('Object belongs to a different execution context'), False, True,
    ]
    assert guard._wait_for_login(page)
    assert page.wait_for_timeout.call_count == 2


def test_login_redirect_to_login_page_does_not_succeed(guard, monkeypatch):
    page = MagicMock()
    page.url = 'https://work.weixin.qq.com/wework_admin/loginpage_wx'
    page.locator.return_value.first.is_visible.return_value = False
    times = iter([0, 1, 121])
    monkeypatch.setattr('time.monotonic', lambda: next(times, 121))
    assert not guard._wait_for_login(page)


def test_obscura_error_is_summarized_without_page_content(guard):
    guard._wait_for_login = lambda page: False
    guard._save_qr_image = MagicMock()
    page = guard.connector.return_value.new_context.return_value.new_page.return_value
    page.url = 'https://example.invalid/'
    page.frame_locator.return_value.locator.return_value.get_attribute.return_value = '/test.png'
    def report_error(event, handler):
        if event == 'pageerror':
            handler(Exception('Blocked cross-origin Window access PRIVATE'))

    page.on.side_effect = report_error
    guard.login()
    reason = guard.post_message.call_args.kwargs['text']
    assert '跨域窗口' in reason and 'PRIVATE' not in reason
    assert not guard._cookie_valid


def test_login_lands_on_dashboard_then_opens_configured_app_once(guard):
    page = MagicMock()
    page.url = 'https://work.weixin.qq.com/wework_admin/frame#/index'
    page.locator.return_value.first.is_visible.side_effect = [False, False, True]
    assert guard._wait_for_login(page)
    page.goto.assert_called_once_with(guard._urls[0], wait_until='domcontentloaded', timeout=15000)


def test_obscura_anchor_compatibility(guard):
    """复现 Obscura 把 href 放在 Element 父级的情况。"""
    import shutil
    import subprocess

    node = shutil.which('node')
    if not node:
        pytest.skip('需要 Node.js 执行 DOM 属性兼容性测试')
    script = """
        const assert = require('node:assert/strict');
        class Element {
            get href() { return this.value; }
            set href(value) { this.value = value; }
        }
        class HTMLAnchorElement extends Element {}
        const window = {HTMLAnchorElement};
        const location = {origin: 'https://example.org'};
        const proto = HTMLAnchorElement.prototype;
        const descriptor = () => Object.getOwnPropertyDescriptor(proto, 'href');
        const install = () => { %s };
        install();
        assert.equal(descriptor(), undefined);
        location.origin = 'https://work.weixin.qq.com';
        install();
        const original = descriptor();
        const setter = function(value) { original.set.call(this, value); };
        Object.defineProperty(proto, 'href', {set: setter});
        install();
        assert.equal(descriptor().set, setter);
        const link = new HTMLAnchorElement();
        link.href = 'https://example.org/test';
        assert.equal(link.href, 'https://example.org/test');
    """ % guard._anchor_compat
    subprocess.run([node, '-e', script], check=True, timeout=10)
