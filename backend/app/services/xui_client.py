"""3x-ui 面板客户端：只做 HTTP 调用，不掺业务判断。

为什么要单独一层：
- 面板版本之间路径会搬（``/panel/xray/update`` 与 ``/panel/api/xray/update`` 都在用过），
  把候选路径集中在这里，业务层不用关心；
- 入站的 ``settings`` / ``streamSettings`` / ``sniffing`` 在 API 里是**嵌套 JSON 字符串**，
  不是对象，拼错一个引号面板就 500，转换只在这一层做；
- 登录有三种形态（Bearer Token / api 组账号密码 / 表单+CSRF），由本类自动降级。

所有失败统一抛 ``XuiError`` 子类，调用方据此决定停在哪个状态，不要吞异常。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Self

import httpx

logger = logging.getLogger(__name__)

INBOUND_LIST_PATH = "/panel/api/inbounds/list"
INBOUND_ADD_PATH = "/panel/api/inbounds/add"
INBOUND_GET_PATH = "/panel/api/inbounds/get/{inbound_id}"
INBOUND_UPDATE_PATH = "/panel/api/inbounds/update/{inbound_id}"
INBOUND_DEL_PATH = "/panel/api/inbounds/del/{inbound_id}"

# 读 Xray 模板的候选路径：先 api 组，再登录组。
# 2026-11-26 实测 2.4.6：GET 都返回 HTML 页面，真正的读取是 **POST /panel/xray/**，
# 返回 {"success":true,"obj":"{\"xraySetting\":{...},\"inboundTags\":[...]}"}。
# 数据库导出/导入路径。
#
# 2026-12-03 确认：现有面板全部是 **2.4.6**，它只有 ``/server/getDb`` 这一套。
# ``/panel/api/server/*`` 是 3.x 才有的命名，2.4.6 上请求它会落到面板前端路由，
# 返回 **200 + HTML**（不是 404），所以不能靠状态码判断成功——下面 export_database
# 里必须校验内容，否则会把一个 HTML 页面当备份存下来。
#
# 顺序老到新：2.4.6 一次命中；将来升级到 3.x 时前者 404，自然落到后者。
DB_EXPORT_PATHS = ("/server/getDb", "/panel/api/server/getDb")
DB_IMPORT_PATHS = ("/server/importDB", "/panel/api/server/importDB")

XRAY_GET_PATHS = (
    "/panel/api/xray/",
    "/panel/xray/",
    "/panel/api/xray/getDefaultJson",
    "/panel/xray/getDefaultJson",
)
# 写 Xray 模板：3x-ui 一直是表单提交 xraySetting 这个 JSON 字符串。
XRAY_UPDATE_PATHS = (
    "/panel/xray/update",
    "/panel/api/xray/update",
)
# 重启：新版 3x-ui 的 Xray 接口都在 /panel/xray/ 组下（2026-11-29 线上实测）：
#   /panel/server/restartXrayService → 404
#   /panel/api/server/restartXray    → 404
#   /panel/server/restartXray        → 404
# 页面上的「Restart Xray」打的是 /panel/xray/restartXrayService；老的 server 组路径
# 留在末尾做回退，兼容 1.x / 2.3。
RESTART_PATHS = (
    "/panel/xray/restartXrayService",
    "/panel/server/restartXrayService",
    "/panel/api/server/restartXray",
)
# 面板「设置」里的 Xray 重启开关关掉时，上面这些路径一律返回 404（与「路径不存在」同码）。
# 读 webSetting 是为了把这种情况说清楚，否则运维只会看到三条 404。
XRAY_SETTING_PATHS = ("/panel/setting/xraySetting",)
SERVER_STATUS_PATHS = ("/panel/api/server/status", "/panel/server/status")

DEFAULT_TIMEOUT = 20.0


class XuiError(Exception):
    """面板调用失败。``code`` 落库，``detail`` 给人看。"""

    def __init__(self, message: str, *, code: str = "XUI_ERROR", status: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


class XuiAuthError(XuiError):
    def __init__(self, message: str = "3x-ui 面板登录失败", *, status: int | None = None):
        super().__init__(message, code="XUI_AUTH_FAILED", status=status)


class XuiConfigError(XuiError):
    """面板返回了 200 但内容不是预期结构（版本差异/配置损坏）。"""

    def __init__(self, message: str, *, code: str = "XUI_BAD_RESPONSE"):
        super().__init__(message, code=code)


class XuiRestartDisabled(XuiError):
    """面板「设置」里关掉了 Xray 重启：模板保存了但 Xray 没重载。

    这不是网络或路径问题，改代码没用——必须去面板把开关打开，或者在机器上重启 xray。
    """

    def __init__(self, message: str = "面板已关闭 Xray 重启：模板已保存但未生效。"):
        super().__init__(
            message + "请到面板「设置 → Xray 相关设置」打开「允许重启 Xray」，或在机器上重启 xray 后重试。",
            code="XUI_RESTART_DISABLED",
        )


def loads_field(value: Any) -> dict:
    """把面板返回的嵌套 JSON 字符串字段转成 dict。空的按空对象处理。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def dumps_field(value: dict) -> str:
    """转回面板要的字符串形态。面板不接受对象，只接受字符串。"""
    return json.dumps(value, ensure_ascii=False)


