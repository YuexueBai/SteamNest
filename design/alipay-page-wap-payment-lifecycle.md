# 支付宝官方收付款全链路设计（电脑网站支付 + 手机网站支付）

> 状态：已落地实现并完成高危安全加固（后端 + 前端 + 运维 CLI + Claude CLI 终审通过）。
> 仓库：`SteamNest`（FastAPI + SQLAlchemy + SQLite WAL + Pydantic v2）与 `SteamNestFrontEnd`（Vue 3 + Pinia）。
> 签约前提：已具备营业执照（个体户/企业）与 ICP 备案域名，在支付宝开放平台签约官方 **「电脑网站支付」**（`alipay.trade.page.pay`），推荐同时签约 **「手机网站支付」**（`alipay.trade.wap.pay`）。

---

## 0. 结论先行（架构决策）

1. **采用官方直连方案，零新增第三方支付 SDK 依赖。**
   项目已有基于 `cryptography`（RSA2 / SHA256WithRSA）与长连接 `http_gateway` 的签名/验签/查单/同步回跳/异步通知能力；本期直接在 `app/alipay_service.py` 补齐 `alipay.trade.page.pay`、`alipay.trade.wap.pay`、`alipay.trade.close`、`alipay.trade.refund`、`alipay.trade.fastpay.refund.query`，形成完整收付款闭环。
2. **完全移除当面付（`alipay.trade.precreate`），PC 端默认走官方前置嵌入式扫码（`ALIPAY_PC_MODE=embed`）贴合站点深色视觉，并保留整页跳转兜底。**
   - PC 浏览器（默认 `embed` 模式）→ 依然使用官方 **电脑网站支付** `alipay.trade.page.pay`（`product_code=FAST_INSTANT_TRADE_PAY`），由后端同时签发两份链接：
     - `embed_pay_url`：携带 `qr_pay_mode="4"` 与 `qrcode_width=220`（省略 `return_url` 避免同步页挤入小框），嵌入站点深色石墨灰 `<AlipayCheckoutDialog>` 内的 `220×220` 纯二维码卡片中，无多余蓝色顶栏、不跳离网站，前端轮询 `/sync` 丝滑闭环；
     - `pay_url`：标准全页收银台链接（携带 `return_url`），在弹窗底部提供「无法扫码？前往支付宝收银台支付」作为 Safari/无痕模式或账密登录用户的兜底入口；若设 `ALIPAY_PC_MODE=redirect` 则直接整页跳转；
   - 手机浏览器 / H5（且 `ALIPAY_WAP_ENABLED=true`）→ `alipay.trade.wap.pay`（`product_code=QUICK_WAP_WAY`），唤起手机支付宝 App 或 H5 收银台，并携带同源校验过的 `quit_url`。
3. **收款确认坚持「异步通知为主 + 服务端主动查单复核为兜底」，同步回跳绝不单独作为发货凭证。**
   `GET /payments/alipay/return` 在 RSA2 验签后仍强制调用服务端 `alipay.trade.query` 核实真实 `TRADE_SUCCESS` / `TRADE_FINISHED` 与实付金额，再执行幂等入账与后台履约。
4. **收付款闭环：关单防晚付 + Steam 涨价自动原路退款 + 晚到付款兜底退款 + 人工/管理端退款。**
   - 未支付订单取消/超时 → 尽力调用 `alipay.trade.close` 关闭支付宝侧待支付交易；
   - 游戏订单在自动采购前触发 `purchase_price_changed`（例如用户卡在 Steam 打折结束前下单，结账时恢复原价）且确认未扣服务账号 Steam 钱包 → 若 `ALIPAY_AUTO_REFUND_ON_PRICE_CHANGE=true`，自动调用 `alipay.trade.refund` 原路全额退款，订单进入 `refunded` 并立即释放 `reserved_cents` 预扣余额；
   - 订单已超时关闭后才收到支付宝付款成功通知 → 兜底自动原路退款，避免资金滞留；
   - 管理员接口 `POST /admin/orders/{order_type}/{order_id}/refund` 与运维命令 `python -m app.game_cli refund <order_id>` 均支持在线原路退款及 `--offline` 线下退款记账。

---

## 1. 业界完整方案调研与选型对比

在 Python/Web 电商与虚拟商品自动发货场景下，对接支付宝官方「电脑网站支付 + 手机网站支付 + 退款 + 对账」主要有四类成熟路线：

