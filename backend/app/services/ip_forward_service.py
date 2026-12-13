"""把手动挑选的池内 IP 转发到某台中转面板（生成 vless 入口）。

与 ``TransitProvision`` 的区别：那个绑定"客户订单的第 N 条线路"，这个绑定"池里的 IP"。
所以运营可以先把 IP 转发好、看着链接能用，再决定分给哪个客户。

一次转发 = 面板上三个对象（与人工点面板、与自动交付完全一致）：

1. 入站 vless+reality，端口从机器端口段里取最小空闲；
2. socks5 出站指向这个池内 IP（带账密，账密从台账加密字段解出）；
3. 路由 ``inbound-{port}`` → 该出站。

同一台机器的模板改动必须串行（模板是全量覆盖写），所以批量转发时**逐条加锁**，
不是整批锁一次——否则一条 IP 卡住会把整批都堵死。
"""

from __future__ import annotations

import uuid as uuid_lib
from time import perf_counter

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import IpAsset, IpForward, TransitVps
from app.models.base import utcnow
from app.services import transit_service
from app.services.ip_pool_service import decrypt_credentials
from app.services.log_service import write_log
from app.services.transit_service import (
    TransitNotConfigured,
    TransitProvisionError,
    allocate_port,
    build_client_link,
    build_inbound_payload,
    build_outbound,
    build_route_rule,
    panel_credentials,
)
from app.services.xui_client import XuiClient, XuiError

STEP_INBOUND = "建入站"
STEP_OUTBOUND = "加 socks 出站"
STEP_ROUTE = "绑路由"
STEP_SAVE = "保存 Xray 模板"
STEP_RESTART = "重启 Xray"


def _supersede(db: Session, asset_id: int) -> None:
    """同一 IP 只留一条生效转发，旧的标 superseded。"""
    for old in db.scalars(select(IpForward).where(
        IpForward.asset_id == asset_id, IpForward.status == "configured",
    )).all():
        old.status = "superseded"


def forward_asset(db: Session, *, asset: IpAsset, vps: TransitVps, actor=None) -> IpForward:
    """把一条 IP 转发到指定面板。失败抛 ``TransitProvisionError``，记录留在 failed。"""
    started = perf_counter()
    # 批量和历史失败重试都走这里。等到锁后重读状态，避免按退款前的缓存再开入口。
    asset = db.scalar(select(IpAsset).where(IpAsset.id == asset.id)
                      .with_for_update().execution_options(populate_existing=True))
    if asset is None:
        raise ValueError("IP 不存在")
    if asset.status in {"disabled", "refund_hold", "release_check"} or (asset.expires_at and asset.expires_at <= utcnow()):
        raise ValueError("该 IP 已停用、已过期或正在等待核查，不能转发")
    credentials = decrypt_credentials(asset)
    username = credentials.get("username") or None
    password = credentials.get("password") or None

    remark = f"{asset.country_name or asset.country_code or 'IP'}-{asset.ip}"
    record = IpForward(
        asset_id=asset.id, transit_vps_id=vps.id, status="pending",
        exit_ip=asset.ip, remark=remark[:160],
        created_by=getattr(actor, "id", None),
    )
    db.add(record)
    db.flush()
    _supersede(db, asset.id)
    db.flush()

    def fail(step: str, exc: Exception, code: str) -> TransitProvisionError:
        record.status = "failed"
        record.last_error_step = step
        record.error_code = code
        record.error_message = f"[{step}] {str(exc)[:460]}"
        write_log(db, "error", "ip_pool", "forward_step_failed",
                  f"IP {asset.ip}:{asset.port} 转发「{step}」失败：{code}",
                  detail=f"面板={vps.name}\n{type(exc).__name__}: {exc}"[:1200],
                  actor=actor, vps_id=vps.id)
        db.flush()
        return TransitProvisionError(f"{step}失败：{exc}", code=code)

    write_log(db, "info", "ip_pool", "forward_start",
              f"开始把 IP {asset.ip} 转发到面板 {vps.name}",
              detail=f"出口={asset.ip}:{asset.port} 地区={asset.country_name or asset.country_code or '-'} "
                     f"城市={asset.city_name or '-'} 号段={asset.segment or '-'}",
              actor=actor, vps_id=vps.id)

    try:
        password_panel, token = panel_credentials(db, vps)
        with XuiClient(vps.base_url, username=vps.username, password=password_panel,
                       api_token=token) as client:
            # 1) 入站
            try:
                port = allocate_port(vps, client.used_ports())
                client_id = str(uuid_lib.uuid4())
                material = transit_service._new_key_material(vps)
                created = client.add_inbound(build_inbound_payload(
                    vps, remark=remark, port=port, client_id=client_id,
                    email=f"pool-{asset.id}",
                    private_key=material["private_key"], public_key=material["public_key"],
                    short_id=material["short_id"],
                ))
                inbound_id = created.get("id") if isinstance(created, dict) else None
                if inbound_id is None:
                    match = next((item for item in client.list_inbounds()
                                  if int(item.get("port") or 0) == port), None)
                    inbound_id = match.get("id") if match else None
                if inbound_id is None:
                    raise RuntimeError(f"入站已提交但面板查不到端口 {port}")
            except TransitNotConfigured as exc:
                raise fail("分配端口", exc, "PORT_EXHAUSTED") from exc
            except XuiError as exc:
                raise fail(STEP_INBOUND, exc, exc.code) from exc
            record.inbound_id = int(inbound_id)
            record.inbound_port = port
            db.flush()
            write_log(db, "info", "ip_pool", "forward_inbound_created",
                      f"IP {asset.ip} 已建入站 {vps.name}#{inbound_id}:{port}",
                      actor=actor, vps_id=vps.id)

            # 2) 出站 + 路由
            outbound_tag = f"socks-pool-{asset.id}-{int(inbound_id)}"
            try:
                config = client.get_xray_template()
            except XuiError as exc:
                raise fail(STEP_OUTBOUND, exc, exc.code) from exc
            outbounds = config.setdefault("outbounds", [])
            rules = (config.setdefault("routing", {})).setdefault("rules", [])
            if not any(item.get("tag") == outbound_tag for item in outbounds):
                outbounds.append(build_outbound(
                    outbound_tag, host=asset.ip, port=int(asset.port or 0),
                    username=username, password=password,
                ))
            if not any(rule.get("outboundTag") == outbound_tag for rule in rules):
                rules.append(build_route_rule(port, outbound_tag))
            record.outbound_tag = outbound_tag
            db.flush()

            try:
                client.save_xray_template(config)
            except XuiError as exc:
                raise fail(STEP_SAVE, exc, exc.code) from exc
            try:
                client.restart_xray()
            except XuiError as exc:
                raise fail(STEP_RESTART, exc, exc.code) from exc

            link = build_client_link(
                connect_host=vps.connect_host, client_id=client_id, port=port,
                public_key=material["public_key"], short_id=material["short_id"],
                sni=material["sni"], fingerprint=material["fingerprint"], remark=remark,
            )
    except TransitProvisionError:
        raise
    except Exception as exc:  # noqa: BLE001 - 未预料异常也要落到 failed，不能冒成 500
        raise fail("转发", exc, "FORWARD_UNEXPECTED") from exc

    record.status = "configured"
    record.node_link = link
    record.last_error_step = None
    record.error_code = None
    record.error_message = None
    db.flush()
    write_log(db, "info", "ip_pool", "forward_configured",
              f"IP {asset.ip} 已在 {vps.name}:{port} 生成入口",
              detail=f"入口={vps.connect_host}:{port} 出口={asset.ip}:{asset.port}；"
                     f"耗时 {perf_counter() - started:.1f}s",
              actor=actor, vps_id=vps.id)
    return record


