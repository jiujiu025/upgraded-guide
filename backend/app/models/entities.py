from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, JSON, Numeric,
    String, Text, UniqueConstraint, text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class User(TimestampMixin, Base):
    __tablename__ = "users"
    # 后台「销售管理」默认按待审过滤（role + is_active），复合索引让这一步不必全表扫。
    # 这一行必须和 0043 迁移里的 create_index 成对存在：只在迁移里建索引，
    # 空库 `alembic check` 会报 "New upgrade operations detected: remove_index"。
    __table_args__ = (Index("ix_users_role_is_active", "role", "is_active"),)
    username: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(30), index=True)
    display_name: Mapped[str] = mapped_column(String(120))
    phone: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    failed_login_count: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    auth_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # 销售自助注册的审核备注（申请理由 / 拒绝原因）。customer / admin 账号恒为 None。
    # 只有 super_admin 能审批，见 docs/销售自主注册与审核设计.md。
    sales_apply_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    sales_reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    security_question_1: Mapped[str | None] = mapped_column(String(40), nullable=True)
    security_answer_hash_1: Mapped[str | None] = mapped_column(String(255), nullable=True)
    security_question_2: Mapped[str | None] = mapped_column(String(40), nullable=True)
    security_answer_hash_2: Mapped[str | None] = mapped_column(String(255), nullable=True)


class AuthSession(TimestampMixin, Base):
    __tablename__ = "auth_sessions"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    auth_version: Mapped[int] = mapped_column(Integer, nullable=False)
    generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoke_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)


class SalesLoginEvent(TimestampMixin, Base):
    __tablename__ = "sales_login_events"
    __table_args__ = (Index("ix_sales_login_events_user_created", "user_id", "created_at"),)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)
    source_ip: Mapped[str] = mapped_column(String(64), nullable=False, default="unknown")
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)


class AuthRefreshToken(TimestampMixin, Base):
    __tablename__ = "auth_refresh_tokens"
    session_id: Mapped[int] = mapped_column(ForeignKey("auth_sessions.id"), index=True)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Customer(TimestampMixin, Base):
    __tablename__ = "customers"
    name: Mapped[str] = mapped_column(String(120), index=True)
    email: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    phone: Mapped[str | None] = mapped_column(String(40), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="潜在客户", index=True)
    level: Mapped[str] = mapped_column(String(20), default="standard")
    sales_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, unique=True, index=True)
    balance: Mapped[float] = mapped_column(Float, default=0)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, index=True)


class Region(TimestampMixin, Base):
    __tablename__ = "regions"
    name: Mapped[str] = mapped_column(String(80), unique=True)
    country_code: Mapped[str] = mapped_column(String(10))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class Product(TimestampMixin, Base):
    __tablename__ = "products"
    name: Mapped[str] = mapped_column(String(120), index=True)
    product_type: Mapped[str] = mapped_column(String(30), index=True)
    price: Mapped[float] = mapped_column(Float)
    billing_days: Mapped[int] = mapped_column(Integer, default=30)
    region_id: Mapped[int] = mapped_column(ForeignKey("regions.id"), index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    is_in_stock: Mapped[bool] = mapped_column(Boolean, default=True)
    # 资源分类：有值表示按零售价目表的月价线性定价；为空表示固定价商品（如直播专线）
    resource_category: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)


class Node(TimestampMixin, Base):
    __tablename__ = "nodes"
    name: Mapped[str] = mapped_column(String(120), index=True)
    server: Mapped[str] = mapped_column(String(255))
    port: Mapped[int] = mapped_column(Integer)
    protocol: Mapped[str] = mapped_column(String(30))
    region_id: Mapped[int] = mapped_column(ForeignKey("regions.id"), index=True)
    health_status: Mapped[str] = mapped_column(String(30), default="unknown", index=True)
    health_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    health_detail: Mapped[str | None] = mapped_column(String(255), nullable=True)
    health_checked_at: Mapped[datetime | None] = mapped_column(nullable=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)


class CustomerLine(TimestampMixin, Base):
    __tablename__ = "customer_lines"
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    node_id: Mapped[int] = mapped_column(ForeignKey("nodes.id"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    static_ip: Mapped[str | None] = mapped_column(String(255), nullable=True)
    subscription_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime] = mapped_column(nullable=False)
    expires_at: Mapped[datetime] = mapped_column(nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(30), default="active", index=True)
    customer_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 备注标签色：blue / amber / green / purple，NULL 表示不设色。
    # 只做展示分组用，业务逻辑不读它；白名单校验在前端与 PATCH 接口两处都做。
    note_color: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # ---- 停用（status == "disabled"）相关 ----
    # 与 customer_note 分开存：customer_note 是客户自己写的备注，不能拿来放停用原因，
    # 否则客户改一下备注就把"为什么被停"冲掉了。
    suspended_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    node_link: Mapped[str | None] = mapped_column(Text, nullable=True)
    subscription_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    node_qr_data: Mapped[str | None] = mapped_column(Text, nullable=True)
    subscription_qr_data: Mapped[str | None] = mapped_column(Text, nullable=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), nullable=True, index=True)


class RuntimeSetting(TimestampMixin, Base):
    """可在后台改、立即生效的开关（不需要重启容器）。

    环境变量适合"部署时定死"的配置；但"付款后要不要自动扣上游余额"这种开关，
    运营需要能随时掐断，重启 api 就太重了。这里只存少量布尔/短字符串开关，
    读取时优先本表，没有记录才回退到 settings 里的默认值。
    """
    __tablename__ = "runtime_settings"

    # 基类的 TimestampMixin 已经提供了 id 主键，这里用 key 做唯一业务键
    key: Mapped[str] = mapped_column(String(60), nullable=False, index=True, unique=True)
    value: Mapped[str] = mapped_column(String(200), nullable=False)
    # 审计字段，不加外键（与 orders.created_by_user_id 同一理由）
    updated_by: Mapped[int | None] = mapped_column(Integer, nullable=True)