| 方案类型 | 代表项目 / 产品 | 技术栈与部署形态 | 适用场景 | 对 SteamNest 的适配结论 |
| --- | --- | --- | --- | --- |
| **1. 官方协议轻量直连（本项目方案）** | 自研 `alipay_service.py`（`cryptography` RSA2 + `http_gateway`） | 嵌入 FastAPI 进程，零额外依赖与中间件 | 单商户官方直连、已有验签基础设施、追求极致可控与审计清晰 | **最优（采用）**：项目已写完 RSA2 签名/响应原文验签/回调路由，补 4 个接口即闭环，无额外运维面 |
| **2. Python 社区封装库** | `python-alipay-sdk`（`fzlee/alipay`） | PyPI 第三方包直连支付宝 | 从零起步的 Python 小项目，不想自己写 RSA2 签名拼装 | **不必要**：核心验签已自研且单测完备；社区库遇支付宝网关细微变更时更新存在滞后风险 |
| **3. 支付宝官方 Python SDK** | `alipay-sdk-python` / `alipay-sdk-python-all` | 支付宝官方 PyPI 包（由 Java SDK 风格移植） | 需要覆盖几十个开放平台 OpenAPI（如直付通、花呗分期、芝麻信用）的企业项目 | **过重**：接口风格偏 Java 繁琐，且 SteamNest 只用到 6 个核心交易接口 |
| **4. 开源独立聚合支付网关** | **Jeepay（计全支付）**（Spring Boot + Vue）、IJPay（Java）、yansongda/pay（PHP） | 独立部署支付中台 + 管理后台 + MySQL + Redis + MQ | 多商户/服务商特约商户、同时聚合微信/支付宝/云闪付、需要独立分账/对账中台 | **过度设计**：引入 Jeepay 需为单商户站点额外部署一套 Java + MySQL 网关集群，得不偿失 |
| **5. 商业聚合支付 SaaS** | Ping++、拉卡拉/通联聚合、Stripe（跨境） | 第三方通道代收或托管收银台 | 无自签资质或需要多币种国际卡收单 | **不适用**：已有营业执照与备案域名，官方直连费率更低（通常 0.6%）、资金直接入自己支付宝账户、无二清合规风险 |

### 业界标准闭环共识（已在方案中落地或预留）

1. **三端分离与终端路由**：PC 走 `alipay.trade.page.pay`（`FAST_INSTANT_TRADE_PAY`），手机 H5 走 `alipay.trade.wap.pay`（`QUICK_WAP_WAY`），两者均通过 `time_expire`（北京时间绝对截止时间）与本地订单超时严格对齐；**切忌复用已签名参数仅替换 `method`**，因为 `method` 与 `product_code` 均参与签名。
2. **异步通知幂等 + 主动查单补偿**：`notify_url` 校验 `sign`、`app_id`、`seller_id`、`out_trade_no`、`total_amount`，幂等入账后必须返回纯文本 `success`；前端轮询/同步回跳/手动刷新触发 `alipay.trade.query` 补单。
3. **退款幂等与二次确认**：`alipay.trade.refund` 必传确定性 `out_request_no`（同一全额退款重试不换号，防重复退钱）；响应 `code=10000` 仅代表受理成功，必须确认 `fund_change=Y`，若为 `N`（例如幂等重试或异步入账）必须调用 `alipay.trade.fastpay.refund.query` 核实 `refund_status=REFUND_SUCCESS`。
4. **手续费与退款窗口**：支付宝标准交易退款有效期通常为 12 个月；按支付宝最新签约规则核对退款是否退回原交易手续费（通常不退或按协议执行）。
5. **T+1 财务对账（二期预留）**：待订单量上升后接入 `alipay.data.dataservice.bill.downloadurl.query`，每日定时下载前一日账单 CSV 与本地 `game_orders` / `award_orders` 流水比对，自动识别长款/短款/差错单。

---

## 2. 完整收付款链路架构

### 2.1 端到端链路总览

```mermaid
flowchart TD
    U["用户下单 (游戏赠送 / 社区荣誉)"] --> O["创建本地订单<br/>status=pending_payment<br/>锁定金额与 15 分钟预扣"]
    O --> C["POST /payments/alipay/checkout"]
    C -->|"PC 浏览器 (embed 默认)"| PC_EMBED["alipay.trade.page.pay<br/>qr_pay_mode=4 暗色弹窗内嵌纯码<br/>+ 底部收银台跳转兜底"]
    C -->|"PC 浏览器 (redirect 模式)"| PC["alipay.trade.page.pay<br/>FAST_INSTANT_TRADE_PAY<br/>整页跳转官方收银台"]
    C -->|"移动端 H5 (WAP 开启)"| WAP["alipay.trade.wap.pay<br/>QUICK_WAP_WAY + quit_url<br/>唤起手机支付宝 App"]

    PC_EMBED --> CASHIER["支付宝官方扫码 / 收银台 / App"]
    PC --> CASHIER
    WAP --> CASHIER

    CASHIER -->|"同步回跳 GET /payments/alipay/return"| RET["RSA2 验签 + 服务端 alipay.trade.query 复核<br/>重定向 /account?payment=success"]
    CASHIER -->|"异步通知 POST /payments/alipay/notify"| NOTIFY["RSA2 验签 + 金额/商户核对<br/>幂等落库 + 返回 success"]
    RET --> PAID["订单进入 paid<br/>后台触发 Steam 履约"]
    NOTIFY --> PAID

    O -->|"用户取消 / 15 分钟超时"| CANCEL["status=cancelled<br/>释放预扣 + alipay.trade.close 关单"]
    CANCEL -.->|"极端并发: 支付宝晚到 TRADE_SUCCESS"| LATE_REFUND["兜底自动 alipay.trade.refund<br/>status=refunded"]

    PAID -->|"Steam 采购/赠送成功"| DONE["status=gifted / delivered<br/>释放预扣余额"]
    PAID -->|"Steam 涨价中止 (purchase_price_changed)<br/>确认未扣 Steam 钱包"| AUTO_REFUND["自动 alipay.trade.refund<br/>status=refunded + 释放预扣"]
    PAID -->|"其它异常失败需人工介入"| ADMIN_REFUND["管理端 API / game_cli refund<br/>在线退款或 --offline 记账 + 释放预扣"]
```

