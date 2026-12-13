"""中转层：在已采购的住宅 IP 之上加一跳 VPS 入站，把裸 IP 变成可交付的专线。

业务口径（2026-11-13 玖夜确认，2026-11-26 补充拓扑）：

- 静态住宅 IP：上游买一个住宅 IP，直出，无中转；
- 社媒运营专线：同一个住宅 IP + 一跳 VPS 中转；
- 直播专线：同一个住宅 IP + 性能更好的 VPS 中转。

中转机不按"客户买哪个国家"一一对应，而是**按区域组承接**：
北美/欧洲的订单落到美国机，东南亚/南非等落到香港机。国家 → 组的映射在
``transit_routes`` 表里，新增国家改配置即可，不用加机器也不用改代码。

一次中转 = 3x-ui 上的三个对象（与人工点面板完全一致）：

1. 入站：vless + reality，remark 写「地区-出口IP」，导出链接给客户；
2. 出站：socks5 指向刚采购的住宅 IP（带账密）；
3. 路由：``inbound-{port}`` → 该 socks 出站的绑定规则。

三条必须守住的边界：

- 中转没配好，订单只能停 ``pending_transit``，**不能**写 CustomerLine、不能发"已开通"；
- IP 已经买了（钱已花），任何中转失败都**不能**把采购标成 failed，否则会诱导重买；
- 同一台机器改 Xray 模板必须串行（模板是全量覆盖写），否则并发会互相丢配置。
"""
from __future__ import annotations

import json
import logging
import uuid as uuid_lib
from time import perf_counter
from dataclasses import dataclass
from types import SimpleNamespace
from urllib.parse import quote

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Order, Region, TransitProvision, TransitRoute, TransitVps
from app.models.base import utcnow
from app.services.log_service import write_log
from app.services.reality_keys import (
    generate_reality_keypair,
    generate_short_id,
    public_key_from_private,
)
from app.services.transit_credentials import (
    TransitCredentialError,
    decrypt_transit_secret,
    encrypt_transit_secret,
)
from app.services.xui_client import (
    XuiAuthError,
    XuiClient,
    XuiConfigError,
    XuiError,
    dumps_field,
    loads_field,
)

logger = logging.getLogger(__name__)

# 中转交付的步骤名。日志、失败原因、前端展示共用这一份，避免各处叫法不一致。
STEP_ALLOCATE = "选机与分配端口"
STEP_INBOUND = "建入站"
STEP_OUTBOUND = "加 socks 出站"
STEP_ROUTE = "绑路由"
STEP_SAVE = "保存 Xray 模板"
STEP_RESTART = "重启 Xray"
STEP_LINK = "生成客户链接"
STEP_DELIVER = "写客户线路"


def _step_log(db: Session, level: str, action: str, message: str, *,
              detail: str | None = None, order=None, line_id: int | None = None,
              vps_id: int | None = None, actor=None) -> None:
    """每个中转步骤一条日志。失败也不抛出——记日志绝不影响扣过钱的流程。"""
    # 模块顶部已经 import 过 write_log（第 40 行），这里原本又 import 一次，
    # ruff 报 F811 重定义。函数内 import 没有任何作用，删掉。
    write_log(
        db, level, "transit", action, message, detail=detail,
        order_id=getattr(order, "id", None), line_id=line_id, vps_id=vps_id, actor=actor,
    )

# 需要中转的产品线。静态住宅不在此列（直出）。
TRANSIT_CATEGORIES = {"social_media", "live_stream_mobile", "live_stream_pc"}

# 国家 → 区域组的默认映射，只用于首次播种；之后以 transit_routes 表为准。
# 北美/欧洲/中东 → 美国机；东南亚/南亚/南非/澳洲 → 香港机。
DEFAULT_COUNTRY_GROUPS: dict[str, str] = {
    "US": "us", "CA": "us", "MX": "us", "BR": "us",
    "GB": "us", "FR": "us", "DE": "us", "NL": "us", "ES": "us", "IT": "us",
    "PL": "us", "HU": "us", "BG": "us", "DK": "us", "RU": "us",
    "TR": "us", "IL": "us", "AE": "us", "SA": "us",
    "HK": "hk", "TW": "hk", "JP": "hk", "KR": "hk", "SG": "hk", "MY": "hk",
    "TH": "hk", "VN": "hk", "ID": "hk", "PH": "hk", "IN": "hk",
    "BD": "hk", "PK": "hk", "AU": "hk", "ZA": "hk",
}


class TransitNotConfigured(Exception):
    """没有可用中转机（该国家未映射，或组内机器都停用/满载）。

    调用方应把订单置为 ``pending_transit``：IP 已经买了（钱已花），
    但还没加工完，不能交付。
    """


class TransitProvisionError(Exception):
    """面板调用失败。入站可能已经建好，所以同样只能停在待配中转，不能标 failed。"""

    def __init__(self, message: str, *, code: str = "TRANSIT_PROVISION_FAILED"):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class TransitEndpoint:
    """客户侧实际连的入口（中转 VPS），以及它背后的住宅出口 IP。"""

    server: str
    port: int
    protocol: str
    username: str | None
    password: str | None
    exit_ip: str
    panel_ref: str | None = None
    # 下面两项是 2026-11-26 新增：自动交付要靠它们拼 vless 链接与线路备注
    link: str | None = None
    remark: str | None = None


