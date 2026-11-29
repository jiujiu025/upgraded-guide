# 3x-ui 中转自动化设计（社媒 / 直播专线）

> 现状：`transit_service.provision_transit()` 直接抛 `TransitNotConfigured`，社媒与直播单
> 买到上游住宅 IP 后停在 `pending_transit`，只能人工在面板上点。
> 本文把手工步骤拆成可编程动作，并固定数据模型、并发与失败处理。

## 1. 手工步骤 → 自动化动作

| 人工在面板做的 | 自动化对应动作 | 3x-ui 接口 |
| --- | --- | --- |
| 入站列表 → 添加入站（vless + reality） | 生成 UUID / 端口，构造 inbound JSON，`inbounds/add` | `POST /panel/api/inbounds/add` |
| Xray 设置 → 出站规则 → 加 sk5 落地 | 在模板 `outbounds` 追加 socks5 出站（指向已采购的住宅 IP/端口/账密） | 读模板 → 改 → `POST /panel/xray/update` |
| 路由规则里绑定入站与出站 | `routing.rules` 追加 `{inboundTag:["inbound-<port>"], outboundTag:"socks-<标签>"}` | 同上（一次保存） |
| 重启面板 / 重启 Xray | 保存后重启 Xray 使其生效 | `POST /panel/xray/restartXrayService` |
| 导出入站链接 | 按 inbound 字段拼 `vless://` 链接，备注写「地区-出口IP」 | 无需接口，本地拼 |

链接格式（与手工导出一致）：

```
vless://{uuid}@{vps_ip}:{port}?type=tcp&security=reality&pbk={public_key}&fp={fp}&sni={sni}&sid={short_id}&spx=%2F#{国家名}-{出口IP}
```

`#` 后的备注做 URL 编码；`flow` 留空以匹配现有客户端配置（手工示例里没有 `flow` 参数）。

## 2. 数据模型

两张表，迁移编号接 `0035`：

**`transit_vps`（中转机池）**

| 字段 | 说明 |
| --- | --- |
| `id / name` | 例：US-LA-01 |
| `country_code` | 该机器能承接的落地国家；下单国家必须匹配 |
| `base_url` | 面板地址，含面板路径 |
| `api_token_enc` | 加密存储的 API Token（复用现有凭据加密） |
| `connect_host` | 客户侧连接用的公网 IP/域名（可能是 NAT 映射后的地址） |
| `reality_private_key / public_key / short_id` | **留空 = 每条入站自动生成独立密钥对**（与面板现状一致）；填了才固定复用 |
| `sni / dest / fingerprint` | 例：`yahoo.com` / `yahoo.com:443` / `random` |
| `port_start / port_end` | 入站端口分配区间，例 52000-52999 |
| `max_inbounds` | 单机客户上限，超了不再分配（保护重启影响面） |
| `is_enabled / note` | 运营开关 |

**`transit_provisions`（每条线路的中转记录）**

| 字段 | 说明 |
| --- | --- |
| `order_id + line_index` | 唯一键，与 `procurements` 对齐，保证不重复建 |
| `transit_vps_id` | 落到哪台机 |
| `inbound_id / inbound_port / uuid` | 面板侧对象，重试时按它查重 |
| `outbound_tag` | 例 `socks-ORD20261126AB12-1` |
| `exit_ip` | 上游住宅出口 IP，用于备注与核对 |
| `encrypted_exit_credentials` | 上游 socks 账密（加密），重试时重建出站用 |
| `status` | `pending / inbound_created / configured / failed` |
| `error_code / error_message` | 失败原因，供后台重试 |

## 3. 一次交付的调用序列

