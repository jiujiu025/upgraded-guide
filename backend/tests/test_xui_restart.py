"""重启 Xray 的路径与失败判定。

线上事故（2026-11-29，ORD-20261129-96B00E88 / US-02-1）：
    /panel/server/restartXrayService=404
    /panel/api/server/restartXray=404
    /panel/server/restartXray=404
三条候选路径全 404，订单卡在「入站已建，待出站」。四个要点：

1. 路径——新版 3x-ui 的重启挂在 ``/panel/xray/restartXrayService``（Xray 接口同组），
   不是 ``/panel/server/*``；老版本路径保留作回退；
2. 判定——``/panel/*`` 下的 404 是"这个版本没有这个路径"，可以继续试；登录组
   （非 ``/panel/`` 前缀）404 是被重定向到登录页，必须立刻停；
3. 拒绝——``{"success": false}`` 是服务端明确拒绝（xray 没跑 / 开关关着），换路径无用；
4. 开关——面板关掉 Xray 重启时所有路径都是 404，要单独说清楚，且探测失败不能误判。
"""
from __future__ import annotations

import httpx
import pytest

from app.services.xui_client import XuiClient, XuiError, XuiRestartDisabled


@pytest.fixture
def client():
    item = XuiClient(base_url="https://panel.example:54321/secret", api_token="tok")
    item._logged_in = True
    yield item
    item.close()


def _patch(monkeypatch, handler):
    def fake_raw(self, method, path, **kwargs):
        return handler(method, path, **kwargs)

    monkeypatch.setattr(XuiClient, "_raw", fake_raw)


def test_restart_prefers_xray_group_path(client, monkeypatch):
    """新版面板：第一条就命中 /panel/xray/restartXrayService，不再打 server 组。"""
    seen: list[tuple[str, str]] = []

    def handler(method, path, **_kw):
        seen.append((method, path))
        if path == "/panel/setting/xraySetting":
            return (404, "")
        return (200, {"success": True, "msg": "Xray restarted"})

    _patch(monkeypatch, handler)
    client.restart_xray()
    posts = [path for method, path in seen if method == "POST" and "restart" in path.lower()]
    assert posts == ["/panel/xray/restartXrayService"]


def test_restart_falls_back_to_old_server_path(client, monkeypatch):
    """老版本只有 /panel/server/restartXrayService：/panel/ 下 404 要能继续试。"""
    def handler(method, path, **_kw):
        if path == "/panel/xray/restartXrayService":
            return (404, "404 page not found")
        if path == "/panel/setting/xraySetting":
            return (404, "")
        return (200, {"success": True, "msg": "Xray restarted"})

    _patch(monkeypatch, handler)
    client.restart_xray()


def test_restart_reports_all_paths_when_none_match(client, monkeypatch):
    """三条都 404（老版本且登录组前缀也不对）时，错误里要能看到每一条。"""
    def handler(method, path, **_kw):
        return (404, "404 page not found")

    _patch(monkeypatch, handler)
    with pytest.raises(XuiError) as excinfo:
        client.restart_xray()
    message = str(excinfo.value)
    assert excinfo.value.code == "XUI_RESTART"
    assert "/panel/xray/restartXrayService=404" in message
    assert "/panel/server/restartXrayService=404" in message


def test_restart_reports_rejected_instead_of_trying_more_paths(client, monkeypatch):
    """登录组返回 success:false = 服务端明确拒绝，不能当成"路径不对"继续换。"""
    seen: list[str] = []

    def handler(method, path, **_kw):
        seen.append(path)
        if path == "/panel/xray/restartXrayService":
            return (200, {"success": False, "msg": "xray is not running"})
        return (200, {"success": True})

    _patch(monkeypatch, handler)
    with pytest.raises(XuiError) as excinfo:
        client.restart_xray()
    assert "xray is not running" in str(excinfo.value)
    assert seen.count("/panel/xray/restartXrayService") == 1
    assert "/panel/server/restartXrayService" not in seen


