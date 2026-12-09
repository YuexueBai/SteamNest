# 事故报告：Steam 钱包重复扣款（finalize 误判为拒绝）

| 项目 | 内容 |
| --- | --- |
| 事故编号 | INC-2026-12-09-01 |
| 发生日期 | 2026-12-09（Asia/Shanghai） |
| 严重级别 | S2：支付后履约环节财务正确性缺陷，产生真实资金损失 |
| 当前状态 | 代码缺陷已修复（commit `d269f3b`，151/151 测试通过）；订单 12/13 人工对账与多送礼物退款仍待完成 |
| 影响系统 | `SteamNest` 后端：Steam 自动购买 / 直接送礼物流、支付宝支付成功后的后台履约 |
| 涉及版本 | 后端 HEAD `ad6d804`（2026-12-08，接入支付宝支付并加固支付与交付生命周期） |
| 发现方式 | 用户反馈「Steam 拒绝钱包扣款」，排查订单与 Steam 钱包流水后确认 |
| 报告依据 | `app.db` 订单记录、Steam 服务账号购买历史与钱包余额、后端运行日志、只读接口重放 |

> **修复状态（2026-12-09，commit `d269f3b`）**：P1-1 ~ P1-7 的代码层修复已落地——
> finalize 结果改为「Steam 账户账单权威核验」，`success=2` / 结果不明一律转
> `unconfirmed` 并停止自动重试；非幂等 POST 禁止底层透明重发；`transid` 在 finalize
> 前落库；默认 `MAX_ATTEMPTS` 降为 1；已有 `purchase_reference` 的订单不再自动扣款。
> 回归见 `backend/tests/test_modern_cart_checkout.py`（含 INC-2026-12-09-01 场景）。
> **仍需人工完成**：订单 12/13 对账与状态修正、多送礼物退款（P0-2 / P0-3）；P2 告警与
> 每日购买历史对账仅部分落地。

---

## 1. 摘要

2026-12-09 的一笔真实订单（订单 13，Lunarium，¥69.00）在支付宝沙箱付款成功后，后端调用 Steam `checkout/finalizetransaction` 完成钱包直发礼物。Steam 实际**扣款成功并已发出礼物**，但 `finalizetransaction` 返回的是 `{"success": 2, "purchaseresultdetail": 0}`（表示交易已处理/已完成），后端 `_success_flag()` 只把 `1` 视为成功，于是把结果判为「Steam rejected the wallet transaction」，并将订单标记为 `purchase_status=failed`。

自动购买的重试机制把该错误视为**确定性失败**，重新清空购物车、重新 `inittransaction` 取得新交易号、再次 `finalizetransaction`，每次重试都真实扣款并送出一份礼物。订单 13 共尝试 3 次，扣款 **¥69.00 × 3 = ¥207.00**；同一天后台补偿还处理了历史订单 12（酒鬼女神的酒诡，¥15.00），同样扣款一次。

**本次事故真实资金损失合计 ¥222.00，重复送出礼物 4 份，而数据库里两笔订单都显示交付失败。**

---

## 2. 影响

### 2.1 直接财务影响

| 订单 | 商品 | Steam 实扣单价 | 实扣次数 | 小计 | 收款服务账号 | 收礼人 SteamID |
| --- | --- | --- | --- | --- | --- | --- |
| 13 | Lunarium（app 2939790） | ¥69.00 | 3 | ¥207.00 | 日富美 `76561199852301118` | `76561199440894905`（salmon） |
| 12 | 酒鬼女神的酒诡（app 4150720） | ¥15.00 | 1 | ¥15.00 | 喵露露 `76561198974418738` | `76561198786799155` |
| **合计** | | | **4** | **¥222.00** | | |

钱包余额变化（Steam 购买历史直接证据）：

- 日富美：`¥2,061.18 → ¥1,992.18 → ¥1,923.18 → ¥1,854.18`，对应交易号
  `392538996820904413`、`392538996820904449`、`392538996820904517`，均为
  「Gift Purchase / Wallet / Gift sent to salmon」。
- 喵露露：`¥2,465.51 → ¥2,450.51`，对应 ¥15.00 礼品购买一笔。

