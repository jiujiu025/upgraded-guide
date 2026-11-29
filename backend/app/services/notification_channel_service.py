"""通知渠道分发：站内信照旧，渠道推送是附加动作。

设计约束（docs/通知渠道分发设计.md）：
- 业务事务只写 notifications（现有调用点零改动），分发由调度任务异步完成——
  外部 IM API 慢或挂不能拖垮下单事务；
- 投递流水 (notification_id, channel_id, target) 唯一约束做幂等：任务重跑、
  进程重启都不会重复推送；
- 只补发 24 小时内的通知，陈年通知再推是骚扰不是可靠性；
- 渠道连续失败 10 条 → 通知管理员并把渠道降频（只记流水不发送），
  避免 secret 失效后每分钟空转打日志；
- 分发任务自己产生的通知不再分发（防风暴环），最多进群机器人。

渠道密钥加密复用供应商凭据的 AES-GCM 设施（同一密钥材料、不同的关联数据，
解不开彼此），生产校验要求供应商密钥存在，这里顺势复用。
"""

from __future__ import annotations

import base64
import os
from datetime import timedelta

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Notification, NotificationChannel, NotificationChannelBinding, NotificationDelivery
from app.models.base import utcnow

_ASSOCIATED_DATA = b"99ipxin:notification:channel:config:v1"

# 渠道类型 → 是否需要用户绑定（群机器人推的是整个群，没有个人目标）。
CHANNEL_TYPES = {
    "wecom_app": {"label": "企业微信应用消息", "needs_binding": True},
    "wecom_webhook": {"label": "企业微信群机器人", "needs_binding": False},
    "telegram_bot": {"label": "Telegram 机器人", "needs_binding": True},
}

DISPATCH_WINDOW_HOURS = 24
MAX_ATTEMPTS = 3
DEGRADE_THRESHOLD = 10
# 分发任务自己产生的告警通知带这个标记，分发时跳过，防止"渠道失败→告警→
# 再推渠道→再失败"的风暴环。
DISPATCH_MARKER = "[notify-dispatch]"


class ChannelConfigError(Exception):
    """渠道配置缺失或无法解密。"""


class ChannelError(Exception):
    """渠道发送失败（网络/凭据/限流），可重试。"""


def _cipher() -> AESGCM:
    configured = get_settings().supplier_secret_encryption_key
    if not configured:
        raise ChannelConfigError("通知渠道加密未配置，请联系运维")
    try:
        key = bytes.fromhex(configured.get_secret_value())
    except ValueError as exc:
        raise ChannelConfigError("通知渠道加密配置无效，请联系运维") from exc
    if len(key) != 32:
        raise ChannelConfigError("通知渠道加密配置无效，请联系运维")
    return AESGCM(key)


def channel_encryption_ready() -> bool:
    try:
        _cipher()
        return True
    except ChannelConfigError:
        return False


def encrypt_channel_config(value: str) -> str:
    nonce = os.urandom(12)
    encrypted = _cipher().encrypt(nonce, value.encode("utf-8"), _ASSOCIATED_DATA)
    return "v1:" + base64.urlsafe_b64encode(nonce + encrypted).decode("ascii")


def decrypt_channel_config(value: str) -> str:
    if not value.startswith("v1:"):
        raise ChannelConfigError("通知渠道配置格式无效，请重新录入")
    try:
        payload = base64.urlsafe_b64decode(value[3:].encode("ascii"))
        if len(payload) < 29:
            raise ValueError("ciphertext too short")
        return _cipher().decrypt(payload[:12], payload[12:], _ASSOCIATED_DATA).decode("utf-8")
    except (InvalidTag, UnicodeDecodeError, ValueError) as exc:
        raise ChannelConfigError("通知渠道配置无法解密，请检查加密密钥或重新录入") from exc


# ---- Adapter：一个渠道一个发送函数，统一 (config, target, title, content) 契约 ----

def _http_client() -> httpx.Client:
    # Telegram 渠道在境外/香港服务器直连；只有明确配了代理才走代理，
    # 避免国内部署时必须改代码。
    proxy = get_settings().telegram_proxy_url or None
    return httpx.Client(timeout=get_settings().notification_http_timeout_seconds,
                        proxy=proxy if proxy else None)


