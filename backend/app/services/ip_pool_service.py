"""IP 资源池：台账、来源、转发、分配。

一条 IP 的一生：

```
上游采购成功 ─┐
              ├─→ ip_assets（idle）─→ 转发到面板（ip_forwards.configured）
手动录入   ───┘                    └─→ 分配给客户（in_use，生成 CustomerLine）
```

四条不能破的规则：

1. **唯一性靠 (ip, port)**。重复采购、重复粘贴同一行都只入库一次，
   返回 ``skipped`` 而不是报错——批量导入里一条重复不该让整批失败。
2. **转发不改台账状态**。``IpForward`` 是"这个 IP 现在挂在哪台面板、入口是什么"，
   台账 ``status`` 只表示"有没有分给客户"。先转发后分配是正常路径。
3. **同一 IP 只有一条 active 转发**。重新转发会先把旧记录标 ``superseded``，
   否则两个入站抢同一个出口，出问题没人知道哪条在生效。
4. **凭据一律加密**，日志与接口只回 ``has_credentials``，绝不回明文密码。
"""
from __future__ import annotations

import ipaddress
import json
import re
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Customer, IpAsset, IpForward, Order, Region, TransitVps
from app.models.base import utcnow
from app.services.log_service import write_log
from app.services.transit_credentials import (
    TransitCredentialError,
    decrypt_transit_secret,
    encrypt_transit_secret,
)

STATUS_LABELS = {"idle": "空闲", "reserved": "已占位", "in_use": "使用中", "disabled": "已停用",
                 "refund_hold": "退款待处置", "release_check": "到期待核查"}
SOURCE_LABELS = {"supplier": "上游采购", "manual": "手动录入"}

# 手动录入只接收静态住宅：运营补的是"上游没有的号段"，
# 社媒/直播的 IP 必须走上游+中转，手动塞进去会让出口属性说不清。
MANUAL_IP_TYPES = {"static_residential": "静态住宅", "native": "原生住宅", "datacenter": "机房"}

# IP 台账的标签色，与 customer_lines.note_color 同一套取值（见 CustomerLineNoteIn 的 Literal）。
NOTE_COLORS = ("blue", "amber", "green", "purple")


class IpPoolError(Exception):
    """资源池操作失败。``code`` 落日志，消息给人看。"""

    def __init__(self, message: str, *, code: str = "IP_POOL_ERROR"):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- 凭据
def _credential_scope(ip: str, port: int) -> str:
    return f"ip-asset:{ip}:{port}"


def encrypt_credentials(ip: str, port: int, username: str | None, password: str | None) -> str | None:
    if not username and not password:
        return None
    return encrypt_transit_secret(
        json.dumps({"username": username or "", "password": password or ""}),
        scope=_credential_scope(ip, port),
    )


def decrypt_credentials(asset: IpAsset) -> dict:
    """解出 socks 账密。没存过、或密钥换过解不开时返回空，由调用方决定怎么报。"""
    if not asset.encrypted_credentials:
        return {}
    try:
        return json.loads(decrypt_transit_secret(
            asset.encrypted_credentials, scope=_credential_scope(asset.ip, asset.port or 0)))
    except (TransitCredentialError, ValueError):
        return {}


# ---------------------------------------------------------------- 入库
_SEGMENT_RE = re.compile(r"^(\d{1,3}\.\d{1,3}\.\d{1,3})\.\d{1,3}$")


def segment_of(ip: str) -> str | None:
    """按 /24 归号段。客户按号段挑 IP，也是"这个号段上游有没有"的筛选键。"""
    match = _SEGMENT_RE.match((ip or "").strip())
    return f"{match.group(1)}.0/24" if match else None


def _valid_ip(value: str) -> bool:
    try:
        ipaddress.ip_address((value or "").strip())
        return True
    except ValueError:
        return False