class Procurement(TimestampMixin, Base):
    """一次上游采购尝试：某张订单的第 N 条线路 → 上游订单 → 客户线路。

    幂等键是 (order_id, line_index)：同一条线路重复触发只会真实下单一次。
    上游没有幂等键，所以失败**不自动重试**——重试等于重复扣款；超时后应先用
    上游订单查询兜底，查不到再人工处理。
    """
    __tablename__ = "procurements"
    __table_args__ = (
        UniqueConstraint("order_id", "line_index", name="uq_procurement_order_line"),
    )

    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), nullable=False, index=True)
    line_index: Mapped[int] = mapped_column(Integer, nullable=False)
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"), nullable=True, index=True)
    supplier_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # pending / succeeded / failed / manual
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False, index=True)
    external_order_no: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    # 请求参数与上游原始返回：出问题时要能复现，脱敏后再落库
    request_payload: Mapped[str | None] = mapped_column(Text, nullable=True)
    response_payload: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # 交付成功后被采购出来的客户线路
    line_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)


class Order(TimestampMixin, Base):
    __tablename__ = "orders"
    order_no: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    # 升级单专用：升级前的产品。退款时必须按它把线路切回去，
    # 否则钱退了、升级还在（product_id 存的是目标产品，回不去）。
    previous_product_id: Mapped[int | None] = mapped_column(
        ForeignKey("products.id", name="fk_orders_previous_product_id"), nullable=True)
    source_type: Mapped[str] = mapped_column(String(30), default="owned", server_default="owned", nullable=False, index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True, index=True)
    resource_category: Mapped[str | None] = mapped_column(String(50), nullable=True)
    supplier_product_id: Mapped[int | None] = mapped_column(ForeignKey("supplier_products.id", name="fk_orders_supplier_product_id"), nullable=True, index=True)
    supplier_region_id: Mapped[int | None] = mapped_column(ForeignKey("supplier_regions.id", name="fk_orders_supplier_region_id"), nullable=True, index=True)
    supplier_segment_snapshot_id: Mapped[int | None] = mapped_column(ForeignKey("supplier_ip_segment_snapshots.id", name="fk_orders_supplier_segment_snapshot_id"), nullable=True, index=True)
    supplier_quote_id: Mapped[int | None] = mapped_column(ForeignKey("supplier_quotes.id", name="fk_orders_supplier_quote_id"), nullable=True, index=True)
    supplier_cost: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    amount: Mapped[float] = mapped_column(Float)
    payment_method: Mapped[str] = mapped_column(String(30), default="contact_manager")
    status: Mapped[str] = mapped_column(String(30), default="pending_confirm", index=True)
    remark: Mapped[str | None] = mapped_column(Text, nullable=True)
    quantity: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    billing_days: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    unit_price: Mapped[float] = mapped_column(Float, default=0, nullable=False)
    total_amount: Mapped[float] = mapped_column(Float, default=0, nullable=False)
    region_id: Mapped[int | None] = mapped_column(ForeignKey("regions.id"), nullable=True)
    region_name: Mapped[str] = mapped_column(String(80), default="", nullable=False)
    product_name: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    payment_status: Mapped[str] = mapped_column(String(30), default="unpaid", nullable=False)
    assigned_sales_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    order_type: Mapped[str] = mapped_column(String(20), default="purchase", nullable=False)
    renewal_line_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            "customer_lines.id",
            name="fk_orders_renewal_line_id_customer_lines",
            use_alter=True,
        ),
        nullable=True,
        index=True,
    )
    # 兼容旧接口的首条交付线路快照；正式一对多关系由 customer_lines.order_id 维护。
    delivered_line_id: Mapped[int | None] = mapped_column(Integer, nullable=True, unique=True, index=True)
    delivered_quantity: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    renewal_completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    replacement_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    renewal_asset_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    renewal_attempted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    refunded_quantity: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 谁开的单：客户自助 / 销售代客 / 管理员代开。代客下单设计见
    # docs/销售代客下单设计.md；列表页靠这两个字段区分来源和统计代客单量。
    created_via: Mapped[str] = mapped_column(String(20), default="self_service", server_default="self_service", nullable=False)
    # 只存用户 id，不加外键：这是审计字段，用户不会被硬删除；SQLite 也不支持
    # ALTER 加外键（批量重建又要求历史匿名约束先命名），刻意保持可迁移。
    created_by_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # 客户指定城市 / IP 段（可选）：空表示"不指定，交付时自动分配最优城市"。
    # 存的是下单时的快照，后续后台改城市清单不影响历史单。
    requested_city_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    requested_city_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    requested_ip_segment: Mapped[str | None] = mapped_column(String(64), nullable=True)


class Notification(TimestampMixin, Base):
    __tablename__ = "notifications"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(160))
    content: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(30), default="system")
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, index=True)