```
provision_transit(order, accounts)
  1. 选机：country_code 匹配 + is_enabled + 未达 max_inbounds（按 inbound 占用数）
  2. 分配端口：port_range 内取未被 inbounds/list 占用的最小空闲端口
  3. 建入站：settings.clients[0] = {id: uuid, flow: "", email: "ORD...-1"}
             生成 x25519 密钥对（每条入站独立，43 字符 base64url）+ 8 位 shortId
             streamSettings = tcp + reality（sni/dest/fingerprint 取机器配置）
             remark 直接写「地区-出口IP」（建的时候就知道出口）
  3.5 出口账密加密留档（`encrypted_exit_credentials`）：入站建好但出站没保存时，
             重试靠它重建 socks 出站，不必回头找上游要密码
  4. 读 Xray 模板 → 追加 socks5 出站（住宅 IP + 端口 + 账密）
  5. 追加 routing rule（inbound-{port} → socks-{tag}）→ 保存 → 重启 Xray
  6. 回写入站 remark = 「{国家中文名}-{出口IP}」，导出链接
  7. 返回 TransitEndpoint（server/port/protocol/用户名密码为空/exit_ip）
```

`provision_transit` 返回后，`auto_procure_order` 继续走原有逻辑生成 `CustomerLine`：
`node_link` 填 vless 链接，`static_ip` 填出口 IP（客户真正关心的落地地址）。

## 4. 并发与幂等（资金与稳定性）

- **同一台 VPS 改 Xray 模板必须串行**：模板是全量覆盖写，两个订单同时读改写会互相丢配置。
  做法：`SELECT ... FOR UPDATE` 锁 `transit_vps` 行，锁内完成「读模板 → 追加 → 保存 → 重启」。
- **幂等键 `(order_id, line_index)`**：重试前先 `inbounds/get/{id}` 确认入站是否已存在；
  存在就跳过创建，只补后续步骤，绝不建第二条。
- **已建入站但模板保存失败**：记 `inbound_created`，订单仍 `pending_transit`，
  后台重试只补出站与路由，不重复建入站。
- **重启的代价**：每次保存模板并重启 Xray，该机上所有客户会瞬断 1-3 秒。
  所以按国家分机、单机限 100-200 条，并允许把同一批订单合并成一次保存。

## 5. 已实现（2026-11-26）

| 位置 | 内容 |
| --- | --- |
| `app/models/entities.py` | `TransitVps` / `TransitRoute` / `TransitProvision` |
| `alembic/versions/0036_transit.py` | 三张表与索引 |
| `app/services/xui_client.py` | 面板客户端：Token / 账号密码 / CSRF 三种登录自动降级，入站 CRUD、Xray 模板读写、重启 |
| `app/services/transit_credentials.py` | 面板密码与出口账密的 AES-GCM（AAD 带机器名 / 订单号，贴错即解密失败） |
| `app/services/transit_service.py` | 选机、端口分配、入站/出站/路由构造、链接拼接、幂等重试、`retry_provision` |
| `app/services/procurement_service.py` | 社媒单交付改用中转入口（vless），`deliver_pending_transit` 供后台重试 |
| `app/api/transit_admin_routes.py` | 机器池 CRUD、只读测连通、国家映射、待配中转列表、`POST /admin/orders/{id}/retry-transit` |
| `frontend/src/views/TransitPanelsView.vue` | 后台「中转面板」页：面板增改/检测、国家映射、待配中转重试 |
| `tests/test_transit_provision.py` / `test_transit_admin.py` | 入站只建一次、保存失败留 `inbound_created`、凭据不回显、重试交付 |

后台接口：

```
GET    /api/admin/transit/vps              机器列表（只回 has_password / has_api_token）
POST   /api/admin/transit/vps              录入机器（密码/Token 加密）
PATCH  /api/admin/transit/vps/{id}         改配置；password 传空串表示清除
POST   /api/admin/transit/vps/{id}/test    只读连通性：入站数、socks 出站数、路由数、下一个空闲端口
GET    /api/admin/transit/routes           国家 → 区域组（首次访问自动播种默认映射）
PUT    /api/admin/transit/routes/{country} 改某个国家走哪组机器
GET    /api/admin/transit/provisions       待配中转 / 失败记录
POST   /api/admin/orders/{id}/retry-transit 补做中转并交付（仅 pending_transit 可用）
```

## 6. 落地步骤

