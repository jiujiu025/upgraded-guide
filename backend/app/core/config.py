from functools import lru_cache
from ipaddress import ip_network
from typing import Literal
from urllib.parse import urlsplit

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

INSECURE_JWT_SECRETS = {"change-this-in-production", "development-only-change-this-secret"}


class Settings(BaseSettings):
    database_url: str = "sqlite:///./data/ops_platform.db"
    # 连接池参数只对 PostgreSQL 生效：SQLite 单文件没有"连接被服务端掐断"的问题。
    # pre_ping 是这里最关键的一项，见 app/db.py 的说明。
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_recycle_seconds: int = 1800
    db_connect_timeout_seconds: int = 5
    jwt_secret_key: str = "development-only-change-this-secret"
    jwt_expire_minutes: int = 10
    refresh_session_days: int = 7
    session_token_hash_key: SecretStr | None = None
    admin_username: str = "admin"
    admin_password: str = ""
    frontend_origin: str = "http://localhost:5173"
    # 额外的跨域来源（逗号分隔），用于官网独立域名等场景。主来源仍是 frontend_origin，
    # 两者合并去重后作为 CORS 白名单；生产环境每个来源都必须过与主来源相同的校验。
    frontend_origins: str = ""
    environment: Literal["development", "test", "production"] = "development"
    rate_limit_backend: Literal["memory", "redis"] = "memory"
    redis_url: str = "redis://localhost:6379/0"
    trusted_proxy_cidrs: str = "127.0.0.1/32,::1/128"
    login_rate_limit: int = 10
    # 登录限流的 IP 总量上限：与 login_rate_limit（IP+用户名粒度）配合，
    # 见 registration_service.enforce_login_rate_limit 的说明。
    login_ip_rate_limit: int = 30
    registration_rate_limit: int = 5
    # 销售自助注册：开通后 /public/register-sales 才收单，否则 403。关掉随时能关，
    # 已注册待审的申请不受影响（后台仍能同意/拒绝）。
    sales_self_register_enabled: bool = True
    sales_register_rate_limit: int = 3
    # 公开只读接口（产品列表、算价预览）的每 IP 每分钟上限：这两个口不需要登录，
    # 不设限就等于把算价逻辑开放给任何人刷。
    public_rate_limit: int = 60
    # 注册图形验证码的出题接口每 IP 每分钟上限。一道题 180 秒有效，正常客户点几下
    # 刷新到不了 30 次；这个口不设限等于免费送题库给脚本。
    captcha_rate_limit: int = 30
    # 资源池路由的最低毛利率（百分比）：供应商成本超过客户价 ×(1-该值) 时不自动采购，
    # 转人工并告警。先做成配置项，路由上线后改为后台可改的运行时设置。
    min_order_margin_percent: int = 20
    # 代客下单的最大折扣（百分比）。30 表示最多 7 折；0 表示完全不允许折扣。
    # 折扣只有管理员能设置，销售下单只能按标价。
    max_order_discount_percent: int = 30
    rate_limit_window_seconds: int = 60
    global_proxy_api_key: SecretStr | None = None
    # 985Proxy（第二个上游）：正式 https://open-api.985proxy.com，沙箱 sandbox-open-api.985proxy.com。
    # 默认指向沙箱，正式上线前改 env；未配 Key 时资源池页显示"未配置"，不会去请求上游。
    nineeightfive_api_key: SecretStr | None = None
    nineeightfive_base_url: str = "https://sandbox-open-api.985proxy.com"
    # 静态住宅通道标识，在上游后台建通道时生成；空值表示还没建通道。
    nineeightfive_zone: str | None = None
    supplier_secret_encryption_key: SecretStr | None = None
    payment_secret_encryption_key: SecretStr | None = None
    global_proxy_base_url: str = "https://admin.quanqiudaili.com"
    supplier_http_timeout_seconds: float = 10.0
    supplier_read_retry_attempts: int = 3
    supplier_retry_backoff_seconds: float = 0.25
    supplier_retry_max_delay_seconds: float = 5.0
    # 付款后自动向上游采购并交付。默认关闭：一旦打开就是真扣上游余额，必须先配好 Key
    # 并用沙箱或小额订单验证过。生产在 .env.production 里显式置 true。
    supplier_auto_procurement_enabled: bool = False
    # 自动采购后是否直接生成客户线路（否则只落采购单，仍由人工交付）
    supplier_auto_deliver_after_procure: bool = True
    supplier_catalog_ttl_minutes: int = 1440
    supplier_inventory_ttl_minutes: int = 30
    supplier_quote_ttl_minutes: int = 1440
    supplier_inventory_batch_size: int = 10
    supplier_snapshot_retention_days: int = 7
    # 待开通中转的自动重试。中转失败后订单会停在 pending_transit，靠这个任务补。
    # 默认开启：它只补"已买过 IP 的单"，不会产生新的扣款，因此不像自动采购那样需要
    # 人工开关；但每次重试成功都要重启一次 Xray（同机客户瞬断 1-3 秒），所以批量上限
    # 很小、失败后按指数退避（15 → 30 → 60 分钟封顶），避免一张配不好的单反复炸机。
    transit_retry_enabled: bool = True
    transit_retry_interval_minutes: int = 15
    transit_retry_batch_limit: int = 3
    transit_retry_max_attempts: int = 8
    scheduler_enabled: bool = True
    scheduler_poll_seconds: int = 60
    task_lock_ttl_seconds: int = 900
    order_payment_timeout_minutes: int = 1440
    line_reminder_days: str = "7,3,1"
    # 到期后仍按 "active" 记账的宽限小时数：上游节点真正断线和本地账面之间常有时间差，
    # 这里留出缓冲，避免账面先标到期、客户其实还能用。默认 0 表示到期即置 expired。
    line_expiry_grace_hours: int = 0
    payment_reconcile_grace_minutes: int = 5
    # 只通过"本地模拟闭环"验收时，线上单笔金额被压到这个上限，避免没跑过真实
    # 回调就先放开大额收款；跑通一笔真实支付并登记 live 验收后自动解除。
    payment_sandbox_max_cents: int = 10000
    # 通知渠道分发：外部 IM 接口的超时（秒）与每轮批量上限（防限流风暴）。
    notification_http_timeout_seconds: float = 10.0
    notification_dispatch_batch_limit: int = 50
    # Telegram 通知渠道。香港/境外服务器可直连 api.telegram.org，默认留空；
    # 若部署在大陆或出口受限，把 api_base 指到自建反代域名（或代理）即可，
    # 不需要改代码。代理建议走 api_base 反代而不是 PROXY_URL——反代不带凭据，
    # 换机器时只改一处配置。
    telegram_api_base: str = "https://api.telegram.org"
    telegram_proxy_url: str | None = None
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    @model_validator(mode="after")
    def validate_production_settings(self):
        self._parse_trusted_proxy_networks()
        if self.login_rate_limit < 1 or self.registration_rate_limit < 1 or self.rate_limit_window_seconds < 1:
            raise ValueError("限流次数和时间窗口必须为正整数")
        if self.sales_register_rate_limit < 1:
            raise ValueError("销售注册限流次数必须为正整数")
        if self.login_ip_rate_limit < self.login_rate_limit:
            raise ValueError("登录 IP 总量上限不得小于单账号登录限流次数")
        if self.jwt_expire_minutes != 10 or self.refresh_session_days != 7:
            raise ValueError("访问令牌与刷新会话有效期必须分别为 10 分钟和 7 天")
        if self.supplier_http_timeout_seconds <= 0:
            raise ValueError("供应商 HTTP 超时时间必须大于 0")
        if self.supplier_read_retry_attempts < 1 or self.supplier_read_retry_attempts > 5:
            raise ValueError("供应商只读重试次数必须在 1 到 5 之间")
        if self.supplier_retry_backoff_seconds < 0 or self.supplier_retry_max_delay_seconds <= 0:
            raise ValueError("供应商重试退避参数无效")
        if min(self.supplier_catalog_ttl_minutes, self.supplier_inventory_ttl_minutes, self.supplier_quote_ttl_minutes) < 1:
            raise ValueError("供应商快照有效期必须为正整数")
        if not 1 <= self.supplier_inventory_batch_size <= 50:
            raise ValueError("供应商库存轮转批量必须在 1 到 50 之间")
        if self.supplier_snapshot_retention_days < 1:
            raise ValueError("供应商快照保留天数必须为正整数")
        if self.scheduler_poll_seconds < 10:
            raise ValueError("调度轮询间隔不得小于 10 秒")
        if self.task_lock_ttl_seconds < 60:
            raise ValueError("任务锁有效期不得小于 60 秒")
        if self.order_payment_timeout_minutes < 1:
            raise ValueError("订单支付超时时间必须为正整数")
        if self.payment_reconcile_grace_minutes < 0:
            raise ValueError("支付对账宽限时间不得为负数")
        if self.notification_http_timeout_seconds <= 0:
            raise ValueError("通知渠道 HTTP 超时时间必须大于 0")
        if not 1 <= self.notification_dispatch_batch_limit <= 500:
            raise ValueError("通知分发每轮批量必须在 1 到 500 之间")
        if not self.telegram_api_base.startswith(("https://", "http://")):
            raise ValueError("TELEGRAM_API_BASE 必须是 http(s) 地址")
        if self.telegram_proxy_url and "://" not in self.telegram_proxy_url:
            raise ValueError("TELEGRAM_PROXY_URL 必须带协议前缀，如 socks5:// 或 http://")
        if not 100 <= self.payment_sandbox_max_cents <= 10000000:
            raise ValueError("沙箱单笔上限必须在 1 元到 10 万元之间（单位：分）")
        if not 1 <= self.db_pool_size <= 50 or not 0 <= self.db_max_overflow <= 50:
            raise ValueError("数据库连接池大小必须在 1 到 50 之间、溢出连接在 0 到 50 之间")
        if self.db_pool_recycle_seconds < 60:
            raise ValueError("数据库连接回收时间不得小于 60 秒")
        if not 1 <= self.db_connect_timeout_seconds <= 60:
            raise ValueError("数据库连接超时必须在 1 到 60 秒之间")
        self._parse_line_reminder_days()
        if not 0 <= self.line_expiry_grace_hours <= 720:
            raise ValueError("线路到期宽限小时数必须在 0 到 720 之间")
        if not 1 <= self.public_rate_limit <= 6000:
            raise ValueError("公开接口限流必须在每分钟 1 到 6000 次之间")
        if not 1 <= self.captcha_rate_limit <= 600:
            raise ValueError("验证码出题限流必须在每分钟 1 到 600 次之间")
        if not 0 <= self.max_order_discount_percent <= 90:
            raise ValueError("代客下单最大折扣必须在 0 到 90% 之间")
        self._parse_frontend_origins()
        if self.global_proxy_base_url.rstrip("/") != "https://admin.quanqiudaili.com":
            raise ValueError("全球代理 API 地址必须使用官方 HTTPS 地址")
        if self.environment != "production":
            return self

        if "jwt_secret_key" in self.model_fields_set and self.jwt_secret_key in INSECURE_JWT_SECRETS:
            raise ValueError("生产环境禁止使用默认 JWT_SECRET_KEY")
        if "jwt_secret_key" in self.model_fields_set and (len(self.jwt_secret_key.encode("utf-8")) < 32 or len(set(self.jwt_secret_key)) < 12):
            raise ValueError("生产环境 JWT_SECRET_KEY 必须使用至少 32 字节的高熵随机值")

        required = {"database_url", "jwt_secret_key", "session_token_hash_key", "frontend_origin", "redis_url", "trusted_proxy_cidrs"}
        missing = sorted(required - self.model_fields_set)
        if missing:
            raise ValueError(f"生产环境缺少必需配置: {', '.join(missing)}")
        if not self.session_token_hash_key or len(self.session_token_hash_key.get_secret_value()) < 32:
            raise ValueError("生产环境必须配置独立的 SESSION_TOKEN_HASH_KEY")
        encryption_key = self.supplier_secret_encryption_key.get_secret_value() if self.supplier_secret_encryption_key else ""
        try:
            encryption_key_bytes = bytes.fromhex(encryption_key)
        except ValueError as exc:
            raise ValueError("生产环境必须配置 64 位十六进制 SUPPLIER_SECRET_ENCRYPTION_KEY") from exc
        if len(encryption_key_bytes) != 32 or len(set(encryption_key_bytes)) < 12:
            raise ValueError("生产环境必须配置 64 位十六进制 SUPPLIER_SECRET_ENCRYPTION_KEY")
        payment_encryption_key = self.payment_secret_encryption_key.get_secret_value() if self.payment_secret_encryption_key else ""
        try:
            payment_encryption_key_bytes = bytes.fromhex(payment_encryption_key)
        except ValueError as exc:
            raise ValueError("生产环境必须配置 64 位十六进制 PAYMENT_SECRET_ENCRYPTION_KEY") from exc
        if len(payment_encryption_key_bytes) != 32 or len(set(payment_encryption_key_bytes)) < 12:
            raise ValueError("生产环境必须配置独立的 64 位十六进制 PAYMENT_SECRET_ENCRYPTION_KEY")
        if payment_encryption_key_bytes == encryption_key_bytes:
            raise ValueError("PAYMENT_SECRET_ENCRYPTION_KEY 不得与供应商凭据加密密钥相同")

        database_url = urlsplit(self.database_url.replace("postgresql+psycopg://", "postgresql://", 1))
        if database_url.scheme != "postgresql" or not database_url.hostname:
            raise ValueError("生产环境 DATABASE_URL 必须是显式配置的 PostgreSQL 地址")
        if database_url.hostname.lower() in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("生产环境 DATABASE_URL 禁止使用 localhost 或回环地址")

        if self.frontend_origin == "*" or "*" in self.frontend_origin:
            raise ValueError("生产环境 FRONTEND_ORIGIN 禁止使用通配符")
        frontend_origin = urlsplit(self.frontend_origin)
        if frontend_origin.scheme != "https" or not frontend_origin.hostname:
            raise ValueError("生产环境 FRONTEND_ORIGIN 必须是有效的 HTTPS 来源")
        if frontend_origin.hostname.lower() in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("生产环境 FRONTEND_ORIGIN 禁止使用 localhost 或回环地址")
        if frontend_origin.username or frontend_origin.password or frontend_origin.query or frontend_origin.fragment or frontend_origin.path not in {"", "/"}:
            raise ValueError("生产环境 FRONTEND_ORIGIN 必须只包含 HTTPS 来源，不得包含凭据、路径、查询或片段")

        if self.rate_limit_backend != "redis":
            raise ValueError("生产环境 RATE_LIMIT_BACKEND 必须为 redis")
        redis_url = urlsplit(self.redis_url)
        if redis_url.scheme not in {"redis", "rediss"} or not redis_url.hostname:
            raise ValueError("生产环境 REDIS_URL 必须是有效的 Redis 地址")
        if redis_url.hostname.lower() in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("生产环境 REDIS_URL 禁止使用 localhost 或回环地址")
        return self

    def _parse_line_reminder_days(self):
        raw = [item.strip() for item in self.line_reminder_days.split(",") if item.strip()]
        if not raw:
            raise ValueError("LINE_REMINDER_DAYS 不能为空")
        try:
            days = sorted({int(item) for item in raw})
        except ValueError as exc:
            raise ValueError("LINE_REMINDER_DAYS 必须是逗号分隔的正整数") from exc
        if days[0] < 1 or days[-1] > 90:
            raise ValueError("LINE_REMINDER_DAYS 取值必须在 1 到 90 天之间")
        return tuple(days)

    @property
    def line_reminder_day_list(self) -> tuple[int, ...]:
        return self._parse_line_reminder_days()

    def _parse_trusted_proxy_networks(self):
        values = [item.strip() for item in self.trusted_proxy_cidrs.split(",") if item.strip()]
        if not values:
            raise ValueError("TRUSTED_PROXY_CIDRS 不能为空")
        try:
            networks = tuple(ip_network(item, strict=False) for item in values)
        except ValueError as exc:
            raise ValueError("TRUSTED_PROXY_CIDRS 包含无效 IP 或 CIDR") from exc
        if any(network.prefixlen == 0 for network in networks):
            raise ValueError("TRUSTED_PROXY_CIDRS 禁止信任全部地址")
        return networks

    @property
    def trusted_proxy_networks(self):
        return self._parse_trusted_proxy_networks()

    def _parse_frontend_origins(self) -> tuple[str, ...]:
        """主来源 + 额外来源，去重后作为 CORS 白名单。

        生产环境每个额外来源都要过与 FRONTEND_ORIGIN 相同的检查：必须 https、
        不含凭据/路径/查询/片段、不得是回环地址、不得是通配符。开发环境放宽到
        允许 http，但仍然拒绝通配符——allow_credentials=True 时带 * 是浏览器的
        错误用法，也是安全事故。
        """
        extra = [item.strip().rstrip("/") for item in self.frontend_origins.split(",") if item.strip()]
        primary = self.frontend_origin.rstrip("/")
        for origin in extra:
            if not origin or "*" in origin:
                raise ValueError("FRONTEND_ORIGINS 禁止使用通配符")
            parsed = urlsplit(origin)
            if not parsed.hostname:
                raise ValueError(f"无效的跨域来源: {origin}")
            if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
                raise ValueError(f"跨域来源不得包含凭据、路径、查询或片段: {origin}")
            if self.environment == "production":
                if parsed.scheme != "https":
                    raise ValueError(f"生产环境跨域来源必须使用 HTTPS: {origin}")
                if parsed.hostname.lower() in {"localhost", "127.0.0.1", "::1"}:
                    raise ValueError(f"生产环境跨域来源禁止使用 localhost 或回环地址: {origin}")
        # 主来源的严格校验留在生产分支里做，那里能给出"缺少必需配置"等更准确的报错。
        if not primary or "*" in primary:
            raise ValueError("FRONTEND_ORIGIN 禁止使用通配符")
        seen: list[str] = []
        for origin in [primary, *extra]:
            if origin not in seen:
                seen.append(origin)
        return tuple(seen)

    @property
    def cors_origins(self) -> tuple[str, ...]:
        return self._parse_frontend_origins()


@lru_cache
def get_settings() -> Settings:
    return Settings()
