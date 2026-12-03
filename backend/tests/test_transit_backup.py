"""面板备份与迁移：备份要能原样重建，恢复要认端口冲突。

最关键的约束：端口、UUID、reality 私钥、shortId 必须原样带过去，
否则客户手里的链接就废了，迁移等于让所有客户重新配置一次。
"""
import gzip
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import hash_password
from app.db import get_db
from app.main import app
from app.models import TransitBackup, TransitVps, User
from app.models.base import Base
from app.services import transit_backup_service, transit_service  # noqa: F401


class FakePanel:
    def __init__(self, inbounds=None, xray=None, fail=None):
        self.inbounds = inbounds if inbounds is not None else []
        self.xray = xray or {
            "outbounds": [
                {"tag": "direct", "protocol": "freedom"},
                {"tag": "blocked", "protocol": "blackhole"},
                {"tag": "socks-ORD-1-1", "protocol": "socks",
                 "settings": {"servers": [{"address": "1.2.3.4", "port": 1080}]}},
            ],
            "routing": {"domainStrategy": "AsIs", "rules": [
                {"type": "field", "inboundTag": ["api"], "outboundTag": "api"},
                {"type": "field", "inboundTag": ["inbound-52000"], "outboundTag": "socks-ORD-1-1"},
            ]},
        }
        self.fail = fail
        self.added = []
        self.saved = 0
        self.restarts = 0

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None

    def list_inbounds(self):
        return self.inbounds

    def used_ports(self):
        return {int(item["port"]) for item in self.inbounds}

    # --- V1：面板原生整库快照 ---
    def export_database(self):
        if self.fail:
            raise self.fail
        # 造一个 1KB 的假 SQLite 文件头 + 填充，够通过"内容过短"的防呆检查
        return b"SQLite format 3\x00" + b"x" * 1200, ".db"

    def import_database(self, content, filename):
        if self.fail:
            raise self.fail
        self.imported = {"content": content, "filename": filename}

    def add_inbound(self, payload):
        if self.fail:
            raise self.fail
        self.added.append(payload)
        self.inbounds.append({"id": len(self.inbounds) + 1, "port": payload["port"],
                              "tag": f"inbound-{payload['port']}", **payload})
        return {"id": len(self.inbounds)}

    def get_xray_template(self):
        return json.loads(json.dumps(self.xray))

    def save_xray_template(self, config):
        self.xray = config
        self.saved += 1

    def restart_xray(self):
        self.restarts += 1


SAMPLE_INBOUND = {
    "id": 7, "port": 52000, "tag": "inbound-52000", "remark": "越南-5.6.7.8",
    "protocol": "vless", "enable": True, "up": 100, "down": 200, "total": 0,
    "settings": json.dumps({"clients": [{"id": "uuid-b", "flow": "", "email": "ORD-1-1"}],
                            "decryption": "none"}),
    "streamSettings": json.dumps({"security": "reality", "realitySettings": {
        "privateKey": "priv-key", "shortIds": ["d816"], "serverNames": ["yahoo.com"]}}),
    "sniffing": json.dumps({"enabled": True}),
}


@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("TRANSIT_BACKUP_DIR", str(tmp_path / "backups"))
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    db = Session()

    root = User(username="root", password_hash=hash_password("Admin_123456"),
                role="super_admin", display_name="超级管理员")
    ops = User(username="ops", password_hash=hash_password("Admin_123456"),
               role="admin", display_name="管理员")
    db.add_all([root, ops])
    source = TransitVps(name="HK-01", group_code="hk", base_url="https://old.example.com/x",
                        username="admin", connect_host="9.9.9.9",
                        reality_private_key=None, reality_public_key=None, reality_short_id=None,
                        port_start=52000, port_end=52999, max_inbounds=200, is_enabled=True)
    target = TransitVps(name="HK-02", group_code="hk", base_url="https://new.example.com/x",
                        username="admin", connect_host="8.8.8.8",
                        reality_private_key=None, reality_public_key=None, reality_short_id=None,
                        port_start=52000, port_end=52999, max_inbounds=200, is_enabled=False)
    db.add_all([source, target])
    db.commit()

    def override_db():
        session = Session()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_db
    client = TestClient(app)
    yield {"client": client, "db": db, "source": source, "target": target, "tmp": tmp_path}
    app.dependency_overrides.clear()
    db.close()
    engine.dispose()