class XuiClient:
    def __init__(
        self,
        base_url: str,
        *,
        username: str | None = None,
        password: str | None = None,
        api_token: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        verify_tls: bool = False,
    ) -> None:
        self.base = (base_url or "").rstrip("/")
        if not self.base:
            raise XuiConfigError("3x-ui 面板地址为空", code="XUI_NO_BASE_URL")
        if not api_token and not (username and password):
            raise XuiConfigError("缺少面板凭据（Token 或账号密码）", code="XUI_NO_CREDENTIAL")
        self.api_token = api_token or None
        self.username = username or None
        self.password = password or None
        # X-Requested-With 是 3x-ui 判断"这是 ajax 请求还是浏览器导航"的唯一依据
        # （见 web/controller/util.go 的 isAjax）。不带这个头时，面板在登录态失效
        # 的请求上会 **307 重定向到登录页 HTML** 而不是返回 401 JSON，
        # 再叠加 follow_redirects=True，最终拿到的是「200 + 登录页」——
        # 这正是之前到处要判断"内容是不是 HTML"的根因。
        # 带上它，未登录会得到干净的 401，能直接触发重新登录。
        headers = {
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
        }
        if self.api_token:
            headers["Authorization"] = f"Bearer {self.api_token}"
        self.client = httpx.Client(
            timeout=timeout, verify=verify_tls, follow_redirects=True, headers=headers,
        )
        self._logged_in = bool(self.api_token)

    # ---- 生命周期 -------------------------------------------------------
    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ---- 登录 -----------------------------------------------------------
    def login(self) -> None:
        if self._logged_in:
            return
        if not (self.username and self.password):
            raise XuiAuthError()
        attempts: list[str] = []
        # 1) 新版 api 组：JSON 登录，成功后 cookie 自动留在 jar 里
        status, body = self._raw("POST", "/panel/api/login",
                                 json_body={"username": self.username, "password": self.password})
        if status == 200 and isinstance(body, dict) and body.get("success"):
            self._logged_in = True
            return
        attempts.append(f"/panel/api/login={status}")
        # 2) 表单登录（老版本）
        status, body = self._raw("POST", "/login",
                                 data={"username": self.username, "password": self.password})
        if status == 200 and isinstance(body, dict) and body.get("success"):
            self._logged_in = True
            return
        attempts.append(f"/login={status}")
        # 3) 带 CSRF 的表单登录：先访问首页种 cookie，再换 token
        csrf = self._csrf_token()
        headers = {"X-CSRF-Token": csrf} if csrf else {}
        status, body = self._raw("POST", "/login", headers=headers,
                                 data={"username": self.username, "password": self.password})
        if status == 200 and isinstance(body, dict) and body.get("success"):
            self._logged_in = True
            return
        attempts.append(f"/login+csrf={status}")
        raise XuiAuthError("3x-ui 面板登录失败（" + "，".join(attempts) + "）")

    def _csrf_token(self) -> str:
        self._raw("GET", "/", expect_json=False)
        status, payload = self._raw("GET", "/csrf-token", headers={"X-Requested-With": "XMLHttpRequest"})
        if status != 200 or not isinstance(payload, dict):
            return ""
        obj = payload.get("obj") or payload.get("token")
        return obj if isinstance(obj, str) else ""

    # ---- 底层请求 -------------------------------------------------------
    def _raw(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        data: Any = None,
        headers: dict | None = None,
        expect_json: bool = True,
    ) -> tuple[int, Any]:
        url = f"{self.base}{path}"
        try:
            resp = self.client.request(method, url, json=json_body, data=data, headers=headers)
        except httpx.HTTPError as exc:
            raise XuiError(f"面板请求失败：{type(exc).__name__} {exc}", code="XUI_NETWORK") from exc
        if resp.status_code in (401, 403):
            raise XuiAuthError(f"面板拒绝访问（{resp.status_code}），请检查账号或 Token", status=resp.status_code)
        if not expect_json:
            return resp.status_code, None
        try:
            return resp.status_code, resp.json()
        except ValueError:
            return resp.status_code, (resp.text or "")[:500]

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        self.login()
        status, body = self._raw(method, path, **kwargs)
        if status >= 400:
            raise XuiError(f"{path} 返回 {status}：{str(body)[:200]}", code="XUI_HTTP", status=status)
        if not isinstance(body, dict):
            raise XuiConfigError(f"{path} 返回非 JSON：{str(body)[:200]}")
        if body.get("success") is False:
            raise XuiError(f"{path} 失败：{body.get('msg') or body}", code="XUI_REJECTED", status=status)
        return body.get("obj")

    # ---- 入站 -----------------------------------------------------------
    def list_inbounds(self) -> list[dict]:
        obj = self._call("GET", INBOUND_LIST_PATH)
        if isinstance(obj, list):
            return obj
        if isinstance(obj, dict) and isinstance(obj.get("items"), list):
            return obj["items"]
        return []

    def get_inbound(self, inbound_id: int) -> dict | None:
        """查不到时返回 None：幂等重试要靠它判断入站是否已经建过。"""
        try:
            obj = self._call("GET", INBOUND_GET_PATH.format(inbound_id=inbound_id))
        except XuiError as exc:
            if exc.status == 404:
                return None
            raise
        return obj if isinstance(obj, dict) else None

    def add_inbound(self, payload: dict) -> dict:
        obj = self._call("POST", INBOUND_ADD_PATH, json_body=payload)
        return obj if isinstance(obj, dict) else {}

    def update_inbound(self, inbound_id: int, payload: dict) -> dict:
        obj = self._call("POST", INBOUND_UPDATE_PATH.format(inbound_id=inbound_id), json_body=payload)
        return obj if isinstance(obj, dict) else {}

    def delete_inbound(self, inbound_id: int) -> None:
        self._call("POST", INBOUND_DEL_PATH.format(inbound_id=inbound_id))

    def used_ports(self) -> set[int]:
        ports: set[int] = set()
        for item in self.list_inbounds():
            try:
                ports.add(int(item.get("port")))
            except (TypeError, ValueError):
                continue
        return ports

    # ---- Xray 模板（出站 + 路由） ---------------------------------------
    def export_database(self) -> tuple[bytes, str]:
        """下载面板原生数据库快照（V1 备份）。

        对应面板「系统状态 → 管理 → 备份与恢复 → 备份」，三种版本的接口不一样：
        - 3.0+ 走 REST 风格的 ``/panel/api/server/getDb``；
        - 2.x 走 ``/server/getDb``；
        两者失败时再试表单提交（部分版本只认 POST）。

        与 ``list_inbounds`` 的区别：这里拿到的是面板**整个**数据库，
        包含入站、客户端、面板账号、设置、证书——恢复时是整库覆盖，
        不是逐条重建。所以调用方必须明确这是"整机搬迁"语义。

        返回 ``(内容字节, 建议后缀)``：SQLite 装的是 .db，PostgreSQL 版装的是
        pg_dump 的 .dump，后缀不同，界面上要让用户看得出来。
        """
        self.login()
        errors: list[str] = []
        for path in DB_EXPORT_PATHS:
            for method in ("GET", "POST"):
                try:
                    resp = self.client.request(method, f"{self.base}{path}")
                except httpx.HTTPError as exc:
                    errors.append(f"{path}({method})={type(exc).__name__}")
                    continue
                if resp.status_code in (401, 403):
                    raise XuiAuthError(
                        f"面板拒绝导出数据库（{resp.status_code}），请检查账号或 Token",
                        status=resp.status_code,
                    )
                if resp.status_code != 200:
                    errors.append(f"{path}({method})={resp.status_code}")
                    continue
                content = resp.content or b""
                # 面板读不到数据库时会返回一段 JSON 错误或 HTML 页面，
                # 直接当备份存下来最危险——恢复时才发现是个坏包。
                # 2.4.6 上更常见：请求了不存在的路由，前端返回 200 + 登录页 HTML。
                if len(content) < 512:
                    errors.append(f"{path}({method})=内容过短({len(content)}B)")
                    continue
                head = content[:20].lstrip()
                if head.startswith(b"<"):
                    errors.append(f"{path}({method})=返回网页而非数据库（该面板不支持此路径）")
                    continue
                if head.startswith(b"{"):
                    errors.append(f"{path}({method})=返回 JSON 错误：{content[:120].decode('utf-8', 'ignore')}")
                    continue
                suffix = ".dump" if content[:5] == b"PGDMP" else ".db"
                # SQLite 快照必须以 "SQLite format 3" 开头。不在这里卡死的话，
                # 任何非空二进制都会被当成有效备份，等到恢复时才炸。
                if suffix == ".db" and not content.startswith(b"SQLite format 3"):
                    errors.append(f"{path}({method})=不是有效的 SQLite 文件")
                    continue
                return content, suffix
        raise XuiError(
            "导出面板数据库失败（" + "，".join(errors) + "）。"
            "提示：2.4.x 用 /server/getDb，3.x 用 /panel/api/server/getDb；"
            "若两条都失败，通常是面板地址或登录态有问题，可先点「诊断」看连通性。",
            code="XUI_DB_EXPORT",
        )

    def import_database(self, content: bytes, filename: str) -> None:
        """上传数据库文件覆盖面板（V1 恢复）。

        **这是破坏性操作**：面板拿到文件后会整体替换自己的数据库，
        当前所有入站、客户端、账号设置全部丢失并变成备份里的那一份。
        调用方必须先做好目标面板的现场备份，再调用这里。

        上传方式按版本依次尝试：
        1. multipart 的 ``/panel/api/server/importDB``（3.0+）
        2. 同上路径但走老命名 ``/server/importDB``（2.x）
        """
        self.login()
        errors: list[str] = []
        for path in DB_IMPORT_PATHS:
            try:
                # 导入比普通接口慢得多：面板收到整个数据库后会落盘并重启自身。
                # 用默认 20s 超时会把"正在重启"误判成失败，而实际上已经导入成功了，
                # 操作人就会重复点一次——第二次可能覆盖掉刚恢复好的库。
                resp = self.client.request(
                    "POST", f"{self.base}{path}",
                    files={"db": (filename, content, "application/octet-stream")},
                    timeout=120.0,
                )
            except httpx.HTTPError as exc:
                errors.append(f"{path}={type(exc).__name__}")
                continue
            if resp.status_code in (401, 403):
                raise XuiAuthError(
                    f"面板拒绝导入数据库（{resp.status_code}）", status=resp.status_code
                )
            if resp.status_code >= 400:
                errors.append(f"{path}={resp.status_code}")
                continue
            # 面板成功时返回 {"success":true}；返回 200 但 success=false 说明校验没过。
            # **必须要求显式的 success 字段**：2.4.6 上没有这个路由时，前端会返回
            # 200 + 登录页 HTML，解析成 JSON 失败后如果当成成功，就会出现
            # "界面提示已恢复、实际数据库根本没动"——这类静默失败比报错危险得多。
            try:
                body = resp.json()
            except ValueError:
                errors.append(f"{path}=返回网页而非接口响应（该面板不支持此路径）")
                continue
            if not isinstance(body, dict):
                errors.append(f"{path}=响应不是 JSON 对象")
                continue
            if body.get("success") is not True:
                errors.append(f"{path}={body.get('msg') or '面板未返回 success=true'}")
                continue
            return
        raise XuiError(
            "导入面板数据库失败（" + "，".join(errors) + "）。"
            "提示：2.4.x 用 /server/importDB，3.x 用 /panel/api/server/importDB。",
            code="XUI_DB_IMPORT",
        )

    def get_xray_template(self) -> dict:
        """读当前 Xray 模板。

        2.4.x 的正确姿势是 POST `/panel/xray/`（GET 返回的是页面 HTML），
        这里先按 POST 试一遍，再回退 GET 候选，兼容老版本。
        """
        self.login()
        errors: list[str] = []
        status, body = self._raw("POST", "/panel/xray/")
        if status == 200 and isinstance(body, dict) and body.get("success") is not False:
            template = _extract_template(body)
            if template:
                return template
        errors.append(f"POST /panel/xray/={status}")
        for path in XRAY_GET_PATHS:
            status, body = self._raw("GET", path)
            if status != 200:
                errors.append(f"{path}={status}")
                continue
            template = _extract_template(body)
            if template:
                return template
            errors.append(f"{path}=empty")
        raise XuiConfigError("读不到 Xray 模板（" + "，".join(errors) + "）", code="XUI_NO_TEMPLATE")

    def save_xray_template(self, config: dict) -> None:
        self.login()
        payload = {"xraySetting": dumps_field(config)}
        errors: list[str] = []
        for path in XRAY_UPDATE_PATHS:
            status, _body = self._raw("POST", path, data=payload, expect_json=False)
            if status < 400:
                return
            errors.append(f"{path}={status}")
        raise XuiError("保存 Xray 模板失败（" + "，".join(errors) + "）", code="XUI_SAVE_TEMPLATE")

    def restart_xray(self) -> None:
        """保存模板后必须重启才生效。重启会让同机客户瞬断，调用方要合并变更。

        2026-11-29 线上事故（ORD-20261129-96B00E88）后重写的判定规则：
        - 新版 3x-ui 的 Xray 接口全在 ``/panel/xray/`` 组下，页面上的「Restart Xray」
          打的就是 ``/panel/xray/restartXrayService``；server 组路径只在老版本存在；
        - ``/panel/`` 下 404 = "这个版本没这个路径"，可以继续试下一个；
        - ``{"success": false}`` = 服务端明确拒绝（xray 没在跑 / 开关关着），换路径无用；
        - 全部 404 时要再查一次 xray 状态与面板开关，把「到底为什么」写进错误里，
          不能只报三条 404 —— 那会把"重启被关掉"伪装成"路径不存在"。
        - 绝不能静默成功：出站/路由已保存但 Xray 没重载，客户连上去就是不通。
        """
        self.login()
        if self._restart_switch_off():
            raise XuiRestartDisabled()
        errors: list[str] = []
        for path in RESTART_PATHS:
            status, body = self._raw("POST", path)
            errors.append(f"{path}={status}")
            if status < 400:
                if isinstance(body, dict) and body.get("success") is False:
                    raise XuiError(
                        f"重启 Xray 被面板拒绝：{body.get('msg') or body}",
                        code="XUI_RESTART", status=status,
                    )
                return
        raise self._restart_failure(errors)

    def _restart_failure(self, errors: list[str]) -> XuiError:
        """全部候选路径都没通时，给出可执行的失败原因。"""
        detail = "，".join(errors)
        if self._xray_stopped():
            return XuiError(
                f"Xray 未在运行，重启也没有成功：请到面板「设置」里启动 Xray，"
                f"或在机器上执行 x-ui 检查进程（{detail}）",
                code="XUI_RESTART",
            )
        return XuiError(f"重启 Xray 失败（{detail}）", code="XUI_RESTART")

    def _xray_stopped(self) -> bool:
        """xray 是否处于停止状态。查不到按"没停"处理，不要误报。"""
        try:
            return not self._xray_running()
        except XuiError:
            return False

    def _restart_switch_off(self) -> bool:
        """面板是否关掉了 Xray 重启。探测失败一律按"开着"处理，不拦正常交付。"""
        try:
            if not self._xray_running():
                return False
            for path in XRAY_SETTING_PATHS:
                status, body = self._raw("GET", path)
                if status != 200 or not isinstance(body, dict) or body.get("success") is False:
                    continue
                obj = body.get("obj")
                if not isinstance(obj, dict):
                    continue
                # 新版把 web 设置包在 xraySetting 里，老版本直接平铺
                inner = obj.get("xraySetting")
                settings = inner if isinstance(inner, dict) else obj
                # 字段名随版本变过：restartXrayOnWeb / xrayRestartEnabled 都见过，
                # 缺字段时当成开着（旧版本没有这个开关）
                for key in ("restartXrayOnWeb", "xrayRestartEnabled", "restartXray"):
                    if key in settings:
                        return not bool(settings.get(key))
                return False
        except XuiError:
            return False
        return False

    def _xray_running(self) -> bool:
        for path in SERVER_STATUS_PATHS:
            method = "POST" if path.startswith("/panel/api/") else "GET"
            status, body = self._raw(method, path)
            if status != 200 or not isinstance(body, dict) or body.get("success") is False:
                continue
            state = str(((body.get("obj") or {}).get("xray") or {}).get("state") or "").lower()
            return state not in ("stop", "stopped", "error")


def _extract_template(body: Any) -> dict:
    """把面板返回的模板剥成纯 xray 配置。

    实测 2.4.6：``{success, msg, obj}`` 里的 obj 是**字符串**，
    再解析一层是 ``{"xraySetting": {...}, "inboundTags": [...]}``；
    老版本可能直接给对象。这里逐层剥，剥到含 outbounds/routing 的那一层。
    """
    candidate: Any = body
    if isinstance(body, dict):
        candidate = body.get("obj", body)

    for _ in range(3):
        if isinstance(candidate, str):
            try:
                candidate = json.loads(candidate)
            except ValueError:
                return {}
            continue
        if isinstance(candidate, dict) and isinstance(candidate.get("xraySetting"), (dict, str)):
            candidate = candidate["xraySetting"]
            continue
        break

    if not isinstance(candidate, dict):
        return {}
    if "outbounds" not in candidate and "routing" not in candidate:
        return {}
    return candidate