def _telegram_html_escape(value: str) -> str:
    """sendMessage 用 HTML parse_mode 时必须转义；客户名里出现 * _ 会让 markdown 解析报 400。"""
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _wecom_access_token(client: httpx.Client, corpid: str, secret: str) -> str:
    response = client.get("https://qyapi.weixin.qq.com/cgi-bin/gettoken",
                          params={"corpid": corpid, "corpsecret": secret})
    payload = response.json()
    if payload.get("errcode") != 0:
        raise ChannelError(f"企微获取 access_token 失败: {payload.get('errmsg')}")
    return payload["access_token"]


def send_wecom_app(config: dict, target: str, title: str, content: str) -> None:
    corpid = config.get("corpid")
    secret = config.get("secret")
    agent_id = config.get("agent_id")
    if not corpid or not secret or not agent_id:
        raise ChannelConfigError("企微应用消息缺少 corpid/secret/agent_id")
    with _http_client() as client:
        token = _wecom_access_token(client, str(corpid), str(secret))
        response = client.post("https://qyapi.weixin.qq.com/cgi-bin/message/send",
                               params={"access_token": token},
                               json={"touser": target, "msgtype": "text", "agentid": int(agent_id),
                                     "text": {"content": f"{title}\n{content}"}})
    payload = response.json()
    if payload.get("errcode") != 0:
        # 42001 token 过期等可重试错误与 81013 无效 userid 混在一起，统一按
        # ChannelError 上抛，由流水里的 last_error 区分人工处理。
        raise ChannelError(f"企微应用消息发送失败: {payload.get('errmsg')}")


def send_wecom_webhook(config: dict, target: str, title: str, content: str) -> None:
    webhook_url = config.get("webhook_url")
    if not webhook_url:
        raise ChannelConfigError("企微群机器人缺少 webhook_url")
    with _http_client() as client:
        response = client.post(str(webhook_url), json={"msgtype": "markdown",
                                                       "markdown": {"content": f"**{title}**\n{content}"}})
    if response.status_code >= 400:
        raise ChannelError(f"企微群机器人发送失败: HTTP {response.status_code}")
    payload = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    if payload.get("errcode") not in (None, 0):
        raise ChannelError(f"企微群机器人发送失败: {payload.get('errmsg')}")


def send_telegram(config: dict, target: str, title: str, content: str) -> None:
    """Telegram 机器人私聊。target 是 chat_id（数字，群为负数）。

    走 HTML parse_mode：比纯文本好读，且只需转义三个字符，不像 markdown 那样
    会被客户名里的 * _ 打断。禁用链接预览——通知正文里的 URL 是给站内用的，
    在 TG 里展开预览既多余又可能碰到被墙域名。
    """
    bot_token = config.get("bot_token")
    if not bot_token:
        raise ChannelConfigError("Telegram 渠道缺少 bot_token")
    api_base = (get_settings().telegram_api_base or "https://api.telegram.org").rstrip("/")
    text = f"<b>{_telegram_html_escape(title)}</b>\n{_telegram_html_escape(content)}"
    with _http_client() as client:
        response = client.post(f"{api_base}/bot{bot_token}/sendMessage",
                               json={"chat_id": target, "text": text, "parse_mode": "HTML",
                                     "disable_web_page_preview": True})
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if response.status_code >= 400 or payload.get("ok") is False:
        # 常见：400 chat not found（没先给 bot 发 /start）、403 bot was blocked、
        # 429 Too Many Requests。统一按可重试上抛，流水里看 last_error 区分。
        description = payload.get("description") or f"HTTP {response.status_code}"
        raise ChannelError(f"Telegram 发送失败: {description}")


ADAPTERS = {
    "wecom_app": send_wecom_app,
    "wecom_webhook": send_wecom_webhook,
    "telegram_bot": send_telegram,
}


def send_to_channel(channel: NotificationChannel, target: str, title: str, content: str) -> None:
    adapter = ADAPTERS.get(channel.channel_type)
    if adapter is None:
        raise ChannelConfigError(f"未知渠道类型: {channel.channel_type}")
    config = decrypt_channel_config(channel.config_encrypted)
    import json
    adapter(json.loads(config), target, title, content)