1. 跑迁移：`alembic upgrade head`（新增 0036）。
2. 配 `SUPPLIER_SECRET_ENCRYPTION_KEY`（32 字节 hex，与供应商凭据共用）；不配则密码无法加密保存。
3. 录第一台美国机：`POST /api/admin/transit/vps`，字段见第 4 节；`connect_host` 填客户实际连接的地址。
4. 测连通：`POST /api/admin/transit/vps/{id}/test`，确认能列出已有入站、读到 Xray 模板。
5. 核对国家映射：`GET /api/admin/transit/routes`，默认北美/欧洲走 `us`、东南亚/南非走 `hk`，按实际机器改。
6. 开自动采购：后台「资源池」里打开开关，或 `SUPPLIER_AUTO_PROCUREMENT_ENABLED=true`。
7. 小额真实验证：下一单社媒，确认订单从 `pending_transit` 直接变成 `delivered`，
   客户线路里是 `vless://` 链接，且 `curl ifconfig.me` 返回住宅出口 IP。

### 运营注意

- **单机容量**：每次保存模板并重启，该机所有客户瞬断 1-3 秒。默认 `max_inbounds=200`，
  按机器性能下调；超过就加机器或拆组。
- **同组多机**：选机按本地占用数最少的优先，新单自然摊开，不需要人工指定。
- **密钥策略**：默认每条入站独立一对 x25519 密钥（面板上 34 条入站实测就是各不相同的
  privateKey）。只有想统一 pbk 时，才在机器上填固定密钥。
- **未映射国家**：`transit_routes` 里没有的国家会直接报"没有配置中转区域"，
  订单停 `pending_transit`，不会乱配到别的组。
- **停用一台面板**：只关 `is_enabled`，新单不再选它，同组其他机器按"占用最少"接手；
  机上已有线路照常跑，客户不受影响。若该组没有其它启用中的机器，新单会停在
  `pending_transit`（页面上停用前会先提示，并显示这台已挂多少条线路）。
- **停用不等于迁机**：入站绑定在具体 VPS 上，把客户挪到另一台等于重建线路、换链接。
  这个动作不做自动化，需要时按订单单独处理。

## 6.5 实测记录（2026-11-26，面板 2.4.6b）

用真实面板（34 条入站、19 个 socks 出站、29 条路由）验证过的接口事实：

| 动作 | 实际接口 | 返回 |
| --- | --- | --- |
| 登录 | `POST /login`（表单 username/password） | `{"success":true}` + cookie |
| 入站列表 | `GET /panel/api/inbounds/list` | `obj` 数组，含 `tag`（= `inbound-{port}`） |
| 读 Xray 模板 | **`POST /panel/xray/`** | `obj` 是**字符串**，解开是 `{xraySetting, inboundTags}` |
| 存 Xray 模板 | `POST /panel/xray/update`（表单 `xraySetting`） | `{"success":true}` |
| 重启 Xray | **`POST /panel/xray/restartXrayService`** | 见 6.6：server 组路径在 2.4.6 上全是 404 |
| 默认模板 | `GET /panel/setting/getDefaultJsonConfig` | 新面板的初始模板 |

`GET /panel/xray/` 返回的是 183KB 的页面 HTML，早期按 GET 实现会读不到配置——已改成 POST 优先。

## 6.6 重启路径修正（2026-11-29 线上实测）

订单 `ORD-20261129-96B00E88`（US-02-1，入站 52000，出口 96.62.83.49）在交付时卡住：

```
/panel/server/restartXrayService=404
/panel/api/server/restartXray=404
/panel/server/restartXray=404
```

三个候选路径在 2.4.6 上都不存在。**Xray 相关的接口整体挂在 `/panel/xray/` 组下**，
重启是 `POST /panel/xray/restartXrayService`（与 `POST /panel/xray/`、`POST /panel/xray/update` 同组）。
6.5 节那条「页面上按钮打 /panel/server/...」的记录是错的，已更正。

`xui_client.restart_xray()` 一并改了三处判定：

1. 路径顺序改为 xray 组优先，server 组只做老版本回退；
2. `/panel/` 下 404 = 路径不对，继续试；`{"success": false}` = 面板拒绝，立刻停并带上面板 msg；
3. 全部 404 时复查 xray 状态与面板「设置」里的重启开关：xray 停了/开关关了要直接说清楚，
   不能再把「重启被关掉」报成「路径不存在」。此前曾把 `restartXrayOnWeb=false`
   误读成 `true`（字段包在 `obj.xraySetting` 里，老版本才平铺），实际表现正好相反。