def login(client, username="root") -> dict:
    response = client.post("/api/auth/login", json={"username": username, "password": "Admin_123456"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_backup_contains_everything_needed_to_rebuild(api, monkeypatch):
    panel = FakePanel(inbounds=[SAMPLE_INBOUND])
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: panel)

    client = api["client"]
    headers = login(client)
    response = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["inbound_count"] == 1
    assert body["outbound_count"] == 3
    assert body["rule_count"] == 2
    assert body["status"] == "ready"

    path = api["tmp"] / "backups" / body["filename"]
    assert path.exists()
    payload = json.loads(gzip.decompress(path.read_bytes()).decode("utf-8"))
    inbound = payload["inbounds"][0]
    # 端口、UUID、私钥、shortId 缺一不可，否则客户链接会失效
    assert inbound["port"] == 52000
    assert "uuid-b" in inbound["settings"]
    assert "priv-key" in inbound["streamSettings"]
    assert payload["xray"]["outbounds"][2]["tag"] == "socks-ORD-1-1"


def test_only_super_admin_can_touch_backups(api, monkeypatch):
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: FakePanel(inbounds=[SAMPLE_INBOUND]))
    headers = login(api["client"], "ops")
    response = api["client"].post(f"/api/admin/transit/vps/{api['source'].id}/backups", headers=headers)
    assert response.status_code == 403


def test_restore_dry_run_reports_conflicts_without_writing(api, monkeypatch):
    source_panel = FakePanel(inbounds=[SAMPLE_INBOUND])
    target_panel = FakePanel(inbounds=[{"id": 1, "port": 52000, "remark": "已占用"}])
    monkeypatch.setattr(transit_service, "XuiClient",
                        lambda *a, **k: source_panel if "old" in str(a[0]) else target_panel)

    client = api["client"]
    headers = login(client)
    backup = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups", headers=headers).json()

    plan = client.post(f"/api/admin/transit/backups/{backup['id']}/restore",
                       json={"target_vps_id": api["target"].id, "dry_run": True},
                       headers=headers).json()
    assert plan["dry_run"] is True
    assert plan["conflicts"] == [52000]
    assert plan["will_create"] == 0
    assert target_panel.added == []


def test_restore_rebuilds_inbounds_and_xray(api, monkeypatch):
    source_panel = FakePanel(inbounds=[SAMPLE_INBOUND])
    target_panel = FakePanel(inbounds=[])
    monkeypatch.setattr(transit_service, "XuiClient",
                        lambda *a, **k: source_panel if "old" in str(a[0]) else target_panel)

    client = api["client"]
    headers = login(client)
    backup = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups", headers=headers).json()

    plan = client.post(f"/api/admin/transit/backups/{backup['id']}/restore",
                       json={"target_vps_id": api["target"].id, "dry_run": False},
                       headers=headers).json()
    assert plan["created"] == [52000]
    assert plan["skipped"] == []

    added = target_panel.added[0]
    assert added["port"] == 52000
    assert "uuid-b" in added["settings"]
    assert "priv-key" in added["streamSettings"]
    # 目标面板自带 direct/blocked 不能被重复添加，备份里的 socks 出站要补上
    tags = [item["tag"] for item in target_panel.xray["outbounds"]]
    assert tags.count("direct") == 1
    assert "socks-ORD-1-1" in tags
    assert target_panel.saved == 1 and target_panel.restarts == 1

    # 按 id 找：V2 恢复现在会额外生成一份回滚点快照，列表 [0] 未必是被恢复的那份
    listed = client.get("/api/admin/transit/backups", headers=headers).json()
    detail = next(item for item in listed if item["id"] == backup["id"])
    assert detail["status"] == "restored"
    assert detail["restored_to_vps_id"] == api["target"].id
    # 回滚点确实生成了
    assert any(item["note"] and "前置快照" in item["note"] for item in listed)