### 2.2 业务与数据影响

- 订单 12、13 在数据库中为 `status=paid`、`purchase_status=failed`，用户界面会显示交付失败，但实际礼物已经送出，**订单状态与事实不一致**。
- 同一收礼人（订单 13）收到 3 份相同游戏礼物，存在被 Steam 判定异常、用户误接受多份、退款/客服成本等风险。
- 订单 12 的收礼人是旧绑定账号 `76561198786799155`，当前绑定账号已切换为 `76561199440894905`，因此后台补偿会因「The bound Steam account changed」跳过，未继续扣款，但订单仍长期处于失败态。
- 若在修复前继续下新订单，同样缺陷会再次造成重复扣款。

### 2.3 未受影响部分

- 支付宝侧仅收到沙箱付款，不涉及真实支付宝资金。
- 订单 13 已在 `STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS=3` 上限；订单 12 被绑定校验拦截。截至本报告编写时，没有新的扣款发生。

---

## 3. 时间线

| 时间（2026-12-09，UTC+8） | 事件 |
| --- | --- |
| 前一日 16:03:31 | 订单 12 支付成功；当时 `STEAM_GAME_DELIVERY_ENABLED=false`，未执行真实交付 |
| 约 10:55 | 本地联调开启真实最终交货：`STEAM_GAME_DELIVERY_ENABLED=true`、`STEAM_AWARD_DELIVERY_ENABLED=true`、`STEAM_ALLOW_SANDBOX_REAL_DELIVERY=true`，启动前后端 |
| 10:57:28 | 订单 13 创建（Lunarium，收礼人 salmon） |
| 10:57:58 | 支付宝沙箱付款成功，后台开始自动购买 |
| 10:58:43 | 订单 13 第 3 次自动购买尝试结束；`purchase_status=failed`、`purchase_attempts=3`，错误「Steam rejected the wallet transaction」。三次尝试均已真实扣款并送出礼物 |
| 10:59:43 | 后台补偿扫描处理订单 12，真实扣款 ¥15.00 并送出礼物，同样记录为失败 |
| 11:00 左右 | 用户在订单页点击「重试赠送」，接口返回 502（尝试次数已达上限，未产生第 4 次扣款） |
| 11:05–11:15 | 排查：对照 Steam 购买历史与钱包余额，确认 3+1 笔真实购买；用已完成交易号只读重放 finalize，复现 `{"success":2,"purchaseresultdetail":0}`，定位误判代码 |
| 11:20 左右 | 确认根因与止血状态，输出本报告 |

> 说明：自动购买内部每次尝试的精确起止时间没有单独日志，表中 10:58:43 为订单最后一次更新的落库时间。

---

## 4. 技术经过

### 4.1 正常预期流程

`app/steam_service.py` 的现代购物车直发礼物流：

1. `IAccountCartService/DeleteCart` 清空购物车；
2. `IAccountCartService/AddItemsToCart` 加购并绑定收礼人；
3. `POST checkout.steampowered.com/checkout/inittransaction` 初始化交易，取得 `transid`；
4. `GET checkout.steampowered.com/checkout/getfinalprice/` 复核最终金额；
5. `POST checkout.steampowered.com/checkout/finalizetransaction` 完成钱包扣款并直发礼物；
6. `GET store.steampowered.com/api/gettransactionstatus/` 校验交易状态（审计用途）。

代码注释明确要求：**提交后无法确认结果的失败必须视为「未完成」，不得自动重复扣款**（`steam_service.py:1842` 附近）。

### 4.2 实际发生

`finalizetransaction` 返回：

```json
{"success": 2, "purchaseresultdetail": 0}
```

在 Steam 的语义里，这一组合表示「该交易已经处理/已完成」（重复提交或再次查询已完成交易时会返回该结果）。但后端（以下行号为修复前 commit `ad6d804` 的位置，当前实现已重构）：

- `_success_flag()`（`app/steam_service.py:1894`）只接受 `1`，`2` 被判为失败；
- `_purchase_detail()`（`app/steam_service.py:1947`）优先取 `specificerrortext` / `error`，都没有，再看
  `purchaseresultdetail`；由于值为 `0`，落入兜底文案 `"Steam rejected the wallet transaction"`；