覆盖用例：`tests/test_xui_restart.py`（11 条）。

**教训**：入站建成、模板保存成功，只差重启 —— 这种"只差一步"最容易被误判为成功。
现在重启失败一定抛 `XUI_RESTART`，订单留在 `inbound_created`，后台重试只补出站与路由。

## 6.7 待开通中转的自动重试与逐步日志（2026-11-29）

### 自动重试

`app/tasks/transit.py` + 任务注册表里的 `transit_retry`（默认每 15 分钟一轮），
把停在 `pending_transit` 的单自动补完，人工重试（接口 + 页面按钮）**全部保留**。

| 约束 | 取值 | 理由 |
| --- | --- | --- |
| 每轮上限 | `TRANSIT_RETRY_BATCH_LIMIT=3` | 每次成功都要重启 Xray，同机客户瞬断 1–3 秒 |
| 同机限制 | 一轮内同一 `transit_vps` 最多重启一次 | 剩下的单留到下一轮，避免连续踢客户 |
| 退避 | 失败 1 次等 15 分钟、2 次 30 分钟、3 次起 60 分钟封顶 | 一张"凭据坏了"的单不能每轮炸一次机 |
| 上限 | `TRANSIT_RETRY_MAX_ATTEMPTS=8` 次后停止自动重试 | 再试下去只是噪音，转人工 |
| 开关 | `TRANSIT_RETRY_ENABLED=true`（默认开） | 它不产生新的扣款，只补已有 IP 的单 |

三条硬边界不变：只处理 `pending_transit` 且已有 `transit_provisions` 记录的单；
全程不调用上游下单接口；失败一律保持 `pending_transit`，**绝不标 failed**。

放弃自动重试时把 `error_code` 打成 `TRANSIT_RETRY_EXHAUSTED` 并只写一条
`transit_retry_exhausted` 日志（靠这个标记去重，避免每轮刷同一条）。

### 逐步日志

`_provision_one` 现在每个步骤一条 `system_logs`（`category=transit`）：

| action | 时机 | 关键字段 |
| --- | --- | --- |
| `transit_port_allocated` | 分配端口 | 机器、端口段、出口 IP |
| `transit_inbound_created` / `transit_inbound_reused` | 建入站 / 复用已有入站 | 入站 id、端口、remark |
| `transit_outbound_added` | 追加 socks 出站 | 出站 tag、出口 IP:端口、出站总数 |
| `transit_route_added` | 追加路由 | 入站 tag → 出站 tag、插入位置、规则总数 |
| `transit_template_saved` | 保存模板 | 出站/路由数（并提示同机瞬断） |
| `transit_restart_ok` | 重启成功 | 机器名 |
| `transit_configured` | 整条配好 | 入口、出口、耗时、第几次尝试 |
| `transit_step_failed` | 任一步失败 | 步骤名 + 错误码 + 面板/端口/出口 |

`transit_provisions` 新增 `attempt_count / last_attempt_at / last_error_step`：
页面「待配中转」直接显示"卡在哪一步、试了几次、还有几分钟自动重试"，
不用去翻系统日志。失败时 `error_message` 也带 `[步骤名]` 前缀。

交付与采购环节同样补齐：`transit_retry_start / succeeded / failed`、
`transit_delivered`、`line_created`（每条线路一条）、`delivery_slot_rejected`（占位失败）。

迁移：`0041_transit_attempts`。

## 7. 验收

1. `scripts/xui_probe.py` 能读到入站列表与 Xray 模板（只读，不改配置）。
2. 用一台测试 VPS + 一笔真实订单：建入站 → 加出站 → 绑路由 → 重启 → 拼链接 →
   客户端能连上，`curl ifconfig.me` 返回的正是上游住宅 IP。
3. 断网 / 面板 500 时：订单停 `pending_transit`，采购记录保留上游单号，重试只补缺的步骤。
4. 同机并发两单：两条入站、两条出站、两条路由都在，模板没有丢配置。