def test_download_returns_archive(api, monkeypatch):
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: FakePanel(inbounds=[SAMPLE_INBOUND]))
    client = api["client"]
    headers = login(client)
    backup = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups", headers=headers).json()

    response = client.get(f"/api/admin/transit/backups/{backup['id']}/download", headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/gzip")
    payload = json.loads(gzip.decompress(response.content).decode("utf-8"))
    assert payload["vps"]["name"] == "HK-01"


def test_delete_removes_file_and_record(api, monkeypatch):
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: FakePanel(inbounds=[SAMPLE_INBOUND]))
    client = api["client"]
    headers = login(client)
    backup = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups", headers=headers).json()
    path = api["tmp"] / "backups" / backup["filename"]
    assert path.exists()

    assert client.delete(f"/api/admin/transit/backups/{backup['id']}", headers=headers).status_code == 200
    assert not path.exists()
    assert api["db"].scalar(select(TransitBackup)) is None


def test_migration_backs_up_both_panels_and_moves_records(api, monkeypatch):
    """迁移 = 备份源 → 备份目标（回滚点）→ 恢复到目标 → 记录改指向。"""
    from app.models import Region, Customer, Order, Order as OrderModel, Product
    from app.services import transit_migration_service as migration

    source_panel = FakePanel(inbounds=[SAMPLE_INBOUND], xray={
        "outbounds": [{"tag": "socks-ORD-1-1", "protocol": "socks",
                       "settings": {"servers": [{"address": "1.2.3.4", "port": 1080}]}}],
        "routing": {"rules": [{"type": "field", "inboundTag": ["inbound-52000"],
                               "outboundTag": "socks-ORD-1-1"}]},
    })
    target_panel = FakePanel(inbounds=[])
    monkeypatch.setattr(transit_service, "XuiClient",
                        lambda *a, **k: source_panel if "old" in str(a[0]) else target_panel)

    db = api["db"]
    # 迁移后新单要落到目标机，目标必须是启用的
    api["target"].is_enabled = True
    db.commit()

    client = api["client"]
    headers = login(client)

    response = client.post("/api/admin/transit/migrate", json={
        "source_vps_id": api["source"].id, "target_vps_id": api["target"].id, "dry_run": True,
    }, headers=headers)
    assert response.status_code == 200, response.text
    plan = response.json()
    assert plan["dry_run"] is True
    # 两台连接地址不同 → 需要改 DNS
    assert plan["requires_dns"] is True

    done = client.post("/api/admin/transit/migrate", json={
        "source_vps_id": api["source"].id, "target_vps_id": api["target"].id, "dry_run": False,
    }, headers=headers)
    assert done.status_code == 200, done.text
    result = done.json()
    # 目标机原本是空的（这个 fixture 里没有中转记录），入站靠恢复建出来
    assert result["restored"]["created"] == [52000]
    assert result["provisions"] == 0
    # 必须留下回滚点，否则点错了没法退
    assert result["rollback_backup_id"]

    rollback = db.get(TransitBackup, result["rollback_backup_id"])
    assert rollback.note.startswith("迁移回滚点")
    assert rollback.vps_id == api["target"].id


def test_migration_rejects_same_or_disabled_target(api, monkeypatch):
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: FakePanel(inbounds=[]))
    client = api["client"]
    headers = login(client)

    same = client.post("/api/admin/transit/migrate", json={
        "source_vps_id": api["source"].id, "target_vps_id": api["source"].id,
    }, headers=headers)
    assert same.status_code == 400

    api["target"].is_enabled = False
    api["db"].commit()
    disabled = client.post("/api/admin/transit/migrate", json={
        "source_vps_id": api["source"].id, "target_vps_id": api["target"].id,
    }, headers=headers)
    assert disabled.status_code == 400
    assert "停用" in disabled.json()["detail"]


