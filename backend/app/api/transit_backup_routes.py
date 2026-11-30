"""面板备份与迁移接口。

全部限定 super_admin：备份文件里有 reality 私钥和客户 UUID，恢复又是覆盖性操作，
不适合普通管理员。

典型迁移路径：
1. 对旧面板「立即备份」→ 生成 .json.gz；
2. 在新机器装好 3x-ui，在「中转面板」里录入为新面板（先停用）；
3. 备份记录上点「恢复」选新面板，先 dry-run 看端口冲突，再执行；
4. 改 DNS 解析指到新机器，客户链接不用换。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import require_roles
from app.db import get_db
from app.models import TransitBackup, TransitVps, User
from app.services import transit_backup_service as backups
from app.services.audit_service import write_audit

router = APIRouter(prefix="/admin/transit", tags=["面板备份与迁移"])


class RestoreIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_vps_id: int
    # 默认只预检：迁移是覆盖性操作，先看冲突再决定执行
    dry_run: bool = True


def _backup_view(item: TransitBackup) -> dict:
    return {
        "id": item.id,
        "vps_id": item.vps_id,
        "vps_name": item.vps_name,
        "filename": item.filename,
        "size_bytes": item.size_bytes,
        "checksum": item.checksum,
        "format": item.format or "v2",
        "db_kind": item.db_kind,
        "inbound_count": item.inbound_count,
        "outbound_count": item.outbound_count,
        "rule_count": item.rule_count,
        "status": item.status,
        "note": item.note,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "restored_at": item.restored_at.isoformat() if item.restored_at else None,
        "restored_to_vps_id": item.restored_to_vps_id,
        "error_message": item.error_message,
    }


@router.post("/vps/{vps_id}/backups")
def create_backup(vps_id: int, db: Session = Depends(get_db),
                  user: User = Depends(require_roles("super_admin"))):
    vps = db.get(TransitVps, vps_id)
    if vps is None:
        raise HTTPException(status_code=404, detail="面板不存在")
    try:
        record = backups.create_backup(db, vps, actor=user)
    except backups.BackupError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    write_audit(db, user, "backup_create", "transit_backup", record.id,
                f"备份面板 {vps.name}：{record.inbound_count} 条入站")
    db.commit()
    db.refresh(record)
    return _backup_view(record)


@router.get("/vps/{vps_id}/backup-doctor")
def backup_doctor(vps_id: int, db: Session = Depends(get_db),
                  user: User = Depends(require_roles("super_admin"))):
    """备份前置条件体检：逐项告出"卡在哪一步"，而不是给一句"服务不可用"。

    备份失败的原因归三类，处理方式完全不同，用户不该自己去猜：
    - 凭据：密文解不开 → 去「中转面板 → 编辑」重新录入密码 / Token；
    - 连通：连不上 base_url → 查网络、端口、反代路径；
    - 结构：登录成功但读不到入站或 Xray 模板 → 面板版本/权限问题。

    每项独立 try，一项失败不影响其它项继续跑，方便一次看全。
    """
    vps = db.get(TransitVps, vps_id)
    if vps is None:
        raise HTTPException(status_code=404, detail="面板不存在")

    report: dict = {
        "vps_id": vps.id, "vps_name": vps.name, "base_url": vps.base_url,
        "connect_host": vps.connect_host, "is_enabled": vps.is_enabled,
        "checks": [],
    }

    def add(name: str, ok: bool, message: str, hint: str | None = None) -> None:
        report["checks"].append({"name": name, "ok": ok, "message": message, "hint": hint})

    # 1) 凭据能否解密
    try:
        from app.services.transit_service import panel_credentials
        password, token = panel_credentials(db, vps)
        if not password and not token:
            add("凭据", False, "面板没有配置密码或 API Token",
                "在「中转面板 → 编辑」里补上密码或 Token")
        else:
            add("凭据", True, f"解密成功（{'Token' if token else '账号密码'}）")
    except Exception as exc:  # noqa: BLE001
        add("凭据", False, f"解密失败：{exc}",
            "加密密钥可能被改过：重新录入面板密码 / API Token 即可")

    # 2) 连通性与登录
    client = None
    try:
        client = backups._client_for(db, vps)
        client.login()
        add("连通性", True, f"登录成功（{vps.base_url}）")
    except Exception as exc:  # noqa: BLE001
        add("连通性", False, f"登录失败：{type(exc).__name__}: {exc}",
            "确认面板地址、端口、反代路径可访问；容器内能否出网")
        client = None

    # 3) 读入站
    if client is not None:
        try:
            inbounds = client.list_inbounds()
            add("入站列表", True, f"读到 {len(inbounds)} 条入站")
        except Exception as exc:  # noqa: BLE001
            add("入站列表", False, f"读取失败：{exc}", "面板版本差异或登录态失效")
        # 4) 读 Xray 模板
        try:
            template = client.get_xray_template()
            add("Xray 模板", True,
                f"读到 {len(template.get('outbounds') or [])} 个出站、"
                f"{len((template.get('routing') or {}).get('rules') or [])} 条路由")
        except Exception as exc:  # noqa: BLE001
            add("Xray 模板", False, f"读取失败：{exc}",
                "面板「设置」里可能关闭了 Xray 控制；或版本不支持该接口")
    else:
        add("入站列表", False, "跳过：连通性未通过")
        add("Xray 模板", False, "跳过：连通性未通过")

    report["ok"] = all(item["ok"] for item in report["checks"])
    return report


@router.post("/vps/{vps_id}/backups/v1")
def create_backup_v1(vps_id: int, db: Session = Depends(get_db),
                     user: User = Depends(require_roles("super_admin"))):
    """V1 备份：自动执行面板「备份与恢复 → 备份」，产出整库快照。

    与 V2 的区别一句话：V1 是**面板自己的数据库**（含账号、设置、证书），
    V2 是**平台结构化的入站清单**（只够重建线路）。整机搬迁用 V1。
    """
    vps = db.get(TransitVps, vps_id)
    if vps is None:
        raise HTTPException(status_code=404, detail="面板不存在")
    try:
        record = backups.create_backup_v1(db, vps, actor=user)
    except backups.BackupError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    write_audit(db, user, "backup_v1_create", "transit_backup", record.id,
                f"V1 整库快照 {vps.name}（{record.db_kind}）")
    db.commit()
    db.refresh(record)
    return _backup_view(record)


class RestoreV1In(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_vps_id: int
    # 整库覆盖是破坏性操作，必须显式确认；不设默认 True，逼前端写清楚
    confirm_overwrite: bool = False


@router.post("/backups/{backup_id}/restore-v1")
def restore_backup_v1(backup_id: int, payload: RestoreV1In, db: Session = Depends(get_db),
                      user: User = Depends(require_roles("super_admin"))):
    """V1 恢复：把整库快照覆盖到目标面板。

    危险点写在响应里返回给前端展示：目标面板的登录账号会变成备份里的那份。
    """
    backup = db.get(TransitBackup, backup_id)
    if backup is None:
        raise HTTPException(status_code=404, detail="备份不存在")
    target = db.get(TransitVps, payload.target_vps_id)
    if target is None:
        raise HTTPException(status_code=404, detail="目标面板不存在")
    try:
        result = backups.restore_backup_v1(
            db, backup, target, actor=user, confirm_overwrite=payload.confirm_overwrite)
    except backups.BackupError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    write_audit(db, user, "backup_v1_restore", "transit_backup", backup.id,
                f"V1 快照整库覆盖到 {target.name}（回滚点 {result['rollback_snapshot']}）")
    db.commit()
    return result


@router.get("/backups")
def list_backups(
    vps_id: int | None = Query(default=None),
    status: str | None = Query(default=None, max_length=20),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles("super_admin")),
):
    query = select(TransitBackup).order_by(TransitBackup.id.desc()).limit(limit)
    if vps_id:
        query = select(TransitBackup).where(TransitBackup.vps_id == vps_id).order_by(
            TransitBackup.id.desc()).limit(limit)
    if status:
        query = query.where(TransitBackup.status == status)
    rows = list(db.scalars(query).all())
    return [_backup_view(item) for item in rows]


@router.get("/backups/{backup_id}/download")
def download_backup(backup_id: int, db: Session = Depends(get_db),
                    user: User = Depends(require_roles("super_admin"))):
    record = db.get(TransitBackup, backup_id)
    if record is None:
        raise HTTPException(status_code=404, detail="备份不存在")
    try:
        path = backups.resolve_path(record)
    except backups.BackupError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    if not path.exists():
        raise HTTPException(status_code=404, detail="备份文件不存在，可能已被清理")
    write_audit(db, user, "backup_download", "transit_backup", record.id,
                f"下载面板 {record.vps_name} 的备份 {record.filename}")
    db.commit()
    return FileResponse(path, media_type="application/gzip", filename=record.filename)


@router.post("/backups/{backup_id}/restore")
def restore_backup(backup_id: int, payload: RestoreIn, db: Session = Depends(get_db),
                   user: User = Depends(require_roles("super_admin"))):
    record = db.get(TransitBackup, backup_id)
    if record is None:
        raise HTTPException(status_code=404, detail="备份不存在")
    target = db.get(TransitVps, payload.target_vps_id)
    if target is None:
        raise HTTPException(status_code=404, detail="目标面板不存在")

    try:
        plan = backups.restore(db, record, target, dry_run=payload.dry_run, actor=user)
    except backups.BackupError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    if not payload.dry_run:
        write_audit(db, user, "backup_restore", "transit_backup", record.id,
                    f"把 {record.vps_name} 的备份恢复到 {target.name}："
                    f"新建 {len(plan.get('created') or [])}、跳过 {len(plan.get('skipped') or [])}")
        db.commit()
    return plan


class MigrateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_vps_id: int
    target_vps_id: int
    dry_run: bool = True


@router.post("/migrate")
def migrate_panel(payload: MigrateIn, db: Session = Depends(get_db),
                  user: User = Depends(require_roles("super_admin"))):
    """把源面板整体迁到目标面板，并留下回滚点。

    默认 dry_run：迁移是覆盖性操作，先让运营确认"几台机器、要不要改 DNS"再执行。
    """
    from app.services import transit_migration_service as migration

    source = db.get(TransitVps, payload.source_vps_id)
    target = db.get(TransitVps, payload.target_vps_id)
    if source is None or target is None:
        raise HTTPException(status_code=404, detail="面板不存在")
    try:
        return migration.migrate(db, source, target, dry_run=payload.dry_run, actor=user)
    except migration.MigrationError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.post("/migrations/{backup_id}/rollback")
def rollback_migration(backup_id: int, db: Session = Depends(get_db),
                       user: User = Depends(require_roles("super_admin"))):
    from app.services import transit_migration_service as migration

    try:
        return migration.rollback_migration(db, backup_id, actor=user)
    except migration.MigrationError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.delete("/backups/{backup_id}")
def delete_backup(backup_id: int, db: Session = Depends(get_db),
                  user: User = Depends(require_roles("super_admin"))):
    record = db.get(TransitBackup, backup_id)
    if record is None:
        raise HTTPException(status_code=404, detail="备份不存在")
    backups.remove_file(record)
    write_audit(db, user, "backup_delete", "transit_backup", record.id,
                f"删除面板 {record.vps_name} 的备份 {record.filename}")
    db.delete(record)
    db.commit()
    return {"ok": True}
