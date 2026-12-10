# 支付宝收付款全链路（电脑网站支付 + 手机网站支付）

> 状态：已实现并通过高危/中危加固；真机扫码尺寸与 T+1 账单样本仍待人工验证（见文末）。
> 本仓库为后端；前端收银台位于 `SteamNestFrontEnd`。
> 环境变量默认值以 `backend/app/core/config.py` 与 `.env.example` 为准，本文只解释非显而易见的约束。

## 0. 架构决策

1. **官方直连，零第三方支付 SDK**：基于 `cryptography` 的 RSA2 签名/验签，复用项目 `http_gateway` 长连接池，覆盖 `page.pay`、`wap.pay`、`trade.query`、`trade.close`、`trade.refund`、`fastpay.refund.query`。
2. **已移除当面付 `alipay.trade.precreate`**。PC 端默认 `ALIPAY_PC_MODE=redirect`（新标签页打开官方收银台，原页保留深色等待弹窗并轮询）；可选 `embed` 内嵌 `qr_pay_mode=4` 纯二维码，并保留整页收银台兜底。移动端在 `ALIPAY_WAP_ENABLED=true` 时走 `wap.pay`。
3. **异步通知是资金主通道**：`notify` 验签 + 核对 `app_id`/`seller_id`/金额后幂等入账并返回纯文本 `success`；同步回跳只作为触发信号，必须服务端 `trade.query` 复核，绝不单独作为发货凭证。
4. **收付款闭环**：未支付取消/超时尽力 `trade.close`；Steam 涨价中止采购时自动原路退款；超时后晚到付款自动退款；管理员/CLI 支持在线退款与线下记账。

## 1. 端到端链路

```text
用户下单 (game/award) → 本地订单 pending_payment + 预占余额/点数
  → POST /payments/alipay/checkout
      ├─ PC redirect：pay_url 新标签页收银台
      ├─ PC embed：embed_pay_url（qr_pay_mode=4）
      └─ WAP：wap.pay + quit_url
  → 支付宝付款
      ├─ POST /payments/alipay/notify（验签/金额核对/幂等入账 → paid → 后台履约）
      └─ GET  /payments/alipay/return（验签 + trade.query 复核 → 302 前端）
  → 履约成功 gifted/delivered；失败保持 paid 可重试
  → 取消/超时 cancelled + close；晚到付款或人工退款 → refunding → refunded
```

## 2. 状态机与幂等

- 游戏订单：`pending_payment → paid → gifted`；`cancelled`；退款经 `refunding → refunded`。
- 奖励订单：`pending_payment → paid → delivering → delivered / partially_delivered / failed`；取消/退款同上。`delivering` 持有独占 `delivery_lease_token` 与心跳。
- `out_trade_no = SN{G|A}{order_id}T{created_ts}`；`out_request_no = RF{G|A}{order_id}T{created_ts}`。同一订单重复拉起收银台、重复退款都复用同一单号。
- **跨环境风险**：单号不含部署前缀。若 staging 与生产共用同一个支付宝 App，且订单 id 与创建秒相同，会生成相同 `out_trade_no` 互相干扰。两套环境必须使用不同 App，或在上线前给单号加部署前缀并落库。
- 所有支付/取消/退款状态迁移使用条件 `UPDATE ... WHERE status=...` 并校验 `rowcount`，禁止「先 SELECT 再整体赋值」。

## 3. 退款与资金安全护栏（`app/domains/payments/lifecycle.py`）

1. 已交付订单拒绝退款（`409 order_already_delivered`）。
2. 游戏订单 `purchase_status` 为 `purchasing/purchased/unconfirmed` 时默认拒绝退款（`409 purchase_not_refundable`）；人工核对 Steam 未扣款后才允许 `force=true`。
3. 在线退款在**同一事务**内原子写入 `status=refunding` 与 `refund_tasks(pending)`，与履约/交付互斥；外部失败由维护循环指数退避重试，孤儿 `refunding` 自动收敛。
4. `trade.refund` 返回 `code=10000` 但 `fund_change=N` 时，必须 `fastpay.refund.query` 确认 `REFUND_SUCCESS`；金额、`out_trade_no`、`trade_no`、`out_request_no` 不符转 `manual_review`。
5. `partially_delivered` 奖励订单默认只退未送达点数对应金额；全额退款须 `force=true` 且填原因。
6. 离线退款要求存在 `paid_at` 或 `payment_reference`，记录操作员/凭证；`offline:pending` 占位绝不自动补建在线退款。
7. 退款终态不覆盖 `order.error`，原因写入 `refund_reason`。

## 4. 关键配置（完整默认值见 `core/config.py`）