### 2.2 支付与退款关键时序

```mermaid
sequenceDiagram
    participant Browser as 前端 (Vue / Pinia)
    participant API as SteamNest Backend
    participant Alipay as 支付宝网关
    participant Steam as Steam 结账 / 履约

    Browser->>API: POST /payments/alipay/checkout (channel=auto, return_origin, quit_url)
    API->>API: 校验 pending_payment / 未过期 / CNY / RSA2 签名
    API-->>Browser: { flow: "page"|"wap", pay_url, form_html, out_trade_no }
    Browser->>Alipay: window.location.assign(pay_url) 打开官方收银台

    Note over Browser,Alipay: 用户在支付宝收银台完成付款

    par 异步通知（资金权威通道）
        Alipay->>API: POST /payments/alipay/notify (TRADE_SUCCESS)
        API->>API: RSA2 验签 + 核对 app_id / seller_id / total_amount
        API->>API: 幂等 mark_paid + 后台派发履约
        API-->>Alipay: "success"
    and 同步回跳（用户页面跳转）
        Alipay->>Browser: 302 -> GET /payments/alipay/return?...
        Browser->>API: GET /payments/alipay/return
        API->>Alipay: alipay.trade.query 复核真实支付状态
        API-->>Browser: 302 -> /account?payment=success&orders=game&order_id=42
    end

    API->>Steam: AddItemsToCart -> inittransaction -> getfinalprice
    alt Steam 价格未上涨
        API->>Steam: finalizetransaction 直接赠送礼物
        Steam-->>API: 赠送成功
        API->>API: status=gifted, 释放 reserved_cents
    else Steam 打折已结束导致涨价 (purchase_price_changed)
        API->>API: 熔断中止，绝不调用 finalizetransaction
        API->>Alipay: alipay.trade.refund (out_request_no=RFG42T...)
        Alipay-->>API: code=10000, fund_change=Y
        API->>API: status=refunded, 释放 reserved_cents, 发布 game_order.refunded
    end
```

---

## 3. 状态机、幂等号与安全边界

### 3.1 订单状态机

- **游戏订单（`GameOrderStatus`）**：`pending_payment` → `paid` → `gifted`；取消/超时进入 `cancelled`；原路退款或人工退款记账经由互斥中间态 `refunding` → `refunded`。
- **社区荣誉订单（`AwardOrderStatus`）**：`pending_payment` → `paid` → `delivering`（持有独占 `delivery_lease_token` 与心跳续租）→ `delivered` / `partially_delivered` / `failed`；取消/超时进入 `cancelled`；退款经由 `refunding` → `refunded`（`TERMINAL_STATUSES` 包含 `refunded`，不占用服务账号点数）。

### 3.2 确定性幂等单号

| 单号 | 生成规则 | 说明 |
| --- | --- | --- |
| 商户订单号 `out_trade_no` | `SN{G\|A}{order_id}T{created_ts}` | 同一订单重复拉起收银台复用同一订单号，避免支付宝侧重复建单 |
| 退款请求号 `out_request_no` | `RF{G\|A}{order_id}T{created_ts}` | 同一笔全额退款任意重试保持完全一致，支付宝严格幂等拦截重复退款 |

### 3.3 退款安全护栏（`app/payment_lifecycle.py`）