class InboxThread(TimestampMixin, Base):
    __tablename__ = "inbox_threads"
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    assigned_sales_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    subject: Mapped[str] = mapped_column(String(160), index=True)
    status: Mapped[str] = mapped_column(String(30), default="open", index=True)
    related_order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), nullable=True, index=True)
    related_line_id: Mapped[int | None] = mapped_column(ForeignKey("customer_lines.id"), nullable=True, index=True)
    last_message_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    customer_unread_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    staff_unread_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class InboxMessage(TimestampMixin, Base):
    __tablename__ = "inbox_messages"
    thread_id: Mapped[int] = mapped_column(ForeignKey("inbox_threads.id"), index=True)
    sender_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    sender_role: Mapped[str] = mapped_column(String(30), index=True)
    content: Mapped[str] = mapped_column(Text)
    customer_read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    staff_read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class HealthIncident(TimestampMixin, Base):
    __tablename__ = "health_incidents"
    node_id: Mapped[int] = mapped_column(ForeignKey("nodes.id"), index=True)
    fault_type: Mapped[str] = mapped_column(String(40))
    reason: Mapped[str] = mapped_column(String(255))
    started_at: Mapped[datetime] = mapped_column(nullable=False)
    recovered_at: Mapped[datetime | None] = mapped_column(nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="open", index=True)
    acknowledged_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    handling_note: Mapped[str | None] = mapped_column(Text, nullable=True)


class AuditLog(TimestampMixin, Base):
    __tablename__ = "audit_logs"
    # 系统动作（支付回调、定时任务、自动采购）没有操作人，actor_id 允许为空；
    # 查询侧用 outer join，这类记录显示为「系统」。审计里最需要回溯的恰恰是它们。
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(80), index=True)
    resource_type: Mapped[str] = mapped_column(String(50))
    resource_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)


class ScheduledTaskRun(TimestampMixin, Base):
    """定时任务的执行流水。只由调度进程写入，接口只读。"""

    __tablename__ = "scheduled_task_runs"
    task_name: Mapped[str] = mapped_column(String(60), index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    triggered_by: Mapped[str] = mapped_column(String(20), default="scheduler", nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, index=True, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class Supplier(TimestampMixin, Base):
    __tablename__ = "suppliers"
    code: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120))
    adapter_type: Mapped[str] = mapped_column(String(80))
    base_url: Mapped[str] = mapped_column(String(255))
    secret_ref: Mapped[str] = mapped_column(String(160))
    encrypted_api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="active", index=True)
    auto_purchase_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class ResourcePool(TimestampMixin, Base):
    __tablename__ = "resource_pools"
    code: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(30), default="active", index=True)
    strategy: Mapped[str] = mapped_column(String(50), default="priority_manual_fallback")


class ResourcePoolSupplier(TimestampMixin, Base):
    __tablename__ = "resource_pool_suppliers"
    __table_args__ = (UniqueConstraint("pool_id", "supplier_id", name="uq_resource_pool_supplier"),)
    pool_id: Mapped[int] = mapped_column(ForeignKey("resource_pools.id"), index=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), index=True)
    priority: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class SupplierProduct(TimestampMixin, Base):
    __tablename__ = "supplier_products"
    __table_args__ = (UniqueConstraint("supplier_id", "external_product_ref", name="uq_supplier_product_ref"),)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), index=True)
    external_product_ref: Mapped[str] = mapped_column(String(80))
    name_snapshot: Mapped[str] = mapped_column(String(200))
    suffix: Mapped[str | None] = mapped_column(String(50), nullable=True)
    resource_category: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    local_product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), nullable=True, index=True)
    currency: Mapped[str] = mapped_column(String(3), default="CNY")
    is_available: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    source_endpoint: Mapped[str] = mapped_column(String(255))
    last_synced_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class SupplierRegion(TimestampMixin, Base):
    __tablename__ = "supplier_regions"
    __table_args__ = (
        UniqueConstraint(
            "supplier_product_id", "external_country_ref", "external_city_ref",
            name="uq_supplier_product_region_ref",
        ),
    )
    supplier_product_id: Mapped[int] = mapped_column(ForeignKey("supplier_products.id"), index=True)
    external_country_ref: Mapped[str] = mapped_column(String(80))
    country_code: Mapped[str] = mapped_column(String(10), index=True)
    country_name: Mapped[str] = mapped_column(String(120))
    external_city_ref: Mapped[str] = mapped_column(String(160), default="", nullable=False)
    city_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    local_region_id: Mapped[int | None] = mapped_column(ForeignKey("regions.id"), nullable=True, index=True)
    is_available: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    source_endpoint: Mapped[str] = mapped_column(String(255))
    last_synced_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ProductSupplyRule(TimestampMixin, Base):
    __tablename__ = "product_supply_rules"
    __table_args__ = (
        UniqueConstraint("product_id", "region_id", "pool_id", name="uq_product_region_pool_rule"),
    )
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    region_id: Mapped[int] = mapped_column(ForeignKey("regions.id"), index=True)
    pool_id: Mapped[int] = mapped_column(ForeignKey("resource_pools.id"), index=True)
    supplier_product_id: Mapped[int] = mapped_column(ForeignKey("supplier_products.id"), index=True)
    supplier_region_id: Mapped[int] = mapped_column(ForeignKey("supplier_regions.id"), index=True)
    mode: Mapped[str] = mapped_column(String(30), default="manual", nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)


class SupplierQuote(TimestampMixin, Base):
    __tablename__ = "supplier_quotes"
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), index=True)
    supplier_product_id: Mapped[int | None] = mapped_column(ForeignKey("supplier_products.id"), nullable=True, index=True)
    external_product_ref: Mapped[str] = mapped_column(String(80), index=True)
    country_code: Mapped[str | None] = mapped_column(String(10), nullable=True, index=True)
    duration_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    unit_cost: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    total_cost: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), default="CNY")
    is_custom: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_available: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    source_endpoint: Mapped[str] = mapped_column(String(255))
    quoted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)