- `_classify_checkout_error()`（`app/steam_service.py:1961`）未识别该组合，返回
  `code="purchase_finalize_failed"`、HTTP 502。

调用方 `game_orders.py` 将 `SteamServiceError`（非 `SteamPurchaseUnconfirmed`）视为确定性失败：

- 订单置 `purchase_status=failed`、记录 `purchase_error`；
- `retry_paid_orders_once()`（`app/game_orders.py:1735` 起）把 `failed` 列为可重试状态；
- 后台每 `STEAM_GAME_AUTO_PURCHASE_RETRY_INTERVAL_SECONDS`（默认 60 秒）重跑 `deliver_order`，直到
  `purchase_attempts >= STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS`（当时默认 3，现已改为 1）。

于是「已扣款 + 已送礼」的每次尝试都被当作失败并重试，形成重复扣款。

### 4.3 为什么第一笔会拿到 `success=2`

有两种可能，二者都成立且都需要修：

1. **HTTP 层透明重试非幂等请求**。`app/framework/http_client.py:332-354`（修复前 commit `ad6d804` 的位置）在复用的 keep-alive 连接上遇到
   `RemoteDisconnected / ConnectionResetError` 时，会**无差别重发同一个请求一次**。如果第一次
   `finalizetransaction` 已被 Steam 处理、扣款成功，但连接在读取响应前断开，重试就会收到
   `{"success":2,...}`「已完成」，而调用方只看到第二次响应。
2. Steam 对该礼品结账流程本身的首次提交也可能返回 `success=2`，需要调用方主动查询交易状态确认。

无论属于哪一种，**把 `success=2` 当作「Steam 拒绝」都是错误的**；`success=2` 必须进入「可能已扣款」的核对分支。

### 4.4 复现与验证（只读、不会二次扣款）

使用已完成的历史交易号重放 finalize（服务账号「日富美」的 checkout 会话）：

```http
POST https://checkout.steampowered.com/checkout/finalizetransaction
Content-Type: application/x-www-form-urlencoded

sessionid=<服务账号 checkout sessionid>&transid=392538996820904413
```

响应：

```json
{"success":2,"purchaseresultdetail":0}
```

与数据库里保存的错误文案、以及 `_purchase_detail()` 的兜底逻辑完全吻合，证明本次「拒绝」是误判。

> 安全说明：该重放只能对**已经完成**的交易号执行；绝不能对一个尚未 finalize 的 `transid` 重放，否则可能触发真实扣款。

---

## 5. 根因分析

### 5.1 直接原因

`finalizetransaction` 的完成语义没有被正确建模：`success=2` 被当作失败，且错误详情被兜底文案覆盖，导致「已扣款」被记录成「被拒绝」。

### 5.2 促成因素

1. **失败分类可重试**：`purchase_finalize_failed` 被视为确定性失败，`failed` 状态又在后台补偿的可重试集合中，重试会重新走完整购买流程（新 `transid`、新扣款）。
2. **非幂等 POST 透明重试**：HTTP 客户端对 `finalizetransaction` 这种非幂等请求做连接级自动重发，可能把「响应丢失」变成「重复提交」。
3. **缺少提交前/后的确定性记录**：`transid` 在 finalize 前没有落库；finalize 的原始响应没有写审计日志，事故后无法直接还原第一现场。
4. **状态核验形同虚设**：`gettransactionstatus` 只在 finalize 被判成功后调用；且当前实现请求该接口会返回 403（实测），即使调用也只会把 `verified` 降级为 `false`，无法兜住异常。
5. **无自动对账**：没有定时比对 Steam 购买历史与本地订单，重复扣款只能靠人工发现。

### 5.3 过程因素（放大影响）

- 本次为「沙箱付款 + 真实交付」的真单测试，真实扣款被显式打开；
- `STEAM_GAME_AUTO_PURCHASE_MAX_CENTS=0`、`STEAM_GAME_AUTO_PURCHASE_DAILY_LIMIT_CENTS=0` 未设置任何金额上限；
- `STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS=3` 让单笔订单最多可扣 3 次，恰好全部用满；
- 没有针对「单笔订单多次购买尝试」的告警，事故期间只有一条 warning 日志。