1. **已交付订单拒绝退款**：`gifted` / `delivered` 返回 `409 order_already_delivered`。
2. **防钱货两失**：游戏订单若 `purchase_status` 为 `purchasing` / `purchased` / `unconfirmed`（可能已扣服务账号 Steam 钱包），默认拒绝退款（`409 purchase_not_refundable`）；只有运维人工核对确认 Steam 未扣款后才允许传 `force=true`。
3. **`fund_change != Y` 二次复核**：`alipay.trade.refund` 返回 `code=10000` 但 `fund_change=N` 时，自动调用 `alipay.trade.fastpay.refund.query` 核实 `refund_status=REFUND_SUCCESS`，未确认到账绝不提前标记 `refunded`。
4. **开放重定向防护**：`return_origin` 与 `quit_url` 均强制通过 `_is_allowed_origin` 同源白名单校验（仅允许本地调试地址或 `ALIPAY_FRONTEND_URL` / `ALIPAY_RETURN_URL` 同源域名）。
5. **时间对齐与宽限**：`page.pay` / `wap.pay` 均传入与本地 `order.expires_at` 严格对齐的北京时间绝对超时 `time_expire`（不再人为延后）；入账确认以支付宝实际付款时间（`gmt_payment` / `send_pay_date`）配合 `ALIPAY_LATE_PAYMENT_GRACE_SECONDS`（默认 300s）宽限期判定，避免异步通知延迟造成按时付款被误退。
6. **退款原子占位与持久化重试**：在线退款在同一事务内原子写入 `status=refunding` 与 `refund_tasks`（`pending`），避免并发履约造成钱货两失，并在外部退款失败/超时/进程重启后由后台维护循环按指数退避自动收敛（含孤儿 `refunding` 订单自愈与近期取消订单主动查单对账）。
7. **沙箱禁真实交付护栏**：`ALIPAY_IS_SANDBOX=true` 时默认阻断真实 Steam 钱包扣款与点数发放，启动阶段直接拒绝“沙箱支付 + 开启真实交付”组合（除非显式设置 `STEAM_ALLOW_SANDBOX_REAL_DELIVERY=true`）。

---

## 4. 配置项、数据库字段与 API 契约

### 4.1 环境变量（`backend/app/config.py` & `.env.example`）

| 变量 | 默认值 | 正式环境建议 | 说明 |
| --- | --- | --- | --- |
| `STEAM_PAYMENT_MODE` | `alipay` | `alipay` | 启用支付宝模式 |
| `ALIPAY_GATEWAY_URL` | 沙箱网关 | `https://openapi.alipay.com/gateway.do` | 正式环境务必替换为官方正式网关 |
| `ALIPAY_IS_SANDBOX` | `true` | `false` | 关闭沙箱标记 |
| `ALIPAY_PC_MODE` | `redirect` | `redirect` | `redirect`（默认，新标签页打开官方收银台，原页保留深色等待弹窗同步结果）/ `embed`（弹窗内嵌 `qr_pay_mode=4` 纯二维码） |
| `ALIPAY_WAP_ENABLED` | `true` | 按签约情况 | 同时签了「手机网站支付」保持 `true`；仅签「电脑网站支付」设为 `false` |
| `ALIPAY_NOTIFY_URL` | 空 | `https://<备案域名>/payments/alipay/notify` | 支付宝服务器异步回调地址（必须公网 HTTPS 可达） |
| `ALIPAY_RETURN_URL` | 本地地址 | `https://<备案域名>/payments/alipay/return` | 支付完成后浏览器同步回跳后端地址 |
| `ALIPAY_FRONTEND_URL` | 本地地址 | `https://<备案域名>` | 同步回跳校验后重定向的前端域名 |
| `ALIPAY_AUTO_REFUND_ON_PRICE_CHANGE` | `true` | `true` | Steam 涨价中止自动采购时自动原路退款 |
| `ALIPAY_CLOSE_ON_CANCEL` | `true` | `true` | 本地取消/超时时尽力调用 `alipay.trade.close` 关单 |
| `STEAM_ALLOW_SANDBOX_REAL_DELIVERY` | `false` | `false` | 沙箱模式下是否显式允许真实 Steam 交付（默认禁止） |
| `ALIPAY_LATE_PAYMENT_GRACE_SECONDS` | `300` | `300` | 按支付宝实际付款时间判定的迟到宽限窗口（秒） |
| `ALIPAY_REFUND_RETRY_MAX_ATTEMPTS` | `10` | `10` | 退款失败持久化重试上限 |
| `ALIPAY_REFUND_RETRY_BASE_SECONDS` | `30` | `30` | 退款失败指数退避基数（秒） |
| `STEAM_AWARD_DELIVERY_HEARTBEAT_SECONDS` | `30` | `30` | 奖励交付租约心跳续期间隔（秒） |

### 4.2 数据库新增列与表（自动平滑迁移）

`game_orders` 与 `award_orders` 均新增以下 4 个可空列（SQLite 由 `ensure_schema_updates()` 自动 `ALTER TABLE` 补齐）：

- `refund_reference VARCHAR(128)`：退款请求号（支付宝 `out_request_no` 或 `"offline"`）
- `refunded_cents INTEGER`：实际退款金额（分）
- `refunded_at DATETIME`：退款完成时间（UTC）
- `refund_reason VARCHAR(256)`：退款原因

补充并发安全列、索引与持久化重试表：

- `award_orders.delivery_lease_token VARCHAR(64)`：奖励交付独占租约令牌
- `uq_award_orders_user_pending`：每用户最多一笔 `pending_payment` 社区奖励订单的部分唯一索引
- `refund_tasks` 表：持久化记录在线退款重试队列（`order_type`, `order_id`, `out_trade_no`, `out_request_no`, `payment_reference`, `amount_cents`, `status`, `attempts`, `next_retry_at`, `last_error`）