def test_rollback_requires_a_rollback_point(api, monkeypatch):
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: FakePanel(inbounds=[SAMPLE_INBOUND]))
    client = api["client"]
    headers = login(client)
    backup = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups", headers=headers).json()

    response = client.post(f"/api/admin/transit/migrations/{backup['id']}/rollback", headers=headers)
    assert response.status_code == 400
    assert "回滚点" in response.json()["detail"]


def test_backup_with_broken_credentials_reports_409_not_500(api, monkeypatch):
    """凭据解不开时必须给"去重新录入密码"，不能是 500「服务暂时不可用」。

    线上现象（2026-11-30）：点「立即备份」直接报服务不可用。
    根因是 ``panel_credentials`` 抛的 TransitCredentialError 没被 create_backup 接住，
    一路冒到全局异常处理器，前端只能显示 5xx 的统一兜底文案。
    换加密密钥、改过机器名、密文被截断都会走到这条路径。
    """
    from app.services.transit_credentials import TransitCredentialError

    def explode(*_args, **_kwargs):
        raise TransitCredentialError("中转机凭据无法解密，请检查加密密钥或重新录入")

    monkeypatch.setattr(transit_backup_service, "panel_credentials", explode)

    client = api["client"]
    headers = login(client)
    response = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups", headers=headers)

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    # 用户需要看到"怎么修"，而不只是一句"不可用"
    assert "无法解密" in detail
    assert "重新录入" in detail


def test_backup_with_broken_credentials_reports_409_not_500(api, monkeypatch):
    """凭据解不开时必须给"去重新录入密码"，不能是 500「服务暂时不可用」。

    线上现象（2026-11-30）：点「立即备份」直接报服务不可用。
    根因是 ``panel_credentials`` 抛的 TransitCredentialError 没被 create_backup 接住，
    一路冒到全局异常处理器，前端只能显示 5xx 的统一兜底文案。
    换加密密钥、改过机器名、密文被截断都会走到这条路径。
    """
    from app.services.transit_credentials import TransitCredentialError

    def explode(*_args, **_kwargs):
        raise TransitCredentialError("中转机凭据无法解密，请检查加密密钥或重新录入")

    monkeypatch.setattr(transit_backup_service, "panel_credentials", explode)

    client = api["client"]
    headers = login(client)
    response = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups", headers=headers)

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    # 用户需要看到"怎么修"，而不只是一句"不可用"
    assert "无法解密" in detail
    assert "重新录入" in detail


def test_backup_doctor_pinpoints_credential_failure(api, monkeypatch):
    """体检接口要能指出卡在哪一步，而不是只说"备份失败"。

    用户点备份看到"服务不可用"时，最需要知道的是"去重新录密码"还是"查网络"。
    """
    from app.services.transit_credentials import TransitCredentialError

    def explode(*_args, **_kwargs):
        raise TransitCredentialError("中转机凭据无法解密")

    # 诊断接口内部 from ... import panel_credentials，所以打在 transit_service 上
    monkeypatch.setattr(transit_service, "panel_credentials", explode)

    client = api["client"]
    headers = login(client)
    response = client.get(f"/api/admin/transit/vps/{api['source'].id}/backup-doctor", headers=headers)
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["ok"] is False
    cred = next(item for item in report["checks"] if item["name"] == "凭据")
    assert cred["ok"] is False
    assert "解密失败" in cred["message"]
    # 必须给出可操作的下一步
    assert "重新录入" in (cred["hint"] or "")