# ---- Telegram：让用户自己拿到 chat_id ----
#
# 不想为了取一个 chat_id 让人上服务器 curl getUpdates，也不想让用户把消息转发给
# 第三方 bot（正文就流出去了）。做法：后台轮询代表 bot 收消息，用户对 bot 发
# /start 或 /id，bot 直接回自己的 chat_id；后台绑定页再一键列出最近会话。
# 这样"取 chat_id"这一步完全不碰服务器，管理员只需要点一下。

TELEGRAM_SEEN_PREFIX = "telegram_seen:"
TELEGRAM_SEEN_TTL_SECONDS = 3600


def _telegram_api(config: dict, method: str, payload: dict | None = None) -> dict:
    bot_token = config.get("bot_token")
    if not bot_token:
        raise ChannelConfigError("Telegram 渠道缺少 bot_token")
    api_base = (get_settings().telegram_api_base or "https://api.telegram.org").rstrip("/")
    url = f"{api_base}/bot{bot_token}/{method}"
    with _http_client() as client:
        response = client.get(url) if payload is None else client.post(url, json=payload)
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code >= 400 or body.get("ok") is False:
        raise ChannelError(f"Telegram {method} 失败: {body.get('description') or response.status_code}")
    return body


def _seen_store():
    """最近会话缓存放 Redis（与限流同一个实例）；没配 Redis 就不缓存，功能降级为
    "只回 chat_id、不列表"，不影响发送。"""
    try:
        from app.core.config import get_settings as _get
        if not _get().redis_url:
            return None
        from redis import Redis
        return Redis.from_url(_get().redis_url, decode_responses=True,
                              socket_connect_timeout=2, socket_timeout=2)
    except Exception:  # noqa: BLE001 - 缓存不可用绝不能影响主流程
        return None


def _seen_key(channel_id: int) -> str:
    return f"{TELEGRAM_SEEN_PREFIX}{channel_id}"


def recent_telegram_chats(channel_id: int) -> list[dict]:
    store = _seen_store()
    if store is None:
        return []
    try:
        raw = store.get(_seen_key(channel_id))
        import json
        return json.loads(raw) if raw else []
    except Exception:  # noqa: BLE001
        return []