def requires_transit(resource_category: str | None) -> bool:
    return (resource_category or "") in TRANSIT_CATEGORIES


# ---------------------------------------------------------------- 路由与选机
def ensure_transit_routes(db: Session) -> None:
    """把默认国家映射补进表里。只补缺失的，不覆盖运营改过的值。"""
    existing = set(db.scalars(select(TransitRoute.country_code)).all())
    added = 0
    for code, group in DEFAULT_COUNTRY_GROUPS.items():
        if code in existing:
            continue
        db.add(TransitRoute(country_code=code, group_code=group, is_enabled=True, note="默认映射"))
        added += 1
    if added:
        db.flush()


def route_for_country(db: Session, country_code: str) -> TransitRoute | None:
    """国家 → 映射行（含可选的面板点名）。停用或未配置返回 None。"""
    code = (country_code or "").strip().upper()
    if not code:
        return None
    route = db.scalar(select(TransitRoute).where(TransitRoute.country_code == code))
    if route is None:
        ensure_transit_routes(db)
        route = db.scalar(select(TransitRoute).where(TransitRoute.country_code == code))
    if route is None or not route.is_enabled:
        return None
    return route


def group_for_country(db: Session, country_code: str) -> str | None:
    route = route_for_country(db, country_code)
    return route.group_code if route else None


def pick_vps(db: Session, group_code: str, pinned_vps_id: int | None = None) -> TransitVps | None:
    """挑一台还能接的机器：启用、本地占用未到上限、占用最少的优先。

    ``pinned_vps_id`` 非空时只认这台：国家映射里点名了机器，就不能再去别台凑数。
    钉住的机器满了/停用会返回 None，由调用方把订单停在待配中转并说明原因，
    而不是悄悄换一台——那是运营明确要避免的"跑错片区"。

    容量按 ``transit_provisions`` 计数，不去逐台请求面板——机器多了那样太慢。
    手工在面板上加的入站不计入，所以 ``max_inbounds`` 要留出余量。
    """
    condition = [TransitVps.is_enabled.is_(True)]
    if pinned_vps_id:
        condition.append(TransitVps.id == pinned_vps_id)
    else:
        condition.append(TransitVps.group_code == group_code)
    machines = db.scalars(
        select(TransitVps).where(*condition).order_by(TransitVps.id)
    ).all()
    if not machines:
        return None
    best: tuple[int, TransitVps] | None = None
    for machine in machines:
        used = db.scalar(
            select(func.count()).select_from(TransitProvision).where(
                TransitProvision.transit_vps_id == machine.id,
                TransitProvision.status.in_(("inbound_created", "configured")),
            )
        ) or 0
        if used >= machine.max_inbounds:
            continue
        if best is None or used < best[0]:
            best = (used, machine)
    return best[1] if best else None


def allocate_port(vps: TransitVps, used: set[int]) -> int:
    """在机器的端口段里取最小空闲端口。耗尽时抛错，不要偷偷用段外端口。"""
    for port in range(vps.port_start, vps.port_end + 1):
        if port not in used:
            return port
    raise TransitNotConfigured(f"{vps.name} 的端口段 {vps.port_start}-{vps.port_end} 已用尽")


# ---------------------------------------------------------------- 面板对象
def build_inbound_payload(
    vps: TransitVps,
    *,
    remark: str,
    port: int,
    client_id: str,
    email: str,
    private_key: str,
    public_key: str,
    short_id: str,
) -> dict:
    reality = {
        "show": False,
        "xver": 0,
        "dest": vps.dest,
        "serverNames": [vps.sni],
        "privateKey": private_key,
        "minClient": "",
        "maxClient": "",
        "maxTimediff": 0,
        "shortIds": [short_id],
        "settings": {
            "publicKey": public_key,
            "fingerprint": vps.fingerprint,
            "serverName": "",
            "spiderX": "/",
        },
    }
    return {
        "up": 0,
        "down": 0,
        "total": 0,
        "remark": remark[:120],
        "enable": True,
        "expiryTime": 0,
        "listen": "",
        "port": port,
        "protocol": "vless",
        "settings": dumps_field({
            "clients": [{
                "id": client_id,
                "flow": "",
                "email": email[:80],
                "limitIp": 0,
                "totalGB": 0,
                "expiryTime": 0,
                "enable": True,
            }],
            "decryption": "none",
            "fallbacks": [],
        }),
        "streamSettings": dumps_field({
            "network": "tcp",
            "security": "reality",
            "externalProxy": [],
            "realitySettings": reality,
            "tcpSettings": {"acceptProxyProtocol": False, "header": {"type": "none"}},
        }),
        "sniffing": dumps_field({
            "enabled": True,
            "destOverride": ["http", "tls", "quic", "fakedns"],
            "metadataOnly": False,
            "routeOnly": False,
        }),
        "allocate": dumps_field({"strategy": "always", "refresh": 5, "concurrency": 3}),
    }