# ---------------------------------------------------------------- V1 / V2 两种格式
def test_v1_export_saves_whole_database(api, monkeypatch):
    """V1 备份 = 把你手动的「备份与恢复 → 备份」自动化，产出整库快照。

    与 V2 的关键差异：V1 拿的是面板数据库本身（含账号/设置/证书），
    所以入库时 format=v1、db_kind=sqlite，并且不谎报入站条数。
    """
    panel = FakePanel()
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: panel)

    client = api["client"]
    headers = login(client)
    response = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups/v1", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["format"] == "v1"
    assert body["db_kind"] == "sqlite"
    # 整库快照不解析内容，条数留 0 而不是编一个数字
    assert body["inbound_count"] == 0
    assert body["filename"].endswith(".db")
    assert (api["tmp"] / "backups" / body["filename"]).exists()


def test_v2_backup_is_marked_format_v2(api, monkeypatch):
    """V2 备份必须标 format=v2，否则恢复时分不清该走哪条通道。"""
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: FakePanel(inbounds=[SAMPLE_INBOUND]))
    client = api["client"]
    headers = login(client)
    response = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["format"] == "v2"


def test_v1_restore_requires_explicit_confirmation(api, monkeypatch):
    """整库覆盖必须显式确认：点击一次就换掉目标面板的账号是不可接受的。"""
    panel = FakePanel()
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: panel)

    client = api["client"]
    headers = login(client)
    created = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups/v1", headers=headers)
    backup_id = created.json()["id"]

    response = client.post(f"/api/admin/transit/backups/{backup_id}/restore-v1",
                           json={"target_vps_id": api["target"].id, "confirm_overwrite": False},
                           headers=headers)
    assert response.status_code == 400
    assert "确认" in response.json()["detail"]
    # 没有回滚点、没有导入，目标面板没被动过
    assert not hasattr(panel, "imported")


def test_v1_restore_takes_rollback_snapshot_first(api, monkeypatch):
    """V1 恢复前必须先给目标面板打回滚点。

    目标面板的账号密码会被备份覆盖，没有回滚点就再也回不去。
    """
    panel = FakePanel()
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: panel)

    client = api["client"]
    headers = login(client)
    created = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups/v1", headers=headers)
    backup_id = created.json()["id"]
    # fixture 里的目标面板默认停用；V1 恢复要求目标可用（停用机接不了新单）
    api["target"].is_enabled = True
    api["db"].commit()

    response = client.post(f"/api/admin/transit/backups/{backup_id}/restore-v1",
                           json={"target_vps_id": api["target"].id, "confirm_overwrite": True},
                           headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["rollback_snapshot"], "必须返回回滚点文件名"
    assert body["rollback_snapshot"].endswith(".db")
    # 回滚点确实落盘了
    assert (api["tmp"] / "backups" / body["rollback_snapshot"]).exists()
    # 必须明确告知账号被覆盖，否则用户刷新页面被踢出去还不知道为什么
    assert "登录账号" in body["warning"]
    assert panel.imported["filename"].endswith(".db")


def test_restore_rejects_format_mismatch(api, monkeypatch):
    """V1 包不能走 V2 恢复，反之亦然——否则用户会以为"恢复了但没效果"。"""
    panel = FakePanel()
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: panel)

    client = api["client"]
    headers = login(client)
    v1 = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups/v1", headers=headers)
    v1_id = v1.json()["id"]

    wrong = client.post(f"/api/admin/transit/backups/{v1_id}/restore",
                        json={"target_vps_id": api["target"].id, "dry_run": True},
                        headers=headers)
    assert wrong.status_code == 400
    assert "V1" in wrong.json()["detail"]