def test_restart_stops_at_login_route_404(client, monkeypatch):
    """登录组 404（被重定向到登录页）说明前缀不存在，这三个候选都要试到。"""
    seen: list[tuple[str, str]] = []

    def handler(method, path, **_kw):
        seen.append((method, path))
        return (404, "<html>login</html>")

    _patch(monkeypatch, handler)
    with pytest.raises(XuiError) as excinfo:
        client.restart_xray()
    assert excinfo.value.code == "XUI_RESTART"
    posts = [path for method, path in seen if method == "POST" and "restart" in path.lower()]
    assert posts == [
        "/panel/xray/restartXrayService",
        "/panel/server/restartXrayService",
        "/panel/api/server/restartXray",
    ]
    # 失败原因要能让人看出"试了哪几条、都是什么码"
    assert "=404" in str(excinfo.value)


def test_restart_switch_off_gives_actionable_reason(client, monkeypatch):
    """面板关掉 Xray 重启时（全部 404），要提示去设置里打开，而不是抛「都 404」。"""
    calls: list[tuple[str, str]] = []

    def handler(method, path, **_kw):
        calls.append((method, path))
        if path == "/panel/api/server/status":
            return (200, {"success": True, "obj": {"xray": {"state": "running"}}})
        if path == "/panel/setting/xraySetting":
            return (200, {"success": True, "obj": {"xraySetting": {"restartXrayOnWeb": False}}})
        return (404, "xray restart disabled")

    _patch(monkeypatch, handler)
    with pytest.raises(XuiRestartDisabled) as excinfo:
        client.restart_xray()
    assert "设置" in str(excinfo.value)
    assert not any("restart" in path.lower() and method == "POST" for method, path in calls)


def test_restart_switch_on_does_not_block(client, monkeypatch):
    """开关是开的：照常重启。"""
    calls: list[tuple[str, str]] = []

    def handler(method, path, **_kw):
        calls.append((method, path))
        if path == "/panel/api/server/status":
            return (200, {"success": True, "obj": {"xray": {"state": "running"}}})
        if path == "/panel/setting/xraySetting":
            return (200, {"success": True, "obj": {
                "xraySetting": {"restartXrayOnWeb": True},
            }})
        return (200, {"success": True})

    _patch(monkeypatch, handler)
    client.restart_xray()
    assert calls[-1] == ("POST", "/panel/xray/restartXrayService")


def test_restart_switch_lookup_failure_still_tries(client, monkeypatch):
    """探测开关本身失败（旧版本没这个路径）就照常重启，不能因为探测把交付拦住。"""
    calls: list[tuple[str, str]] = []

    def handler(method, path, **_kw):
        calls.append((method, path))
        if path == "/panel/api/server/status":
            return (404, "")
        if path == "/panel/setting/xraySetting":
            return (404, "")
        return (200, {"success": True})

    _patch(monkeypatch, handler)
    client.restart_xray()
    assert calls[-1] == ("POST", "/panel/xray/restartXrayService")


def test_xray_stopped_is_not_reported_as_switch_off(client, monkeypatch):
    """xray 没在跑是配置问题，不是开关问题：不要误报成「去设置里打开」。"""
    def handler(method, path, **_kw):
        if path == "/panel/api/server/status":
            return (200, {"success": True, "obj": {"xray": {"state": "stop"}}})
        if path == "/panel/setting/xraySetting":
            return (200, {"success": True, "obj": {"xraySetting": {"restartXrayOnWeb": False}}})
        return (404, "")

    _patch(monkeypatch, handler)
    with pytest.raises(XuiError) as excinfo:
        client.restart_xray()
    assert excinfo.value.code == "XUI_RESTART"


def test_template_saved_but_restart_failed_is_not_success(client, monkeypatch):
    """保存成功、重启失败必须抛错：模板没生效，客户连上去就是不通。"""
    calls: list[str] = []

    def handler(method, path, **_kw):
        calls.append(path)
        if path == "/panel/setting/xraySetting":
            return (404, "")
        if "restart" in path.lower():
            return (500, "boom")
        return (200, {"success": True})

    _patch(monkeypatch, handler)
    client.save_xray_template({"outbounds": [], "routing": {"rules": []}})
    with pytest.raises(XuiError):
        client.restart_xray()
    assert calls[0] == "/panel/xray/update"


def test_network_error_is_not_swallowed(monkeypatch):
    item = XuiClient(base_url="https://panel.example:54321/secret", api_token="tok")
    item._logged_in = True

    def boom(*_a, **_kw):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(item.client, "request", boom)
    with pytest.raises(XuiError) as excinfo:
        item.restart_xray()
    assert excinfo.value.code == "XUI_NETWORK"
    item.close()