def build_outbound(tag: str, *, host: str, port: int, username: str | None, password: str | None) -> dict:
    server: dict = {"address": host, "port": int(port or 0)}
    if username:
        server["users"] = [{"user": username, "pass": password or ""}]
    return {"tag": tag, "protocol": "socks", "settings": {"servers": [server]}}


def build_route_rule(port: int, outbound_tag: str) -> dict:
    return {"type": "field", "inboundTag": [f"inbound-{port}"], "outboundTag": outbound_tag}


def build_client_link(
    *,
    connect_host: str,
    client_id: str,
    port: int,
    public_key: str,
    short_id: str,
    sni: str,
    fingerprint: str,
    remark: str,
) -> str:
    """按面板导出的格式拼 vless 链接。flow 留空，与手工导出一致。"""
    query = (
        f"type=tcp&security=reality&pbk={public_key}"
        f"&fp={fingerprint}&sni={sni}&sid={short_id}&spx=%2F"
    )
    return f"vless://{client_id}@{connect_host}:{port}?{query}#{quote(remark)}"


# ---------------------------------------------------------------- 主流程
def panel_credentials(db: Session, vps: TransitVps) -> tuple[str | None, str | None]:
    """解密面板凭据。Token 优先；没有 Token 用账号密码。

    密码用与供应商同一套 AES-GCM，AAD 带机器名：贴错机器的密文会解密失败，
    而不是静默拿 A 机的密码去登录 B 机。
    """
    password = decrypt_transit_secret(vps.encrypted_password, scope=f"transit:{vps.name}:password") \
        if vps.encrypted_password else None
    token = decrypt_transit_secret(vps.encrypted_api_token, scope=f"transit:{vps.name}:token") \
        if vps.encrypted_api_token else None
    return password, token


def _remember_exit_credentials(
    provision: TransitProvision,
    *,
    order_id: int,
    index: int,
    host: str,
    port: int | None,
    username: str | None,
    password: str | None,
) -> None:
    """把上游 socks 账密加密存到中转记录。

    采购表出于安全只存 ip/port，不存密码。不在这里留一份，一旦出现
    "入站已建、出站未保存"的中断，重试就得再找上游要密码。
    """
    if provision.encrypted_exit_credentials or not host:
        return
    try:
        provision.encrypted_exit_credentials = encrypt_transit_secret(
            json.dumps({"ip": host, "port": int(port or 0), "username": username, "password": password}),
            scope=f"transit-exit:{order_id}:{index}",
        )
    except TransitCredentialError:
        # 加密密钥没配时，优先把线路交付出去；代价是自动重试需要人工补凭据
        logger.warning("中转出口凭据未加密保存（加密密钥未配置）order=%s index=%s", order_id, index)


def _account_from_record(record: TransitProvision, *, order_id: int):
    """从记录恢复上游账号，供"待配中转"重试使用。恢复不了返回 None。"""
    if not record.encrypted_exit_credentials:
        return None
    try:
        data = json.loads(decrypt_transit_secret(
            record.encrypted_exit_credentials,
            scope=f"transit-exit:{order_id}:{record.line_index}",
        ))
    except (TransitCredentialError, ValueError):
        return None
    if not data.get("ip"):
        return None
    return SimpleNamespace(
        ip=data.get("ip"), host=data.get("ip"), port=data.get("port"),
        username=data.get("username"), password=data.get("password"), expires_at=None,
    )


def _new_key_material(vps: TransitVps) -> dict:
    """新建入站用的密钥材料。

    面板现状（实测 34 条入站）是**每条入站独立一对**，所以默认每条生成；
    机器上显式配了固定密钥时才复用——那是给"想统一 pbk"的场景留的口子。
    """
    private_key = (vps.reality_private_key or "").strip()
    public_key = (vps.reality_public_key or "").strip()
    if not private_key:
        private_key, public_key = generate_reality_keypair()
    elif not public_key:
        public_key = public_key_from_private(private_key) or ""
    return {
        "private_key": private_key,
        "public_key": public_key,
        "short_id": (vps.reality_short_id or "").strip() or generate_short_id(),
        "sni": vps.sni,
        "fingerprint": vps.fingerprint,
    }


def _inbound_key_material(inbound: dict, vps: TransitVps) -> dict:
    """从面板已存在的入站读回密钥，保证重试生成的链接与首次一致。"""
    stream = loads_field(inbound.get("streamSettings"))
    reality = stream.get("realitySettings") or {}
    settings = reality.get("settings") or {}
    private_key = (reality.get("privateKey") or "").strip()
    public_key = (settings.get("publicKey") or "").strip()
    if not public_key and private_key:
        public_key = public_key_from_private(private_key) or ""
    short_ids = [item for item in (reality.get("shortIds") or []) if item]
    server_names = [item for item in (reality.get("serverNames") or []) if item]
    return {
        "private_key": private_key,
        "public_key": public_key,
        "short_id": short_ids[0] if short_ids else (vps.reality_short_id or ""),
        "sni": server_names[0] if server_names else vps.sni,
        "fingerprint": settings.get("fingerprint") or vps.fingerprint,
    }


