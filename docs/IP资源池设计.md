# IP 资源池（2026-11-29）

> 一句话：客户买到的每个 IP、运营自己补录的每个 IP，都在同一个池子里看得见，
> 能看到来源、地区、号段、谁在用、转到哪台面板；选中即可批量转发或分配。

## 1. 为什么单独建表

`procurements` 是"一次采购的凭据"：唯一键 `(order_id, line_index)`、只存 ip/port 不存密码、
生命周期跟一张订单走。资源池要回答的是另一类问题：

- 这个 IP 现在谁在用？（可能已经换了三次客户）
- 它从哪来？上游哪张单，还是我手工补的？
- 它转到哪台面板、入口是什么？
- 我要的那批号段还有没有空闲 IP？

手动录入的 IP 更是完全没有采购记录。所以新建两张表，`procurements` 只在入库时做来源引用。

## 2. 数据模型

### `ip_assets`（IP 台账）

| 字段 | 说明 |
| --- | --- |
| `ip / port` | 唯一键 `(ip, port)`：同一 IP 不同端口算两条可售资源 |
| `encrypted_credentials` | socks 账密（AES-GCM，AAD = `ip-asset:{ip}:{port}`） |
| `source` | `supplier`（上游采购）/ `manual`（后台录入） |
| `supplier_id / source_ref / procurement_id` | 上游档案、上游单号、采购记录（对账用） |
| `region_id / country_code / country_name` | 地区快照：地区被改名停用后仍说得清是哪国 |
| `city_name` | 城市（上游按城市下单，手动录入也要填） |
| `segment` | **按 /24 归的号段**，如 `96.62.83.0/24`。客户按号段挑 IP，也是"上游有没有这个号段"的筛选键 |
| `ip_type` | 上游按商品分类回填；手动录入限 `static_residential / native / datacenter` |
| `status` | `idle` 空闲 / `reserved` 已占位 / `in_use` 使用中 / `disabled` 已停用 |
| `customer_id / order_id / line_id` | 谁在用（交付时自动回填） |
| `expires_at / note` | 到期日、备注 |

### `ip_forwards`（转发记录）

| 字段 | 说明 |
| --- | --- |
| `asset_id` | 哪条 IP |
| `transit_vps_id` | 转到哪台面板 |
| `status` | `pending / configured / failed / superseded` |
| `inbound_id / inbound_port / outbound_tag` | 面板上的三个对象 |
| `node_link` | 客户可用的 `vless://` 链接 |
| `last_error_step / error_code / error_message` | 卡在哪一步 |

## 3. 三条不变式

1. **唯一性靠 `(ip, port)`**。重复采购、重复粘贴同一行都只入库一次；
   批量导入里重复只计数不报错——批里一条重复不该让整批失败。
2. **转发不改台账状态**。`status` 只表示"有没有分给客户"。先转发、后分配是正常路径；
   同一个 IP 重新转发时旧记录标 `superseded`，保证同一时刻只有一条生效。
3. **凭据加密，接口只回 `has_credentials`**。

## 4. 生命周期

```
上游采购成功 ──→ asset_registered（source=supplier）
                    │
手动录入/粘贴 ──→ asset_manual_created（source=manual）
                    ↓
            空闲 idle ──→ 转发到面板 ──→ ip_forwards.configured（生成 vless 链接）
                    │
                    └──→ 交付给客户 ──→ in_use + customer_id/order_id/line_id
                                          ↓
                                     线路释放 → idle
```

采购入池在 `procurement_service._register_assets()`：**台账写失败只记日志，不影响交付**
（台账是可见性需求，不能因为写不进去就把已扣款的 IP 卡住）。交付时按 `(出口 IP, 端口)`
回填 `in_use`，找不到台账只记一条 `asset_not_found` 警告。

## 5. 接口

```
GET    /api/admin/ip-pool/summary                 总数/空闲/使用中/手动/已转发/国家数/号段数
GET    /api/admin/ip-pool/facets                  筛选下拉（国家、号段，取库里真实值）
GET    /api/admin/ip-pool/assets                  列表（状态/来源/国家/号段/客户/关键词 + 分页）
POST   /api/admin/ip-pool/assets/manual           单条手动录入
POST   /api/admin/ip-pool/assets/bulk             批量粘贴（一行一条 ip:port:user:pass，≤500 行）
POST   /api/admin/ip-pool/assets/{id}/disable     停用（使用中不允许）
POST   /api/admin/ip-pool/assets/{id}/enable      启用
POST   /api/admin/ip-pool/assets/{id}/assign      分配给客户
POST   /api/admin/ip-pool/assets/{id}/release     释放回池
GET    /api/admin/ip-pool/forwards                转发记录
POST   /api/admin/ip-pool/forwards                批量转发 {asset_ids[], vps_id}
POST   /api/admin/ip-pool/forwards/{id}/retry     失败重试
GET    /api/admin/ip-pool/manual-options          手动录入的类型选项
```

批量转发 `POST /assets` 逐条独立提交：一条面板 500 不影响其余，结果里逐条给 `ok/error`。

## 6. 前端

- 侧边栏：「IP 资源池」`/admin/ip-pool`（新），原「资源池」改名「上游资源池」（页面标题同步改），
  两者职责分开：前者管 IP 台账，后者管供应商目录/成本/上架。
- 列表列：IP/端口、来源（含上游单号）、地区/城市、号段、状态+类型、使用方（客户/线路）、
  转发入口（面板:端口 + 复制链接）、操作（分配/释放/停用）。
- 筛选：状态、来源、国家、号段、关键词。全选本页 + 多选 → 转发到面板。
- 手动录入：单条表单 / 批量粘贴两个入口；批量结果会如实报"新增 X、跳过重复 Y、Z 行格式有误"。

## 7. 运维注意

- **一次批量转发 = 每 IP 一次模板保存 + 重启**。同机客户每次瞬断 1–3 秒，
  批量请挑空闲时段；接口单次上限 50 条。
- **停用不等于释放**。`disabled` 只是不再出现在分配候选里，历史线路仍指向它；
  要收回必须用「释放」并同步改客户线路。
- `release_for_line(line_id)` 传空 id 会直接返回 0：`line_id IS NULL` 会命中所有
  "手工分配没挂线路"的记录，一次误调用能把整池放空（已加保护 + 用例）。
