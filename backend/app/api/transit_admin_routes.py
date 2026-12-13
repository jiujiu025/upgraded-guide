"""后台：中转机池、国家映射、待配中转与重试。

运营在这里录入 3x-ui 面板（地址、账号密码或 Token、reality 密钥、端口段），
系统才能把社媒/直播订单自动加工成 vless 专线。

安全口径：
- 面板密码/Token 只写不读，列表接口只回"已配置/未配置"和脱敏账号；
- 测试连通会真实请求面板，但不改任何配置（只读入站与 Xray 模板）；
- 重试中转只在订单处于 pending_transit 时可用，交付走与自动采购同一套线路生成逻辑。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import require_roles
from app.db import get_db
from app.models import (
    CustomerLine, Order, Region, TransitProvision, TransitRoute, TransitVps, User,
)
from app.services.audit_service import write_audit
from app.services.procurement_service import deliver_pending_transit
from app.services.settings_service import auto_procurement_enabled
from app.tasks.transit import transit_retry_summary
from app.services.transit_credentials import (
    TransitCredentialError,
    decrypt_transit_secret,
    encrypt_transit_secret,
)
from app.services.transit_service import (
    TransitNotConfigured,
    TransitProvisionError,
    ensure_transit_routes,
)
from app.services.xui_client import XuiClient, XuiError

router = APIRouter(prefix="/admin", tags=["管理员中转机"])


class TransitVpsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=2, max_length=60)
    group_code: str = Field(min_length=1, max_length=20)
    base_url: str = Field(min_length=8, max_length=255)
    username: str | None = Field(default=None, max_length=80)
    password: str | None = Field(default=None, max_length=200)
    api_token: str | None = Field(default=None, max_length=300)
    connect_host: str = Field(min_length=3, max_length=120)
    # 留空 = 每条入站自动生成独立密钥对（与手动操作一致）
    reality_private_key: str | None = Field(default=None, max_length=120)
    reality_public_key: str | None = Field(default=None, max_length=120)
    reality_short_id: str | None = Field(default=None, max_length=32)
    sni: str = Field(default="yahoo.com", max_length=120)
    dest: str = Field(default="yahoo.com:443", max_length=160)
    fingerprint: str = Field(default="random", max_length=20)
    port_start: int = Field(default=52000, ge=1024, le=65535)
    port_end: int = Field(default=52999, ge=1024, le=65535)
    max_inbounds: int = Field(default=200, ge=1, le=2000)
    is_enabled: bool = True
    note: str | None = Field(default=None, max_length=255)


class TransitVpsUpdateIn(BaseModel):
    """只改传了的字段；密码/Token 传空字符串表示清除。"""

    model_config = ConfigDict(extra="forbid")

    group_code: str | None = Field(default=None, max_length=20)
    base_url: str | None = Field(default=None, max_length=255)
    username: str | None = Field(default=None, max_length=80)
    password: str | None = Field(default=None, max_length=200)
    api_token: str | None = Field(default=None, max_length=300)
    connect_host: str | None = Field(default=None, max_length=120)
    reality_private_key: str | None = Field(default=None, max_length=120)
    reality_public_key: str | None = Field(default=None, max_length=120)
    reality_short_id: str | None = Field(default=None, max_length=32)
    sni: str | None = Field(default=None, max_length=120)
    dest: str | None = Field(default=None, max_length=160)
    fingerprint: str | None = Field(default=None, max_length=20)
    port_start: int | None = Field(default=None, ge=1024, le=65535)
    port_end: int | None = Field(default=None, ge=1024, le=65535)
    max_inbounds: int | None = Field(default=None, ge=1, le=2000)
    is_enabled: bool | None = None
    note: str | None = Field(default=None, max_length=255)


class TransitRouteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    group_code: str = Field(min_length=1, max_length=20)
    # 可再点名一台面板：不填 = 组内按负载自动挑
    pinned_vps_id: int | None = None
    is_enabled: bool = True
    note: str | None = Field(default=None, max_length=200)


class TransitRouteBulkIn(BaseModel):
    """按大洲 / 区域批量改映射。

    运营的真实动作是"把这批东南亚国家统一指到 HK-01"，一个个国家改 30 多次不现实。
    两种选法可以叠加（先按大洲缩小、再手工剔掉几个），最终取交集：
    - ``continent``：按大洲整批选（asia / europe / north_america ...）；
    - ``country_codes``：手工点选的国家代码，覆盖 continent 的结果。
    ``pinned_vps_id`` 为 None 表示"取消点名"，回到组内自动挑机。
    """

    model_config = ConfigDict(extra="forbid")

    group_code: str = Field(min_length=1, max_length=20)
    pinned_vps_id: int | None = None
    is_enabled: bool = True
    continent: str | None = Field(default=None, max_length=30)
    country_codes: list[str] = Field(default_factory=list, max_length=300)
    # 只对当前已存在的映射生效？默认 False 表示"选到的国家没有映射就补一条"，
    # 否则运营还要先去新建国家才能批量改，多一步且容易漏。
    only_existing: bool = False


class TransitRoutePinnedIn(BaseModel):
    """一键把所有国家指到某一台面板（按大洲范围）。

    与 bulk 的区别：这里锁死"必须点名到这台"，不允许不指定，避免误操作变成"取消钉机"。
    """

    model_config = ConfigDict(extra="forbid")

    pinned_vps_id: int = Field(gt=0)
    continent: str | None = Field(default=None, max_length=30)
    country_codes: list[str] = Field(default_factory=list, max_length=300)


def _vps_view(vps: TransitVps, used_inbounds: int = 0) -> dict:
    return {
        "id": vps.id,
        "name": vps.name,
        "group_code": vps.group_code,
        "base_url": vps.base_url,
        "username": vps.username,
        "connect_host": vps.connect_host,
        "sni": vps.sni,
        "dest": vps.dest,
        "fingerprint": vps.fingerprint,
        "port_start": vps.port_start,
        "port_end": vps.port_end,
        "max_inbounds": vps.max_inbounds,
        # 停用前运营要能看清影响面：这台上已经有多少条线路
        "used_inbounds": used_inbounds,
        "is_enabled": vps.is_enabled,
        "note": vps.note,
        # 只暴露"配没配"，不回密文也不回明文
        "has_password": bool(vps.encrypted_password),
        "has_api_token": bool(vps.encrypted_api_token),
        "reality_public_key": vps.reality_public_key,
    }


@router.get("/transit/summary")
def transit_summary(db: Session = Depends(get_db), user: User = Depends(require_roles("super_admin", "admin"))):
    """页面顶部的一句话状态：自动开通开没开、有多少机器、多少单卡在中转。

    自动采购是资金开关，不能由中转页代开；这里只如实告诉运营"为什么面板没动"。
    """
    return {
        "auto_procurement_enabled": auto_procurement_enabled(db),
        "panels": db.scalar(select(func.count()).select_from(TransitVps)) or 0,
        "enabled_panels": db.scalar(
            select(func.count()).select_from(TransitVps).where(TransitVps.is_enabled.is_(True))
        ) or 0,
        "pending_transit_orders": db.scalar(
            select(func.count()).select_from(Order).where(Order.status == "pending_transit")
        ) or 0,
        # 自动重试的现状：开着没有、多久一轮、哪些单已经放弃自动重试
        "transit_retry": transit_retry_summary(db),
    }


@router.get("/transit/vps")
def list_transit_vps(db: Session = Depends(get_db), user: User = Depends(require_roles("super_admin", "admin"))):
    rows = db.scalars(select(TransitVps).order_by(TransitVps.group_code, TransitVps.id)).all()
    # 已用条数一次算完，别在循环里逐台查（机器多了就是 N+1）
    used = dict(db.execute(
        select(TransitProvision.transit_vps_id, func.count())
        .where(TransitProvision.status.in_(("inbound_created", "configured")))
        .group_by(TransitProvision.transit_vps_id)
    ).all())
    return [_vps_view(item, used.get(item.id, 0)) for item in rows]


@router.post("/transit/vps")
def create_transit_vps(payload: TransitVpsIn, db: Session = Depends(get_db),
                       user: User = Depends(require_roles("super_admin", "admin"))):
    if payload.port_start > payload.port_end:
        raise HTTPException(status_code=422, detail="端口段起始不能大于结束")
    if not (payload.api_token or (payload.username and payload.password)):
        raise HTTPException(status_code=422, detail="请填写 API Token，或面板账号与密码")
    vps = TransitVps(
        name=payload.name, group_code=payload.group_code, base_url=payload.base_url.rstrip("/"),
        username=payload.username, connect_host=payload.connect_host,
        reality_private_key=payload.reality_private_key,
        reality_public_key=payload.reality_public_key,
        reality_short_id=payload.reality_short_id,
        sni=payload.sni, dest=payload.dest, fingerprint=payload.fingerprint,
        port_start=payload.port_start, port_end=payload.port_end,
        max_inbounds=payload.max_inbounds, is_enabled=payload.is_enabled, note=payload.note,
    )
    _write_credentials(vps, password=payload.password, token=payload.api_token)
    try:
        db.add(vps)
        db.flush()
        write_audit(db, user, "create", "transit_vps", vps.id, f"新增中转机 {vps.name}（{vps.group_code}）")
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="中转机名称已存在") from exc
    db.refresh(vps)
    return _vps_view(vps)


@router.patch("/transit/vps/{vps_id}")
def update_transit_vps(vps_id: int, payload: TransitVpsUpdateIn, db: Session = Depends(get_db),
                       user: User = Depends(require_roles("super_admin", "admin"))):
    vps = db.get(TransitVps, vps_id)
    if vps is None:
        raise HTTPException(status_code=404, detail="中转机不存在")
    data = payload.model_dump(exclude_unset=True)
    password = data.pop("password", None)
    token = data.pop("api_token", None)
    for field, value in data.items():
        setattr(vps, field, value)
    if vps.port_start > vps.port_end:
        raise HTTPException(status_code=422, detail="端口段起始不能大于结束")
    if password is not None or token is not None:
        _write_credentials(vps, password=password, token=token)
    if "is_enabled" in data:
        detail = f"{'启用' if data['is_enabled'] else '停用'}中转机 {vps.name}"
    else:
        detail = f"修改中转机 {vps.name}"
    write_audit(db, user, "update", "transit_vps", vps.id, detail)
    db.commit()
    db.refresh(vps)
    return _vps_view(vps, _used_count(db, vps.id))


def _used_count(db: Session, vps_id: int) -> int:
    return db.scalar(
        select(func.count()).select_from(TransitProvision).where(
            TransitProvision.transit_vps_id == vps_id,
            TransitProvision.status.in_(("inbound_created", "configured")),
        )
    ) or 0


def _write_credentials(vps: TransitVps, *, password: str | None, token: str | None) -> None:
    """空字符串 = 清除；None = 不动。密文按机器名做 AAD。"""
    if password is not None:
        vps.encrypted_password = (
            encrypt_transit_secret(password, scope=f"transit:{vps.name}:password") if password else None
        )
    if token is not None:
        vps.encrypted_api_token = (
            encrypt_transit_secret(token, scope=f"transit:{vps.name}:token") if token else None
        )


@router.post("/transit/vps/{vps_id}/test")
def test_transit_vps(vps_id: int, db: Session = Depends(get_db),
                     user: User = Depends(require_roles("super_admin", "admin"))):
    """只读摸排：登录、列出入站、读 Xray 模板。不改任何配置。"""
    vps = db.get(TransitVps, vps_id)
    if vps is None:
        raise HTTPException(status_code=404, detail="中转机不存在")
    try:
        password = decrypt_transit_secret(vps.encrypted_password, scope=f"transit:{vps.name}:password") \
            if vps.encrypted_password else None
        token = decrypt_transit_secret(vps.encrypted_api_token, scope=f"transit:{vps.name}:token") \
            if vps.encrypted_api_token else None
    except TransitCredentialError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    try:
        with XuiClient(vps.base_url, username=vps.username, password=password, api_token=token) as client:
            inbounds = client.list_inbounds()
            template = client.get_xray_template()
    except XuiError as exc:
        raise HTTPException(status_code=400, detail=f"{exc.code}: {exc}") from exc
    outbounds = template.get("outbounds") or []
    rules = (template.get("routing") or {}).get("rules") or []
    ports = {int(item.get("port")) for item in inbounds if str(item.get("port", "")).isdigit()}
    free = [port for port in range(vps.port_start, min(vps.port_end, vps.port_start + 20) + 1) if port not in ports]
    return {
        "ok": True,
        "inbound_count": len(inbounds),
        "socks_outbounds": sum(1 for item in outbounds if item.get("protocol") == "socks"),
        "routing_rules": len(rules),
        "next_free_port": free[0] if free else None,
    }


@router.get("/transit/routes")
def list_transit_routes(db: Session = Depends(get_db),
                        user: User = Depends(require_roles("super_admin", "admin"))):
    ensure_transit_routes(db)
    db.commit()
    rows = db.scalars(select(TransitRoute).order_by(TransitRoute.group_code, TransitRoute.country_code)).all()
    machines = {item.id: item for item in db.scalars(select(TransitVps)).all()}
    from app.data.site_catalog import continent_of

    return [
        {"country_code": item.country_code, "group_code": item.group_code,
         # 大洲给前端按区批量选：运营说"东南亚那一批"，指的是洲不是组代码
         "continent": continent_of(item.country_code),
         "pinned_vps_id": item.pinned_vps_id,
         # 面板被删/改名后要能看出映射挂在哪台，所以带上名字而不是只有 id
         "pinned_vps_name": machines[item.pinned_vps_id].name if item.pinned_vps_id in machines else None,
         "pinned_vps_enabled": machines[item.pinned_vps_id].is_enabled if item.pinned_vps_id in machines else None,
         "is_enabled": item.is_enabled, "note": item.note}
        for item in rows
    ]


@router.post("/transit/routes/bulk")
def bulk_update_transit_routes(payload: TransitRouteBulkIn, db: Session = Depends(get_db),
                               user: User = Depends(require_roles("super_admin", "admin"))):
    """按大洲 / 手工选中国家批量改映射，一次请求改完。

    为什么要有这个：运营的真实动作是「把东南亚这一批统一指到 HK-01」，
    逐个国家 PUT 三十多次不现实，中途失败还会留下半套配置。这里一次事务写完，
    要么全成要么全不动。

    两个校验点与单条 PUT 保持一致（否则批量接口会变成绕过校验的后门）：
    - 指定的面板必须存在；
    - 面板的 group_code 必须与目标组一致，否则等于绕过区域映射。
    """
    pinned = None
    if payload.pinned_vps_id is not None:
        pinned = db.get(TransitVps, payload.pinned_vps_id)
        if pinned is None:
            raise HTTPException(status_code=404, detail="指定的面板不存在")
        if pinned.group_code != payload.group_code:
            raise HTTPException(
                status_code=422,
                detail=f"面板 {pinned.name} 属于 {pinned.group_code} 组，与所选区域 {payload.group_code} 不一致",
            )

    targets = _resolve_bulk_countries(db, payload)
    if not targets:
        raise HTTPException(status_code=422, detail="没有选中任何国家：先选大洲或勾选具体国家")

    existing = {item.country_code: item
                for item in db.scalars(select(TransitRoute)
                                       .where(TransitRoute.country_code.in_(targets))).all()}
    if payload.only_existing:
        targets = [code for code in targets if code in existing]
        if not targets:
            raise HTTPException(status_code=422, detail="选中的国家都还没有映射记录")

    created = updated = 0
    for code in targets:
        route = existing.get(code)
        if route is None:
            db.add(TransitRoute(country_code=code, group_code=payload.group_code,
                                pinned_vps_id=payload.pinned_vps_id,
                                is_enabled=payload.is_enabled, note=None))
            created += 1
        else:
            route.group_code = payload.group_code
            route.pinned_vps_id = payload.pinned_vps_id
            route.is_enabled = payload.is_enabled
            updated += 1
    target_label = payload.group_code + (f"/{pinned.name}" if pinned else "/自动")
    write_audit(db, user, "bulk_update", "transit_route", None,
                f"批量改映射 {created + updated} 个国家 → {target_label}"
                f"（新建 {created} / 更新 {updated}）：{','.join(targets[:40])}"
                + ("…" if len(targets) > 40 else ""))
    db.commit()
    return {"changed": created + updated, "created": created, "updated": updated,
            "countries": targets, "group_code": payload.group_code,
            "pinned_vps_id": payload.pinned_vps_id,
            "pinned_vps_name": pinned.name if pinned else None}


def _resolve_bulk_countries(db: Session, payload: TransitRouteBulkIn | "TransitRoutePinnedIn") -> list[str]:
    """把"大洲 + 手工勾选"解析成最终要改的国家代码列表。

    手工勾选优先：勾了国家就只改这些（允许跨大洲），否则按大洲整批取。
    大洲的来源是「库里已有的映射」+「上架国家」，两者取并集——
    只在购买页上架、还没建映射的国家也该能被批量指过去。
    """
    ticked = [code.strip().upper() for code in payload.country_codes if code and code.strip()]
    ticked = list(dict.fromkeys(ticked))
    if ticked:
        return ticked
    if not payload.continent:
        return []

    from app.data.site_catalog import continent_of

    known = {item.country_code.upper()
             for item in db.scalars(select(TransitRoute)).all()}
    known |= _listed_country_codes(db)
    return sorted(code for code in known if continent_of(code) == payload.continent)


def _listed_country_codes(db: Session) -> set[str]:
    """系统里真实存在的国家代码（地区表 + 台账 + 线路）。

    只用 Region 表会漏掉"只在 IP 台账里出现过、还没建地区记录"的国家，
    那些国家同样需要配映射，否则客户下单时找不到落地机器。
    """
    from app.data.site_catalog import COUNTRY_POPULARITY, CONTINENT_BY_COUNTRY

    codes = {item.country_code.upper()
             for item in db.scalars(select(Region).where(Region.country_code.is_not(None))).all()}
    # 有已知大洲的国家才纳入批量范围：没登记过的代码连归到哪个洲都不知道，
    # 强行加进来只会让"按大洲批量"出现一堆 other。
    known_continents = set(CONTINENT_BY_COUNTRY) | set(COUNTRY_POPULARITY)
    return {code for code in codes if code in known_continents}


@router.post("/transit/routes/pin-vps")
def pin_countries_to_vps(payload: TransitRoutePinnedIn, db: Session = Depends(get_db),
                         user: User = Depends(require_roles("super_admin", "admin"))):
    """一键把某个大洲 / 勾选的国家全部点名到某一台面板。

    与 bulk 的区别只在语义：这里 pinned_vps_id 必填，调用方意图是"必须落在这台"，
    不会因为漏传参数退化成"取消点名"。组代码从面板本身推导，不需要再传一遍，
    也就不存在"组与面板不一致"这种情况。
    """
    vps = db.get(TransitVps, payload.pinned_vps_id)
    if vps is None:
        raise HTTPException(status_code=404, detail="指定的面板不存在")
    if not vps.is_enabled:
        # 停用的面板接不了新单，把国家指过去只会让订单全部卡在待配中转
        raise HTTPException(status_code=422, detail=f"面板 {vps.name} 已停用，请先启用再指定")

    proxy = TransitRouteBulkIn(group_code=vps.group_code, pinned_vps_id=vps.id,
                               is_enabled=True, continent=payload.continent,
                               country_codes=payload.country_codes)
    targets = _resolve_bulk_countries(db, proxy)
    if not targets:
        raise HTTPException(status_code=422, detail="没有选中任何国家：先选大洲或勾选具体国家")

    existing = {item.country_code: item
                for item in db.scalars(select(TransitRoute)
                                       .where(TransitRoute.country_code.in_(targets))).all()}
    for code in targets:
        route = existing.get(code)
        if route is None:
            db.add(TransitRoute(country_code=code, group_code=vps.group_code,
                                pinned_vps_id=vps.id, is_enabled=True, note=None))
        else:
            route.group_code = vps.group_code
            route.pinned_vps_id = vps.id
            route.is_enabled = True
    write_audit(db, user, "pin_vps", "transit_route", None,
                f"批量指定 {len(targets)} 个国家 → {vps.name}（{vps.group_code}）："
                + ",".join(targets[:40]) + ("…" if len(targets) > 40 else ""))
    db.commit()
    return {"changed": len(targets), "countries": targets, "pinned_vps_id": vps.id,
            "pinned_vps_name": vps.name, "group_code": vps.group_code}


@router.put("/transit/routes/{country_code}")
def update_transit_route(country_code: str, payload: TransitRouteIn, db: Session = Depends(get_db),
                         user: User = Depends(require_roles("super_admin", "admin"))):
    code = country_code.strip().upper()
    pinned = None
    if payload.pinned_vps_id:
        pinned = db.get(TransitVps, payload.pinned_vps_id)
        if pinned is None:
            raise HTTPException(status_code=404, detail="指定的面板不存在")
        if pinned.group_code != payload.group_code:
            # 钉一台别的组的机器，等于绕过区域映射，之后排查会极其混乱
            raise HTTPException(
                status_code=422,
                detail=f"面板 {pinned.name} 属于 {pinned.group_code} 组，与所选区域 {payload.group_code} 不一致",
            )
    route = db.scalar(select(TransitRoute).where(TransitRoute.country_code == code))
    if route is None:
        route = TransitRoute(country_code=code, group_code=payload.group_code,
                             pinned_vps_id=payload.pinned_vps_id,
                             is_enabled=payload.is_enabled, note=payload.note)
        db.add(route)
        db.flush()
    else:
        route.group_code = payload.group_code
        route.pinned_vps_id = payload.pinned_vps_id
        route.is_enabled = payload.is_enabled
        route.note = payload.note
    target = f"{payload.group_code}" + (f"/{pinned.name}" if pinned else "/自动")
    write_audit(db, user, "update", "transit_route", route.id,
                f"{code} → {target}（{'启用' if payload.is_enabled else '停用'}）")
    db.commit()
    return {"country_code": code, "group_code": payload.group_code,
            "pinned_vps_id": payload.pinned_vps_id,
            "pinned_vps_name": pinned.name if pinned else None,
            "is_enabled": payload.is_enabled, "note": payload.note}


def _next_retry_minutes(provision) -> int | None:
    """还有几分钟轮到这张单自动重试；人工重试随时可用，不受这个数限制。"""
    from datetime import timedelta

    from app.models.base import utcnow
    from app.tasks.transit import backoff_minutes

    if provision.last_attempt_at is None:
        return 0
    due = provision.last_attempt_at + timedelta(minutes=backoff_minutes(provision.attempt_count or 0))
    return max(0, int((due - utcnow()).total_seconds() // 60))


@router.get("/transit/provisions")
def list_transit_provisions(
    status: str | None = Query(default=None, max_length=20),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles("super_admin", "admin")),
):
    query = select(TransitProvision, Order.order_no, TransitVps.name).join(
        Order, Order.id == TransitProvision.order_id, isouter=True,
    ).join(TransitVps, TransitVps.id == TransitProvision.transit_vps_id, isouter=True)
    if status:
        query = query.where(TransitProvision.status == status)
    rows = db.execute(query.order_by(TransitProvision.id.desc()).limit(limit)).all()
    return [
        {
            "id": provision.id,
            "order_id": provision.order_id,
            "order_no": order_no,
            "line_index": provision.line_index,
            "vps_name": vps_name,
            "status": provision.status,
            "inbound_port": provision.inbound_port,
            "exit_ip": provision.exit_ip,
            "remark": provision.remark,
            "error_code": provision.error_code,
            "error_message": provision.error_message,
            # 卡在哪一步、自动重试了几次、下次什么时候再试——页面不用翻系统日志
            "last_error_step": provision.last_error_step,
            "attempt_count": provision.attempt_count or 0,
            "last_attempt_at": provision.last_attempt_at,
            "next_retry_in_minutes": _next_retry_minutes(provision),
        }
        for provision, order_no, vps_name in rows
    ]


@router.post("/transit/provisions/retry-all")
def retry_all_pending_transit(
    limit: int = Query(default=5, ge=1, le=20),
    db: Session = Depends(get_db),
    user: User = Depends(require_roles("super_admin", "admin")),
):
    """把积压的待配中转订单批量补做一遍。

    每单独立事务：一台订单失败（面板满、面板连不上）不会把其它订单一起回滚。
    默认只跑 5 单——每单都可能触发一次 Xray 重启，一次跑太多等于让同机客户
    反复瞬断，运营看着也不安心。
    """
    # 采购单看订单状态；升级单看线路状态，两者都要覆盖
    pending = list(db.scalars(
        select(Order).where(Order.status == "pending_transit").order_by(Order.id).limit(limit)
    ).all())
    upgrade_lines = list(db.scalars(
        select(CustomerLine).where(CustomerLine.status == "pending_transit")
        .order_by(CustomerLine.id).limit(limit)
    ).all())
    upgrade_orders = []
    for line in upgrade_lines:
        order = db.scalar(select(Order).where(
            Order.renewal_line_id == line.id, Order.order_type == "upgrade",
        ).order_by(Order.id.desc()))
        if order is not None and order.id not in {item.id for item in pending}:
            upgrade_orders.append(order)
    orders = (pending + upgrade_orders)[:limit]
    results = []
    for order in orders:
        try:
            if order.order_type == "upgrade":
                from app.services.procurement_service import apply_upgrade_transit

                outcome = apply_upgrade_transit(db, order.id)
                ok = outcome != "pending_transit"
                results.append({"order_id": order.id, "order_no": order.order_no,
                                "ok": ok, "line_ids": [order.renewal_line_id] if ok else [],
                                **({} if ok else {"error": "中转仍未配置成功，见系统日志"})})
                continue
            created = deliver_pending_transit(db, order, actor=user)
            results.append({"order_id": order.id, "order_no": order.order_no,
                            "ok": True, "line_ids": created})
        except Exception as exc:  # noqa: BLE001 - 单笔失败不能拖垮整批
            db.rollback()
            results.append({"order_id": order.id, "order_no": order.order_no,
                            "ok": False, "error": str(exc)[:200]})
    succeeded = sum(1 for item in results if item["ok"])
    return {
        "attempted": len(results), "succeeded": succeeded,
        "failed": len(results) - succeeded, "results": results,
    }


def _retry_upgrade_transit(db: Session, order: Order, user: User) -> dict:
    """升级单补中转：成功把线路切回 active，失败保留待配中转并说明原因。"""
    from app.services.procurement_service import apply_upgrade_transit

    line = db.get(CustomerLine, order.renewal_line_id) if order.renewal_line_id else None
    if line is None:
        raise HTTPException(status_code=409, detail="升级单缺少原线路，无法补中转")
    if line.status not in ("pending_transit", "active", "expired"):
        raise HTTPException(status_code=409, detail=f"线路当前状态 {line.status}，不需要补中转")

    result = apply_upgrade_transit(db, order.id)
    if result == "pending_transit":
        raise HTTPException(
            status_code=409,
            detail="中转仍未配置成功，请到「系统日志 → 中转」查看具体原因（面板不可用或缺少出口账密）",
        )
    db.refresh(line)
    return {"status": line.status, "line_ids": [line.id], "result": result}


@router.post("/orders/{order_id}/retry-transit")
def retry_transit(order_id: int, db: Session = Depends(get_db),
                  user: User = Depends(require_roles("super_admin", "admin"))):
    """待配中转订单：补做中转并交付。已配置好的线路不会重建。"""
    order = db.get(Order, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="订单不存在")
    # 升级单不走采购/交付那套：它只需要给既有线路补一个中转入站
    if order.order_type == "upgrade":
        return _retry_upgrade_transit(db, order, user)
    if order.status not in {"pending_transit", "partially_delivered"}:
        raise HTTPException(status_code=409, detail="订单不在待配中转状态")
    try:
        created = deliver_pending_transit(db, order, actor=user)
    except (TransitNotConfigured, TransitProvisionError) as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.refresh(order)
    return {"status": order.status, "line_ids": created}