def _provision_one(
    db: Session,
    *,
    order: Order,
    vps: TransitVps,
    provision: TransitProvision,
    account,
    index: int,
    region_name: str,
    client: XuiClient,
) -> TransitEndpoint:
    """一条线路的中转：入站 → 出站 → 路由 → 重启 → 链接。已完成的步骤不重复做。

    每个步骤都写一条系统日志（category=transit），失败时记 ``last_error_step``，
    这样「待配中转」页面不翻日志也能看到卡在建入站还是重启。
    """
    started = perf_counter()
    exit_ip = (getattr(account, "ip", None) or getattr(account, "host") or "").strip()
    exit_port = getattr(account, "port", None)
    exit_user = getattr(account, "username", None)
    exit_pass = getattr(account, "password", None)
    remark = f"{region_name}-{exit_ip}".strip("-")
    # 先把出口账密留档：后面任何一步失败，重试都能靠它重建出站而不必回头找上游
    _remember_exit_credentials(
        provision, order_id=order.id, index=index, host=exit_ip,
        port=exit_port, username=exit_user, password=exit_pass,
    )
    db.flush()
    provision.attempt_count = (provision.attempt_count or 0) + 1
    provision.last_attempt_at = utcnow()

    def fail(step: str, exc: Exception, code: str) -> TransitProvisionError:
        """统一收尾：记步骤、记日志、把错误码原样带出去。"""
        provision.last_error_step = step
        provision.error_code = code
        provision.error_message = f"[{step}] {str(exc)[:460]}"
        _step_log(db, "error", "transit_step_failed",
                  f"订单 {order.order_no} 第 {index} 条线路「{step}」失败：{code}",
                  detail=f"面板={vps.name} 端口={provision.inbound_port or '-'}\n"
                         f"出口={exit_ip}:{exit_port}\n{type(exc).__name__}: {exc}"[:1500],
                  order=order, vps_id=vps.id)
        db.flush()
        return TransitProvisionError(f"{step}失败：{exc}", code=code)

    # 1) 入站：已经有 inbound_id 就先确认面板上还在，避免重复建
    try:
        existing = client.get_inbound(provision.inbound_id) if provision.inbound_id else None
    except XuiError as exc:
        raise fail(STEP_INBOUND, exc, exc.code) from exc
    if existing:
        inbound_id = provision.inbound_id
        port = provision.inbound_port or int(existing.get("port") or 0)
        clients = loads_field(existing.get("settings")).get("clients") or []
        client_id = provision.uuid or (str(clients[0].get("id")) if clients else str(uuid_lib.uuid4()))
        # 从面板读回这条入站自己的密钥，重试生成的链接与首次交付必须一字不差
        material = _inbound_key_material(existing, vps)
        _step_log(db, "info", "transit_inbound_reused",
                  f"订单 {order.order_no} 第 {index} 条复用已有入站 {vps.name}#{inbound_id}",
                  detail=f"端口={port}；重试不重建入站", order=order, vps_id=vps.id)
    else:
        try:
            port = provision.inbound_port or allocate_port(vps, client.used_ports())
        except TransitNotConfigured as exc:
            raise fail(STEP_ALLOCATE, exc, "PORT_EXHAUSTED") from exc
        client_id = provision.uuid or str(uuid_lib.uuid4())
        material = _new_key_material(vps)
        _step_log(db, "info", "transit_port_allocated",
                  f"订单 {order.order_no} 第 {index} 条分配端口 {vps.name}:{port}",
                  detail=f"机器={vps.name} 端口段={vps.port_start}-{vps.port_end} 出口={exit_ip}",
                  order=order, vps_id=vps.id)
        try:
            created = client.add_inbound(build_inbound_payload(
                vps, remark=remark, port=port, client_id=client_id,
                email=f"{order.order_no}-{index}",
                private_key=material["private_key"], public_key=material["public_key"],
                short_id=material["short_id"],
            ))
        except XuiError as exc:
            raise fail(STEP_INBOUND, exc, exc.code) from exc
        inbound_id = created.get("id") if isinstance(created, dict) else None
        if inbound_id is None:
            # 面板没回 id 时按端口反查，仍拿不到就失败（不能留一条对不上的记录）
            try:
                match = next((item for item in client.list_inbounds()
                              if int(item.get("port") or 0) == port), None)
            except XuiError as exc:
                raise fail(STEP_INBOUND, exc, exc.code) from exc
            inbound_id = match.get("id") if match else None
        if inbound_id is None:
            raise fail(STEP_INBOUND,
                       RuntimeError(f"入站已提交但面板查不到端口 {port} 的记录"),
                       "XUI_INBOUND_MISSING")
        provision.inbound_id = int(inbound_id)
        provision.inbound_port = port
        provision.uuid = client_id
        provision.exit_ip = exit_ip
        provision.remark = remark
        provision.status = "inbound_created"
        provision.last_error_step = None
        db.flush()
        _step_log(db, "info", "transit_inbound_created",
                  f"订单 {order.order_no} 第 {index} 条已建入站 {vps.name}#{inbound_id}:{port}",
                  detail=f"remark={remark} 出口={exit_ip}:{exit_port}",
                  order=order, vps_id=vps.id)

    # 2) 出站 + 路由：模板全量覆盖写，读改写必须在同一把锁里
    outbound_tag = provision.outbound_tag or f"socks-{order.order_no}-{index}"
    try:
        config = client.get_xray_template()
    except XuiError as exc:
        raise fail(STEP_OUTBOUND, exc, exc.code) from exc
    outbounds = config.setdefault("outbounds", [])
    routing = config.setdefault("routing", {})
    rules = routing.setdefault("rules", [])

    has_outbound = any(item.get("tag") == outbound_tag for item in outbounds)
    if not has_outbound:
        outbounds.append(build_outbound(
            outbound_tag, host=exit_ip, port=int(exit_port or 0),
            username=exit_user, password=exit_pass,
        ))
        _step_log(db, "info", "transit_outbound_added",
                  f"订单 {order.order_no} 第 {index} 条加入 socks 出站 {outbound_tag}",
                  detail=f"指向住宅出口 {exit_ip}:{exit_port}（返回 {len(outbounds)} 个出站）",
                  order=order, vps_id=vps.id)
    inbound_tag = f"inbound-{port}"
    has_rule = any(
        inbound_tag in (rule.get("inboundTag") or []) or rule.get("outboundTag") == outbound_tag
        for rule in rules
    )
    if not has_rule:
        # 插在最后一条 inboundTag 规则之后：规则按顺序匹配，这样既不影响面板上
        # 已有的 api/blocked/bittorrent 规则，也不会把新规则顶到兜底策略后面。
        insert_at = len(rules)
        for pos in range(len(rules) - 1, -1, -1):
            if rules[pos].get("inboundTag"):
                insert_at = pos + 1
                break
        rules.insert(insert_at, build_route_rule(port, outbound_tag))
        _step_log(db, "info", "transit_route_added",
                  f"订单 {order.order_no} 第 {index} 条绑定路由 {inbound_tag} → {outbound_tag}",
                  detail=f"插入位置={insert_at}，共 {len(rules)} 条路由规则",
                  order=order, vps_id=vps.id)

    if not (has_outbound and has_rule):
        try:
            client.save_xray_template(config)
        except XuiError as exc:
            provision.status = "inbound_created"
            raise fail(STEP_SAVE, exc, exc.code) from exc
        _step_log(db, "info", "transit_template_saved",
                  f"订单 {order.order_no} 第 {index} 条已保存 Xray 模板（{vps.name}）",
                  detail=f"出站={len(outbounds)} 路由={len(rules)}；注意：同机其他客户会瞬断 1-3 秒",
                  order=order, vps_id=vps.id)
        try:
            client.restart_xray()
        except XuiError as exc:
            provision.status = "inbound_created"
            raise fail(STEP_RESTART, exc, exc.code) from exc
        _step_log(db, "info", "transit_restart_ok",
                  f"订单 {order.order_no} 第 {index} 条已重启 Xray（{vps.name}）",
                  order=order, vps_id=vps.id)
    else:
        _step_log(db, "info", "transit_template_unchanged",
                  f"订单 {order.order_no} 第 {index} 条出站与路由都已存在，跳过保存与重启",
                  detail=f"出站={outbound_tag} 入站={inbound_tag}",
                  order=order, vps_id=vps.id)

    link = build_client_link(
        connect_host=vps.connect_host, client_id=client_id, port=port,
        public_key=material["public_key"], short_id=material["short_id"],
        sni=material["sni"], fingerprint=material["fingerprint"], remark=remark,
    )
    provision.outbound_tag = outbound_tag
    provision.exit_ip = exit_ip
    provision.remark = remark
    provision.node_link = link
    provision.status = "configured"
    provision.error_code = None
    provision.error_message = None
    provision.last_error_step = None
    db.flush()
    _step_log(db, "info", "transit_configured",
              f"订单 {order.order_no} 第 {index} 条中转已配置（{vps.name}:{port}）",
              detail=f"入口={vps.connect_host}:{port} 出口={exit_ip}；"
                     f"耗时 {perf_counter() - started:.1f}s，第 {provision.attempt_count} 次尝试",
              order=order, vps_id=vps.id)

    return TransitEndpoint(
        server=vps.connect_host,
        port=port,
        protocol="vless",
        username=None,
        password=None,
        exit_ip=exit_ip,
        panel_ref=f"{vps.name}#{inbound_id}",
        link=link,
        remark=remark,
    )