def region_snapshot(db: Session, region_id: int | None, country_code: str | None) -> tuple[int | None, str | None, str | None]:
    """回填国家快照：台账要能在地区被改名/停用后仍然说清"这是哪国的 IP"。"""
    region = db.get(Region, region_id) if region_id else None
    if region is not None:
        return region.id, region.country_code, region.name
    if country_code:
        found = db.scalar(select(Region).where(Region.country_code == country_code).order_by(Region.id))
        if found is not None:
            return found.id, found.country_code, found.name
        return None, country_code, None
    return None, None, None


def register_supplier_ip(
    db: Session,
    *,
    ip: str,
    port: int | None,
    username: str | None,
    password: str | None,
    region_id: int | None,
    country_code: str | None,
    city_name: str | None,
    supplier_id: int | None,
    source_ref: str | None,
    procurement_id: int | None,
    ip_type: str | None,
    expires_at: datetime | None,
    order: Order | None = None,
) -> IpAsset | None:
    """把上游刚买到的 IP 写进资源池。已存在则返回 None（重复采购不写重台账）。"""
    if not _valid_ip(ip):
        write_log(db, "warning", "ip_pool", "asset_rejected",
                  f"上游返回的 IP 格式不合法：{ip}", order_id=getattr(order, "id", None))
        return None
    port_value = int(port or 0)
    existing = db.scalar(select(IpAsset).where(IpAsset.ip == ip, IpAsset.port == port_value))
    if existing is not None:
        # 同一个 IP 又买了一次：不新建台账，但把来源单号补上，方便对账
        if source_ref and not existing.source_ref:
            existing.source_ref = source_ref[:80]
        return None
    region_pk, code, name = region_snapshot(db, region_id, country_code)
    asset = IpAsset(
        ip=ip, port=port_value,
        encrypted_credentials=encrypt_credentials(ip, port_value, username, password),
        source="supplier", supplier_id=supplier_id, source_ref=(source_ref or None),
        procurement_id=procurement_id, region_id=region_pk, country_code=code,
        country_name=name, city_name=city_name, segment=segment_of(ip), ip_type=ip_type,
        status="idle", expires_at=expires_at,
    )
    try:
        # 同一批其他出口已经入账，唯一键冲突只能撤回当前这一条。
        with db.begin_nested():
            db.add(asset)
            db.flush()
    except IntegrityError:
        return None
    write_log(db, "info", "ip_pool", "asset_registered",
              f"IP {ip}:{port_value} 已入库（上游采购）",
              detail=f"上游单号={source_ref or '-'} 地区={name or code or '-'} "
                     f"城市={city_name or '-'} 号段={asset.segment or '-'}",
              order_id=getattr(order, "id", None))
    return asset


def create_manual_asset(
    db: Session,
    *,
    ip: str,
    port: int | None,
    username: str | None,
    password: str | None,
    country_code: str | None,
    city_name: str | None,
    ip_type: str = "static_residential",
    note: str | None = None,
    expires_at: datetime | None = None,
    actor=None,
) -> IpAsset:
    """手动录入一条静态住宅 IP（上游没有的号段自己补）。"""
    ip = (ip or "").strip()
    if not _valid_ip(ip):
        raise IpPoolError(f"IP 格式不正确：{ip}", code="INVALID_IP")
    if ip_type not in MANUAL_IP_TYPES:
        raise IpPoolError("手动录入只支持静态住宅 / 原生住宅 / 机房三类", code="INVALID_TYPE")
    port_value = int(port or 0)
    if port_value < 0 or port_value > 65535:
        raise IpPoolError("端口必须在 0-65535 之间", code="INVALID_PORT")
    if db.scalar(select(IpAsset.id).where(IpAsset.ip == ip, IpAsset.port == port_value)) is not None:
        raise IpPoolError(f"{ip}:{port_value} 已在资源池里", code="DUPLICATE")
    region_pk, code, name = region_snapshot(db, None, (country_code or "").strip().upper() or None)
    asset = IpAsset(
        ip=ip, port=port_value,
        encrypted_credentials=encrypt_credentials(ip, port_value, username, password),
        source="manual", source_ref=(actor.username if actor is not None else "manual")[:80],
        region_id=region_pk, country_code=code, country_name=name,
        city_name=(city_name or "").strip() or None, segment=segment_of(ip),
        ip_type=ip_type, status="idle", note=(note or "").strip() or None,
        expires_at=expires_at,
    )
    db.add(asset)
    db.flush()
    write_log(db, "info", "ip_pool", "asset_manual_created",
              f"手动录入 IP {ip}:{port_value}（{MANUAL_IP_TYPES[ip_type]}）",
              detail=f"地区={name or code or '-'} 城市={asset.city_name or '-'} "
                     f"号段={asset.segment or '-'} 备注={asset.note or '-'}",
              actor=actor)
    return asset