def test_v2_restore_also_takes_rollback_snapshot(api, monkeypatch):
    """V2 虽然只做加法，但"合并出站与路由"仍可能搞乱目标配置，也要有回滚点。"""
    panel = FakePanel(inbounds=[SAMPLE_INBOUND])
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: panel)

    client = api["client"]
    headers = login(client)
    created = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups", headers=headers)
    backup_id = created.json()["id"]

    # dry_run 不产生副作用，不打回滚点
    dry = client.post(f"/api/admin/transit/backups/{backup_id}/restore",
                      json={"target_vps_id": api["target"].id, "dry_run": True}, headers=headers)
    assert dry.status_code == 200
    assert "rollback_snapshot" not in dry.json() or dry.json().get("rollback_snapshot") is None

    real = client.post(f"/api/admin/transit/backups/{backup_id}/restore",
                       json={"target_vps_id": api["target"].id, "dry_run": False}, headers=headers)
    assert real.status_code == 200, real.text
    assert real.json()["rollback_snapshot"]


# ---------------------------------------------------------------- 2.4.6 兼容
def test_export_rejects_html_page_as_database(monkeypatch):
    """2.4.6 上请求不存在的路由会返回 200 + HTML（不是 404）。

    如果只看状态码就存下来，备份包里装的是一个登录页 HTML，
    直到恢复那天才发现是坏包。这里直接钉住"必须校验内容"。
    """
    from app.services.xui_client import XuiError, XuiClient

    client = XuiClient("https://panel.example.com/x", username="u", password="p")
    html = b"<!DOCTYPE html><html><head><title>3x-ui</title></head><body>" + b"x" * 600 + b"</body></html>"

    class FakeResp:
        status_code = 200
        content = html

    monkeypatch.setattr(client, "login", lambda: None)
    monkeypatch.setattr(client.client, "request", lambda *a, **k: FakeResp())

    with pytest.raises(XuiError) as info:
        client.export_database()
    assert "返回网页" in str(info.value)


def test_export_rejects_bytes_that_are_not_sqlite(monkeypatch):
    """非空二进制不等于数据库：必须以 SQLite format 3 开头（或 PGDMP）。"""
    from app.services.xui_client import XuiError, XuiClient

    client = XuiClient("https://panel.example.com/x", username="u", password="p")

    class FakeResp:
        status_code = 200
        content = b"\x00\x01\x02garbage" + b"y" * 600

    monkeypatch.setattr(client, "login", lambda: None)
    monkeypatch.setattr(client.client, "request", lambda *a, **k: FakeResp())

    with pytest.raises(XuiError) as info:
        client.export_database()
    assert "SQLite" in str(info.value)


def test_import_requires_explicit_success_true(monkeypatch):
    """导入必须看到 success=true 才算成功。

    2.4.6 上不存在的路由返回 200 + HTML，原来解析失败后当成成功 →
    "界面提示已恢复、数据库根本没动"。静默失败比报错危险得多。
    """
    from app.services.xui_client import XuiError, XuiClient

    client = XuiClient("https://panel.example.com/x", username="u", password="p")

    class FakeResp:
        status_code = 200
        content = b"<!DOCTYPE html><html></html>"

        def json(self):
            raise ValueError("not json")

    monkeypatch.setattr(client, "login", lambda: None)
    monkeypatch.setattr(client.client, "request", lambda *a, **k: FakeResp())

    with pytest.raises(XuiError) as info:
        client.import_database(b"SQLite format 3\x00" + b"x" * 600, "x-ui.db")
    assert "返回网页" in str(info.value)


def test_export_tries_24x_path_first(monkeypatch):
    """2.4.6 只有 /server/getDb，应该第一个就命中，不去打 3.x 的路径。"""
    from app.services.xui_client import XuiClient

    client = XuiClient("https://panel.example.com/x", username="u", password="p")
    seen = []

    class FakeResp:
        status_code = 200
        content = b"SQLite format 3\x00" + b"x" * 1200

    def fake_request(method, url, **kwargs):
        seen.append(url)
        return FakeResp()

    monkeypatch.setattr(client, "login", lambda: None)
    monkeypatch.setattr(client.client, "request", fake_request)

    content, suffix = client.export_database()
    assert suffix == ".db"
    assert len(seen) == 1
    assert seen[0].endswith("/server/getDb")