class SupplierInventorySnapshot(TimestampMixin, Base):
    __tablename__ = "supplier_inventory_snapshots"
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), index=True)
    supplier_product_id: Mapped[int] = mapped_column(ForeignKey("supplier_products.id"), index=True)
    supplier_region_id: Mapped[int | None] = mapped_column(ForeignKey("supplier_regions.id"), nullable=True, index=True)
    country_code: Mapped[str] = mapped_column(String(10), index=True)
    city_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    availability: Mapped[str] = mapped_column(String(30), index=True)
    available_quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_endpoint: Mapped[str] = mapped_column(String(255))
    checked_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)


class SupplierSyncRun(TimestampMixin, Base):
    __tablename__ = "supplier_sync_runs"
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), index=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    sync_type: Mapped[str] = mapped_column(String(30), index=True)
    status: Mapped[str] = mapped_column(String(30), default="running", nullable=False, index=True)
    items_seen: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    items_changed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(255), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SupplierIpSegmentSnapshot(TimestampMixin, Base):
    __tablename__ = "supplier_ip_segment_snapshots"
    __table_args__ = (
        UniqueConstraint("sync_run_id", "cidr", name="uq_supplier_segment_run_cidr"),
    )
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), index=True)
    supplier_product_id: Mapped[int] = mapped_column(ForeignKey("supplier_products.id"), index=True)
    supplier_region_id: Mapped[int | None] = mapped_column(ForeignKey("supplier_regions.id"), nullable=True, index=True)
    sync_run_id: Mapped[int] = mapped_column(ForeignKey("supplier_sync_runs.id"), index=True)
    country_code: Mapped[str] = mapped_column(String(10), index=True)
    city_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    cidr: Mapped[str] = mapped_column(String(64), nullable=False)
    requested_quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    duration_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_segment_sufficient: Mapped[bool] = mapped_column(Boolean, nullable=False)
    is_request_sufficient: Mapped[bool] = mapped_column(Boolean, nullable=False)
    checked_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)


class RetailPriceRule(TimestampMixin, Base):
    __tablename__ = "retail_price_rules"
    __table_args__ = (
        UniqueConstraint("resource_category", "country_code", "billing_days", name="uq_retail_price_category_country_days"),
        CheckConstraint("billing_days >= 30", name="ck_retail_price_minimum_30_days"),
        CheckConstraint("unit_price > 0", name="ck_retail_price_positive"),
    )
    resource_category: Mapped[str] = mapped_column(String(50), index=True)
    country_code: Mapped[str] = mapped_column(String(10), index=True)
    billing_days: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="CNY", nullable=False)
    source_version: Mapped[str] = mapped_column(String(100), nullable=False)


class WalletAccount(TimestampMixin, Base):
    __tablename__ = "wallet_accounts"
    __table_args__ = (
        CheckConstraint("balance_cents >= 0", name="ck_wallet_balance_nonnegative"),
        UniqueConstraint("user_id"),
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    balance_cents: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="CNY", nullable=False)


class PaymentChannelConfig(TimestampMixin, Base):
    __tablename__ = "payment_channel_configs"
    merchant_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    encrypted_secret: Mapped[str | None] = mapped_column(Text, nullable=True)
    channel_types: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    min_amount_cents: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    max_amount_cents: Mapped[int] = mapped_column(Integer, default=10000000, nullable=False)
    online_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class PaymentChannelAcceptance(TimestampMixin, Base):
    """支付通道验收记录：开启线上收款的前提证据。

    为什么需要这张表：线上收款曾经是"写死关闭"，理由是没验收过就不许开。
    但字符串写死只能二选一——要么永远收不了钱，要么有人手工改库绕过检查。
    这里把"关闭"换成"没证据不许开"：每条记录是一次真实跑过的验签与入账核对，
    商户号或密钥一变，旧记录自动失效（靠 ``secret_fingerprint`` 比对）。
    """

    __tablename__ = "payment_channel_acceptances"
    __table_args__ = (
        CheckConstraint("amount_cents >= 0", name="ck_payment_acceptance_amount_nonnegative"),
        Index("ix_payment_acceptance_scope", "merchant_id", "secret_fingerprint", "status"),
    )
    # simulated：本地闭环（模拟回调验签 + 入账 + 巡检）；live：真实支付单核对
    mode: Mapped[str] = mapped_column(String(12), nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(80), nullable=False)
    # 密钥指纹，不存明文也不存密文；换密钥后旧验收自动失效
    secret_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    # 验收时的支付方式快照（排序后逗号拼接）。新增一种没验过的支付方式要重新验，
    # 所以这里存字符串而不是 JSON——PostgreSQL 的 json 类型不支持等值比较。
    channel_types_key: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    out_trade_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    amount_cents: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # 逐项检查结果，形如 [{"name": "callback_signature", "ok": true, "detail": "..."}]
    checks: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    verified_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    verified_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)