def _mark_failure(db: Session, provision: TransitProvision, exc: XuiError) -> None:
    """失败留痕。入站已建时状态保持不变，重试只会补出站与路由。"""
    provision.status = provision.status if provision.inbound_id else "failed"
    provision.error_code = exc.code
    provision.error_message = str(exc)[:500]
    db.flush()


def stop_line_transit(db: Session, line_id: int) -> bool:
    """旧订阅移除后，已导出的连接还可能有效。仅停用能核实为该线路独占的入站。"""
    records = db.scalars(select(TransitProvision).where(TransitProvision.line_id == line_id,
        TransitProvision.inbound_id.is_not(None)).with_for_update()).all()
    if not records:
        return False
    for record in records:
        if record.status == "stopped":
            continue
        try:
            vps = db.scalar(select(TransitVps).where(TransitVps.id == record.transit_vps_id).with_for_update())
            if not vps or not record.uuid or not record.inbound_port:
                raise ValueError("入站归属资料不完整")
            password, token = panel_credentials(db, vps)
            with XuiClient(vps.base_url, username=vps.username, password=password, api_token=token) as client:
                current = client.get_inbound(record.inbound_id) or {}
                clients = loads_field(current.get("settings")).get("clients", [])
                if (current.get("id") != record.inbound_id or current.get("port") != record.inbound_port
                        or len(clients) != 1 or clients[0].get("id") != record.uuid):
                    raise ValueError("入站与原交付快照不匹配")
                if current.get("enable") is not False:
                    client.update_inbound(record.inbound_id, {**current, "enable": False})
                    confirmed = client.get_inbound(record.inbound_id) or {}
                    if confirmed.get("enable") is not False or confirmed.get("id") != record.inbound_id:
                        raise ValueError("未确认入站停用")
            record.status = "stopped"
            record.error_code = None
        except Exception as exc:
            record.status = "stop_pending"
            record.error_code = "STOP_UNCONFIRMED"
            write_log(db, "error", "transit", "stop_unconfirmed", f"线路 #{line_id} 停用待核查：{type(exc).__name__}",
                      order_id=record.order_id, line_id=line_id)
    return all(record.status == "stopped" for record in records)


