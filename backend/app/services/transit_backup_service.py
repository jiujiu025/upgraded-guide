"""面板备份与迁移。

一次备份 = 平台侧机器配置 + 面板上**每条入站的完整定义** + Xray 模板（出站与路由）。
之所以要这么全：迁移时端口、UUID、reality 私钥、shortId 必须一模一样，客户手里的
链接才不会失效；换机器只需要把域名解析指到新 IP。

文件落在服务器本地（``TRANSIT_BACKUP_DIR``，默认 ``backend/data/transit-backups``），
gzip 压缩、权限 600。备份里有私钥和客户 UUID，所以只给超级管理员下载。
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import re
from pathlib import Path

from sqlalchemy.orm import Session

from app.models import TransitBackup, TransitVps
from app.models.base import utcnow
from app.services.log_service import write_log
from app.services.transit_credentials import TransitCredentialError
from app.services.transit_service import panel_credentials
from app.services.xui_client import XuiClient, XuiError

logger = logging.getLogger(__name__)

FORMAT_VERSION = 1
_DEFAULT_ROOT = Path(__file__).resolve().parents[2] / "data" / "transit-backups"
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]+")


class BackupError(Exception):
    def __init__(self, message: str, *, code: str = "BACKUP_ERROR", status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def storage_root() -> Path:
    import os

    configured = os.environ.get("TRANSIT_BACKUP_DIR")
    root = Path(configured) if configured else _DEFAULT_ROOT
    root.mkdir(parents=True, exist_ok=True)
    return root


def _safe_stem(name: str) -> str:
    return _SAFE_NAME.sub("-", name).strip("-.")[:60] or "panel"


def resolve_path(backup: TransitBackup) -> Path:
    """只允许解析到存储根目录内部，避免数据库被改写后读到任意文件。"""
    root = storage_root().resolve()
    path = (root / backup.storage_key).resolve()
    if root not in path.parents:
        raise BackupError("备份文件路径非法", code="BAD_PATH", status=400)
    return path


def _client_for(db: Session, vps: TransitVps) -> XuiClient:
    # 测试与本地联调会把 XuiClient 整体替换成假面板，这里必须走模块属性，
    # 不能 from ... import XuiClient 绑死（那样替换不生效，还会因缺凭据报错）。
    from app.services import transit_service

    client_cls = getattr(transit_service, "XuiClient", XuiClient)
    password, token = panel_credentials(db, vps)
    return client_cls(vps.base_url, username=vps.username, password=password, api_token=token)


def create_backup(db: Session, vps: TransitVps, *, actor=None, note: str | None = None) -> TransitBackup:
    # 这里要接三类异常，缺一类就会变成 500「服务暂时不可用」——用户看不出到底哪里坏了：
    # 1) XuiError：面板连不上 / 登录失败 / 读不到模板，属于上游问题（502）；
    # 2) TransitCredentialError：凭据密文解不开（换了加密密钥、改过机器名、密文被截断）。
    #    这是配置问题不是上游问题，之前漏接就表现为点「立即备份」直接报服务不可用；
    # 3) 其它网络/解析异常（httpx 超时、JSON 结构不对）也别让它裸奔成 500。
    try:
        with _client_for(db, vps) as client:
            inbounds = client.list_inbounds()
            xray = client.get_xray_template()
    except TransitCredentialError as exc:
        raise BackupError(
            f"面板「{vps.name}」的登录凭据无法解密：{exc}。"
            "通常是加密密钥（SUPPLIER_SECRET_ENCRYPTION_KEY）被改过，"
            "请在「中转面板 → 编辑」里重新录入密码 / API Token 后再备份。",
            code="CREDENTIAL_DECRYPT_FAILED", status=409,
        ) from exc
    except XuiError as exc:
        raise BackupError(f"读取面板失败：{exc}", code=exc.code, status=502) from exc
    except (OSError, ValueError) as exc:
        # OSError 覆盖 httpx 连接/超时（它继承自 Exception 不一定带 status），
        # ValueError 覆盖 JSON 解析失败。两者都不是"用户填错了"，归 502。
        raise BackupError(f"读取面板失败：{exc}", code="PANEL_UNREACHABLE", status=502) from exc
    except Exception as exc:  # noqa: BLE001 — 见下
        # 最后一道网：面板客户端在版本差异下可能抛出乎意料的异常（属性缺失、
        # 三方库内部错误）。不接住就会变成 500「服务暂时不可用」，
        # 而备份失败本身没有副作用（文件还没写），完全可以告诉用户真实原因。
        logger.exception("backup_failed vps=%s", vps.name)
        raise BackupError(
            f"备份失败：{type(exc).__name__}: {exc}", code="BACKUP_FAILED", status=500,
        ) from exc

    payload = {
        "format": FORMAT_VERSION,
        "created_at": utcnow().isoformat() + "Z",
        "vps": {
            "name": vps.name, "group_code": vps.group_code,
            "connect_host": vps.connect_host, "base_url": vps.base_url,
            "sni": vps.sni, "dest": vps.dest, "fingerprint": vps.fingerprint,
            "port_start": vps.port_start, "port_end": vps.port_end,
            "max_inbounds": vps.max_inbounds,
        },
        "inbounds": inbounds,
        "xray": {
            "outbounds": xray.get("outbounds") or [],
            "rules": (xray.get("routing") or {}).get("rules") or [],
            "domainStrategy": (xray.get("routing") or {}).get("domainStrategy"),
        },
    }
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    compressed = gzip.compress(raw, compresslevel=6)

    stamp = utcnow().strftime("%Y%m%d-%H%M%S")
    filename = f"{_safe_stem(vps.name)}-{stamp}.json.gz"
    path = storage_root() / filename
    path.write_bytes(compressed)
    try:
        path.chmod(0o600)   # 里面有私钥与客户 UUID
    except OSError:
        pass

    record = TransitBackup(
        vps_id=vps.id, vps_name=vps.name, filename=filename, storage_key=filename,
        size_bytes=len(compressed), checksum=hashlib.sha256(compressed).hexdigest(),
        inbound_count=len(inbounds), outbound_count=len(payload["xray"]["outbounds"]),
        rule_count=len(payload["xray"]["rules"]), status="ready", format="v2",
        note=(note or "")[:255] or None, created_by=actor.id if actor else None,
    )
    db.add(record)
    write_log(db, "info", "transit", "backup_created",
              f"面板 {vps.name} 已备份：{len(inbounds)} 条入站、{len(payload['xray']['outbounds'])} 个出站",
              detail=filename, actor=actor, vps_id=vps.id)
    db.flush()
    return record


# ---------------------------------------------------------------- V1：面板原生快照
def create_backup_v1(db: Session, vps: TransitVps, *, actor=None, note: str | None = None) -> TransitBackup:
    """V1 备份：把你手动做的「系统状态 → 管理 → 备份与恢复 → 备份」自动化。

    拿到的是面板**整个数据库**（x-ui.db / x-ui.dump），不只是入站：
    面板账号、设置、证书、流量统计全在里面。所以：

    - 恢复时是**整库覆盖**，目标面板现有的一切都会被替换掉；
    - 适合整机搬迁、灾难恢复；不适合"只想搬几个客户线路"（那是 V2）。

    与 V2 的取舍写在这里而不是散在代码里，因为选错了代价很大：
    V1 恢复会连目标面板的账号密码一起换掉，操作人可能直接登不上面板。
    """
    try:
        with _client_for(db, vps) as client:
            content, suffix = client.export_database()
    except TransitCredentialError as exc:
        raise BackupError(
            f"面板「{vps.name}」的登录凭据无法解密：{exc}。"
            "请在「中转面板 → 编辑」里重新录入密码 / API Token 后再备份。",
            code="CREDENTIAL_DECRYPT_FAILED", status=409,
        ) from exc
    except XuiError as exc:
        raise BackupError(f"导出面板数据库失败：{exc}", code=exc.code, status=502) from exc

    stamp = utcnow().strftime("%Y%m%d-%H%M%S")
    filename = f"{_safe_stem(vps.name)}-v1-{stamp}{suffix}"
    path = storage_root() / filename
    path.write_bytes(content)
    try:
        path.chmod(0o600)   # 整库快照里有客户 UUID 与面板密钥
    except OSError:
        pass

    record = TransitBackup(
        vps_id=vps.id, vps_name=vps.name, filename=filename, storage_key=filename,
        size_bytes=len(content), checksum=hashlib.sha256(content).hexdigest(),
        # 整库快照拿不到结构化的入站条数（没解析 db），留 0 并在界面上说明；
        # 硬编一个假的数字比留空更误导人。
        inbound_count=0, outbound_count=0, rule_count=0,
        status="ready", format="v1",
        db_kind="postgres" if suffix == ".dump" else "sqlite",
        note=(note or "")[:255] or None,
        created_by=actor.id if actor else None,
    )
    db.add(record)
    write_log(db, "info", "transit", "backup_v1_created",
              f"面板 {vps.name} 已导出整库快照（{len(content) / 1024:.0f} KB）",
              detail=filename, actor=actor, vps_id=vps.id)
    db.flush()
    return record


def restore_backup_v1(db: Session, backup: TransitBackup, target: TransitVps, *,
                      actor=None, confirm_overwrite: bool = False) -> dict:
    """V1 恢复：把整库快照写回目标面板。

    两道闸门，都是为了让"覆盖"这件事不可能被误触：

    1. ``confirm_overwrite=True`` 必填——这是覆盖性操作，不能在界面上点一下就跑；
    2. 恢复前自动给目标面板打一份 V1 快照（回滚点）。目标面板原有的账号密码
       会被备份覆盖，没有回滚点就再也回不去。

    第三个隐藏风险要提醒操作人：**如果备份来自别的面板，恢复后登录密码变成
    源面板的**。这里不自动改目标面板的记录，但会把这件事写进返回值和日志，
    否则操作人刷新页面就被踢出去了还不知道为什么。
    """
    if not confirm_overwrite:
        raise BackupError(
            "V1 恢复会整库覆盖目标面板（含登录账号），需要显式确认",
            code="CONFIRM_REQUIRED", status=400,
        )
    if backup.format != "v1":
        raise BackupError("这不是 V1 备份包，请改用 V2 恢复", code="FORMAT_MISMATCH", status=400)
    if target.id == backup.vps_id:
        # 同机恢复意义不大，而且中途出错会把正在跑的面板弄坏
        raise BackupError("V1 恢复只能恢复到另一台面板", code="SAME_TARGET", status=400)
    if not target.is_enabled:
        raise BackupError(f"目标面板 {target.name} 已停用，请先启用", code="TARGET_DISABLED", status=400)

    path = resolve_path(backup)
    if not path.exists():
        raise BackupError("备份文件不存在，可能已被清理", code="FILE_MISSING", status=404)
    content = path.read_bytes()

    # 回滚点：先给目标面板留一份自己能回去的现场
    rollback_note = None
    try:
        rollback = create_backup_v1(db, target, actor=actor, note=f"V1 恢复前置快照（恢复 #{backup.id}）")
        # **必须立刻提交**。不提交的话，下面导入失败时路由层会 db.rollback()，
        # 连这条回滚点记录一起撤掉——文件还躺在磁盘上，但台账里查不到，
        # 界面上既看不到也没法用它恢复。而"导入失败"恰恰是最需要回滚点的时刻。
        db.commit()
        rollback_note = rollback.filename
    except (BackupError, XuiError) as exc:
        # 拿不到回滚点就不做覆盖操作：宁可失败也不做不可逆的事
        db.rollback()
        raise BackupError(
            f"无法为目标面板创建回滚点，已中止恢复：{exc}",
            code="ROLLBACK_SNAPSHOT_FAILED", status=502,
        ) from exc

    try:
        with _client_for(db, target) as client:
            client.import_database(content, backup.filename)
    except XuiError as exc:
        backup.status = "failed"
        backup.error_message = str(exc)[:500]
        write_log(db, "error", "transit", "backup_v1_restore_failed",
                  f"V1 快照 #{backup.id} 恢复到 {target.name} 失败：{exc.code}",
                  detail=str(exc)[:800], actor=actor, vps_id=target.id)
        db.flush()
        raise BackupError(f"恢复失败：{exc}", code=exc.code, status=502) from exc

    backup.status = "restored"
    backup.restored_at = utcnow()
    backup.restored_to_vps_id = target.id
    backup.error_message = None

    # 凭据同步：整库覆盖后，目标面板的登录密码就是**源面板**那一套了，
    # 但 transit_vps 里存的还是旧密码。放任不管的话，这台面板之后所有自动操作
    # （建入站、交付、再备份）都会登录失败，而且报错是"账号密码错误"，
    # 很容易被当成面板坏了。
    #
    # 能自动修的前提：源面板的凭据也在平台里（同一次录入）。两个都存了就直接复制过去；
    # 存不了的情况下不能瞎猜，只能把这件事说清楚让人手工改。
    credentials_synced = False
    try:
        source = db.get(TransitVps, backup.vps_id) if backup.vps_id else None
        if source is not None:
            # 不能直接赋值密文：AES-GCM 的 AAD 里带了 ``transit:{面板名}:xxx``，
            # 源面板的密文用目标面板的 scope 解不开（这是有意设计，防止贴错机器）。
            # 所以必须"用源的 scope 解开 → 用目标的 scope 重新加密"。
            from app.services.transit_credentials import encrypt_transit_secret

            src_password, src_token = panel_credentials(db, source)
            if src_password:
                target.encrypted_password = encrypt_transit_secret(
                    src_password, scope=f"transit:{target.name}:password")
                credentials_synced = True
            if src_token:
                target.encrypted_api_token = encrypt_transit_secret(
                    src_token, scope=f"transit:{target.name}:token")
                credentials_synced = True
            if credentials_synced and source.username:
                target.username = source.username
    except Exception:  # noqa: BLE001 — 同步失败不该让已完成的恢复变成报错
        logger.warning("V1 恢复后同步凭据失败 backup=%s target=%s", backup.id, target.id)

    write_log(db, "info", "transit", "backup_v1_restored",
              f"V1 快照 #{backup.id} 已整库覆盖到 {target.name}（回滚点 {rollback_note}，"
              f"凭据{'已同步' if credentials_synced else '需人工更新'}）",
              actor=actor, vps_id=target.id)
    db.flush()
    if credentials_synced:
        warning = ("目标面板的账号、设置与证书已被备份包覆盖，平台里的登录凭据已同步为源面板的。"
                   "如需回去请用回滚点快照。")
    else:
        warning = ("目标面板的登录账号、设置与证书已被备份包覆盖，但平台里没有源面板的凭据记录，"
                   "无法自动同步。请立即到「中转面板 → 编辑」把密码改成该备份对应的那个，"
                   "否则这台面板后续的自动操作都会登录失败。")
    return {
        "backup_id": backup.id, "target_vps_id": target.id, "target_vps_name": target.name,
        "rollback_snapshot": rollback_note, "format": "v1",
        "credentials_synced": credentials_synced,
        "warning": warning,
    }


def read_payload(backup: TransitBackup) -> dict:
    path = resolve_path(backup)
    if not path.exists():
        raise BackupError("备份文件不存在，可能已被清理", code="FILE_MISSING", status=404)
    try:
        data = json.loads(gzip.decompress(path.read_bytes()).decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise BackupError(f"备份文件损坏：{exc}", code="FILE_CORRUPT", status=422) from exc
    if data.get("format") != FORMAT_VERSION:
        raise BackupError("备份格式版本不匹配，请用相同版本恢复", code="FORMAT_MISMATCH", status=422)
    return data


def _inbound_for_create(item: dict) -> dict:
    """去掉面板自己维护的字段（id/tag/流量统计），其余原样重建。

    端口、UUID、reality 私钥、shortId 必须原样带过去，否则客户链接就失效了。
    """
    def as_text(value):
        return value if isinstance(value, str) else json.dumps(value or {}, ensure_ascii=False)

    payload = {
        "up": 0, "down": 0, "total": item.get("total") or 0,
        "remark": (item.get("remark") or "")[:120],
        "enable": bool(item.get("enable", True)),
        "expiryTime": item.get("expiryTime") or 0,
        "listen": item.get("listen") or "",
        "port": int(item["port"]),
        "protocol": item.get("protocol") or "vless",
        "settings": as_text(item.get("settings")),
        "streamSettings": as_text(item.get("streamSettings")),
        "sniffing": as_text(item.get("sniffing")),
    }
    if item.get("allocate"):
        payload["allocate"] = as_text(item.get("allocate"))
    return payload


def restore(db: Session, backup: TransitBackup, target: TransitVps, *, dry_run: bool = True,
            actor=None, take_rollback: bool = True) -> dict:
    """V2 恢复：逐条重建入站 + 合并出站与路由。

    与 V1 的本质区别（选之前必须知道）：
    - **只做加法**：端口冲突跳过、不删目标已有入站，目标面板账号设置不动；
    - 因此它是可逆的、风险低的，适合"只搬几个客户线路"。

    ``take_rollback``：真正执行（非 dry_run）前，先给目标面板打一份 V2 快照。
    即使只做加法，"合并出站和路由"也可能把目标面板的配置搞乱，
    有回滚点才能一键退回。dry_run 不产生任何副作用，所以不打。
    """
    if backup.status == "failed":
        raise BackupError("这份备份上次恢复失败，请先检查错误信息", code="BACKUP_FAILED", status=409)
    if backup.format == "v1":
        # 走错入口时直接说清楚，别让用户以为"恢复了但没效果"
        raise BackupError("这是 V1 整库快照，请使用 V1 恢复", code="FORMAT_MISMATCH", status=400)
    data = read_payload(backup)
    inbounds = data.get("inbounds") or []

    rollback_note = None
    if not dry_run and take_rollback:
        try:
            snapshot = create_backup(db, target, actor=actor, note=f"V2 恢复前置快照（恢复 #{backup.id}）")
            # 同 V1：立即提交，否则导入/合并失败时 rollback 会把这条回滚点记录一起撤掉
            db.commit()
            rollback_note = snapshot.filename
        except (BackupError, XuiError) as exc:
            db.rollback()
            raise BackupError(
                f"无法为目标面板创建回滚点，已中止恢复：{exc}",
                code="ROLLBACK_SNAPSHOT_FAILED", status=502,
            ) from exc

    try:
        with _client_for(db, target) as client:
            used = client.used_ports()
            conflicts = [int(item["port"]) for item in inbounds if int(item["port"]) in used]
            plan = {
                "backup_id": backup.id,
                "target_vps": {"id": target.id, "name": target.name, "connect_host": target.connect_host},
                "total_inbounds": len(inbounds),
                "conflicts": conflicts,
                "will_create": len(inbounds) - len(conflicts),
                "outbounds_to_add": len(data["xray"]["outbounds"]),
                "rules_to_add": len(data["xray"]["rules"]),
                "dry_run": dry_run,
            }
            if dry_run:
                return plan

            created, skipped, failed = [], [], []
            for item in inbounds:
                port = int(item["port"])
                if port in used:
                    skipped.append({"port": port, "reason": "目标面板已有同端口入站"})
                    continue
                try:
                    client.add_inbound(_inbound_for_create(item))
                    created.append(port)
                except XuiError as exc:
                    failed.append({"port": port, "reason": str(exc)[:160]})

            if created:
                config = client.get_xray_template()
                outbounds = config.setdefault("outbounds", [])
                existing = {item.get("tag") for item in outbounds}
                for outbound in data["xray"]["outbounds"]:
                    if outbound.get("tag") not in existing:
                        outbounds.append(outbound)
                        existing.add(outbound.get("tag"))
                routing = config.setdefault("routing", {})
                rules = routing.setdefault("rules", [])
                known = {tuple(rule.get("inboundTag") or []) for rule in rules}
                for rule in data["xray"]["rules"]:
                    key = tuple(rule.get("inboundTag") or [])
                    if key and key not in known:
                        rules.append(rule)
                        known.add(key)
                client.save_xray_template(config)
                client.restart_xray()

            plan.update({"created": created, "skipped": skipped, "failed": failed,
                         "dry_run": False, "rollback_snapshot": rollback_note})
    except XuiError as exc:
        backup.status = "failed"
        backup.error_message = str(exc)[:500]
        write_log(db, "error", "transit", "backup_restore_failed",
                  f"备份 #{backup.id} 恢复到 {target.name} 失败：{exc.code}",
                  detail=str(exc)[:800], actor=actor, vps_id=target.id)
        db.flush()
        raise BackupError(f"恢复失败：{exc}", code=exc.code, status=502) from exc

    if plan["failed"]:
        backup.status = "failed"
        backup.error_message = f"{len(plan['failed'])} 条入站恢复失败"[:500]
    else:
        backup.status = "restored"
        backup.restored_at = utcnow()
        backup.restored_to_vps_id = target.id
    write_log(db, "warning", "transit", "backup_restored",
              f"备份 #{backup.id} 已恢复到 {target.name}：新建 {len(plan['created'])}、跳过 {len(plan['skipped'])}、失败 {len(plan['failed'])}",
              actor=actor, vps_id=target.id)
    db.flush()
    return plan


def remove_file(backup: TransitBackup) -> None:
    try:
        resolve_path(backup).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("删除备份文件失败 %s: %s", backup.filename, exc)