| 变量 | 说明 |
| --- | --- |
| `STEAM_PAYMENT_MODE` | `alipay`（默认）/ `callback` |
| `ALIPAY_IS_SANDBOX` | 默认 `true`；正式环境必须 `false` |
| `ALIPAY_GATEWAY_URL` | 正式：`https://openapi.alipay.com/gateway.do` |
| `ALIPAY_PC_MODE` | `redirect`（默认）/ `embed` |
| `ALIPAY_WAP_ENABLED` | 是否已签约手机网站支付 |
| `ALIPAY_NOTIFY_URL` / `ALIPAY_RETURN_URL` / `ALIPAY_FRONTEND_URL` | 生产必须是公网 HTTPS |
| `ALIPAY_SELLER_ID` | 生产环境启动时强制要求非空 |
| `ALIPAY_LATE_PAYMENT_GRACE_SECONDS` | 按支付宝实际付款时间判定的迟到宽限，默认 300s |
| `ALIPAY_AUTO_REFUND_ON_PRICE_CHANGE` | Steam 涨价中止时自动原路退款 |
| `ALIPAY_CLOSE_ON_CANCEL` | 取消/超时时尽力关单 |
| `ALIPAY_REFUND_RETRY_*` | 退款失败持久化重试上限与退避 |
| `STEAM_ALLOW_SANDBOX_REAL_DELIVERY` | 默认 `false`；显式开启才允许沙箱支付 + 真实交付 |

生产启动校验：非沙箱时拒绝空 `ALIPAY_SELLER_ID`、非公网 HTTPS 的 notify/frontend；沙箱 + 真实交付默认拒绝启动，除非显式设置 `STEAM_ALLOW_SANDBOX_REAL_DELIVERY=true`。`return_origin` / `quit_url` 的 localhost 限制在**每次请求**由 `_is_allowed_origin` 执行，不是启动期校验。

## 5. 数据库

`game_orders` / `award_orders` 新增（由 `ensure_schema_updates()` 自动补齐）：

- `refund_reference`、`refunded_cents`、`refunded_at`、`refund_reason`
- `award_orders.delivery_lease_token`
- 部分唯一索引 `uq_award_orders_user_pending`（每用户最多一笔待支付奖励订单）
- `refund_tasks`：`order_type`、`order_id`、`out_trade_no`、`out_request_no`、`payment_reference`、`amount_cents`、`status`、`attempts`、`next_retry_at`、`last_error`
- `payment_audit_logs`：资金操作审计，写入使用独立 SAVEPOINT，不污染主事务

## 6. HTTP 接口

| 路径 | 方法 | 鉴权 | 说明 |
| --- | --- | --- | --- |
| `/payments/config` | GET | 公开 | 支付模式、`alipay_pc_mode`、沙箱标记、交货开关 |
| `/payments/alipay/checkout` | POST | 用户 | 创建收银台链接；返回 `pay_url` / `embed_pay_url` / 结构化表单字段 |
| `/payments/alipay/orders/{order_type}/{order_id}/sync` | POST | 用户 | 主动查单并同步状态（带最小间隔/限流） |
| `/payments/alipay/return` | GET | 验签 | 同步回跳 + `trade.query` 复核 + 302 |
| `/payments/alipay/notify` | POST | 验签 | 异步通知；幂等入账、晚到退款；返回 `success` |
| `/admin/orders/{order_type}/{order_id}/refund` | POST | 管理员 | 在线退款 / 线下记账 |
| `/admin/payments/audit-logs` | GET | 管理员 | 支付审计流水 |
| `/admin/payments/reconcile-bill` | POST | 管理员 | 手动触发 T+1 账单对账 |

`notify` 有 64 KiB 请求体上限与字段数上限；checkout/sync/return/notify 均有限流（`ALIPAY_*_RATE_LIMIT_PER_MINUTE`，0 表示不限）。

## 7. 上线检查清单

- [ ] 开放平台签约「电脑网站支付」，按需签约「手机网站支付」。
- [ ] RSA2 公钥模式：`ALIPAY_APP_PRIVATE_KEY` 与应用公钥配对，`ALIPAY_PUBLIC_KEY` 填**支付宝公钥**。
- [ ] 生产 `.env`：正式网关、`ALIPAY_IS_SANDBOX=false`、`ALIPAY_SELLER_ID`、HTTPS 三个回调地址。
- [ ] Nginx 已放行 `/payments/` 并确认支付宝能访问 `/payments/alipay/notify`。
- [ ] 用 0.01–1 元真实订单验证：下单 → 付款 → notify 入账 → 回跳 → 履约/退款。
- [ ] 确认退款窗口：支付宝标准交易退款有效期通常为 12 个月；按签约协议核对退款是否退回原交易手续费（通常不退）。超期订单只能线下处理并记账。
- [ ] 首次启用 `embed` 时目视确认二维码无裁剪；用一笔含部分退款的 T+1 账单验证对账解析。

## 8. 加固记录（2026-12-08）

- Critical：退款/履约互斥、`mark_paid` 与取消/过期丢失更新。
- High：网关响应强制验签、拒绝重复 JSON key、迟到支付按真实付款时间判定、退款失败持久化重试、notify 移出事件循环、CLI 条件更新、沙箱交付护栏、单进程护栏、奖励交付租约。
- Medium：`seller_id`/notify 启动校验、开放重定向、退款金额核对、离线退款凭证、解绑关单队列、前端轮询终态、配置短缓存、移除 HTML 注入、iframe 域名白名单、接口限流、审计/指标/T+1 对账、部分交付退款核算、GBK 通知验签、保留原始错误。

回归：`backend/tests/test_payment_hardening.py`、`test_payment_medium_hardening.py`、`test_modern_cart_checkout.py`、`test_alipay_payment.py`。