def stop_refunded_lines(order_id: int) -> None:
    from app.db import SessionLocal
    from app.models import CustomerLine, Order
    from app.services.audit_service import write_audit
    with SessionLocal() as db:
        line_ids = db.scalars(select(CustomerLine.id).join(Order, CustomerLine.order_id == Order.id).where(
            Order.id == order_id, Order.status == "refunded", CustomerLine.status == "disabled",
            Order.customer_id == CustomerLine.customer_id)).all()
        for line_id in line_ids:
            line = db.scalar(select(CustomerLine).where(CustomerLine.id == line_id,
                CustomerLine.order_id == order_id, CustomerLine.status == "disabled").with_for_update())
            if line:
                confirmed = stop_line_transit(db, line.id)
                write_audit(db, None, "refund_stop", "customer_line", line.id,
                            "中转已确认停用" if confirmed else "外部连接停用待人工核查")
            db.commit()


def prepare_transit(db: Session, order, accounts: list) -> None:
    # 先落齐所有序号，选机或第一个面板失败时，后面的出口也有恢复依据。
    existing = {r.line_index: r for r in db.scalars(select(TransitProvision).where(TransitProvision.order_id == order.id))}
    for index, account in enumerate(accounts, 1):
        record = existing.get(index)
        if not record:
            record = TransitProvision(order_id=order.id, line_index=index, status="pending")
            db.add(record)
        host = getattr(account, "ip", None) or getattr(account, "host", "")
        if record.exit_ip and record.exit_ip != host:
            raise TransitNotConfigured("原出口与采购快照不一致，请人工核对")
        record.exit_ip = host
        _remember_exit_credentials(record, order_id=order.id, index=index, host=host,
                                   port=getattr(account, "port", None), username=getattr(account, "username", None),
                                   password=getattr(account, "password", None))
    db.flush()


def provision_transit(
    db: Session,
    *,
    order,
    accounts: list,
    country_code: str,
    city_name: str | None = None,
) -> list[TransitEndpoint]:
    """给已经买到的住宅 IP 逐个建立中转，返回客户侧接入信息。

    ``accounts`` 是上游返回的代理账号列表（带 ip / port / username / password）。

    没有可用机器时抛 ``TransitNotConfigured``；面板调用失败抛 ``TransitProvisionError``。
    两种情况下调用方都必须把订单停在 ``pending_transit``——IP 的钱已经花了，
    标成 failed 会诱导人工重买。
    """
    if not accounts:
        raise TransitNotConfigured("没有需要配置中转的住宅 IP")

    prepare_transit(db, order, accounts)
    route = route_for_country(db, country_code)
    if route is None:
        raise TransitNotConfigured(f"{country_code} 没有配置中转区域，请先在后台补国家映射")
    group = route.group_code

    region = db.get(Region, order.region_id) if getattr(order, "region_id", None) else None
    region_name = (region.name if region else "") or country_code

    endpoints: list[TransitEndpoint] = []
    for index, account in enumerate(accounts, start=1):
        provision = db.scalar(select(TransitProvision).where(
            TransitProvision.order_id == order.id,
            TransitProvision.line_index == index,
        ))
        if provision is not None and provision.status == "configured" and provision.node_link:
            vps_done = db.get(TransitVps, provision.transit_vps_id) if provision.transit_vps_id else None
            endpoints.append(TransitEndpoint(
                server=vps_done.connect_host if vps_done else "",
                port=provision.inbound_port or 0,
                protocol="vless",
                username=None, password=None,
                exit_ip=provision.exit_ip or "",
                panel_ref=f"{provision.transit_vps_id}#{provision.inbound_id}",
                link=provision.node_link,
                remark=provision.remark,
            ))
            continue

        vps = db.get(TransitVps, provision.transit_vps_id) if provision and provision.transit_vps_id else None
        if vps is None:
            vps = pick_vps(db, group, getattr(route, "pinned_vps_id", None))
        if vps is None:
            if getattr(route, "pinned_vps_id", None):
                raise TransitNotConfigured(
                    f"{country_code} 指定了面板但该面板不可用（停用或已达承载上限），"
                    "请到「中转面板 → 国家映射」调整"
                )
            raise TransitNotConfigured(f"区域 {group} 没有可用中转机（停用或已达承载上限）")

        # 锁住机器：同一台机器的模板改动必须串行，并发读改写会丢配置
        db.execute(select(TransitVps.id).where(TransitVps.id == vps.id).with_for_update())

        if provision is None:
            provision = TransitProvision(
                order_id=order.id, line_index=index, transit_vps_id=vps.id, status="pending",
            )
            db.add(provision)
            db.flush()
        else:
            provision.transit_vps_id = provision.transit_vps_id or vps.id

        try:
            password, token = panel_credentials(db, vps)
            with XuiClient(
                vps.base_url, username=vps.username, password=password, api_token=token,
            ) as client:
                endpoints.append(_provision_one(
                    db, order=order, vps=vps, provision=provision, account=account,
                    index=index, region_name=region_name, client=client,
                ))
        except TransitProvisionError:
            # _provision_one 已经分好类（入站已建 / 保存失败…），不要二次包装把 code 盖掉
            raise
        except (XuiAuthError, XuiConfigError, XuiError) as exc:
            _mark_failure(db, provision, exc)
            raise TransitProvisionError(str(exc), code=exc.code) from exc
        except Exception as exc:  # noqa: BLE001
            # 凭据解密失败、字段缺失这类问题不能让裸异常冒到调用方：
            # 调用方只认 TransitProvisionError，裸异常会把订单卡在"采购中"。
            provision.status = provision.status if provision.inbound_id else "failed"
            provision.error_code = "TRANSIT_UNEXPECTED"
            provision.error_message = f"{type(exc).__name__}: {exc}"[:500]
            db.flush()
            raise TransitProvisionError(f"{type(exc).__name__}: {exc}", code="TRANSIT_UNEXPECTED") from exc

    return endpoints