# ---------------------------------------------------------------- 2.4.6 兼容
def test_export_rejects_html_page_as_database(monkeypatch):
    """2.4.6 上请求不存在的路由会返回 200 + HTML（不是 404）。

    如果只看状态码就存下来，备份包里装的是一个登录页 HTML，
    直到恢复那天才发现是坏包。这里直接钉住"必须校验内容"。
    """
    from app.services.xui_client import XuiError, XuiClient

    client = XuiClient("https://panel.example.com/x", username="u", password="p")
    html = b"<!DOCTYPE html><html><head><title>3x-ui</title></head><body>" + b"x" * 600 + b"</body></html>"

    class FakeResp:
        status_code = 200
        content = html

    monkeypatch.setattr(client, "login", lambda: None)
    monkeypatch.setattr(client.client, "request", lambda *a, **k: FakeResp())

    with pytest.raises(XuiError) as info:
        client.export_database()
    assert "返回网页" in str(info.value)


def test_export_rejects_bytes_that_are_not_sqlite(monkeypatch):
    """非空二进制不等于数据库：必须以 SQLite format 3 开头（或 PGDMP）。"""
    from app.services.xui_client import XuiError, XuiClient

    client = XuiClient("https://panel.example.com/x", username="u", password="p")

    class FakeResp:
        status_code = 200
        content = b"\x00\x01\x02garbage" + b"y" * 600

    monkeypatch.setattr(client, "login", lambda: None)
    monkeypatch.setattr(client.client, "request", lambda *a, **k: FakeResp())

    with pytest.raises(XuiError) as info:
        client.export_database()
    assert "SQLite" in str(info.value)


def test_import_requires_explicit_success_true(monkeypatch):
    """导入必须看到 success=true 才算成功。

    2.4.6 上不存在的路由返回 200 + HTML，原来解析失败后当成成功 →
    "界面提示已恢复、数据库根本没动"。静默失败比报错危险得多。
    """
    from app.services.xui_client import XuiError, XuiClient

    client = XuiClient("https://panel.example.com/x", username="u", password="p")

    class FakeResp:
        status_code = 200
        content = b"<!DOCTYPE html><html></html>"

        def json(self):
            raise ValueError("not json")

    monkeypatch.setattr(client, "login", lambda: None)
    monkeypatch.setattr(client.client, "request", lambda *a, **k: FakeResp())

    with pytest.raises(XuiError) as info:
        client.import_database(b"SQLite format 3\x00" + b"x" * 600, "x-ui.db")
    assert "返回网页" in str(info.value)


def test_export_tries_24x_path_first(monkeypatch):
    """2.4.6 只有 /server/getDb，应该第一个就命中，不去打 3.x 的路径。"""
    from app.services.xui_client import XuiClient

    client = XuiClient("https://panel.example.com/x", username="u", password="p")
    seen = []

    class FakeResp:
        status_code = 200
        content = b"SQLite format 3\x00" + b"x" * 1200

    def fake_request(method, url, **kwargs):
        seen.append(url)
        return FakeResp()

    monkeypatch.setattr(client, "login", lambda: None)
    monkeypatch.setattr(client.client, "request", fake_request)

    content, suffix = client.export_database()
    assert suffix == ".db"
    assert len(seen) == 1
    assert seen[0].endswith("/server/getDb")


# ---------------------------------------------------------------- V1 三个已修 bug 的回归
def test_v1_rollback_snapshot_survives_restore_failure(api, monkeypatch):
    """导入失败时，回滚点记录必须还在。

    原来没有 commit：失败后路由层 db.rollback() 会把回滚点记录一起撤掉，
    文件躺在磁盘上但台账里查不到 —— 而"导入失败"正是最需要回滚点的时刻。
    """
    from app.services.xui_client import XuiError

    panel = FakePanel()
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: panel)

    client = api["client"]
    headers = login(client)
    created = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups/v1", headers=headers)
    backup_id = created.json()["id"]
    api["target"].is_enabled = True
    api["db"].commit()

    # 让导入炸掉
    monkeypatch.setattr(panel, "import_database",
                        lambda *a, **k: (_ for _ in ()).throw(XuiError("面板重启中")))

    response = client.post(f"/api/admin/transit/backups/{backup_id}/restore-v1",
                           json={"target_vps_id": api["target"].id, "confirm_overwrite": True},
                           headers=headers)
    assert response.status_code == 502

    listed = client.get("/api/admin/transit/backups", headers=headers).json()
    rollback = [item for item in listed if "前置快照" in (item["note"] or "")]
    assert rollback, "恢复失败后回滚点记录必须还在，否则没法用它救回来"
    # 文件也要真的在
    assert (api["tmp"] / "backups" / rollback[0]["filename"]).exists()