### 4.3 HTTP 接口清单

| 路径 | 方法 | 鉴权 | 说明 |
| --- | --- | --- | --- |
| `/payments/config` | `GET` | 公开 | 返回 `alipay_pc_mode`（`embed`/`redirect`）、`alipay_wap_enabled`、`alipay_sandbox`、交货开关 |
| `/payments/alipay/checkout` | `POST` | 用户 Bearer | 入参 `{ order_type, order_id, channel="auto", qr_width?, return_origin?, quit_url? }`；返回 `{ flow, pc_mode, pay_url, form_html, embed_pay_url, embed_form_html, out_trade_no, total_amount, ... }` |
| `/payments/alipay/return` | `GET` | RSA2 验签 | 同步回跳 + 服务端 `query_trade` 复核 + 重定向 `/account?payment=...` |
| `/payments/alipay/notify` | `POST` | RSA2 验签 | 支付宝异步通知；幂等入账（含晚到自动退款）；成功返回纯文本 `success` |
| `/payments/alipay/orders/{order_type}/{order_id}/sync` | `POST` | 用户 Bearer | 主动向支付宝查单并同步本地状态 |
| `/admin/orders/{order_type}/{order_id}/refund` | `POST` | 管理员 Bearer | 管理端人工发起在线退款或线下记账（`{ reason?, offline=false, force=false }`） |

---

## 5. 前端收银台交互链路（`SteamNestFrontEnd`）

1. 用户在商品页或账号中心点击支付 → 调用 `useAlipayPaymentStore().startCheckout({ orderType, orderId, ... })`。
2. 先读取 `/payments/config`：
   - **PC 端 `alipay_pc_mode === 'redirect'`（默认）**：点击支付时在同步调用栈内预开深色过渡新标签页（防浏览器弹窗拦截），拿到签名 `pay_url` 后清空 `opener` 并把新标签页切至支付宝官方收银台；**原页面始终留在原地并展示深色等待弹窗**，通过三路机制同步状态：① 新标签页回跳 `/account?payment=success` 时经 `BroadcastChannel` + `localStorage` 事件即时通知原页；② 用户切回原页时 `visibilitychange` / `focus` 立即触发 `/sync`；③ 后台 2.5 秒轮询兜底（并支持手动点「已完成付款，刷新状态」）。若浏览器仍拦截自动弹窗，弹窗内直接给出原生 `<a target="_blank">` 按钮，绝不原地替代。
   - **PC 端 `alipay_pc_mode === 'embed'`（可选）**：打开深色石墨灰 `<AlipayCheckoutDialog>`，通过受限 `sandbox="allow-scripts allow-forms allow-same-origin"` 的 `<iframe :src="embed_pay_url" />`（禁止顶层跳转）嵌入 `220×220` 官方 `qr_pay_mode=4` 纯二维码，同时提供底部新标签页收银台兜底链接。
   - **移动端 H5（`alipay_wap_enabled !== false`）**：当前页直接 `window.location.assign(pay_url)` 唤起手机支付宝 App，付完或取消后由 `return_url` / `quit_url` 回到站点。
3. 整页跳转模式支付完成后，支付宝回跳 `GET /payments/alipay/return` → 后端验签并查单后 302 到 `/account?payment=success&orders=game&order_id=42` → `AccountCenterPage` 读取并立即清理 URL query（防止刷新重复提示），展示结果 toast 并刷新订单列表。
4. 若订单触发退款（例如 Steam 涨价自动原路退款、超时晚付自动退款或人工退款），订单列表展示 `已退款` 状态胶囊，并在展开详情中展示退款时间、退款金额、退款单号与原因。

---

## 6. 正式上线检查清单与运维手册

### 6.1 支付宝开放平台签约与配置

- [ ] 使用营业执照注册企业/个体户支付宝账号并登录开放平台，创建网页/移动应用。
- [ ] 在应用能力列表中绑定并签约 **「电脑网站支付」**（必选，需填写已 ICP 备案域名）；如需手机端拉起支付宝 App，同时签约 **「手机网站支付」**（否则将 `.env` 中 `ALIPAY_WAP_ENABLED` 设为 `false`）。
- [ ] 配置应用接口加签方式为 **RSA2（公钥模式）**，本地生成 2048 位私钥写入 `ALIPAY_APP_PRIVATE_KEY`，上传应用公钥后拷贝 **「支付宝公钥」**（注意不是应用公钥！）写入 `ALIPAY_PUBLIC_KEY`。
- [ ] 在开放平台配置应用网关与授权回调域名为备案 HTTPS 域名，并验证 `https://<域名>/payments/alipay/notify` 能穿透 Nginx 正常转发至后端（现有 `nginx/conf.d/default.conf` 已匹配 `location ~ ^/(auth|steam|payments|admin|system|docs)(/|$)`）。
- [ ] 将 `.env` 切换为正式配置：`ALIPAY_GATEWAY_URL=https://openapi.alipay.com/gateway.do`、`ALIPAY_IS_SANDBOX=false`、`STEAM_GAME_DELIVERY_ENABLED=true`、`STEAM_AWARD_DELIVERY_ENABLED=true`。
- [ ] 用 0.01~1 元真实订单完成一轮端到端验收：下单 → 跳转支付宝付款 → 异步通知入账 → 同步回跳 `/account` → 履约/退款验证。