def parse_bulk_lines(text: str) -> tuple[list[dict], list[str]]:
    """批量粘贴解析：一行一条，`ip:port:user:pass` 或 `ip:port`，也接受逗号/制表符分隔。

    返回 (成功行, 错误说明)。解析失败的行原样报出来，不静默丢弃——
    批量导入最怕"导了 100 行只进去 98 行却不知道少了哪两条"。
    """
    rows: list[dict] = []
    errors: list[str] = []
    for number, raw in enumerate((text or "").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [item.strip() for item in re.split(r"[:,\t]", line)]
        ip = parts[0] if parts else ""
        if not _valid_ip(ip):
            errors.append(f"第 {number} 行：IP 不合法「{line[:60]}」")
            continue
        try:
            port = int(parts[1]) if len(parts) > 1 and parts[1] else 0
        except ValueError:
            errors.append(f"第 {number} 行：端口不是数字「{line[:60]}」")
            continue
        rows.append({
            "ip": ip, "port": port,
            "username": parts[2] if len(parts) > 2 and parts[2] else None,
            "password": parts[3] if len(parts) > 3 and parts[3] else None,
        })
    return rows, errors


def bulk_create_manual(
    db: Session, *, rows: list[dict], country_code: str | None, city_name: str | None,
    ip_type: str = "static_residential", note: str | None = None, actor=None,
) -> dict:
    """批量录入：逐条独立处理，重复的跳过并计数，错误不打断整批。"""
    created: list[int] = []
    skipped: list[str] = []
    failed: list[dict] = []
    for row in rows:
        try:
            asset = create_manual_asset(
                db, ip=row["ip"], port=row.get("port"), username=row.get("username"),
                password=row.get("password"), country_code=country_code, city_name=city_name,
                ip_type=ip_type, note=note, actor=actor,
            )
            created.append(asset.id)
        except IpPoolError as exc:
            if exc.code == "DUPLICATE":
                skipped.append(f"{row['ip']}:{row.get('port') or 0}")
            else:
                failed.append({"line": f"{row['ip']}:{row.get('port') or 0}", "error": str(exc)})
    write_log(db, "info", "ip_pool", "asset_bulk_created",
              f"批量录入 IP：新增 {len(created)} 条，跳过重复 {len(skipped)} 条，失败 {len(failed)} 条",
              detail=f"地区={country_code or '-'} 城市={city_name or '-'}\n"
                     f"重复={', '.join(skipped[:20]) or '无'}\n"
                     f"失败={'; '.join(item['line'] + ' ' + item['error'] for item in failed[:10]) or '无'}",
              actor=actor)
    return {"created": created, "skipped": skipped, "failed": failed}


# ---------------------------------------------------------------- 查询
def list_assets(
    db: Session, *, status: str | None = None, source: str | None = None,
    country_code: str | None = None, segment: str | None = None,
    customer_id: int | None = None, keyword: str | None = None,
    note_color: str | None = None, expiring_days: int | None = None,
    page: int = 1, page_size: int = 50,
) -> dict:
    query = select(IpAsset)
    if status:
        query = query.where(IpAsset.status == status)
    if source:
        query = query.where(IpAsset.source == source)
    if country_code:
        query = query.where(IpAsset.country_code == country_code.upper())
    if segment:
        query = query.where(IpAsset.segment == segment)
    if customer_id:
        query = query.where(IpAsset.customer_id == customer_id)
    # 标签色筛选。这一行之前漏了：参数一路透传进函数却没进 WHERE，
    # 前端点"蓝色 3"看着按钮高亮了，列表其实没变——这类"静默失效"最难被发现。
    if note_color:
        query = query.where(IpAsset.note_color == note_color)
    # 到期看板：之前只能在前端按当页过滤，翻页就失真。放到 SQL 里才和服务端分页对得上。
    # expiring_days=0 表示"只要已过期"；正数表示"今天起 N 天内到期（含已过期）"。
    if expiring_days is not None:
        # 用 utcnow：expires_at 落库就是 UTC 朴素时间（见 models/base.utcnow）。
        # 之前写成 datetime.now()（服务器本地时间），UTC+8 机器上会多算 8 小时，
        # 刚好到期的 IP 被漏进/漏出看板，测试在 UTC 环境下还发现不了。
        deadline = utcnow() + timedelta(days=expiring_days)
        query = query.where(IpAsset.expires_at.is_not(None), IpAsset.expires_at <= deadline)
    if keyword:
        like = f"%{keyword.strip()}%"
        query = query.where(IpAsset.ip.like(like) | IpAsset.city_name.like(like)
                            | IpAsset.note.like(like) | IpAsset.source_ref.like(like))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = db.scalars(
        query.order_by(IpAsset.id.desc())
        .offset(max(0, (page - 1)) * page_size).limit(page_size)
    ).all()
    return {"total": total, "page": page, "page_size": page_size, "items": [_asset_view(db, item) for item in rows]}


def _asset_view(db: Session, asset: IpAsset) -> dict:
    forward = db.scalar(
        select(IpForward).where(IpForward.asset_id == asset.id, IpForward.status == "configured")
        .order_by(IpForward.id.desc())
    )
    customer = db.get(Customer, asset.customer_id) if asset.customer_id else None
    vps = db.get(TransitVps, forward.transit_vps_id) if forward and forward.transit_vps_id else None
    return {
        "id": asset.id,
        "ip": asset.ip,
        "port": asset.port,
        "source": asset.source,
        "source_label": SOURCE_LABELS.get(asset.source, asset.source),
        "source_ref": asset.source_ref,
        "country_code": asset.country_code,
        "country_name": asset.country_name,
        "city_name": asset.city_name,
        "segment": asset.segment,
        "ip_type": asset.ip_type,
        "ip_type_label": MANUAL_IP_TYPES.get(asset.ip_type or "", asset.ip_type),
        "status": asset.status,
        "status_label": STATUS_LABELS.get(asset.status, asset.status),
        "has_credentials": bool(asset.encrypted_credentials),
        "customer_id": asset.customer_id,
        "customer_name": customer.name if customer else None,
        "order_id": asset.order_id,
        "line_id": asset.line_id,
        "last_line_id": asset.last_line_id,
        "updated_at": asset.updated_at,
        "expires_at": asset.expires_at,
        "note": asset.note,
        # 标签色必须回传：不回的话前端永远渲染成无颜色，
        # 点色块保存成功了页面也不变色（PATCH 只更新本地字段，重新拉列表又变回无色）。
        "note_color": asset.note_color,
        "created_at": asset.created_at,
        "forward": {
            "id": forward.id,
            "vps_id": forward.transit_vps_id,
            "vps_name": vps.name if vps else None,
            "inbound_port": forward.inbound_port,
            "node_link": forward.node_link,
            "remark": forward.remark,
        } if forward else None,
    }


def assets_summary(db: Session) -> dict:
    """页面顶部统计：总数/空闲/使用中/手动录入/已转发。"""
    def count(*conditions) -> int:
        query = select(func.count()).select_from(IpAsset)
        for condition in conditions:
            query = query.where(condition)
        return db.scalar(query) or 0

    configured = db.scalar(
        select(func.count()).select_from(IpForward).where(IpForward.status == "configured")) or 0
    # 到期看板的全池口径：前端之前拿不到，只能按当页算，翻页后数字会变。
    now = utcnow()
    deadline = now + timedelta(days=7)
    expiring = count(IpAsset.expires_at.is_not(None), IpAsset.expires_at <= deadline)
    critical = count(IpAsset.expires_at.is_not(None), IpAsset.expires_at <= now + timedelta(days=3))
    return {
        "total": count(),
        "idle": count(IpAsset.status == "idle"),
        "in_use": count(IpAsset.status == "in_use"),
        "refund_hold": count(IpAsset.status == "refund_hold"),
        "release_check": count(IpAsset.status == "release_check"),
        "manual": count(IpAsset.source == "manual"),
        "supplier": count(IpAsset.source == "supplier"),
        "forwarded": configured,
        "expiring_7": expiring,
        "expiring_3": critical,
        "countries": db.scalar(
            select(func.count(func.distinct(IpAsset.country_code))).select_from(IpAsset)) or 0,
        "segments": db.scalar(
            select(func.count(func.distinct(IpAsset.segment))).select_from(IpAsset)) or 0,
    }


def distinct_facets(db: Session) -> dict:
    """筛选下拉的候选值，取库里真实存在的数据，不写死。"""
    countries = db.execute(
        select(IpAsset.country_code, IpAsset.country_name, func.count())
        .where(IpAsset.country_code.is_not(None))
        .group_by(IpAsset.country_code, IpAsset.country_name).order_by(IpAsset.country_code)
    ).all()
    segments = db.execute(
        select(IpAsset.segment, func.count()).where(IpAsset.segment.is_not(None))
        .group_by(IpAsset.segment).order_by(IpAsset.segment)
    ).all()
    # 标签色分布：和客户管理列表同一口径，前端据此决定显示哪几枚彩色筛选按钮。
    color_rows = db.execute(
        select(IpAsset.note_color, func.count())
        .where(IpAsset.note_color.is_not(None))
        .group_by(IpAsset.note_color)
    ).all()
    color_counts = {color: int(total) for color, total in color_rows}
    return {
        "countries": [{"code": code, "name": name or code, "count": total} for code, name, total in countries],
        "segments": [{"segment": seg, "count": total} for seg, total in segments],
        "note_colors": [
            {"value": color, "count": color_counts.get(color, 0)} for color in NOTE_COLORS
        ],
    }


# ---------------------------------------------------------------- 标签
def set_note_color(db: Session, asset: IpAsset, note_color: str | None, *, actor=None) -> IpAsset:
    """给台账打/清标签色。白名单在这里再挡一次：服务层也可能被定时任务或脚本调用。"""
    if note_color is not None and note_color not in NOTE_COLORS:
        raise IpPoolError(f"不支持的标签色：{note_color}", code="INVALID_COLOR")
    previous = asset.note_color
    asset.note_color = note_color
    write_log(db, "info", "ip_pool", "asset_note_color",
              f"IP {asset.ip} 标签色 {previous or '-'} → {note_color or '-'}", actor=actor)
    db.flush()
    return asset


# ---------------------------------------------------------------- 分配
def mark_in_use(db: Session, asset: IpAsset, *, customer_id: int, order_id: int | None,
                line_id: int | None, actor=None) -> None:
    asset.status = "in_use"
    asset.customer_id = customer_id
    asset.order_id = order_id
    asset.line_id = line_id
    write_log(db, "info", "ip_pool", "asset_assigned",
              f"IP {asset.ip}:{asset.port} 已分配给客户 #{customer_id}",
              detail=f"订单=#{order_id or '-'} 线路=#{line_id or '-'}", actor=actor)


def hold_refunded_assets(db: Session, order: Order, *, line_ids: list[int]) -> None:
    # 手工分配可能只挂了线路。订单和线路同时存在时必须都匹配，不能按一侧覆盖另一侧的归属。
    matched = [and_(IpAsset.order_id == order.id, IpAsset.line_id.is_(None))]
    if line_ids:
        matched.append(and_(
            or_(IpAsset.order_id == order.id, IpAsset.order_id.is_(None)),
            or_(IpAsset.line_id.in_(line_ids), and_(
                # 到期任务已清空当前归属；仅仍在核查的资源可用历史线路匹配。
                IpAsset.status == "release_check", IpAsset.line_id.is_(None),
                IpAsset.last_line_id.in_(line_ids),
            )),
        ))
    assets = db.scalars(select(IpAsset).where(
        or_(IpAsset.customer_id == order.customer_id, IpAsset.customer_id.is_(None)),
        or_(*matched),
    ).with_for_update().execution_options(populate_existing=True))
    for asset in assets:
        asset.order_id = order.id
        asset.status = "refund_hold"


def release_for_line(db: Session, line_id: int, *, actor=None) -> int:
    """线路被删/退回时把 IP 放回池子，避免永久锁死一个 IP。

    ``line_id`` 必须是真的线路 id：传 None 时 Line IS NULL 会命中所有
    "已分配但没挂线路"的记录（手工分配就是这种），一次误调用能把整池放空。
    """
    if not line_id:
        return 0
    rows = db.scalars(select(IpAsset).where(
        IpAsset.line_id == line_id, IpAsset.status.not_in(("refund_hold", "release_check")),
    ).with_for_update()).all()
    for asset in rows:
        asset.last_line_id = line_id
        asset.status = "disabled" if asset.expires_at and asset.expires_at <= utcnow() else "idle"
        asset.customer_id = None
        asset.order_id = None
        asset.line_id = None
        write_log(db, "info", "ip_pool", "asset_released",
                  f"IP {asset.ip}:{asset.port} 已从线路 #{line_id} 释放回池", actor=actor)
    return len(rows)


def claim_idle_asset(
    db: Session, *, country_code: str | None, city_name: str | None = None,
    segment: str | None = None, actor=None,
) -> IpAsset | None:
    """给一张订单挑一个空闲 IP（手动录入的优先用——上游没有的号段补进来就是为了卖）。

    挑不到返回 None，由调用方决定是否回退到"只交付上游账号、不建台账"。
    """
    query = (
        select(IpAsset)
        .where(IpAsset.status == "idle", IpAsset.source == "manual",
               (IpAsset.expires_at.is_(None) | (IpAsset.expires_at > utcnow()))).with_for_update()
    )
    if country_code:
        query = query.where(IpAsset.country_code == country_code.upper())
    if city_name:
        query = query.where(IpAsset.city_name == city_name)
    if segment:
        query = query.where(IpAsset.segment == segment)
    asset = db.scalars(query.order_by(IpAsset.id)).first()
    if asset is None:
        return None
    asset.status = "reserved"
    db.flush()
    write_log(db, "info", "ip_pool", "asset_reserved",
              f"IP {asset.ip}:{asset.port} 已占位等待交付",
              detail=f"地区={asset.country_name or asset.country_code or '-'} "
                     f"城市={asset.city_name or '-'}", actor=actor)
    return asset


__all__ = [
    "IpPoolError", "STATUS_LABELS", "SOURCE_LABELS", "MANUAL_IP_TYPES",
    "encrypt_credentials", "decrypt_credentials", "segment_of",
    "register_supplier_ip", "create_manual_asset", "parse_bulk_lines", "bulk_create_manual",
    "list_assets", "assets_summary", "distinct_facets",
    "mark_in_use", "release_for_line", "claim_idle_asset",
]