---

## 6. 当前处置与待办

### 6.1 已生效的止血

- 订单 13：`purchase_attempts=3` 已达上限，后台补偿与手动重试都会被拒绝。
- 订单 12：收礼人与当前绑定账号不一致，后台补偿在下单/交付前置校验即退出，不会再发起扣款。
- 当前没有其它 `paid` 订单处于可重试状态。

### 6.2 仍需人工完成

1. **登录两个收礼账号核对礼物**：
   - `76561199440894905`（salmon）：3 份 Lunarium；
   - `76561198786799155`：1 份 酒鬼女神的酒诡。
   对多送的 2 份 Lunarium 与 1 份 酒鬼女神的酒诡，按 Steam 退款政策申请退款/退回钱包。
2. **订单对账**：确认实际扣款金额、交易号与礼物归属后，将订单 12、13 的 `purchase_status` 修正为
   `purchased`（或在退款完成后标记退款），避免后台继续按失败订单处理。
3. **真单演练预算**：修复已上线，但真单测试仍建议设置 `STEAM_GAME_AUTO_PURCHASE_MAX_CENTS` 与日限额，并保持 `MAX_ATTEMPTS=1`。

---

## 7. 纠正与预防措施

### P0（立即，修复前必须完成）

| # | 措施 | 验收标准 |
| --- | --- | --- |
| P0-1 | 暂停真实交付：`STEAM_GAME_DELIVERY_ENABLED=false`（或仅保留演练模式） | `/payments/config` 返回 `game_delivery_enabled=false` |
| P0-2 | 对订单 12、13 完成人工对账与状态修正 | 数据库状态与 Steam 购买历史一致，无「已扣款但 failed」订单 |
| P0-3 | 处理重复礼物退款 | 多送礼物已退款或用户书面确认保留 |

### P1（代码修复）

> 以下 P1-1 ~ P1-7 已在 commit `d269f3b` 完成，并由 `test_modern_cart_checkout.py` 回归覆盖。

| # | 措施 | 代码位置 / 验收 |
| --- | --- | --- |
| P1-1 | 将 `success=2`（尤其 `purchaseresultdetail=0`）建模为「已完成/待核对」，不得归为拒绝 | `steam_service.py` `_success_flag` / `_classify_checkout_error`；对已完成 `transid` 的重放测试不得再产生 `purchase_finalize_failed` |
| P1-2 | finalize 任何非 `1` 响应或传输异常，一律进入「未确认」分支：先用 `transid` 查询交易状态/购买历史，能确认则标记 `purchased`，不能确认则 `unconfirmed` 并停止 | 新增单元测试：`success=2`、超时、连接重置三种路径均不得自动重试 |
| P1-3 | `transid` 在 finalize 前落库；finalize 原始响应（`success`、`purchaseresultdetail`、错误文本）写审计日志 | 可从数据库还原每次 finalize 的第一现场 |
| P1-4 | 禁止对非幂等 POST 做透明重试：为 `finalizetransaction`、`inittransaction`、`AddItemsToCart` 增加 `idempotent=False`，连接异常直接抛「可能已提交」 | `http_client.py` 不再自动重发上述请求；新增测试覆盖 stale keep-alive 场景 |
| P1-5 | 修复 `gettransactionstatus` 的 403，并把它作为 finalize 异常后的权威核验通道 | 使用服务账号会话可稳定返回交易状态与 `purchaseresultdetail` |
| P1-6 | 重试前置幂等检查：同一订单已有 `transid` / 已有对应 Steam 购买记录时禁止再次购买 | `deliver_order` 在领取 `purchasing` 前校验；重复请求返回 409 |
| P1-7 | 默认 `STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS` 降为 1（已落地） | 配置与文档一致 |

### P2（流程与可观测性）