class RenewalOutreach(TimestampMixin, Base):
    """一次到期触达的留痕。

    为什么不用 ``Notification`` 代替：Notification 是发给客户的站内信，客户不登录就没人看见。
    实际流程是销售在微信里催续费，系统唯一能做的是告诉销售"今天该找谁"，并记下"找过了"。
    这张表存的就是后者——谁、何时、通过什么渠道、说了什么、结果如何。

    文案存快照而不是引用模板：模板会随产品和价格变，三个月后回看要知道当时到底发的是哪句话。
    """

    __tablename__ = "renewal_outreaches"
    __table_args__ = (
        Index("ix_renewal_outreaches_line_created", "line_id", "created_at"),
    )
    line_id: Mapped[int] = mapped_column(ForeignKey("customer_lines.id"), index=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    # 触达人。销售离职后仍要能回答"这条线是谁跟的"，所以不删不覆盖。
    sales_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    channel: Mapped[str] = mapped_column(String(20), nullable=False)
    outcome: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    # 触达时的剩余天数与到期日快照：线路续费后 expires_at 会变，历史记录不能跟着漂。
    days_left: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class PaymentOrder(TimestampMixin, Base):
    __tablename__ = "payment_orders"
    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="ck_payment_order_amount_positive"),
        UniqueConstraint("out_trade_no", name="uq_payment_order_out_trade_no"),
        UniqueConstraint("idempotency_key", name="uq_payment_order_idempotency_key"),
    )
    out_trade_no: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(100), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    purpose: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), nullable=True, index=True)
    sales_id_snapshot: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    channel: Mapped[str] = mapped_column(String(30), nullable=False)
    provider_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="pending", nullable=False, index=True)
    platform_trade_no: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    payment_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)


class WalletTransaction(TimestampMixin, Base):
    __tablename__ = "wallet_transactions"
    __table_args__ = (
        CheckConstraint("amount_cents != 0", name="ck_wallet_transaction_amount_nonzero"),
        CheckConstraint("balance_before_cents >= 0 AND balance_after_cents >= 0", name="ck_wallet_transaction_balances_nonnegative"),
        UniqueConstraint("idempotency_key", name="uq_wallet_transaction_idempotency_key"),
    )
    wallet_account_id: Mapped[int] = mapped_column(ForeignKey("wallet_accounts.id"), index=True)
    transaction_type: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    balance_before_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    balance_after_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(100), nullable=False)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    payment_order_id: Mapped[int | None] = mapped_column(ForeignKey("payment_orders.id"), nullable=True, index=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), nullable=True, index=True)
    remark: Mapped[str | None] = mapped_column(String(500), nullable=True)


class RefundFields(TimestampMixin):
    payment_order_id: Mapped[int] = mapped_column(ForeignKey("payment_orders.id"), index=True)
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    channel: Mapped[str] = mapped_column(String(30), nullable=False)
    external_reference: Mapped[str | None] = mapped_column(String(120), nullable=True)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    actor_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    status: Mapped[str] = mapped_column(String(30), default="completed", nullable=False)


class PaymentRefund(RefundFields, Base):
    __tablename__ = "payment_refunds"
    __table_args__ = (UniqueConstraint("payment_order_id"),)


class UndeliveredRefund(RefundFields, Base):
    # 未交付退款与最终退款各最多一次，旧库唯一约束及历史凭证原样保留。
    __tablename__ = "undelivered_refunds"
    __table_args__ = (UniqueConstraint("payment_order_id"),)


class SalesCommissionEntry(TimestampMixin, Base):
    __tablename__ = "sales_commission_entries"
    __table_args__ = (UniqueConstraint("idempotency_key", name="uq_sales_commission_idempotency_key"),)
    sales_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    payment_order_id: Mapped[int] = mapped_column(ForeignKey("payment_orders.id"), index=True)
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    basis_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    rate_basis_points: Mapped[int] = mapped_column(Integer, default=1500, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(100), nullable=False)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)


