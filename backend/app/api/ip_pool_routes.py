"""后台：IP 资源池。

运营视角的三件事，全部在这个页面上完成：

1. **看**：客户买到的每个 IP 都在这里——来源（上游采购 / 手动录入）、地区、城市、
   号段、状态、谁在用、转到哪台面板。上游采购自动入池，不需要人工登记。
2. **转发**：选中一个或多个 IP + 选一台面板 → 批量建入站/出站/路由，生成 vless 入口。
   转发不改台账状态，先转发后分配是正常路径。
3. **补货**：上游没有的号段自己录。单条表单或批量粘贴（一行一条），只收静态住宅类。

安全口径：
- 凭据只写不读，列表只回 ``has_credentials``；
- 批量操作的每一条独立提交，一条失败不拖累其余；
- 所有动作写系统日志（category=ip_pool）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import require_roles
from app.db import get_db
from app.models import Customer, CustomerLine, IpAsset, IpForward, TransitVps, User
from app.models.base import utcnow
from app.services import ip_forward_service
from app.services.audit_service import write_audit
from app.services.ip_pool_service import (
    IpPoolError,
    MANUAL_IP_TYPES,
    assets_summary,
    bulk_create_manual,
    create_manual_asset,
    distinct_facets,
    list_assets,
    mark_in_use,
    parse_bulk_lines,
    set_note_color,
)
from app.services.log_service import write_log

router = APIRouter(prefix="/admin/ip-pool", tags=["管理员 IP 资源池"])

Admin = Depends(require_roles("super_admin", "admin"))


class ManualAssetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ip: str = Field(min_length=7, max_length=64)
    port: int = Field(default=0, ge=0, le=65535)
    username: str | None = Field(default=None, max_length=80)
    password: str | None = Field(default=None, max_length=120)
    country_code: str | None = Field(default=None, max_length=10)
    city_name: str | None = Field(default=None, max_length=160)
    ip_type: Literal["static_residential", "native", "datacenter"] = "static_residential"
    note: str | None = Field(default=None, max_length=300)


class BulkAssetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=200_000)
    country_code: str | None = Field(default=None, max_length=10)
    city_name: str | None = Field(default=None, max_length=160)
    ip_type: Literal["static_residential", "native", "datacenter"] = "static_residential"
    note: str | None = Field(default=None, max_length=300)

    @field_validator("text")
    @classmethod
    def _limit_lines(cls, value: str) -> str:
        # 一次贴几千行会让面板请求排队，也会让日志爆炸；500 条足够一次补货
        if len([line for line in value.splitlines() if line.strip()]) > 500:
            raise ValueError("一次最多批量录入 500 条")
        return value


class NoteColorIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note_color: Literal["blue", "amber", "green", "purple"] | None = None


class ForwardIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_ids: list[int] = Field(min_length=1, max_length=50)
    vps_id: int


class AssignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    customer_id: int
    line_id: int | None = None
    note: str | None = Field(default=None, max_length=300)


@router.get("/summary")
def summary(db: Session = Depends(get_db), user: User = Admin):
    return assets_summary(db)


@router.get("/facets")
def facets(db: Session = Depends(get_db), user: User = Admin):
    """筛选下拉：国家与号段取库里真实存在的值。"""
    return distinct_facets(db)


@router.get("/assets")
def list_ip_assets(
    status: str | None = Query(default=None, max_length=20),
    source: str | None = Query(default=None, max_length=20),
    country_code: str | None = Query(default=None, max_length=10),
    segment: str | None = Query(default=None, max_length=64),
    customer_id: int | None = None,
    keyword: str | None = Query(default=None, max_length=80),
    # 到期看板按 SQL 过滤：0 = 只看已过期；N = 今天起 N 天内（含已过期）。
    # 之前只在前端按当页筛，翻页就失真，和"共 N 条"对不上。
    expiring_days: int | None = Query(default=None, ge=0, le=365),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    user: User = Admin,
):
    return list_assets(
        db, status=status, source=source, country_code=country_code, segment=segment,
        customer_id=customer_id, keyword=keyword, expiring_days=expiring_days,
        page=page, page_size=page_size,
    )


@router.post("/assets/manual")
def create_manual(payload: ManualAssetIn, db: Session = Depends(get_db), user: User = Admin):
    try:
        asset = create_manual_asset(
            db, ip=payload.ip, port=payload.port, username=payload.username,
            password=payload.password, country_code=payload.country_code,
            city_name=payload.city_name, ip_type=payload.ip_type, note=payload.note,
            actor=user,
        )
    except IpPoolError as exc:
        db.rollback()
        raise HTTPException(status_code=409 if exc.code == "DUPLICATE" else 422, detail=str(exc)) from exc
    db.commit()
    return {"id": asset.id, "ip": asset.ip, "port": asset.port,
            "segment": asset.segment, "status": asset.status}


@router.post("/assets/bulk")
def create_bulk(payload: BulkAssetIn, db: Session = Depends(get_db), user: User = Admin):
    rows, errors = parse_bulk_lines(payload.text)
    if not rows:
        raise HTTPException(status_code=422, detail="没有解析出任何有效行：" + "；".join(errors[:5]))
    result = bulk_create_manual(
        db, rows=rows, country_code=payload.country_code, city_name=payload.city_name,
        ip_type=payload.ip_type, note=payload.note, actor=user,
    )
    db.commit()
    return {
        "parsed": len(rows), "created": len(result["created"]),
        "skipped": result["skipped"], "failed": result["failed"], "parse_errors": errors,
    }


@router.post("/assets/{asset_id}/note-color")
def set_asset_note_color(
    asset_id: int,
    payload: NoteColorIn,
    db: Session = Depends(get_db),
    user: User = Admin,
):
    """给 IP 打标签色（传 null 清除）。只影响展示分组，不动状态与分配关系。"""
    asset = db.get(IpAsset, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="IP 不存在")
    try:
        set_note_color(db, asset, payload.note_color, actor=user)
        db.commit()
    except IpPoolError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"id": asset.id, "note_color": asset.note_color}


@router.post("/assets/{asset_id}/disable")
def disable_asset(asset_id: int, db: Session = Depends(get_db), user: User = Admin):
    """停用一个 IP：不再出现在分配候选里，但不删记录（历史线路要能反查）。"""
    asset = db.scalar(select(IpAsset).where(IpAsset.id == asset_id).with_for_update())
    if asset is None:
        raise HTTPException(status_code=404, detail="IP 不存在")
    if asset.status not in {"idle", "disabled"}:
        raise HTTPException(status_code=409, detail="该 IP 正在使用中，请先从客户线路释放")
    asset.status = "disabled"
    write_log(db, "info", "ip_pool", "asset_disabled",
              f"IP {asset.ip}:{asset.port} 已停用", actor=user)
    db.commit()
    return {"status": asset.status}


@router.post("/assets/{asset_id}/enable")
def enable_asset(asset_id: int, db: Session = Depends(get_db), user: User = Admin):
    asset = db.scalar(select(IpAsset).where(IpAsset.id == asset_id).with_for_update())
    if asset is None:
        raise HTTPException(status_code=404, detail="IP 不存在")
    if asset.expires_at and asset.expires_at <= utcnow():
        raise HTTPException(409, "资源已经过期，请先核对上游有效期")
    if asset.status != "disabled" or asset.customer_id or asset.line_id:
        raise HTTPException(status_code=409, detail="只有已停用的 IP 可以启用")
    asset.status = "idle"
    write_log(db, "info", "ip_pool", "asset_enabled",
              f"IP {asset.ip}:{asset.port} 已重新启用", actor=user)
    db.commit()
    return {"status": asset.status}


@router.post("/assets/{asset_id}/assign")
def assign_asset(asset_id: int, payload: AssignIn, db: Session = Depends(get_db), user: User = Admin):
    """把池里的 IP 分配给客户（不改线路，只标台账；线路本身走交付流程）。"""
    # 与退款保持相同的锁顺序，避免退款扫描结束后又挂上一条已停用的线路。
    if payload.line_id is not None and not db.scalar(select(CustomerLine.id).where(
            CustomerLine.id == payload.line_id, CustomerLine.customer_id == payload.customer_id,
            CustomerLine.status == "active", CustomerLine.expires_at > utcnow()).with_for_update()):
        raise HTTPException(409, "目标线路与客户不匹配或已失效")
    asset = db.scalar(select(IpAsset).where(IpAsset.id == asset_id).with_for_update()
                      .execution_options(populate_existing=True))
    if asset is None:
        raise HTTPException(status_code=404, detail="IP 不存在")
    if (asset.status != "idle" or asset.customer_id or asset.line_id or
            (asset.expires_at and asset.expires_at <= utcnow())):
        raise HTTPException(status_code=409, detail="该 IP 当前不可分配")
    customer = db.get(Customer, payload.customer_id)
    if customer is None or customer.is_deleted:
        raise HTTPException(status_code=404, detail="客户不存在")
    mark_in_use(db, asset, customer_id=customer.id, order_id=None,
                line_id=payload.line_id, actor=user)
    if payload.note:
        asset.note = payload.note
    db.commit()
    return {"status": asset.status, "customer_id": asset.customer_id}


@router.post("/assets/{asset_id}/release")
def release_asset(asset_id: int, db: Session = Depends(get_db), user: User = Admin,
                  confirmed_stopped: bool = False, expected_updated_at: datetime | None = None):
    asset = db.scalar(select(IpAsset).where(IpAsset.id == asset_id).with_for_update()
                      .execution_options(populate_existing=True))
    if asset is None:
        raise HTTPException(status_code=404, detail="IP 不存在")
    pending = asset.status in {"refund_hold", "release_check"}
    if (expected_updated_at is not None and expected_updated_at != asset.updated_at) or (confirmed_stopped and not pending):
        raise HTTPException(409, "资源状态已变化，请刷新后重新核对")
    if not pending and asset.status != "in_use":
        raise HTTPException(409, "当前资源不可释放")
    if pending and not confirmed_stopped:
        raise HTTPException(409, "请先核实上游及原连接均已停用")
    line_id = asset.line_id or (asset.last_line_id if pending else None)
    if line_id and db.scalar(select(CustomerLine.id).where(CustomerLine.id == line_id,
            CustomerLine.status == "active", CustomerLine.expires_at > utcnow())):
        raise HTTPException(409, "客户线路仍在使用，不能释放")
    result = "disabled" if asset.expires_at and asset.expires_at <= utcnow() else "idle"
    write_audit(db, user, "ip_asset_release", "ip_asset", asset.id,
                f"原状态={asset.status}; 订单={asset.order_id}; 线路={line_id}; 客户={asset.customer_id}; "
                f"已核实上游及原连接停用={'是' if confirmed_stopped else '不适用'}; 结果={result}")
    asset.last_line_id = asset.line_id or asset.last_line_id
    asset.status = result
    asset.customer_id = None
    asset.order_id = None
    asset.line_id = None
    write_log(db, "info", "ip_pool", "asset_released",
              f"IP {asset.ip}:{asset.port} {'已过期，保持停用' if result == 'disabled' else '已释放回池'}", actor=user)
    db.commit()
    return {"status": asset.status}


@router.get("/forwards")
def list_forwards(
    status: str | None = Query(default=None, max_length=20),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    user: User = Admin,
):
    query = select(IpForward, IpAsset, TransitVps).join(
        IpAsset, IpAsset.id == IpForward.asset_id,
    ).join(TransitVps, TransitVps.id == IpForward.transit_vps_id, isouter=True)
    if status:
        query = query.where(IpForward.status == status)
    rows = db.execute(query.order_by(IpForward.id.desc()).limit(limit)).all()
    return [{
        "id": forward.id,
        "asset_id": forward.asset_id,
        "ip": asset.ip,
        "port": asset.port,
        "vps_id": forward.transit_vps_id,
        "vps_name": vps.name if vps else None,
        "status": forward.status,
        "inbound_port": forward.inbound_port,
        "node_link": forward.node_link,
        "last_error_step": forward.last_error_step,
        "error_code": forward.error_code,
        "error_message": forward.error_message,
        "created_at": forward.created_at,
    } for forward, asset, vps in rows]


@router.post("/forwards")
def forward_assets(payload: ForwardIn, db: Session = Depends(get_db), user: User = Admin):
    """选中若干 IP + 一台面板 → 批量转发。逐条提交，失败明细在 results 里。"""
    try:
        result = ip_forward_service.batch_forward(
            db, asset_ids=payload.asset_ids, vps_id=payload.vps_id, actor=user)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return result


@router.post("/forwards/{forward_id}/retry")
def retry_forward(forward_id: int, db: Session = Depends(get_db), user: User = Admin):
    try:
        record = ip_forward_service.retry_forward(db, forward_id=forward_id, actor=user)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - 失败原因已经写进记录与日志
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)[:200]) from exc
    db.commit()
    return {"status": record.status, "node_link": record.node_link,
            "inbound_port": record.inbound_port}


@router.get("/manual-options")
def manual_options(user: User = Admin):
    """手动录入表单的下拉：类型只允许这三类，前端不要自己写死一份。"""
    return {"ip_types": [{"value": key, "label": label} for key, label in MANUAL_IP_TYPES.items()]}