1. **告警**：同一订单 `purchase_attempts > 1`、`paid` 超过 N 分钟仍未 `gifted`、同一服务账号 10 分钟内多笔扣款，均触发告警。
2. **对账任务**：每日拉取服务账号 Steam 购买历史，与本地 `game_orders` 比对，输出「Steam 已扣款但本地未 purchased」差异清单。
3. **真单演练规范**：
   - 只允许低價商品；必须设置 `STEAM_GAME_AUTO_PURCHASE_MAX_CENTS` 与日限额；
   - 首次上线/改支付链路时 `MAX_ATTEMPTS=1`；
   - 开跑前后各记录一次服务账号钱包余额，异常差值立即停服排查。
4. **文档**：在支付/交付 runbook 中明确 `success=1/2` 的语义与 `finalizetransaction` 非幂等性。

---

## 8. 附录

### 8.1 关键代码引用

| 文件 | 位置 | 作用 |
| --- | --- | --- |
| `backend/app/steam_service.py` | `purchase_gift_copy()`（约 2705–3355） | 现代购物车结账与 finalize 结果判定 |
| `backend/app/steam_service.py` | finalize 后分支 A–D（约 3114–3340） | 以 Steam 账户账单为权威；歧义一律 `unconfirmed` |
| `backend/app/steam_service.py` | `lookup_transaction_in_account_history()` | 按 `transid` 查账户购买历史 |
| `backend/app/framework/http_client.py` | `_DEFAULT_IDEMPOTENT_METHODS` 与连接复用分支 | 非幂等 POST 禁止透明重发 |
| `backend/app/game_orders.py` | `_auto_purchase_gift()`（约 526–964） | 扣款权领取、失败落库、尝试次数与 `transid` 落库 |
| `backend/app/game_orders.py` | `retry_paid_orders_once()`（约 1900 起） | 有 `purchase_reference` 的订单不再自动扣款 |
| `backend/app/config.py` | `STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS` | 默认值 1 |
| `backend/tests/test_modern_cart_checkout.py` | INC-2026-12-09-01 场景 | success=2 / 超时 / 账单核验回归 |

### 8.2 订单快照（事故后）

```text
id=12  app=4150720  酒鬼女神的酒诡  status=paid  purchase_status=failed
       purchase_attempts=1  recipient=76561198786799155  steam_price=1500
       purchase_error="Steam rejected the wallet transaction"

id=13  app=2939790  Lunarium        status=paid  purchase_status=failed
       purchase_attempts=3  recipient=76561199440894905  steam_price=6900
       purchase_error="Steam rejected the wallet transaction"
```

### 8.3 排查用只读命令（避免触发任何写操作）

```bash
# 订单状态
python - <<'PY'
import sqlite3, json
c = sqlite3.connect("backend/app.db"); c.row_factory = sqlite3.Row
for r in c.execute("select id,game_name,status,purchase_status,purchase_attempts,purchase_error from game_orders where id in (12,13)"):
    print(json.dumps(dict(r), ensure_ascii=False))
PY

# 服务账号钱包余额（经后端公开接口）
curl -s http://127.0.0.1:8000/steam/gift-providers

# Steam 购买历史：使用服务账号会话 GET
# https://store.steampowered.com/account/history/?l=english
# 搜索 "Gift Purchase"、商品名与钱包 tooltip（Previous / Change / New）
```

### 8.4 经验教训

1. **「未知结果」必须是一等状态**：支付/扣款类外部调用只要可能已被对方处理，就不能落到「失败可重试」，更不能让 HTTP 层擅自重发。
2. **成功判定不要只认一个魔法值**：Steam 的 `success` 不是布尔，`2` 有明确业务含义；应枚举、记录原始响应，并在不确定时以对方账本为准。
3. **重试是资金操作的一部分**：自动重试必须带幂等键（`transid` / 订单号）、前置对账和严格上限，而不是简单地再跑一遍下单流程。
4. **审计日志先于结论**：这次第一现场（finalize 原始响应）没有留存，根因只能通过事后重放推断；资金链路的每个关键响应都应可追溯。
5. **真单测试需要预算护栏**：沙箱付款不代表服务账号钱包是假的；开启真实交付时必须同时设置金额上限、尝试次数和余额对比。
