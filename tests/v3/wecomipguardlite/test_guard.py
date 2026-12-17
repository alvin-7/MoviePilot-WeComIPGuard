from types import SimpleNamespace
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
    monkeypatch.setattr(plugin, '_launch_browser', MagicMock())
    monkeypatch.setattr(plugin, 'fetch_public_ip', lambda: '8.8.8.8')
    return plugin


def test_expired_with_ip_pending(guard):
    guard._pending_sync = True
    for _ in range(18):
        guard.keepalive_cookie()
        guard.check_ip()
    assert guard._pending_sync
    guard._launch_browser.assert_not_called()


def test_network_loss_keeps_last_state(guard):
    guard._cookie_valid = True
    guard._pending_sync = True
    guard.probe_cookie_http = lambda: None
    guard.keepalive_cookie()
    assert guard._cookie_valid and guard._pending_sync
    guard._launch_browser.assert_not_called()


def test_failed_auto_login_does_not_loop(guard):
    guard._schedule_login = True
    guard._scheduler = MagicMock()
    guard._wait_for_login = lambda page: False
    guard._save_qr_image = MagicMock()
    guard._launch_browser.side_effect = RuntimeError('offline')
    guard.keepalive_cookie()
    guard.login()
    for _ in range(18):
        guard.keepalive_cookie()
    guard._scheduler.add_job.assert_called_once()
    guard._launch_browser.assert_called_once()


def test_single_write_and_close_on_error(guard):
    guard._pending_sync = True
    guard.probe_cookie_http = lambda: True
    browser = guard._launch_browser.return_value
    context = browser.new_context.return_value
    context.new_page.side_effect = RuntimeError('offline')
    for _ in range(3):
        guard.keepalive_cookie()
        guard.check_ip()
    assert guard._pending_sync
    guard._launch_browser.assert_called_once()
    context.close.assert_called_once()
    browser.close.assert_called_once()


def test_recovery_writes_once(guard, monkeypatch):
    guard._pending_sync = True
    guard.probe_cookie_http = lambda: True
    monkeypatch.setattr('time.sleep', lambda seconds: None)
    page = guard._launch_browser.return_value.new_context.return_value.new_page.return_value
    page.locator.return_value.count.return_value = 0
    guard._overwrite = False
    page.locator.return_value.input_value.side_effect = ['1.1.1.1', '1.1.1.1;8.8.8.8']
    guard.keepalive_cookie()
    guard.keepalive_cookie()
    assert not guard._pending_sync
    guard._launch_browser.assert_called_once()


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
    guard._launch_browser.side_effect = RuntimeError('offline')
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
    guard._launch_browser.assert_not_called()


def test_feishu_expiration_notice(guard):
    guard._feishu_source = 'MP'
    guard._qr_send_users = 'wechat-only'
    guard.send_cookie_status()
    sent = guard.post_message.call_args.kwargs
    assert sent['source'] == 'MP' and sent['channel'] == NotificationChannel.Feishu
    assert not sent.get('userid')


def test_upgrade_uses_builtin_browser_with_previous_remote_settings(monkeypatch):
    from contextlib import ExitStack
    from app.plugins import wecomipguardlite

    plugin = WeComIPGuardLite()
    plugin._load_config({
        'enabled': True, 'obscura_url': 'ws://example.invalid/devtools/browser',
        'obscura_token': 'test-only', 'pending_sync': True, 'feishu_source': 'MP',
        'last_ip': '8.8.8.8', 'keepalive_cron': '*/7 * * * *',
    })
    launch = MagicMock()
    monkeypatch.setattr(wecomipguardlite, 'cloak_launch', launch)
    with ExitStack() as stack:
        context = plugin._browser_context(stack)
        assert context is launch.return_value.new_context.return_value
    launch.assert_called_once_with(headless=True)
    context.close.assert_called_once()
    launch.return_value.close.assert_called_once()
    assert plugin._pending_sync and plugin._current_ip == '8.8.8.8'
    assert plugin._feishu_source == 'MP' and plugin._keepalive_cron == '*/7 * * * *'
    assert 'obscura' not in str(plugin.get_form()).lower()
    assert 'obscura' not in str(plugin.get_page()).lower()


def test_qr_timeout_returns_to_feishu(guard):
    guard._scheduler = MagicMock()
    guard._save_qr_image = MagicMock()
    guard._wait_for_login = lambda page: False
    browser = guard._launch_browser.return_value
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
    guard._launch_browser.assert_not_called()


def test_login_command_dispatches_once(guard):
    guard._scheduler = MagicMock()
    commands = {item['cmd']: item for item in guard.get_command()}
    login = commands['/wecomlogin']
    event = SimpleNamespace(event_data=dict(login['data'], channel='飞书', source='MP', user='caller'))
    guard.on_plugin_action(event)
    guard.receive_message(SimpleNamespace(event_data={'text': '/wecomlogin'}))
    guard._scheduler.add_job.assert_called_once()
    assert guard._scheduler.add_job.call_args.kwargs['kwargs']['route']['userid'] == 'caller'