def test_v1_restore_syncs_credentials_from_source(api, monkeypatch):
    """整库覆盖后必须同步平台里的凭据。

    目标面板的密码变成了源面板的，但 transit_vps 里还是旧密码，
    之后所有自动操作都会登录失败，报错是"账号密码错误"，很容易被当成面板坏了。
    """
    panel = FakePanel()
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: panel)

    client = api["client"]
    headers = login(client)
    created = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups/v1", headers=headers)
    backup_id = created.json()["id"]

    # 造真实加密过的凭据（scope 带机器名，必须按规矩来，否则解密直接拒）
    from app.services.transit_credentials import encrypt_transit_secret

    api["source"].encrypted_password = encrypt_transit_secret(
        "source-pwd", scope=f"transit:{api['source'].name}:password")
    api["source"].username = "source-admin"
    api["target"].encrypted_password = encrypt_transit_secret(
        "target-old-pwd", scope=f"transit:{api['target'].name}:password")
    api["target"].is_enabled = True
    api["db"].commit()

    response = client.post(f"/api/admin/transit/backups/{backup_id}/restore-v1",
                           json={"target_vps_id": api["target"].id, "confirm_overwrite": True},
                           headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["credentials_synced"] is True

    api["db"].refresh(api["target"])
    # 必须是"用源的 scope 解开、用目标的 scope 重新加密"：
    # 直接复制密文的话，目标面板按自己的 scope 解不开（AAD 里带面板名）
    from app.services.transit_credentials import decrypt_transit_secret

    assert decrypt_transit_secret(
        api["target"].encrypted_password, scope=f"transit:{api['target'].name}:password"
    ) == "source-pwd"
    assert api["target"].username == "source-admin"


def test_v1_restore_warns_when_credentials_cannot_be_synced(api, monkeypatch):
    """源面板没有凭据记录时不能瞎猜，要明确告诉用户去手工改。"""
    panel = FakePanel()
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: panel)

    client = api["client"]
    headers = login(client)
    created = client.post(f"/api/admin/transit/vps/{api['source'].id}/backups/v1", headers=headers)
    backup_id = created.json()["id"]

    # 源面板没有任何凭据
    api["source"].encrypted_password = None
    api["source"].encrypted_api_token = None
    api["target"].is_enabled = True
    api["db"].commit()

    response = client.post(f"/api/admin/transit/backups/{backup_id}/restore-v1",
                           json={"target_vps_id": api["target"].id, "confirm_overwrite": True},
                           headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["credentials_synced"] is False
    assert "中转面板" in body["warning"]
    assert "登录失败" in body["warning"]


def test_client_sends_ajax_header(monkeypatch):
    """必须带 X-Requested-With: XMLHttpRequest。

    3x-ui 的 checkLogin 靠这个头判断"ajax 还是浏览器导航"：不带的话会话失效时
    返回 307 跳登录页（再叠加 follow_redirects 就成了 200 + HTML），
    而不是干净的 401 —— 这是之前到处要判断"内容是不是 HTML"的根因。
    """
    from app.services.xui_client import XuiClient

    client = XuiClient("https://panel.example.com/x", username="u", password="p")
    assert client.client.headers.get("X-Requested-With") == "XMLHttpRequest"
