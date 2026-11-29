"""通知分发任务：把窗口内未投递的站内信推到已配置的渠道。"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import NotificationChannel
from app.services.notification_channel_service import (
    DEGRADE_THRESHOLD, DISPATCH_MARKER, ChannelError, ChannelConfigError,
    _degraded_channel_ids, dispatch_pending_notifications, poll_telegram_chats,
)
from app.tasks.notify import notify_admins


def telegram_bind_helper(db: Session, now) -> dict:
    """轮询 Telegram 机器人，回 /start 与 /id 的 chat_id，并缓存最近会话。

    只服务"用户自己取 chat_id"这一步，不走投递流水。单渠道失败不影响其他渠道，
    也不发告警——它是辅助功能，坏了有人来问自然会看日志。
    """
    channels = db.scalars(select(NotificationChannel).where(
        NotificationChannel.channel_type == "telegram_bot",
        NotificationChannel.is_enabled.is_(True),
    )).all()
    handled = failed = 0
    for channel in channels:
        try:
            handled += poll_telegram_chats(channel)["handled"]
        except (ChannelError, ChannelConfigError):
            failed += 1
    return {"channels": len(channels), "handled": handled, "failed": failed}


def notification_dispatch(db: Session, now) -> dict:
    """执行分发并汇报。

    渠道连续失败达到阈值时给管理员发一条带 DISPATCH_MARKER 的站内告警——
    该标记会让这条告警本身不再进入分发（防风暴环）。
    """
    degraded_before = _degraded_channel_ids(db)
    counts = dispatch_pending_notifications(db, now)
    degraded_after = _degraded_channel_ids(db)
    if degraded_after - degraded_before:
        notify_admins(
            db,
            "通知渠道连续失败已降频",
            f"以下通知渠道连续失败达到 {DEGRADE_THRESHOLD} 条，已暂停推送，请到后台检查渠道配置："
            f"渠道 ID {sorted(degraded_after - degraded_before)}。{DISPATCH_MARKER}",
            "system",
            marker="[notify-dispatch]",
        )
    return counts
