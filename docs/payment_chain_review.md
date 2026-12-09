# SteamNest 支付链路生产级代码审查报告

> [!TIP]
> **高危加固已完成（2026-12-08）**：本报告检出的 **2 项 Critical（C1–C2）与 9 项 High（H1–H9）共 11 项高危缺陷**均已全部修复并补充回归/并发单测（后端 **121/121** 全部通过、前端 `vue-tsc && vite build` 通过），经 **Claude CLI 两轮复审与终审确认 11/11 Pass**，完成记录已同步写入 [alipay-page-wap-payment-lifecycle.md](file:///E:/projects2/SteamNest/design/alipay-page-wap-payment-lifecycle.md)。
>
> **中危加固已完成（2026-12-08）**：本报告检出的 **18 项 Medium（M1–M18）缺陷**均已全部修复并补充专项回归测试（[test_payment_medium_hardening.py](file:///E:/projects2/SteamNest/backend/tests/test_payment_medium_hardening.py)，后端 **134/134** 全部通过、前端 `vue-tsc --noEmit && vite build` 通过），经 **Claude CLI 两轮复审与终审确认 M1–M18 全部 Pass、N1–N12/N16 复审问题 13/13 闭环、未引入新的 Critical/High/Medium 缺陷**，完成记录已同步写入 [alipay-page-wap-payment-lifecycle.md](file:///E:/projects2/SteamNest/design/alipay-page-wap-payment-lifecycle.md)。

> 审查工具：Claude CLI (`claude -p`，只读模式)
> 审查范围：`E:\projects2\SteamNest`（后端）与 `E:\projects2\SteamNestFrontEnd`（前端）支付全链路。

## 结论摘要

整体方案方向正确：RSA2 签名/验签、异步通知为主 + 主动查单兜底、确定性 `out_trade_no` / `out_request_no`、`fund_change=N` 二次查询、金额/`app_id` 校验、iframe 禁止顶层跳转等关键设计都已落地。

> [!WARNING]
> 代码存在 **2 个会造成“钱货两失”的严重并发缺陷（Critical）**，以及 9 个高风险（High）的验签、迟到支付、补偿与部署问题。当前代码适合单进程、单实例、低并发的沙箱环境；直接按现状上生产（尤其多 worker / 多容器 / 与 CLI 并行操作）风险很高。

| 级别 | 数量 | 主要风险 |
| --- | --- | --- |
| Critical | 2 | 退款与履约竞态、支付确认与取消/过期丢失更新 |
| High | 9 | 网关响应可跳过验签、JSON 重复 key 验签绕过、迟到支付误退、退款补偿缺失、notify 阻塞事件循环、CLI 重复扣款、沙箱真实交付、多进程假设失效、奖励重复投递 |
| Medium | 18 | `seller_id` 跳过、开放重定向、退款金额核对、离线退款记账、解绑不关单、前端无限轮询、配置缓存、XSS/iframe、限流、对账与编码缺口等 |
| Low | 10 | `out_trade_no` 跨环境碰撞、CLI 覆盖、tab 跳转、BroadcastChannel 校验、CORS、状态机约束、文档不一致等 |

---

## 一、Critical

### C1. 退款与履约之间没有互斥：可能“Steam 已扣款发货 + 支付宝已全额退款”

**位置**

- [payment_lifecycle.py](file:///E:/projects2/SteamNest/backend/app/payment_lifecycle.py#L202)（校验）
- [payment_lifecycle.py](file:///E:/projects2/SteamNest/backend/app/payment_lifecycle.py#L228-L269)（调用支付宝退款，网络耗时）
- [payment_lifecycle.py](file:///E:/projects2/SteamNest/backend/app/payment_lifecycle.py#L271-L287)（无条件写 `refunded` 并按内存对象覆盖状态）
- [game_orders.py](file:///E:/projects2/SteamNest/backend/app/game_orders.py#L690-L777)（Steam 扣款成功后写 `gifted`）
- [award_orders.py](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L1275-L1324)（奖励交付成功后写 `delivered/partially_delivered`）
- 调用入口：[admin_console.py](file:///E:/projects2/SteamNest/backend/app/routers/admin_console.py#L192-L199)、[game_cli.py](file:///E:/projects2/SteamNest/backend/app/game_cli.py#L165-L178)

**问题**

`refund_order()` 先执行 `_validate_refundable()`，随后进行最长 15 秒的支付宝退款网络调用，**期间没有行锁、没有状态占位、没有重新校验**。退款成功后直接用请求开始时加载的 ORM 对象把 `order.status` 写成 `refunded`。

**可复现场景**

1. 游戏订单处于 `paid`、`purchase_status=none`，服务端 60 秒补偿循环或用户点击“重试赠送”开始自动采购。
2. 运维同时通过管理端 API 或 `python -m app.game_cli refund <id>` 发起退款。
3. 退款校验时 `purchase_status=none`，通过；支付宝退款请求在途。
4. 履约线程原子领取 `purchasing`，Steam 钱包扣款成功，订单写成 `gifted`。
5. 退款返回 `fund_change=Y`，`refund_order()` 用内存中的旧对象写 `status=refunded` 并提交，**覆盖 `gifted`**。
6. 结果：用户拿到游戏，同时收到全额退款；本地订单显示“已退款”，`purchase_status` 仍是 `purchased`，账实不符。

奖励订单同样成立：退款校验时订单为 `paid`，异步交付线程随后完成 `AddReaction` 并写 `delivered`，退款返回后覆盖为 `refunded`。`_validate_refundable()` 只拦截 `delivered`，但拦截发生在网络调用之前。

**修复建议**

1. 引入 `refunding` 中间态，并用**条件 UPDATE 原子领取退款权**：
   `UPDATE ... SET status='refunding' WHERE id=? AND status='paid' AND purchase_status NOT IN ('purchasing','purchased','unconfirmed')`，`rowcount != 1` 直接拒绝。
2. 履约领取（[game_orders.py](file:///E:/projects2/SteamNest/backend/app/game_orders.py#L643-L675)、[award_orders.py](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L1080-L1104)）必须显式排除 `refunding`，并在 Steam 扣款前再次读取订单状态。
3. 退款网络调用返回后 `db.refresh(order)` 重新校验：若已 `gifted/delivered`，不得覆盖状态，应转人工核对，绝不能直接写 `refunded`。
4. 管理端、CLI、自动退款统一走同一把“订单级”数据库租约（SQLite 可用 `UPDATE ... WHERE status=...`，Postgres 用 `SELECT ... FOR UPDATE` / advisory lock）。

---

### C2. `mark_paid` 与 `cancel_order` / `expire_pending_orders` 的丢失更新：已付款订单可能被静默取消

**位置**

- [game_orders.py](file:///E:/projects2/SteamNest/backend/app/game_orders.py#L1512-L1547)（`mark_paid` 读状态后直接赋值提交）
- [game_orders.py](file:///E:/projects2/SteamNest/backend/app/game_orders.py#L1701-L1712)（用户取消）
- [game_orders.py](file:///E:/projects2/SteamNest/backend/app/game_orders.py#L1729-L1751)（超时取消）
- [game_orders.py](file:///E:/projects2/SteamNest/backend/app/game_orders.py#L1764-L1782)（解绑取消）
- [award_orders.py](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L1352-L1390)（奖励 `mark_paid`）
- [award_orders.py](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L1625-L1648)（奖励超时取消）
- [payments.py](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L200-L224)（notify/return/sync 共用的确认入口）

**问题**

所有状态迁移都是“先 SELECT 判断、再无条件 UPDATE”。SQLite WAL 只保证单写者，不防止基于旧快照的覆盖写；`expire_pending_orders()` 和 `cancel_order()` 不检查当前数据库状态是否已被改为 `paid`。`SessionLocal(expire_on_commit=False)`（[database.py](file:///E:/projects2/SteamNest/backend/app/database.py#L29)）进一步保留了请求内的旧对象。

**可复现场景 A（最严重）**

1. 订单在 14:59:59 到期，维护循环 `expire_pending_orders()` 读到 `pending_payment`。
2. 同时支付宝 notify 到达，`mark_paid()` 读到 `pending_payment`，写入 `paid` 并提交，向支付宝返回 `success`。
3. 维护循环随后提交 `cancelled`，覆盖 `paid`。
4. 用户已付款，但本地订单被取消，**没有任何退款触发**（notify 已成功返回，支付宝不再重试）。

**可复现场景 B**

用户点击取消的同时支付成功通知到达：`cancel_order()` 把 `paid` 覆盖成 `cancelled`，同样不退款。

**奖励订单**

`award_orders.mark_paid()` 使用 `order:{id}` 锁（[award_orders.py](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L1364)），而 `expire_pending_orders()` 使用 `user:{user_id}` 或 `award:expire_all` 锁（[award_orders.py](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L1628)），**锁键不同，进程内也不互斥**；多进程下更无保护。

**修复建议**

1. 所有状态迁移改为条件更新并检查 `rowcount`：
   - `UPDATE ... SET status='paid' WHERE id=? AND status='pending_payment' AND expires_at > now`
   - `UPDATE ... SET status='cancelled' WHERE id=? AND status='pending_payment'`
2. 取消/过期失败（`rowcount=0`）时必须重新读取订单：若已 `paid`，转迟到支付处理或直接履约，不能报告“已取消”。
3. 增加 `version` 乐观锁列或数据库状态机约束；状态字符串目前没有 CHECK 约束。
4. 单进程内也应统一订单级锁键，不要混用 `user:*` 与 `order:*`。

---

## 二、High

### H1. 支付宝网关同步响应“没有 sign 也接受”，且请求会跟随重定向

**位置**

- [alipay_service.py](file:///E:/projects2/SteamNest/backend/app/alipay_service.py#L517-L524)：`if sign and not verify...`，无 `sign` 直接放行
- [alipay_service.py](file:///E:/projects2/SteamNest/backend/app/alipay_service.py#L441-L456)：`verify_gateway_response`
- [http_client.py](file:///E:/projects2/SteamNest/backend/app/framework/http_client.py#L380) / [L410-L425](file:///E:/projects2/SteamNest/backend/app/framework/http_client.py#L410-L425)：`follow_redirects=True`，跨主机会自动跳转
- [config.py](file:///E:/projects2/SteamNest/backend/app/config.py#L139-L142)：`ALIPAY_GATEWAY_URL` 可被配置成任意地址/协议

**问题**

支付宝同步 JSON 响应（`alipay.trade.query` / `close` / `refund` / `refund.query`）正常情况下都带 `sign`。当前实现把“缺少签名”当作合法响应，等于在 TLS 或 DNS 被突破、网关地址误配为 `http://`、代理返回伪造响应时，接受任意 `TRADE_SUCCESS`、`fund_change=Y`、`REFUND_SUCCESS`。

**攻击/故障场景**

- 网关地址被误配为 HTTP 或内网代理，中间人返回：
  `{"alipay_trade_query_response":{"code":"10000","trade_status":"TRADE_SUCCESS","out_trade_no":"SNG123T...","total_amount":"81.00"}}`
  无 `sign`，代码接受 → `sync`/`return` 把未付款订单标记为已支付并触发履约。
- 退款查询返回伪造 `REFUND_SUCCESS`，管理员/自动退款把未到账的退款标记为成功。

**修复建议**

1. `_post_gateway_json()` 必须要求 `sign` 存在且验签成功，否则抛 `alipay_invalid_signature`；不允许“无签名兼容”。
2. 网关请求使用 `follow_redirects=False`，并校验最终 URL 的 scheme 必须为 `https`、host 属于支付宝官方域名白名单。
3. 生产配置启动时强制校验 `ALIPAY_GATEWAY_URL` 为 `https://openapi.alipay.com/gateway.do`（或明确允许的沙箱域名）。

---

### H2. 网关响应验签与 JSON 解析不是同一对象：重复 key / 字符串内字段名可绕过

**位置**

- [alipay_service.py](file:///E:/projects2/SteamNest/backend/app/alipay_service.py#L352-L388)：`extract_json_object_raw()` 用字符串 `find` 找第一个 `"key"` 和第一个 `{`
- [alipay_service.py](file:///E:/projects2/SteamNest/backend/app/alipay_service.py#L508-L523)：`json.loads(raw_text)` 与原始子串验签分别进行

**问题**

`json.loads()` 对重复 key 取**最后一个**值，而 `extract_json_object_raw()` 验签的是**第一个**同名字段；字段名出现在字符串值中也会被误定位。若攻击者能注入响应（配合 H1 的传输面），可以构造“第一个对象是合法签名内容、最后一个对象是伪造业务数据”的响应，验签通过但业务使用伪造数据。

**修复建议**

1. 使用 `json.loads(..., object_pairs_hook=...)` 拒绝重复 key。
2. 先定位并校验签名，再用同一个解析结果；不要用字符串扫描方式定位 JSON 子对象。
3. 对 `sign` 做类型/长度校验，拒绝空字符串。

---

### H3. 迟到支付判定基于“通知到达时间”，且 `time_expire` 反而把支付宝截止时间延后，导致按时付款被自动退款

**位置**

- [alipay_service.py](file:///E:/projects2/SteamNest/backend/app/alipay_service.py#L208-L217)：`format_time_expire()` 至少取 `now + 60s`
- [game_orders.py](file:///E:/projects2/SteamNest/backend/app/game_orders.py#L1531-L1538)：`mark_paid` 用 `utc_now()` 判断过期
- [award_orders.py](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L1368-L1376)：同上
- [payments.py](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L283-L293)：checkout 时才检查本地过期
- [payments.py](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L459-L493) / [L771-L788](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L771-L788)：确认/迟到退款

**问题**

1. `format_time_expire()` 在订单只剩 10 秒时会把支付宝 `time_expire` 设为 `now+60s`，**比本地 `expires_at` 更晚**，刻意制造了“支付宝允许付款、本地已过期”的窗口。
2. `mark_paid()` 用通知到达时间判断是否过期，而不是支付宝的 `gmt_payment` / 查询结果的 `send_pay_date`。支付宝通知延迟几十秒到数分钟很常见。
3. 结果是：用户在有效期内、甚至压线完成付款，只要通知晚于本地过期时间到达，订单会被标记 `cancelled` 并触发原路退款。用户看到“支付成功”后又被退款。

**修复建议**

1. 本地与支付宝超时严格对齐：`time_expire = order.expires_at`；若担心压线，应在**创建订单时**延长 `expires_at`，而不是只延长支付宝侧。
2. 解析并使用 `gmt_payment`（notify）或 `send_pay_date`（query），以实际支付时间判定是否超时。
3. 为“过期后短时间内付款”定义明确宽限策略（例如 5 分钟内仍履约），避免自动退款冲击正常转化；宽限期外的迟到支付再退款。

---

### H4. 已取消订单的 `sync` 直接短路，迟到支付可能永久滞留；退款失败没有持久化重试

**位置**

- [payments.py](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L434-L444)：`sync` 对 `cancelled` 直接返回 `TRADE_CLOSED`，**不查支付宝**
- [payment_lifecycle.py](file:///E:/projects2/SteamNest/backend/app/payment_lifecycle.py#L407-L444)：`refund_late_payment_for_expired_order()` 失败只记日志返回 `None`
- [payment_lifecycle.py](file:///E:/projects2/SteamNest/backend/app/payment_lifecycle.py#L271-L273)：`payment_reference` 只在退款成功后写入
- [payments.py](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L779-L788)：退款失败返回 `failure`，依赖支付宝重试

**失败场景**

- 订单被本地取消，用户随后在支付宝完成支付。
- 若 `ALIPAY_NOTIFY_URL` 未配置、通知丢失、或退款时支付宝网络/接口失败：
  - `sync` 对 `cancelled` 直接返回“订单已取消”，**不会发现这笔真实付款**；
  - 退款失败后没有本地 `refund_pending` 状态、没有重试队列、没有对账任务；
  - 若支付宝通知重试次数耗尽，资金滞留，只能人工发现。
- 退款失败时 `payment_reference` 未落库，后续排查缺少 `trade_no`。

**修复建议**

1. 新增 `refund_pending` / `refund_failed` 状态与退款任务表（订单号、`trade_no`、金额、重试次数、下次重试时间）。
2. 失败退款进入后台重试循环（指数退避），并接入告警。
3. `sync` 对 `cancelled` 订单也应先 `query_trade`：若 `paid=true`，走迟到退款；只有确认未支付才返回 `TRADE_CLOSED`。
4. 退款请求前先把 `trade_no`/`out_trade_no`/金额持久化，避免失败后信息丢失。

---

### H5. `/payments/alipay/notify` 是 `async def`，却在事件循环中执行同步数据库和最长 15 秒的支付宝网络调用

**位置**

- [payments.py](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L722-L727)：`async def alipay_notify`
- [payments.py](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L749-L794)：同步 `_confirm_order_paid`、`refund_late_payment_for_expired_order`
- [award_orders.py](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L1392-L1399)：关闭异步交付时，`mark_paid` 会同步执行完整 Steam 交付

**问题**

异步通知是支付宝资金确认的主通道。当前实现会在 FastAPI 事件循环里执行：

- SQLAlchemy/SQLite 同步 I/O；
- `alipay.trade.query` / `alipay.trade.refund`（`ALIPAY_TIMEOUT_SECONDS=15`）；
- 若 `STEAM_AWARD_ASYNC_DELIVERY=false`，甚至同步执行多次 `AddReaction`。

单个慢通知即可阻塞整个事件循环，导致健康检查、其他支付回调、页面接口全部超时；高峰期可能级联失败。

**修复建议**

- 将 notify 改为普通 `def`（FastAPI 自动放入线程池），或显式 `await run_in_threadpool(...)`。
- 回调内只做验签、金额校验、原子状态迁移；退款/履约全部投递后台任务。
- 支付宝通知应答应尽快返回，避免其重试。

---

### H6. CLI `reset-purchase` / `clear-unconfirmed` 非原子，可在扣款进行中把 `purchasing` 覆盖为 `failed`，导致重复扣款

**位置**

- [game_cli.py](file:///E:/projects2/SteamNest/backend/app/game_cli.py#L94-L121)：读取订单后直接赋值 `purchase_status=failed` 并提交
- [game_cli.py](file:///E:/projects2/SteamNest/backend/app/game_cli.py#L124-L153)：允许重置 `purchased`
- [game_orders.py](file:///E:/projects2/SteamNest/backend/app/game_orders.py#L643-L675)：履约侧用条件 UPDATE 领取 `purchasing`

**失败场景**

1. 运维执行 `clear-unconfirmed <id>` 或 `reset-purchase <id>`，CLI 读到 `purchase_status=unconfirmed/failed`。
2. 与此同时，API 的补偿循环领取该订单，把 `purchase_status` 原子改为 `purchasing`，向 Steam 发起扣款。
3. CLI 提交 `purchase_status=failed`，覆盖 `purchasing`。
4. 下一轮补偿循环看到 `failed`，再次领取并扣款 → **同一订单重复扣 Steam 钱包**。

`reset-purchase` 还允许把 `purchased` 重置为 `failed`，本身就会明确允许二次扣款。

**修复建议**

1. CLI 重置改为条件 UPDATE：`WHERE id=? AND purchase_status IN (...)` 并检查 `rowcount`。
2. 禁止重置 `purchased`；只允许 `failed`/`dry_run`，`unconfirmed` 必须走“人工确认未扣款”的独立命令并记录审计。
3. 与履约侧共享数据库租约；重置前确认没有 `purchasing` 订单。
4. 增加操作审计日志（谁、何时、原状态、凭据）。

---

### H7. 沙箱模式默认开启且没有“禁止真实交付”护栏

**位置**

- [config.py](file:///E:/projects2/SteamNest/backend/app/config.py#L129-L134)：交付开关默认 `true`
- [config.py](file:///E:/projects2/SteamNest/backend/app/config.py#L179-L184)：`ALIPAY_IS_SANDBOX` 默认由沙箱网关推断为 `true`
- [.env.example](file:///E:/projects2/SteamNest/.env.example#L56-L59)：模板虽关闭交付，但代码默认值相反

**问题**

如果部署时只配置了沙箱 `ALIPAY_APP_ID`/私钥/公钥与真实 Steam 服务账号，却忘记关闭交付或切换正式网关：

- 沙箱付款会验签成功并标记订单已支付；
- `is_alipay_enabled()` 不区分沙箱；
- 订单会真实调用 Steam 钱包扣款/赠送，形成“用沙箱支付换真实商品”。

**修复建议**

1. 启动时若 `ALIPAY_IS_SANDBOX=true` 且 `STEAM_GAME_DELIVERY_ENABLED`/`STEAM_AWARD_DELIVERY_ENABLED=true`，直接拒绝启动或强制关闭交付并告警。
2. `/payments/alipay/checkout` 在沙箱模式下返回明确提示，禁止真实交付。
3. 生产部署校验 `ALIPAY_GATEWAY_URL`、`ALIPAY_IS_SANDBOX=false`、`ALIPAY_NOTIFY_URL` 非空。

---

### H8. 多进程/多实例部署假设全面失效：余额预扣、日限额、锁、补偿都可能重复

**位置**

- [game_orders.py](file:///E:/projects2/SteamNest/backend/app/game_orders.py#L64-L76)：`threading.Lock`、`_last_purchase_at`、购物车锁
- [game_orders.py](file:///E:/projects2/SteamNest/backend/app/game_orders.py#L1168-L1172)：下单余额校验在进程内锁中
- [game_orders.py](file:///E:/projects2/SteamNest/backend/app/game_orders.py#L332-L359)：`reserved_cents` 是“先 SUM 再下单”
- [game_orders.py](file:///E:/projects2/SteamNest/backend/app/game_orders.py#L622-L629)：日限额先查后扣
- [award_orders.py](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L93-L94) / [L800](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L800)：奖励点数预占也是进程内 `StripedLock`
- [database.py](file:///E:/projects2/SteamNest/backend/app/database.py#L18-L29)：SQLite + WAL，无行锁

**问题**

代码注释已承认“SQLite 单进程部署下足够”，但生产环境一旦使用多个 uvicorn worker、多个容器或滚动发布：

- 两个 worker 可同时为同一服务账号创建订单，各自看到相同可用余额，造成**超额预扣/超卖**；
- 日限额可被突破；
- 同一用户的奖励订单可能并发创建两份（`_has_incomplete_order` 先查后写）；
- 购物车试算与扣款互斥失效。

**修复建议**

1. 明确部署约束：如坚持单进程，启动时检测 worker 数并拒绝多进程；否则迁移 Postgres + 行锁/`SERIALIZABLE` 或 Redis 分布式锁。
2. 余额预扣改为数据库原子操作（余额账户表 + `UPDATE ... WHERE available >= ?`）。
3. 奖励点数预占增加数据库唯一约束（同一用户只允许一个未完成订单）或 `SELECT FOR UPDATE`。

---

### H9. 奖励交付的“超时抢占”可能在原交付仍在执行时重复 `AddReaction`

**位置**

- [award_orders.py](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L1073-L1077)：`_is_stale_delivering()` 以 `updated_at` 超过 300 秒判定僵死
- [award_orders.py](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L1080-L1104)：条件 UPDATE 抢占 `delivering`
- [award_orders.py](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L1144-L1171)：允许重新领取僵死 `delivering`
- [award_orders.py](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L1236-L1260)：外部交付期间不更新心跳

**问题**

交付期间没有周期性刷新 `updated_at`。单次交付最坏耗时为：每项最多 4 次尝试 × `STEAM_AWARD_REQUEST_TIMEOUT_SECONDS=30s`，再叠加 `_confirm_reactions` 的 3 次查询；订单项较多时很容易超过 300 秒。第二个 worker 会把仍在运行的订单判为僵死并重新领取，导致同一批奖励被重复赠送、点数重复消耗。

**修复建议**

1. 交付过程中定期写心跳（例如每 30 秒 `UPDATE updated_at`）。
2. 引入 `delivery_lease_token`，领取和写回都校验 token，防止旧执行者覆盖新结果。
3. 按订单项做原子领取/幂等（`AddReaction` 前查询已获得奖励），并加大僵死阈值或可配置。

---

## 三、Medium

### M1. `seller_id` 校验在默认配置下被静默跳过

- 位置：[payments.py](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L745-L747)；[config.py](file:///E:/projects2/SteamNest/backend/app/config.py#L138)；[.env.example](file:///E:/projects2/SteamNest/.env.example#L42)
- 问题：`if client.settings.seller_id and ...`，默认 `ALIPAY_SELLER_ID` 为空，生产漏配时完全不校验收款方。
- 建议：正式环境（`ALIPAY_IS_SANDBOX=false`）强制要求 `ALIPAY_SELLER_ID`；缺失时启动失败或拒绝支付。同步回跳也可补充 `seller_id` 校验。

### M2. `_is_allowed_origin` 在生产环境仍允许任意 localhost origin

- 位置：[payments.py](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L92-L112)（`_is_allowed_origin`）、[L115-L120](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L115-L120)（`_resolve_return_url`）、[L73-L89](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L73-L89)（`_resolve_quit_url`）、[L123-L134](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L123-L134)（`_resolve_frontend_base`）
- 问题：`host in {"127.0.0.1","localhost"}` 无条件放行。攻击者可让 `return_url` / `quit_url` 指到自己机器上的任意端口；付款后支付宝会把带签名的查询参数跳到本地服务，可能触发本地管理面板/开发服务的 GET 副作用。`X-Forwarded-Host` 也未受 `TRUST_PROXY_HEADERS` 控制。
- 建议：仅 `ALIPAY_IS_SANDBOX` 或显式 `DEBUG` 时允许 localhost；生产只允许配置的 HTTPS origin；读取转发头前校验 `TRUST_PROXY_HEADERS`。

### M3. 退款金额未核对，部分退款可能被记为全额退款

- 位置：[payment_lifecycle.py](file:///E:/projects2/SteamNest/backend/app/payment_lifecycle.py#L247-L269) / [L274-L275](file:///E:/projects2/SteamNest/backend/app/payment_lifecycle.py#L274-L275)
- 问题：`refund_fee` / `query_res.refund_amount` 只用来覆盖 `actual_refunded_cents`，未验证等于请求金额；即使支付宝只退了部分金额，订单仍写 `refunded_cents` 并进入 `refunded` 终态。
- 建议：`refund_fee_cents != amount_cents` 时进入人工核对/`refund_partial` 状态，不得标记全额退款；同时校验 `out_trade_no`/`trade_no` 与本地订单一致。

### M4. `offline=true` 可在未付款/已取消订单上凭“强制”记一笔退款

- 位置：[payment_lifecycle.py](file:///E:/projects2/SteamNest/backend/app/payment_lifecycle.py#L131-L136) / [L228-L274](file:///E:/projects2/SteamNest/backend/app/payment_lifecycle.py#L228-L274)；[admin_console.py](file:///E:/projects2/SteamNest/backend/app/routers/admin_console.py#L192-L199)
- 问题：`force=true` 允许对 `cancelled` 订单退款；`offline=true` 跳过支付宝，直接写入 `refunded_cents=price_cents`。对“从未支付”的取消订单可生成虚假退款流水。
- 建议：离线退款要求存在 `paid_at`/`payment_reference`，或显式区分“退款”与“坏账核销”；记录操作员与凭证。

### M5. 解绑 Steam 时取消待支付订单，但不关闭支付宝交易

- 位置：[game_orders.py](file:///E:/projects2/SteamNest/backend/app/game_orders.py#L1764-L1792)；[award_orders.py](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L1594-L1622)；调用方 [steam_binding.py](file:///E:/projects2/SteamNest/backend/app/routers/steam_binding.py#L238-L240)
- 问题：与取消/超时路径不同，解绑路径没有调用 `close_alipay_trade_best_effort`，用户仍可能在已打开的收银台完成付款，增加迟到支付与退款概率。
- 建议：解绑取消后同样尽力 `alipay.trade.close`，或把关闭操作投递后台任务。

### M6. 前端轮询不会在终态/过期后停止

- 位置：[alipayPayment.ts](file:///E:/projects2/SteamNestFrontEnd/src/stores/alipayPayment.ts#L219-L223)（`shouldContinue` 只看 `isOpen/paid/activeRequest`）、[L362-L418](file:///E:/projects2/SteamNestFrontEnd/src/stores/alipayPayment.ts#L362-L418)（只看 `result.paid`）
- 问题：订单已 `refunded`/`cancelled` 或已过期时，`sync` 返回 `paid=false`，前端仍每 2.5 秒查单，可能无限轮询；弹窗倒计时显示“支付已超时”但既不关闭也不停止请求。
- 建议：
  1. `shouldContinue` 增加 `expires_at` 判断，过期即停止并提示；
  2. 根据 `result.order_status` 识别 `refunded/cancelled` 终态，停止轮询并展示原因；
  3. 过期时后端 `sync` 应触发本地过期/关单，避免前端反复查询支付宝。

### M7. `/payments/config` 在 SPA 内永久缓存

- 位置：[payments.ts](file:///E:/projects2/SteamNestFrontEnd/src/api/payments.ts#L46-L64)
- 问题：`cachedConfig` 无 TTL，`force` 参数从未被业务调用。部署切换 `ALIPAY_PC_MODE`、关闭 WAP、关闭支付宝后，长时间打开的页面会继续按旧模式发起支付。
- 建议：增加短 TTL（如 60 秒）或在支付失败时强制刷新一次。

### M8. 前端无条件信任 URL 中的 `payment=success`

- 位置：[AccountCenterPage.ts](file:///E:/projects2/SteamNestFrontEnd/src/components/account/AccountCenterPage/AccountCenterPage.ts#L102-L134)
- 问题：用户手工访问 `/account?payment=success&order_id=123` 会看到“支付成功”提示并向其他标签页广播；虽然服务端 `sync` 会复核，但提示本身可被用于社工/误导。
- 建议：成功提示前以 `syncAlipayOrder` 或订单状态为准，URL 只作为触发信号；至少校验 `order_id` 属于当前用户。

### M9. `window.open(..., 'noopener,noreferrer')` 返回 `null` 导致误判“弹窗被拦截”

- 位置：[alipayPayment.ts](file:///E:/projects2/SteamNestFrontEnd/src/stores/alipayPayment.ts#L181-L184) / [L339-L359](file:///E:/projects2/SteamNestFrontEnd/src/stores/alipayPayment.ts#L339-L359)
- 问题：带 `noopener` 时 `window.open` 规范返回 `null`，即使新标签页已成功打开，也会进入 `popupBlocked=true` 分支。
- 建议：该兜底分支不要用返回值判断；改为记录“已尝试打开”，或使用预先打开的空标签页（主路径已有）。

### M10. 将后端 `form_html` 直接写入 `innerHTML`

- 位置：[alipayPayment.ts](file:///E:/projects2/SteamNestFrontEnd/src/stores/alipayPayment.ts#L108-L126) / [L185-L196](file:///E:/projects2/SteamNestFrontEnd/src/stores/alipayPayment.ts#L185-L196)
- 问题：当前 `build_auto_submit_form()` 已对 key/value 做 HTML 转义（[alipay_service.py](file:///E:/projects2/SteamNest/backend/app/alipay_service.py#L220-L236)），风险可控；但前端把服务端 HTML 当作可信内容注入，属于不必要的攻击面。若后端被攻破或未来加入用户可控字段，会直接变成 XSS。
- 建议：优先只用 `pay_url`；必须使用表单时，在独立空白页/沙箱 iframe 中渲染，或由后端返回结构化参数由前端构造表单。

### M11. iframe 沙箱与尺寸存在兼容/裁剪风险

- 位置：[AlipayCheckoutDialog.vue](file:///E:/projects2/SteamNestFrontEnd/src/components/payments/AlipayCheckoutDialog/AlipayCheckoutDialog.vue#L80-L90)；[AlipayCheckoutDialog.css](file:///E:/projects2/SteamNestFrontEnd/src/components/payments/AlipayCheckoutDialog/AlipayCheckoutDialog.css#L81-L113)
- 问题：
  - `sandbox="allow-scripts allow-forms allow-same-origin"` 对跨域支付宝页面本身可接受（无法访问父页面），但 `allow-same-origin` + `allow-scripts` 是高风险组合，未来若嵌入同源内容会失去隔离；建议评估是否必须。
  - iframe 固定 `220×220`、`scrolling="no"`，支付宝官方页面可能包含顶栏/提示，二维码存在被裁剪风险；跨域无法读取内容高度，无法自适应。
- 建议：在真实沙箱/正式环境验证 220×220 的展示；必要时使用官方推荐的 `qr_pay_mode` 尺寸或改为新标签页主路径；补充 `allow-popups` 前评估需求。

### M12. 公共支付接口无速率限制

- 位置：[payments.py](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L259-L380)（checkout）、[L383-L524](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L383-L524)（sync）、[L527-L709](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L527-L709)（return）、[L722-L794](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L722-L794)（notify）；[alipayPayment.ts](file:///E:/projects2/SteamNestFrontEnd/src/stores/alipayPayment.ts#L219-L223)
- 问题：已登录用户可高频调用 `sync`（前端本身 2.5 秒一次），每次都会同步请求支付宝，消耗网关配额；`notify` 未限制请求体大小，可被匿名大包消耗内存/CPU。
- 建议：按用户/IP 限流；`sync` 加最小间隔/合并；`notify` 限制 body 大小并只解析已知字段。

### M13. `GET /steam/orders` 与后台维护会同步串行关闭支付宝交易

- 位置：[game_orders.py](file:///E:/projects2/SteamNest/backend/app/game_orders.py#L1756-L1760)；[award_orders.py](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L1652-L1658)；[game_orders.py](file:///E:/projects2/SteamNest/backend/app/game_orders.py#L272-L283)；[maintenance.py](file:///E:/projects2/SteamNest/backend/app/maintenance.py#L274-L309)
- 问题：`expire_pending_orders()` 在请求线程/维护线程中逐笔调用支付宝关闭接口（单笔最长 15 秒）。用户有大量过期订单时，`GET /orders` 会长时间占用线程；维护循环也可能被拖慢。
- 建议：关单改为后台任务队列，不阻塞订单查询；合并/批量处理并设置总预算。

### M14. 退款/对账/监控与生产运维缺口

- 位置：[payment_lifecycle.py](file:///E:/projects2/SteamNest/backend/app/payment_lifecycle.py#L339-L347)（仅日志）；[maintenance.py](file:///E:/projects2/SteamNest/backend/app/maintenance.py#L498-L536)（无对账任务）
- 问题：
  - 金额不一致、验签失败、退款失败只有日志，无指标/告警；
  - 设计文档中的 T+1 支付宝账单对账（[alipay-page-wap-payment-lifecycle.md](file:///E:/projects2/SteamNest/design/alipay-page-wap-payment-lifecycle.md#L224-L226)）未实现；
  - 退款失败、迟到支付、`fund_change=N` 无法自动收敛；
  - 没有退款/管理操作审计表。
- 建议：增加 notify/refund 成功率、失败原因、金额不一致计数指标与告警；实现每日账单下载比对；增加 `payment_audit_logs`。

### M15. `ALIPAY_NOTIFY_URL` 可为空且无生产启动校验

- 位置：[config.py](file:///E:/projects2/SteamNest/backend/app/config.py#L156)；[.env.example](file:///E:/projects2/SteamNest/.env.example#L50)
- 问题：异步通知是资金权威通道；未配置时只能依赖同步回跳与前端轮询，WAP/用户关闭页面等场景容易漏单。
- 建议：`STEAM_PAYMENT_MODE=alipay` 且非沙箱时强制要求 `ALIPAY_NOTIFY_URL` 为公网 HTTPS；启动时打印明确告警。

### M16. 奖励“部分交付”订单可被全额退款

- 位置：[payment_lifecycle.py](file:///E:/projects2/SteamNest/backend/app/payment_lifecycle.py#L155-L182)
- 问题：`_validate_refundable()` 只拒绝 `delivered`，允许对 `partially_delivered` 做全额退款；用户可能保留已送出的奖励并获得全额退款。
- 建议：按未送达项计算可退金额，或要求管理员显式 `force` 并记录原因；退款接口返回实际退款构成。

### M17. 通知编码与签名内容编码可能不一致

- 位置：[alipay_service.py](file:///E:/projects2/SteamNest/backend/app/alipay_service.py#L407-L423) / [L429-L439](file:///E:/projects2/SteamNest/backend/app/alipay_service.py#L429-L439)；[payments.py](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L712-L719)
- 问题：`verify_text()` 始终用 UTF-8 编码待验签串；若支付宝以 `gb18030`/GBK 发送包含中文的通知（如 subject/buyer 信息），签名验签可能失败，异步通知被永久拒绝。虽然请求参数带了 `charset=utf-8`，仍建议按回调 `charset` 处理。
- 建议：验签时按 `params["charset"]` 选择编码（RSA 验签的是原始字节）；补充 GBK 通知测试。

### M18. `refund_order()` 覆盖原始错误信息

- 位置：[payment_lifecycle.py](file:///E:/projects2/SteamNest/backend/app/payment_lifecycle.py#L286) / [L311](file:///E:/projects2/SteamNest/backend/app/payment_lifecycle.py#L311)
- 问题：退款时把 `order.error` 覆盖成退款原因，丢失原先的采购/交付失败原因，影响运维排查。
- 建议：新增 `refund_reason`（已有）并保留 `error`，或追加而非覆盖。

---

## 四、Low

### L1. `out_trade_no` 跨环境可能碰撞

[alipay_service.py](file:///E:/projects2/SteamNest/backend/app/alipay_service.py#L160-L167) 使用 `SN{G|A}{order_id}T{unix_ts}`。若 staging 与生产共用同一个支付宝 App，且订单 id 相同、创建时间落在同一秒，会生成相同 `out_trade_no`，可能互相干扰。建议加入部署前缀或随机后缀并落库。

### L2. 已退款订单的 `refund_reference="offline"` 若状态被人工重置，后续在线退款会使用非确定性退款号

[payment_lifecycle.py](file:///E:/projects2/SteamNest/backend/app/payment_lifecycle.py#L221-L223)。正常流程不会发生，但人工改库/重置后会破坏幂等语义。

### L3. `refund_order()` / CLI 不处理奖励订单的离线退款

[game_cli.py](file:///E:/projects2/SteamNest/backend/app/game_cli.py) 只支持游戏订单；奖励订单只能走管理端 API。建议补齐 CLI 或文档明确。

### L4. `sync` 对已支付订单硬编码 `trade_status="TRADE_SUCCESS"`

[payments.py](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L411-L419)。实际可能是 `TRADE_FINISHED`，仅影响展示。

### L5. `_build_frontend_redirect` 在无法解析订单时省略 `orders`，前端默认切到奖励 tab

[payments.py](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L137-L152)；[AccountCenterPage.ts](file:///E:/projects2/SteamNestFrontEnd/src/components/account/AccountCenterPage/AccountCenterPage.ts#L106)。游戏支付验签失败时可能把错误提示展示在奖励订单 tab。

### L6. `BroadcastChannel` 消息未校验 `payment`/`ts`，任意同源脚本可触发一次 sync

[alipayPayment.ts](file:///E:/projects2/SteamNestFrontEnd/src/stores/alipayPayment.ts#L236-L268)。服务端会复核，影响仅是请求放大；建议至少校验 `payment === 'success'` 与时间窗。

### L7. `fetchPaymentConfig` 失败时静默返回 `opened:false`

[alipayPayment.ts](file:///E:/projects2/SteamNestFrontEnd/src/stores/alipayPayment.ts#L525-L535)；[AccountCenterPage.ts](file:///E:/projects2/SteamNestFrontEnd/src/components/account/AccountCenterPage/AccountCenterPage.ts#L352-L355) 提示“请检查服务端支付宝沙箱配置”，与实际原因可能不符。

### L8. CORS 允许所有来源

[main.py](file:///E:/projects2/SteamNest/backend/app/main.py#L86-L91)。当前 Bearer Token 不依赖 Cookie，风险有限；建议收敛到前端域名，避免未来引入 Cookie 后变成 CSRF 面。

### L9. 订单状态是自由字符串，无数据库约束

[models.py](file:///E:/projects2/SteamNest/backend/app/models.py#L272-L278) / [L419-L425](file:///E:/projects2/SteamNest/backend/app/models.py#L419-L425)。任何代码路径都可写入任意状态；建议增加 CHECK 约束或集中状态机模块。

### L10. 文档与实现不一致

[alipay-page-wap-payment-lifecycle.md](file:///E:/projects2/SteamNest/design/alipay-page-wap-payment-lifecycle.md#L13-L16) 称 PC 默认 `embed`，但 [config.py](file:///E:/projects2/SteamNest/backend/app/config.py#L147) 与 [.env.example](file:///E:/projects2/SteamNest/.env.example#L48) 默认 `redirect`；文档称通知校验 `seller_id`，代码在未配置时跳过。建议更新文档或统一默认值。

---

## 五、测试与上线缺口

### 现有测试的实际覆盖

[test_alipay_payment.py](file:///E:/projects2/SteamNest/backend/tests/test_alipay_payment.py#L68-L497) 主要覆盖：

- 金额/订单号/退款号辅助函数；
- 页面支付与 WAP 请求签名；
- 回调参数签名、网关响应签名；
- `close/refund/refund.query` 的成功响应；
- checkout flow 路由；
- 一个自动退款生命周期的 happy path（使用内存 SQLite + FakeClient）。

路由级测试仅有 `test_payment_routes_registered`（[L194-L201](file:///E:/projects2/SteamNest/backend/tests/test_alipay_payment.py#L194-L201)）检查路径存在，**没有真正调用 notify/return/sync/admin refund**。

### 关键缺失

1. **没有 notify/return/sync 的端到端路由测试**：无 `app_id`、`seller_id`、金额不匹配、未知订单、重复通知、`TRADE_CLOSED`、迟到支付退款等场景。
2. **没有并发测试**：`mark_paid` 与 `expire/cancel` 并发、退款与履约并发、重复 notify 并发、CLI 与后台履约并发。现有测试使用内存 SQLite 单线程，无法暴露 C1/C2。
3. **没有验签失败路径**：`_post_gateway_json()` 无 `sign`、签名错误、重复 JSON key、字段名位于字符串中的情况。
4. **没有退款失败路径**：`fund_change=N` 且 query 未确认、query 网络失败、部分退款金额、重复退款、离线退款。
5. **没有编码测试**：GBK/GB18030 通知、包含中文的 subject/buyer 字段。
6. **没有开放重定向测试**：`return_origin`/`quit_url`/`X-Forwarded-Host` 的 localhost、协议、端口、用户信息变体。
7. **没有前端测试基础设施**：[package.json](file:///E:/projects2/SteamNestFrontEnd/package.json#L9-L18) 无 test 脚本，仓库内无 payment/alipay 的 spec/test 文件；`alipayPayment` store、弹窗、跨标签页广播、弹窗拦截、iframe 加载均未被验证。
8. **没有沙箱/正式环境烟雾测试脚本**：0.01 元真实订单、异步通知、退款、迟到支付的验收流程仅存在于设计文档清单。

### 建议补充的测试

- 后端：`pytest` + `httpx.AsyncClient`/`TestClient` 覆盖 notify/return/sync/admin refund；使用文件型 SQLite + WAL、多线程/多会话复现 C1/C2；`freezegun` 控制过期时间；构造签名/重复 key/GBK 回调。
- 前端：Vitest + Vue Test Utils 覆盖 store 状态机、轮询停止、弹窗拦截、跨标签事件；Playwright 覆盖 redirect/embed/WAP 三条真实链路。
- 运维：上线前执行真实沙箱全链路脚本，并验证 notify 在 Nginx 后可达、退款失败告警、账单对账。

---

## 六、建议的修复优先级

1. **立即修（上线阻断）**
   - **C1** 退款/履约互斥；
   - **C2** 支付确认/取消/过期条件更新；
   - **H1 / H2** 网关响应强制验签 + 禁用重定向 + 拒绝重复 key；
   - **H5** notify 移出事件循环。
2. **上线前必须修**
   - **H3** 迟到支付判定与超时对齐；
   - **H4** 退款失败持久化与重试；
   - **H6** CLI 条件更新/禁止 `purchased` 重置；
   - **H7** 沙箱交付护栏；
   - **H8** 明确单进程约束或迁移数据库锁；
   - **H9** 奖励交付心跳/租约。
3. **首批运营加固**
   - **M1** `seller_id`、**M2** 开放重定向、**M3** 退款金额核对、**M4** 离线退款凭证、**M5** 解绑关单、**M6** 前端轮询终态、**M14** 对账/告警。
4. **持续改进**
   - 限流、CORS 收敛、iframe/表单加固、状态机约束、测试体系。

---

## 七、值得肯定的实现

- `out_request_no` 按订单确定性生成，并配合 `fund_change=N → refund.query` 二次确认（[payment_lifecycle.py](file:///E:/projects2/SteamNest/backend/app/payment_lifecycle.py#L221-L269)），对 Alipay 侧重复退款有正确防护。
- 同步回跳不单独作为发货依据，必须服务端 `trade.query` 复核（[payments.py](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L610-L656)）。
- 通知同时校验 `sign`、`app_id`、`seller_id`（配置时）、金额与订单号（[payments.py](file:///E:/projects2/SteamNest/backend/app/routers/payments.py#L734-L763)）。
- `extract_json_object_raw()` + RSA2 原始响应验签方向正确（需修复 H1/H2 的边界）。
- 游戏购买使用条件 UPDATE + 部分唯一索引防重复扣款（[game_orders.py](file:///E:/projects2/SteamNest/backend/app/game_orders.py#L643-L675)）；奖励交付使用原子状态领取（[award_orders.py](file:///E:/projects2/SteamNest/backend/app/award_orders.py#L1080-L1104)）。
- iframe 未授予 `allow-top-navigation`，预开标签页清空 `opener`，具备基本防反向标签页劫持意识。