class CatalogPublication(TimestampMixin, Base):
    __tablename__ = "catalog_publications"
    __table_args__ = (UniqueConstraint("product_id", "version", name="uq_catalog_publication_version"),)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    region_id: Mapped[int] = mapped_column(ForeignKey("regions.id"), index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    supplier_product_id: Mapped[int] = mapped_column(ForeignKey("supplier_products.id"))
    supplier_region_id: Mapped[int] = mapped_column(ForeignKey("supplier_regions.id"))
    inventory_snapshot_id: Mapped[int] = mapped_column(ForeignKey("supplier_inventory_snapshots.id"))
    quote_snapshot_id: Mapped[int] = mapped_column(ForeignKey("supplier_quotes.id"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    withdrawn_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    before_values: Mapped[dict] = mapped_column(JSON, nullable=False)
    after_values: Mapped[dict] = mapped_column(JSON, nullable=False)
    snapshot_version: Mapped[dict] = mapped_column(JSON, nullable=False)


Index("ix_customer_lines_customer_status", CustomerLine.customer_id, CustomerLine.status)
Index("ix_orders_customer_status", Order.customer_id, Order.status)


class SalesInviteCode(TimestampMixin, Base):
    """销售邀请码：走谁的码注册，客户就归谁。

    设计要点见 docs/销售邀请码客户归属设计.md：
    - code 只能系统生成（Crockford Base32 去混淆字符），防钓鱼/防枚举；
    - 一个销售最多 10 个 active 码，分渠道投放但归属同一人；
    - 失效码不拒绝注册（归公海 + 通知管理员），客户无感知。
    """
    __tablename__ = "sales_invite_codes"

    code: Mapped[str] = mapped_column(String(12), unique=True, index=True)
    sales_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="active", index=True)
    max_uses: Mapped[int | None] = mapped_column(Integer, nullable=True)
    used_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    note: Mapped[str | None] = mapped_column(String(120), nullable=True)
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    disabled_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class NotificationChannel(TimestampMixin, Base):
    """通知分发渠道配置（企业微信应用/群机器人，后续 Telegram 等）。

    站内信照旧写 notifications 表；本表只描述"往哪推"。config 加密落库，
    明文只在发送瞬间解密在内存。设计见 docs/通知渠道分发设计.md。
    """
    __tablename__ = "notification_channels"

    channel_type: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(60), nullable=False)
    config_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    # 逗号分隔的 category 白名单，空 = 全部。
    push_categories: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class NotificationChannelBinding(TimestampMixin, Base):
    """用户 ↔ 渠道目标：哪个账号要收、推到哪个地址（企微 userid / TG chat_id）。"""
    __tablename__ = "notification_channel_bindings"
    __table_args__ = (UniqueConstraint("user_id", "channel_id", name="uq_notification_binding_user_channel"),)

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("notification_channels.id"), index=True)
    target: Mapped[str] = mapped_column(String(120), nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class NotificationDelivery(TimestampMixin, Base):
    """投递流水：一条通知 × 一个渠道目标 = 一条流水，唯一约束保证幂等。"""
    __tablename__ = "notification_deliveries"
    __table_args__ = (UniqueConstraint("notification_id", "channel_id", "target", name="uq_notification_delivery_target"),)

    notification_id: Mapped[int] = mapped_column(ForeignKey("notifications.id"), index=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("notification_channels.id"), index=True)
    target: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CatalogListing(TimestampMixin, Base):
    """官网可见性：池 × 产品线 × 国家，**默认全部下架，必须人工上架**。

    设计变更（2026-11-10，见 docs/双上游资源池设计.md 第 3 节）：

    - 旧规则是"有报价即上架"，新规则是"没有任何记录 = 下架"，官网展示完全由管理员决定；
    - `pool_id` 为空表示「平台级上架」，对所有资源池生效；指定 `pool_id` 则该池单独上架/下架，
      路由只在已上架的池里选（池级策略，见设计文档）；
    - 缺价的国家也可以上架（展示「暂无报价」、不可下单），这仍是管理员的有意决定。

    迁移时把当时在售的格子写成 `pool_id=NULL + listed`，保证上线瞬间官网不空。
    """
    __tablename__ = "catalog_listings"
    __table_args__ = (
        # 全局格子（pool_id 为空）与池级格子各自唯一；SQLite/PG 用部分索引表达，
        # 因为 NULL 在唯一约束里互不相等，普通 UNIQUE 挡不住重复的全局行。
        Index("uq_catalog_listing_global_cell", "line_code", "region_id", unique=True,
              sqlite_where=text("pool_id IS NULL"), postgresql_where=text("pool_id IS NULL")),
        Index("uq_catalog_listing_pool_cell", "pool_id", "line_code", "region_id", unique=True,
              sqlite_where=text("pool_id IS NOT NULL"), postgresql_where=text("pool_id IS NOT NULL")),
    )

    # 空 = 平台级（所有池）；非空 = 只作用于该资源池
    pool_id: Mapped[int | None] = mapped_column(ForeignKey("resource_pools.id"), nullable=True, index=True)
    line_code: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    region_id: Mapped[int] = mapped_column(ForeignKey("regions.id"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # 审计字段，不加外键：用户不会被硬删除（与 orders.created_by_user_id 同一理由）。
    updated_by: Mapped[int | None] = mapped_column(Integer, nullable=True)


class CatalogCityOption(TimestampMixin, Base):
    """客户可选的城市码与 IP 段（号段）。设计见 docs/城市与IP段选择设计.md。

    为什么按 (resource_category, country_code) 而不是按 product 记：
    同一个国家下的多个 SKU（不同周期、不同规格）共用一份城市清单，
    上游的库存也是按「国家 + 城市」给的，按商品记一定会对不上。

    ``ip_segments`` 用逗号分隔的短文本存（如 ``1.1.1,1.1.2``）：
    号段是消耗品，数量几十个量级，单独建表收益不大；真正接上游后由号段快照
    （supplier_ip_segment_snapshots）覆盖，这张表只保留人工维护的兜底清单。
    """

    __tablename__ = "catalog_city_options"
    __table_args__ = (
        UniqueConstraint("resource_category", "country_code", "city_code", name="uq_catalog_city_option"),
    )

    resource_category: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    country_code: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    # 城市码：给上游/运营看的稳定标识（美国常用 LAX、NYC 这类三字码，也可自定义）。
    city_code: Mapped[str] = mapped_column(String(32), nullable=False)
    city_name: Mapped[str] = mapped_column(String(80), nullable=False)
    ip_segments: Mapped[str] = mapped_column(String(500), default="", server_default="", nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1", nullable=False, index=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=100, server_default="100", nullable=False)
    note: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # manual = 后台手填；supplier_985 / supplier_global_proxy = 上游同步写入。
    data_source: Mapped[str] = mapped_column(String(30), default="manual", server_default="manual", nullable=False)


class TransitVps(TimestampMixin, Base):
    """一台承接中转的 VPS（3x-ui 面板）。

    业务拓扑（2026-11-26 玖夜确认）：中转机不按"客户买哪个国家"一一对应，而是按
    **区域组**承接——北美/欧洲的订单都落到美国机，东南亚/南非等落到香港机。
    所以机器只标 ``group_code``，具体国家走 ``TransitRoute`` 映射，新增国家不用建机器。

    reality 密钥按机器一对（与人工操作一致）：同一台机上所有入站共用同一组
    privateKey/publicKey/shortId，客户端链接里的 pbk 相同。
    """

    __tablename__ = "transit_vps"

    name: Mapped[str] = mapped_column(String(60), nullable=False, unique=True)
    # us / hk 这类区域组；与 TransitRoute.group_code 对应
    group_code: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    # 面板地址，含面板路径，例 https://1.2.3.4:54321/AbCd
    base_url: Mapped[str] = mapped_column(String(255), nullable=False)
    username: Mapped[str | None] = mapped_column(String(80), nullable=True)
    encrypted_password: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # 以后若改用面板 API Token，写这里；两者都有时 Token 优先
    encrypted_api_token: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # 客户实际连接的地址：机器有 NAT/多网卡时和面板地址不同
    connect_host: Mapped[str] = mapped_column(String(120), nullable=False)
    # 留空 = 每条入站自动生成独立密钥对（面板现状就是这样）；填了则固定复用
    reality_private_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    reality_public_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    reality_short_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sni: Mapped[str] = mapped_column(String(120), default="yahoo.com", server_default="yahoo.com", nullable=False)
    dest: Mapped[str] = mapped_column(String(160), default="yahoo.com:443", server_default="yahoo.com:443", nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(20), default="random", server_default="random", nullable=False)
    # 入站端口分配区间：避开面板端口和已有业务端口
    port_start: Mapped[int] = mapped_column(Integer, default=52000, server_default="52000", nullable=False)
    port_end: Mapped[int] = mapped_column(Integer, default=52999, server_default="52999", nullable=False)
    # 单机承载上限：每次改 Xray 模板要重启，同机客户会瞬断，必须限量
    max_inbounds: Mapped[int] = mapped_column(Integer, default=200, server_default="200", nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1", nullable=False, index=True)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)


class TransitRoute(TimestampMixin, Base):
    """国家 → 中转机区域组，可选再点名具体面板。

    两级路由：``group_code`` 决定"走哪片区域"，``pinned_vps_id`` 决定"必须用哪台机器"。
    大多数情况只配到组（组内按负载自动挑）；只有"这个国家必须落在这台机器"时才钉机器，
    比如香港机只剩一台、或某个国家要放在特定出口。
    """

    __tablename__ = "transit_routes"
    __table_args__ = (
        UniqueConstraint("country_code", name="uq_transit_route_country"),
    )

    country_code: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    group_code: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    # 指定面板：为空 = 组内按负载自动挑；填了就只用这台（端口段/承载上限也按这台算）
    pinned_vps_id: Mapped[int | None] = mapped_column(
        ForeignKey("transit_vps.id", ondelete="SET NULL"), nullable=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1", nullable=False)
    note: Mapped[str | None] = mapped_column(String(200), nullable=True)


class TransitProvision(TimestampMixin, Base):
    """某张订单第 N 条线路的中转配置记录（入站 + 出站 + 路由）。

    幂等键 (order_id, line_index)：重试时先看这条记录，已建好的入站不再重建。
    IP 已经买过、钱已花，所以任何失败都不能把订单标成 failed，只能停在待配中转。
    """

    __tablename__ = "transit_provisions"
    __table_args__ = (
        UniqueConstraint("order_id", "line_index", name="uq_transit_provision_order_line"),
    )

    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), nullable=False, index=True)
    line_index: Mapped[int] = mapped_column(Integer, nullable=False)
    transit_vps_id: Mapped[int | None] = mapped_column(ForeignKey("transit_vps.id"), nullable=True, index=True)
    # pending / inbound_created / configured / failed
    status: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending", nullable=False, index=True)
    inbound_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    inbound_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    uuid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outbound_tag: Mapped[str | None] = mapped_column(String(80), nullable=True)
    exit_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 上游 socks 账密（加密）。重试时靠它重建出站：
    # procurements.response_payload 出于安全只存 ip/port，不存密码，丢了就只能找上游要。
    encrypted_exit_credentials: Mapped[str | None] = mapped_column(Text, nullable=True)
    remark: Mapped[str | None] = mapped_column(String(160), nullable=True)
    node_link: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    line_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # 重试计数：定时任务靠它做退避，避免一张配不好的单每 15 分钟重启一遍 Xray。
    # 人工点重试不计入（人工是"我现在就要"，退避只约束机器）。
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error_step: Mapped[str | None] = mapped_column(String(40), nullable=True)


class ImpersonationSession(TimestampMixin, Base):
    """超级管理员"以某个销售/客户身份查看"的一次记录。

    为什么不复用 AuthSession：模拟必须能**立刻吊销**（管理员点一下就断），
    也必须在 10 分钟内自动失效。混进真实会话会让"退出模拟"变成"退出登录"，
    而且审计上分不清是谁在操作。
    """

    __tablename__ = "impersonation_sessions"

    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    target_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # manual / expired / actor_disabled / forced
    end_reason: Mapped[str | None] = mapped_column(String(30), nullable=True)
    actor_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SystemLog(TimestampMixin, Base):
    """系统运行日志：谁、哪一步、为什么失败。

    与 ``audit_logs`` 的分工：
    - audit_logs 记"人做了什么业务动作"，用于追责与对账；
    - system_logs 记"系统干活时发生了什么"，用于排障（上游扣款后中转失败、
      面板连不上、密钥解不开这类）。
    两者都写，但不要合并：审计要长期保留且可读，运行日志量大、只需要留几十天。
    """

    __tablename__ = "system_logs"
    __table_args__ = (
        Index("ix_system_logs_created_at", "created_at"),
    )

    # info / warning / error
    level: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    # procurement / transit / impersonation / health / panel / order
    category: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    # 短动作名，便于聚合统计：transit_provision_failed / procurement_supplier_error
    action: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    message: Mapped[str] = mapped_column(String(500), nullable=False)
    # 上下文或堆栈，截断后落库；不要塞密钥/密码
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    actor_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    order_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    line_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    vps_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class TransitBackup(TimestampMixin, Base):
    """一台 3x-ui 面板的配置备份。

    备份的是"能原样重建"的东西：每条入站的完整定义（含 UUID、reality 私钥、
    shortId、端口）+ Xray 模板（出站与路由）。恢复时端口和密钥不变，
    客户链接就不用换——换机器只需要把域名解析指过去。
    """

    __tablename__ = "transit_backups"

    vps_id: Mapped[int | None] = mapped_column(ForeignKey("transit_vps.id"), nullable=True, index=True)
    # 快照名称：面板被删后记录仍要能看懂是哪台
    vps_name: Mapped[str] = mapped_column(String(60), nullable=False)
    filename: Mapped[str] = mapped_column(String(160), nullable=False)
    # 相对 storage 根目录的路径，不存绝对路径（换机器后路径会变）
    storage_key: Mapped[str] = mapped_column(String(255), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)
    inbound_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    outbound_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    rule_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # ready / restored / failed
    status: Mapped[str] = mapped_column(String(20), default="ready", nullable=False, index=True)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    restored_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    restored_to_vps_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # 备份格式决定"恢复时会发生什么"，两种不能混：
    #   v1 = 3x-ui 原生数据库快照（x-ui.db / x-ui.dump），恢复是整库覆盖，
    #        连面板账号密码、设置、证书一起还原 —— 适合整机搬迁；
    #   v2 = 平台结构化快照（入站 + Xray 出站路由的 JSON），恢复是逐条 add_inbound，
    #        端口冲突跳过、不动目标已有内容 —— 适合只搬客户线路。
    format: Mapped[str] = mapped_column(String(8), default="v2", server_default="v2",
                                        nullable=False, index=True)
    # v1 才有：数据库类型（sqlite / postgres），决定面板导出的是 .db 还是 .dump
    db_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 面板报告的版本，恢复前用来判断数据库结构是否兼容
    panel_version: Mapped[str | None] = mapped_column(String(32), nullable=True)


class IpAsset(TimestampMixin, Base):
    """IP 资源池里的一条 IP 台账。

    为什么单独建表而不是从 ``procurements`` 反查：
    采购记录只存 ip/port、不存密码，而且是"一次采购"的凭据；资源池要回答的是
    "这个 IP 现在是谁在用、从哪来、转过给哪台面板"，生命周期比采购长得多。
    手动录入的 IP 更是完全没有采购记录，必须有独立落点。

    三条不变式：

    - 一个 IP（+端口）在池里只有一条记录，靠唯一约束兜底，重复入库直接跳过；
    - ``status`` 区分 idle（空闲）、reserved（占位）、in_use（已分配）、disabled（停用）、
      refund_hold（退款待处置）、release_check（到期待核查）；转发到面板改的是 ``IpForward``；
    - 客户线路是 ``CustomerLine``，这里只做**引用**（``line_id``），不重复存线路字段。
    """

    __tablename__ = "ip_assets"
    __table_args__ = (
        UniqueConstraint("ip", "port", name="uq_ip_asset_ip_port"),
    )

    ip: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    port: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # socks5 账密（加密）。上游采购与手动录入都可能有，也可能没有（部分直连 IP）
    encrypted_credentials: Mapped[str | None] = mapped_column(Text, nullable=True)

    # supplier（上游采购）/ manual（后台手动录入）
    source: Mapped[str] = mapped_column(String(20), default="supplier", server_default="supplier",
                                        nullable=False, index=True)
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"), nullable=True, index=True)
    # 上游单号 / 手动录入时的备注来源，出问题凭它去对账
    source_ref: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    procurement_id: Mapped[int | None] = mapped_column(ForeignKey("procurements.id"), nullable=True, index=True)
    supplier_account_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    last_line_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    region_id: Mapped[int | None] = mapped_column(ForeignKey("regions.id"), nullable=True, index=True)
    country_code: Mapped[str | None] = mapped_column(String(10), nullable=True, index=True)
    country_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    city_name: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    # 号段（CIDR 或 /24 前缀）：客户按号段挑 IP，也是"上游没有的号段要手动补"的筛选键
    segment: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # 手动录入时标注属性：原生 / 住宅 / 机房；上游采购按商品分类回填
    ip_type: Mapped[str | None] = mapped_column(String(30), nullable=True, index=True)

    status: Mapped[str] = mapped_column(String(20), default="idle", server_default="idle",
                                        nullable=False, index=True)
    # 台账自己的标签色（blue/amber/green/purple），和客户线路用的是同一套取值：
    # 运营按用途分组（"直播专用""待测""肖总号段"），筛选条据此快速圈出一批。
    note_color: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id"), nullable=True, index=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), nullable=True, index=True)
    line_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    note: Mapped[str | None] = mapped_column(String(300), nullable=True)


class IpForward(TimestampMixin, Base):
    """把一个池里的 IP 转发到某台中转面板的记录（入站 + socks 出站 + 路由）。

    与 ``TransitProvision`` 的区别：那个绑定在"客户订单的第 N 条线路"上，
    这个绑定在"池里的某个 IP"上——运营可以先转发、后分配客户，也可以只转发不分配。

    一个 IP 可以先后有多次转发，但同一时刻只有 ``active`` 那条生效；
    重新转发会先把旧记录标成 ``superseded``，不会留两条抢同一个出口。
    """

    __tablename__ = "ip_forwards"

    asset_id: Mapped[int] = mapped_column(ForeignKey("ip_assets.id", ondelete="CASCADE"),
                                          nullable=False, index=True)
    transit_vps_id: Mapped[int | None] = mapped_column(ForeignKey("transit_vps.id"), nullable=True, index=True)
    # pending / configured / failed / superseded
    status: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending",
                                        nullable=False, index=True)
    inbound_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    inbound_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    outbound_tag: Mapped[str | None] = mapped_column(String(80), nullable=True)
    node_link: Mapped[str | None] = mapped_column(Text, nullable=True)
    remark: Mapped[str | None] = mapped_column(String(160), nullable=True)
    exit_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    last_error_step: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
