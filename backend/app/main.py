from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.audit_routes import router as audit_router
from app.api.catalog_admin_routes import router as catalog_admin_router
from app.api.customer_admin_routes import router as customer_admin_router
from app.api.finance_export_routes import router as finance_export_router
from app.api.finance_routes import router as finance_router
from app.api.inbox_routes import router as inbox_router
from app.api.notification_channel_routes import router as notification_channel_router
from app.api.outreach_routes import router as outreach_router
from app.api.procurement_routes import router as procurement_router
from app.api.routes import router
from app.api.subscription_routes import router as subscription_router
from app.api.supplier_routes import router as supplier_router
from app.api.task_admin_routes import router as task_admin_router
from app.api.health_admin_routes import router as health_admin_router
from app.api.impersonation_routes import auth_router as impersonation_auth_router
from app.api.log_routes import router as log_router
from app.api.impersonation_routes import router as impersonation_router
from app.api.transit_admin_routes import router as transit_admin_router
from app.api.ip_pool_routes import router as ip_pool_router
from app.api.transit_backup_routes import router as transit_backup_router
from app.core.config import get_settings
from app.core.logging_config import configure_logging
from app.core.request_logging import RequestLoggingMiddleware
from app.core.security_headers import SecurityHeadersMiddleware
from app.services.readiness_service import readiness_report
from app.services.registration_service import verify_rate_limit_backend

settings = get_settings()


@asynccontextmanager
async def lifespan(_: FastAPI):
    configure_logging()
    verify_rate_limit_backend()
    yield


# 生产环境必须关掉交互式文档：/docs、/redoc、/openapi.json 会把全部接口结构、
# 字段和错误码挂在公网，等于给扫描器发地图。开发/测试环境保留，方便调试。
def api_docs_paths(environment: str) -> dict[str, str | None]:
    enabled = environment != "production"
    return {
        "docs_url": "/docs" if enabled else None,
        "redoc_url": "/redoc" if enabled else None,
        "openapi_url": "/openapi.json" if enabled else None,
    }


app = FastAPI(
    title="玖玖云运营中台",
    version="0.1.0",
    lifespan=lifespan,
    **api_docs_paths(settings.environment),
)
app.add_middleware(CORSMiddleware, allow_origins=list(settings.cors_origins), allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
app.add_middleware(SecurityHeadersMiddleware)
# 最后添加 = 最外层：这样 404、CORS 预检和未捕获异常的响应也会带上 request_id。
app.add_middleware(RequestLoggingMiddleware)
app.include_router(router, prefix="/api")
app.include_router(inbox_router, prefix="/api")
app.include_router(finance_router, prefix="/api")
app.include_router(customer_admin_router, prefix="/api")
app.include_router(catalog_admin_router, prefix="/api")
app.include_router(supplier_router, prefix="/api")
app.include_router(task_admin_router, prefix="/api")
app.include_router(outreach_router, prefix="/api")
app.include_router(finance_export_router, prefix="/api")
app.include_router(notification_channel_router, prefix="/api")
# 客户订阅：Clash / v2rayN / 小火箭 直接拉取，靠 token 鉴权，不走登录态
app.include_router(subscription_router, prefix="/api")
# 全局操作审计：只读，管理员按人/动作/时间回溯
app.include_router(audit_router, prefix="/api")
# 采购记录：只读列表 + 详情，不返回上游凭据原文
app.include_router(procurement_router, prefix="/api")
# 中转机池：3x-ui 面板、国家映射、待配中转与重试
app.include_router(transit_admin_router, prefix="/api")
app.include_router(ip_pool_router, prefix="/api")
# 面板备份与迁移：备份文件落服务器本地，恢复时端口/密钥不变，换机器只改 DNS
app.include_router(transit_backup_router, prefix="/api")
# 管理员线路健康：所有客户线路 + 面板入站，可筛选与批量检测
app.include_router(health_admin_router, prefix="/api")
# 模拟登录：超级管理员以销售/客户身份进入，10 分钟自动失效
app.include_router(impersonation_router, prefix="/api")
app.include_router(impersonation_auth_router, prefix="/api")
# 系统日志：采购/中转/模拟等关键链路的运行记录，排障用
app.include_router(log_router, prefix="/api")


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc):
    """把"多传了字段"翻译成人话。

    pydantic 严格模式报的是 ``Extra inputs are not permitted``，运营看到完全不知道
    说的是哪个字段、也不知道是自己前端的问题。其它校验错误保持 FastAPI 默认格式。
    """
    extras = [
        str(error["loc"][-1]) for error in exc.errors()
        if error.get("type") == "extra_forbidden" and error.get("loc")
    ]
    if extras:
        return JSONResponse(
            status_code=422,
            content={"detail": f"提交了不支持的字段：{', '.join(extras)}"},
        )
    return await request_validation_exception_handler(request, exc)


@app.get("/healthz")
def healthz():
    """存活探针：只要进程还能响应就返回 200，用来判断"该不该重启"。

    这里故意什么都不查。数据库挂了时返回 500 只会让容器被反复重启，而重启
    治不了数据库；"能不能接流量"由 ``/readyz`` 回答。
    """
    return {"status": "ok", "service": "ops-platform"}


@app.get("/readyz")
def readyz():
    """就绪探针：数据库、共享限流 Redis、数据库结构版本全部可用才返回 200。

    任何一项 fail 都回 503，让负载均衡把流量摘走；响应体里带上逐项结果，
    排障时不用登机器就能看出是"库连不上"还是"迁移没跑"。
    """
    payload, ready = readiness_report()
    return JSONResponse(status_code=200 if ready else 503, content=payload)