def restore_purchase_transit(db: Session, order) -> bool:
    """旧订单可能在建中转记录前失败，只按完整的原采购快照恢复出口顺序。"""
    from app.models import IpAsset, Procurement
    from app.services.ip_pool_service import decrypt_credentials
    if order.order_type != "purchase" or order.status not in {"pending_transit", "partially_delivered"}:
        return False
    purchase = db.scalar(select(Procurement).where(Procurement.order_id == order.id, Procurement.line_index == 0))
    if not purchase or not purchase.external_order_no:
        return False
    try:
        rows = json.loads(purchase.response_payload or "[]")
    except ValueError:
        return False
    if not isinstance(rows, list) or len(rows) != order.quantity:
        return False
    accounts = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not row.get("ip") or not row.get("port"):
            return False
        asset = db.scalar(select(IpAsset).where(IpAsset.procurement_id == purchase.id,
            IpAsset.source_ref == purchase.external_order_no, IpAsset.ip == row["ip"], IpAsset.port == row["port"]).with_for_update())
        if (not asset or asset.id in seen or asset.order_id not in {None, order.id}
                or asset.customer_id not in {None, order.customer_id} or asset.status not in {"reserved", "in_use", "idle"}
                or (asset.expires_at and asset.expires_at <= utcnow())):
            return False
        creds = decrypt_credentials(asset)
        if not creds.get("username") or not creds.get("password"):
            return False
        seen.add(asset.id)
        accounts.append(SimpleNamespace(ip=asset.ip, port=asset.port, username=creds.get("username"), password=creds.get("password")))
    prepare_transit(db, order, accounts)
    return True


def retry_provision(db: Session, *, order) -> list[TransitEndpoint]:
    """给已采购但卡在待配中转的订单补做中转。

    走的是同一个 ``provision_transit``：已 configured 的记录直接返回原链接，
    inbound_created 的记录只补出站与路由，不会重复建入站。
    """
    restore_purchase_transit(db, order)
    records = db.scalars(
        select(TransitProvision).where(TransitProvision.order_id == order.id)
        .order_by(TransitProvision.line_index)
    ).all()
    if not records:
        raise TransitNotConfigured("该订单没有中转记录，请先完成采购")
    if [record.line_index for record in records] != list(range(1, order.quantity + 1)):
        raise TransitNotConfigured("中转记录数量或序号不完整，请核对原采购结果，禁止重复采购")

    region = db.get(Region, order.region_id) if order.region_id else None
    if region is None or not region.country_code:
        raise TransitNotConfigured("订单缺少国家信息，无法判断走哪组中转机")

    accounts = []
    for record in records:
        account = _account_from_record(record, order_id=order.id)
        if account is None:
            raise TransitNotConfigured(
                f"第 {record.line_index} 条线路缺少出口凭据，"
                "自动重试无法重建 socks 出站，需要人工在面板配置"
            )
        accounts.append(account)
    return provision_transit(db, order=order, accounts=accounts, country_code=region.country_code)