def _remember_chat(channel_id: int, chat: dict) -> None:
    store = _seen_store()
    if store is None:
        return
    import json
    chats = [item for item in recent_telegram_chats(channel_id) if item.get("chat_id") != chat["chat_id"]]
    chats.insert(0, chat)
    try:
        store.setex(_seen_key(channel_id), TELEGRAM_SEEN_TTL_SECONDS, json.dumps(chats[:20], ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass


def poll_telegram_chats(channel: NotificationChannel, *, timeout_seconds: int = 0) -> dict:
    """拉一次该 bot 的消息：回 /id 与 /start，并记录最近会话。

    只做绑定辅助（回一条 chat_id），不写投递流水、不发业务通知。绑定仍由管理员
    在后台确认——推送地址不能让用户自己填，否则可以改成别人的。
    """
    import json as _json

    config = _json.loads(decrypt_channel_config(channel.config_encrypted))
    payload = _telegram_api(config, "getUpdates",
                            {"timeout": timeout_seconds, "allowed_updates": ["message"]})
    handled = 0
    for update in payload.get("result") or []:
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if chat_id is None:
            continue
        title = chat.get("title") or " ".join(
            filter(None, [chat.get("first_name"), chat.get("last_name")])
        ) or chat.get("username") or chat.get("type") or ""
        _remember_chat(channel.id, {"chat_id": str(chat_id), "title": title, "type": chat.get("type", "")})
        command = (message.get("text") or "").strip().split("@")[0]
        if command in ("/start", "/id"):
            _telegram_api(config, "sendMessage", {
                "chat_id": chat_id,
                "text": (f"Chat ID: <code>{chat_id}</code>\n"
                         "Send this ID to your administrator to enable notifications."),
                "parse_mode": "HTML",
            })
            handled += 1
    return {"handled": handled, "updates": len(payload.get("result") or [])}


# ---- 分发 ----

def _category_allowed(channel: NotificationChannel, category: str) -> bool:
    if not channel.push_categories:
        return True
    allowed = {item.strip() for item in channel.push_categories.split(",") if item.strip()}
    return category in allowed


def _degraded_channel_ids(db: Session) -> set[int]:
    """连续失败达到阈值的渠道：只记流水不再发送，等管理员处理。"""
    since = utcnow() - timedelta(hours=1)
    rows = db.execute(
        select(NotificationDelivery.channel_id, func.count())
        .where(NotificationDelivery.status == "failed",
               NotificationDelivery.created_at >= since)
        .group_by(NotificationDelivery.channel_id)
    ).all()
    return {channel_id for channel_id, count in rows if count >= DEGRADE_THRESHOLD}


def dispatch_pending_notifications(db: Session, now) -> dict:
    """扫描窗口内未投递的通知，生成投递流水并发送。

    由调度任务每分钟调用；幂等靠唯一约束：并发重入只会在 flush 时撞约束，
    撞到就跳过那一条。
    """
    settings = get_settings()
    window_start = now - timedelta(hours=DISPATCH_WINDOW_HOURS)
    degraded = _degraded_channel_ids(db)
    channels = list(db.scalars(select(NotificationChannel).where(NotificationChannel.is_enabled.is_(True))).all())
    if not channels:
        return {"channels": 0, "delivered": 0, "failed": 0, "skipped": 0}

    notifications = db.scalars(
        select(Notification)
        .where(Notification.created_at >= window_start, Notification.created_at <= now)
        .order_by(Notification.created_at.asc(), Notification.id.asc())
        .limit(settings.notification_dispatch_batch_limit * 10)
    ).all()

    created = sent = failed = skipped = 0
    for notification in notifications:
        if DISPATCH_MARKER in notification.content:
            # 分发自身的告警：只留在站内信，不再推渠道（防风暴环）。
            continue
        for channel in channels:
            if not _category_allowed(channel, notification.category):
                continue
            channel_info = CHANNEL_TYPES[channel.channel_type]
            if channel_info["needs_binding"]:
                bindings = db.scalars(select(NotificationChannelBinding).where(
                    NotificationChannelBinding.channel_id == channel.id,
                    NotificationChannelBinding.is_enabled.is_(True),
                    NotificationChannelBinding.user_id == notification.user_id,
                )).all()
                targets = [binding.target for binding in bindings]
            else:
                # 群机器人：通知的接收人无关紧要，推的是群本身。
                targets = ["group"]
            for target in targets:
                delivery = db.scalar(select(NotificationDelivery).where(
                    NotificationDelivery.notification_id == notification.id,
                    NotificationDelivery.channel_id == channel.id,
                    NotificationDelivery.target == target,
                ))
                if delivery is not None:
                    if delivery.status == "sent" or delivery.status == "skipped":
                        continue
                    # failed / 遗留 pending：有限重试（进程崩在发送中途也会走到这里）。
                    if delivery.attempts >= MAX_ATTEMPTS:
                        continue
                else:
                    delivery = NotificationDelivery(
                        notification_id=notification.id, channel_id=channel.id,
                        target=target, status="pending",
                    )
                    db.add(delivery)
                    db.flush()
                    created += 1
                if channel.id in degraded:
                    delivery.status = "skipped"
                    delivery.last_error = "渠道连续失败已降频，待管理员处理"
                    skipped += 1
                    continue
                try:
                    send_to_channel(channel, target, notification.title, notification.content)
                except (ChannelError, ChannelConfigError, ValueError) as exc:
                    delivery.status = "failed"
                    delivery.attempts += 1
                    delivery.last_error = str(exc)[:300]
                    failed += 1
                else:
                    delivery.status = "sent"
                    delivery.attempts += 1
                    delivery.sent_at = utcnow()
                    sent += 1
                # 每轮批量上限按"已处理投递"计，达到就收尾，剩下的下轮继续。
                if created + sent + failed >= settings.notification_dispatch_batch_limit:
                    db.flush()
                    return {"channels": len(channels), "created": created, "delivered": sent,
                            "failed": failed, "skipped": skipped}
    db.flush()
    return {"channels": len(channels), "created": created, "delivered": sent,
            "failed": failed, "skipped": skipped}