### 6.2 运维 CLI 常用命令

```bash
# 1. 查看所有已支付但未送出的游戏订单
python -m app.game_cli list-paid

# 2. 对未送出订单发起支付宝在线原路退款（自动释放预扣余额）
python -m app.game_cli refund 42 --reason "折扣结束无法履约"

# 3. 已在支付宝商户后台人工退款后，本地记账并释放预扣余额
python -m app.game_cli refund 42 --offline --reason "支付宝后台已手工退款"

# 4. 人工核对确认 Steam 钱包未扣款后，强制对 unconfirmed 订单退款
python -m app.game_cli refund 42 --force --reason "核对 Steam 未扣款，执行原路退款"

# 5. 人工核对确认未扣款后，将 unconfirmed 订单原子放回可重试状态（严禁对 purchased 执行 reset-purchase）
python -m app.game_cli clear-unconfirmed 42 --confirm-not-charged --reason "核对 Steam 钱包无扣款记录"
```

### 6.3 二期演进预留（T+1 自动对账）

后续日均订单量增长后，可在 `alipay_service.py` 扩展 `query_bill_download_url(bill_date)`（调用 `alipay.data.dataservice.bill.downloadurl.query`），由 `maintenance.py` 每日定时拉取前一日支付宝对账单 CSV，按 `out_trade_no` 与本地 `game_orders` / `award_orders` 的支付/退款流水交叉比对并输出差错告警。

---

## 7. 支付链路高危安全审查与加固完成记录（2026-12-07 ~ 2026-12-08）

> 审查与复审工具：Claude CLI（只读静态审查 + 复审 + 终审）
> 自动化验证：后端 `python -m unittest discover -s tests -p "test_*.py"` **121/121 全部通过**（含新增 `backend/tests/test_payment_hardening.py`）；前端 `vue-tsc --noEmit && vite build` 构建通过。
> 终审结论：**Critical（2 项）与 High（9 项）共 11 项高危问题全部 Pass，未引入新的 Critical/High 缺陷。**

| 编号 | 级别 | 风险主题 | 落地修复要点 | 涉及核心文件 | CLI 终审状态 |
| --- | --- | --- | --- | --- | --- |
| **C1** | Critical | 退款与履约并发竞态（钱货两失） | 引入 `refunding` 互斥中间态 + 条件 `UPDATE` 原子占位；游戏 `gifted` 写回校验 `status=paid AND purchase_status=purchasing`；奖励交付、`reconcile_order`、`retry_delivery` 全部改为条件 `UPDATE`/租约校验，退款占位时清空 `delivery_lease_token` | `domain_types.py`, `payment_lifecycle.py`, `game_orders.py`, `award_orders.py` | **Pass** |
| **C2** | Critical | `mark_paid` 与取消/超时丢失更新 | 游戏与奖励的 `mark_paid`、`cancel_order`、`expire_pending_orders`、`cancel_pending_orders_for_user` 全部改为 `WHERE status='pending_payment'` 条件 `UPDATE` 并校验 `rowcount`，统一订单级锁键 | `game_orders.py`, `award_orders.py` | **Pass** |
| **H1** | High | 网关同步响应缺少 `sign` 放行与跟随重定向 | `_post_gateway_json` 强制要求存在且通过 RSA2 验签，设置 `follow_redirects=False` 并拒绝 3xx；`validate_gateway_url` 强校验官方 HTTPS 白名单域名 | `alipay_service.py` | **Pass** |
| **H2** | High | 重复 JSON key / 字符串片段绕过响应验签 | 全量启用 `object_pairs_hook` 拒绝重复键；重写 `extract_json_object_raw` 为顶层 JSON 结构扫描器，验签原文与解析返回对象严格同源 | `alipay_service.py` | **Pass** |
| **H3** | High | 迟到支付误退与 `time_expire` 延后 | `format_time_expire` 严格对齐本地 `expires_at`；解析支付宝真实付款时间 `gmt_payment` / `send_pay_date`，配合 `ALIPAY_LATE_PAYMENT_GRACE_SECONDS` 宽限期判定 | `alipay_service.py`, `config.py`, `game_orders.py`, `award_orders.py`, `routers/payments.py` | **Pass** |
| **H4** | High | 取消订单 `sync` 短路与退款失败资金滞留 | 取消订单 `/sync` 不再短路，主动查单并自动退回晚到付款；新增 `refund_tasks` 表与 `refunding` 同事务原子落库，接入 `maintenance.py` 指数退避重试、孤儿 `refunding` 自愈及近期取消订单主动对账 | `models.py`, `payment_lifecycle.py`, `routers/payments.py`, `maintenance.py` | **Pass** |
| **H5** | High | `/payments/alipay/notify` 阻塞事件循环 | `alipay_notify` 改为同步 `def`（由线程池执行，原始请求体通过异步依赖读取）；奖励履约与晚到退款全部转交 `BackgroundTasks` 异步执行 | `routers/payments.py`, `award_orders.py` | **Pass** |
| **H6** | High | CLI 重置非原子且允许重置 `purchased` | `game_cli.py` 改为条件 `UPDATE`（严禁覆盖 `purchasing`）；`reset-purchase` 仅允许 `failed`/`dry_run`；`clear-unconfirmed` 必须显式 `--confirm-not-charged` 并记录操作人审计日志 | `game_cli.py` | **Pass** |
| **H7** | High | 沙箱模式缺少禁止真实交付护栏 | `is_delivery_enabled()` 在沙箱下默认返回 `False`；`main.py` 启动调用 `validate_payment_runtime_config()` 拒绝“沙箱支付 + 开启真实交付”配置（除非显式开启 `STEAM_ALLOW_SANDBOX_REAL_DELIVERY`） | `config.py`, `alipay_service.py`, `game_orders.py`, `award_orders.py`, `main.py` | **Pass** |
| **H8** | High | SQLite 多进程并发破坏预扣与锁假设 | 启动期加入 SQLite 单进程文件锁与 `WEB_CONCURRENCY`/`UVICORN_WORKERS` 护栏；余额预扣/日限额/点数预占升级 `BEGIN IMMEDIATE` 写锁事务；新增 `uq_award_orders_user_pending` 数据库唯一索引并拆分历史列迁移 | `database.py`, `models.py`, `game_orders.py`, `award_orders.py`, `main.py` | **Pass** |
| **H9** | High | 奖励长耗时交付无心跳被误判僵死抢占 | `AwardOrder` 新增 `delivery_lease_token` 与 `_DeliveryHeartbeat` 后台续租线程（连续失败自动置位 `lease_lost`），租约失效立即停止派发新 `AddReaction` 并拒绝旧写回 | `models.py`, `database.py`, `award_orders.py`, `config.py` | **Pass** |