def upgrade_transit_account(db: Session, *, order, line) -> "SimpleNamespace | None":
    """升级要用的出口账号 = 这条线路自己的固定 IP（含账密，如果上游给过）。

    升级不会再买 IP，所以只能"复用已有的"：
    1. 这条线以前走过中转 → 中转记录里加密存着的出口账密；
    2. 否则从 IP 台账里找同一个 line_id 的那条；
    3. 都没有但线路有 static_ip → 只有 IP 没有账密，中转出站会连不上，
       交给调用方决定（通常意味着历史上是纯住宅直连，需要人工给账密）。
    """
    from types import SimpleNamespace

    for record in db.scalars(
        select(TransitProvision).where(TransitProvision.line_id == line.id)
        .order_by(TransitProvision.line_index)
    ).all():
        account = _account_from_record(record, order_id=record.order_id)
        if account is not None:
            break
    else:
        account = None
    if account is None:
        from app.models import IpAsset
        from app.services.ip_pool_service import decrypt_credentials

        # 升级单本身没有采购记录。多条同单时必须按原线路定位，不能取第一条出口。
        assets = db.scalars(select(IpAsset).where(
            IpAsset.line_id == line.id, IpAsset.customer_id == line.customer_id,
            IpAsset.ip == line.static_ip, IpAsset.status == "in_use",
        )).all()
        if len(assets) == 1:
            asset = assets[0]
            credentials = decrypt_credentials(asset)
            if credentials:
                account = SimpleNamespace(ip=asset.ip, host=asset.ip, port=asset.port,
                                          username=credentials.get("username"), password=credentials.get("password"),
                                          expires_at=asset.expires_at)
    if account is None:
        return None
    if line.static_ip and line.static_ip != account.ip:
        return None
    return account


def upgrade_endpoint_ready(db: Session, *, order, line_id: int) -> TransitEndpoint | None:
    """线路是否已经有一条配置好的中转（重试/后台任务都要幂等）。"""
    provision = db.scalar(select(TransitProvision).where(
        TransitProvision.order_id == order.id,
        TransitProvision.line_id == line_id,
        TransitProvision.status == "configured",
    ))
    if provision is None or not provision.node_link:
        return None
    return configured_endpoint(db, provision)


def configured_endpoint(db: Session, provision: TransitProvision) -> TransitEndpoint:
    vps = db.get(TransitVps, provision.transit_vps_id) if provision.transit_vps_id else None
    return TransitEndpoint(
        server=vps.connect_host if vps else "", port=provision.inbound_port or 0,
        protocol="vless", username=None, password=None, exit_ip=provision.exit_ip or "",
        panel_ref=f"{provision.transit_vps_id}#{provision.inbound_id}",
        link=provision.node_link, remark=provision.remark,
    )


def _node_for_endpoint(db: Session, endpoint: TransitEndpoint, region_id: int):
    """线路的入口指向中转机，客户在「我的线路」里看到的就是新地址。"""
    from app.models import Node

    node = db.scalar(select(Node).where(Node.server == endpoint.server, Node.port == endpoint.port))
    if node is None:
        node = Node(name=f"中转 {endpoint.server}:{endpoint.port}", server=endpoint.server,
                    port=endpoint.port, protocol="vless", region_id=region_id)
        db.add(node)
        db.flush()
    return node


def attach_upgrade_transit(db: Session, *, order, line) -> TransitEndpoint | None:
    """升级单据的中转准备：出口用线路自己的固定 IP，数量恒为 1。

    与采购单的 ``provision_transit`` 分开写，因为约束完全不同：
    - 不向上游买 IP，也不扣上游余额；
    - 一条既有线路升一次档，不存在多条线路；
    - 失败不算故障：客户仍能用原地址，线路停在 pending_transit 即可。
    """
    ready = upgrade_endpoint_ready(db, order=order, line_id=line.id)
    if ready is not None:
        return ready

    account = upgrade_transit_account(db, order=order, line=line)
    if account is None:
        raise TransitNotConfigured(
            "找不到这条线路的出口账密，无法自动配置中转；请在面板上为该线路人工建入站"
        )
    region = db.get(Region, order.region_id or 0)
    if region is None or not region.country_code:
        raise TransitNotConfigured("升级订单缺少国家信息，无法判断走哪组中转机")

    endpoints = provision_transit(db, order=order, accounts=[account],
                                  country_code=region.country_code)
    if not endpoints:
        raise TransitNotConfigured("中转未返回可用入口")
    # 中转记录挂到既有线路上：重试与回滚都要能按 line_id 找到
    for record in db.scalars(select(TransitProvision).where(
            TransitProvision.order_id == order.id)).all():
        record.line_id = line.id
    endpoint = endpoints[0]
    line.node_id = _node_for_endpoint(db, endpoint, region.id).id
    if endpoint.link:
        line.node_link = endpoint.link
        line.node_qr_data = endpoint.link
    # 这里原本有一行 ``line.remark = endpoint.remark``。CustomerLine 上没有 remark 列，
    # SQLAlchemy 对未映射属性的赋值只会写进对象 __dict__，flush 时不落库也不报错，
    # 是一行纯粹的无效代码（已实测确认，不是故障点，别当成"升级卡待配中转"的原因）。
    # 节点名由 _node_for_endpoint 写进 Node.name，中转备注在 TransitProvision.remark 上。
    db.flush()
    return endpoint