def batch_forward(db: Session, *, asset_ids: list[int], vps_id: int, actor=None) -> dict:
    """批量转发。逐条独立提交，一条失败不影响其余（面板里可能有 20 个 IP 要挂）。"""
    vps = db.get(TransitVps, vps_id)
    if vps is None:
        raise ValueError("面板不存在")
    if not vps.is_enabled:
        raise ValueError(f"面板 {vps.name} 已停用，不能接新转发")
    results = []
    for asset_id in asset_ids:
        asset = db.get(IpAsset, asset_id)
        if asset is None:
            results.append({"asset_id": asset_id, "ok": False, "error": "IP 不存在"})
            continue
        try:
            record = forward_asset(db, asset=asset, vps=vps, actor=actor)
            db.commit()
            results.append({"asset_id": asset_id, "ip": asset.ip, "ok": True,
                            "forward_id": record.id, "node_link": record.node_link})
        except Exception as exc:  # noqa: BLE001 - 单条失败不能拖垮整批
            db.rollback()
            results.append({"asset_id": asset_id, "ip": asset.ip, "ok": False, "error": str(exc)[:200]})
    succeeded = sum(1 for item in results if item["ok"])
    write_log(db, "info", "ip_pool", "forward_batch_done",
              f"批量转发到 {vps.name}：成功 {succeeded} / {len(results)} 条",
              detail="\n".join(f"{item.get('ip')} {'OK' if item['ok'] else item.get('error')}"
                               for item in results)[:1500],
              actor=actor, vps_id=vps.id)
    db.commit()
    return {"vps_id": vps.id, "vps_name": vps.name, "attempted": len(results),
            "succeeded": succeeded, "failed": len(results) - succeeded, "results": results}


def retry_forward(db: Session, *, forward_id: int, actor=None) -> IpForward:
    """失败的转发重试：直接按同一条 IP + 同一台面板重跑（会建新入站，旧记录标 superseded）。"""
    record = db.get(IpForward, forward_id)
    if record is None:
        raise ValueError("转发记录不存在")
    asset = db.get(IpAsset, record.asset_id)
    vps = db.get(TransitVps, record.transit_vps_id) if record.transit_vps_id else None
    if asset is None or vps is None:
        raise ValueError("IP 或面板已不存在")
    return forward_asset(db, asset=asset, vps=vps, actor=actor)