前端同步适配：`SteamNestFrontEnd` 已同步补齐 `GameOrderStatus` / `AwardOrderStatus` 的 `refunding` 状态类型、中文文案标签及 `AccountCenterPage` 的 `order_refunding` 回跳提示映射。

---

## 8. 支付链路中危安全加固完成记录（M1–M18，2026-12-08）

> 审查与复审工具：Claude CLI（只读静态审查 + 第二轮终审）
> 自动化验证：后端 `python -m unittest discover -s tests -p "test_*.py"` **134/134 全部通过**（含新增 `backend/tests/test_payment_medium_hardening.py`）；前端 `vue-tsc --noEmit && vite build` 构建通过。
> 终审结论：**Medium（M1–M18）全部 Pass，首轮复审提出的 13 项补强（N1–N12、N16）全部闭环，未引入新的 Critical / High / Medium 缺陷。**

| 编号 | 风险主题 | 落地修复要点 | 涉及核心文件 | CLI 终审状态 |
| --- | --- | --- | --- | --- |
| **M1 / M15** | 生产 `seller_id` 与 `ALIPAY_NOTIFY_URL` 校验 | 启动期生产模式强制要求 `ALIPAY_SELLER_ID` 非空，且 `ALIPAY_NOTIFY_URL`、`ALIPAY_FRONTEND_URL` 必须为公网 HTTPS（拒绝尾点与 IPv4-mapped IPv6 回环）；`notify` 与 `return` 均严格核对 `seller_id` | `alipay_service.py`, `routers/payments.py`, `.env.example` | **Pass** |
| **M2** | 开放重定向与转发头信任 | `_is_allowed_origin` 拒绝 userinfo，生产强制 HTTPS 且默认禁止 localhost（仅沙箱或 `ALIPAY_ALLOW_LOCALHOST_ORIGINS` 放行）；`_resolve_frontend_base` 仅在 `TRUST_PROXY_HEADERS=true` 时读取 `X-Forwarded-*` | `config.py`, `routers/payments.py` | **Pass** |
| **M3** | 退款金额/交易号核对 | 同步与 `query_refund` 两条路径均强制核对 `out_trade_no`、`trade_no`、`out_request_no` 与实退金额等于请求金额；不符立即转 `RefundTaskStatus.MANUAL_REVIEW` 并写入审计与告警，绝不误标 `refunded` | `domain_types.py`, `payment_lifecycle.py` | **Pass** |
| **M4** | 离线退款虚假记账 | `offline=true` 强制要求存在 `paid_at` 或 `payment_reference`（`force=true` 亦不可绕过），支持记录操作员与凭证号（`offline:<voucher>`），claim 阶段写入 `offline:pending` 避免孤儿自愈误触发在线退款 | `payment_lifecycle.py`, `routers/admin_console.py`, `game_cli.py` | **Pass** |
| **M5 / M13** | 解绑关单与异步非阻塞关单队列 | 取消、过期、解绑三条路径统一走 `enqueue_alipay_trade_close` 有界后台线程池，按 `out_trade_no` 去重，不再阻塞 `GET /orders` 与维护循环，停机优雅关闭 | `payment_lifecycle.py`, `game_orders.py`, `award_orders.py`, `main.py` | **Pass** |
| **M6** | 前端终态/过期停轮询与后端过期联动 | 前端 `alipayPayment` store 在 `paid`、`cancelled/refunded/refunding` 终态与倒计时超时后立即停止轮询并触发一次终态核对；后端 `sync` 对已过期未付款订单绕过节流缓存并立刻触发本地过期关单 | `alipayPayment.ts`, `AlipayCheckoutDialog.ts/.vue`, `routers/payments.py` | **Pass** |
| **M7** | `/payments/config` 永久缓存 | 前端改为 60s TTL 缓存，并在 checkout 返回 `409`/`503` 时主动失效缓存 | `api/payments.ts`, `alipayPayment.ts`, `AccountCenterPage.ts` | **Pass** |
| **M8** | 前端盲信 URL `payment=success` | `AccountCenterPage` 将回跳 query 仅作为触发信号，必须经后端 `syncAlipayOrder` 核验订单归属与真实付款状态后才提示成功并跨标签广播 | `AccountCenterPage.ts` | **Pass** |
| **M9** | `window.open(..., 'noopener')` 误判拦截 | 改用先开空白新标签判断返回值、再立即清空 `opener` 并导航的策略，兼顾防反向劫持与准确检测弹窗拦截 | `alipayPayment.ts` | **Pass** |
| **M10** | 移除 `form_html` `innerHTML`/`document.write` 注入 | 后端新增结构化 `form_action`/`form_fields` 字段；前端彻底移除服务端 HTML 注入，优先校验官方 HTTPS `pay_url`，兜底使用纯 DOM API 构造表单 | `alipay_service.py`, `schemas.py`, `routers/payments.py`, `alipayPayment.ts` | **Pass** |
| **M11** | iframe 域名白名单与尺寸防裁剪 | 嵌入 iframe 前通过 `isSafeAlipayUrl` 强制校验官方支付宝 HTTPS 域名且异源；二维码尺寸调至 200px 置于 240×240 容器内并移除过时属性（待沙箱/真机目视确认无裁剪） | `alipayPayment.ts`, `AlipayCheckoutDialog.ts/.vue/.css` | **Pass（代码层）** |
| **M12** | 公共支付接口限流与大包防护 | 新增有界滑动窗口限流（checkout/sync/return/notify，`return` 限流重定向错误提示）、`sync` 最小间隔缓存合并、`notify` 流式请求体上限（64 KiB）与表单字段数上限（128） | `config.py`, `routers/payments.py` | **Pass** |
| **M14** | 审计、指标、告警与 T+1 账单对账 | 新增 `payment_audit_logs` 审计表（`SAVEPOINT` 隔离不污染外层资金事务）、`/system/metrics` 支付事件计数、`payment.alert` 告警事件，以及 `alipay.data.dataservice.bill.downloadurl.query` + 受控白名单跳转下载 + UTF-8/GB18030 表头校验解析 + SQL 键集分页 T+1 每日自动/管理端手动对账 | `models.py`, `database.py`, `framework/metrics.py`, `events.py`, `alipay_service.py`, `payment_lifecycle.py`, `maintenance.py`, `routers/admin_console.py` | **Pass（代码层）** |
| **M16** | 奖励部分交付退款核算 | `partially_delivered` 订单默认仅按未送达点数比例退款并返回明细构成；超额或全额退款须显式 `force=true` 且提供退款原因；持久化重试任务同步更新最新意图金额 | `payment_lifecycle.py`, `schemas.py`, `routers/admin_console.py` | **Pass** |
| **M17** | GBK/GB18030 通知按 `charset` 验签 | 表单解析优先按回调 `charset` / `Content-Type` 解码，`verify_callback_params` 按同一 `charset` 编码原文字节验签，补充 GBK 中文通知单测 | `alipay_service.py`, `routers/payments.py` | **Pass** |
| **M18** | 退款保留原始 `order.error` | `refund_order` 终态写回不再写入/覆盖 `order.error`，退款原因独立落入 `refund_reason` | `payment_lifecycle.py` | **Pass** |

> 上线前实测提醒：在真实支付宝沙箱/生产环境中完成一次 `ALIPAY_PC_MODE=embed` 二维码弹窗目视确认（M11），并用一笔真实 T+1 账单样本（含部分退款行）验证账单下载跳转与字段映射（M14）。
