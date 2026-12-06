# 游戏赠送：去库存化与余额预扣履约（实现说明）

> **Status: Archived（历史阶段说明）**  
> 自动购买现已全面升级为 `IAccountCartService` 直发礼物流，旧 753/1 库存副本链路已移除；现行代码见 `backend/app/steam_service.py` 与 `backend/app/game_orders.py`。
>
> 仓库：`E:\projects2\SteamNest`（FastAPI + SQLAlchemy + Pydantic v2）。
> 本文只改后端；前端契约保持兼容，新增字段前端可忽略。
>
> 关联：前端工作文档 `SteamNestFrontEnd/design/game-gifting-balance-workbench.md`。
> 该文档已完成「余额字段 + 可购状态 + 工作台」；预扣与自动购买已在同一阶段接入，
> 自动结账细节见第 10 节。

## 0. 结论先行（决策已锁定）

1. **库存份数不再参与下单。** 创建订单时不再同步服务账号礼物库存，也不再因
   “没有对应 appid 的礼物副本”而拒绝下单。`available_gifts` 概念保持移除。
2. **余额是下单的唯一可售依据。** 可售余额 = 服务账号实时钱包余额 − 本站未释放的预扣。
   余额读不到时拒绝下单（503），不做“先放行、付款后再说”的赌注。
3. **预扣落库，不落负数。** 订单快照 `reserved_cents` / `reserved_currency`；
   取消、超时、解绑、赠送成功时写 `reservation_released_at` 释放。账本只增不改，
   便于追溯；「已释放」即不再占用。
4. **已接入自动扣款。** 支付后没有可赠送副本时，后端用服务账号的商店会话执行
   `cart/addtocart`（`isgift=1`）→ `checkout/inittransaction`（`steamaccount`）→
   `checkout/getfinalprice` → `checkout/finalizetransaction`，再从库存匹配新副本赠送。
   默认开启；单笔上限、日限额、dry-run 与时间预算可配置。结果无法确认时订单标记
   `purchase_status=unconfirmed`，**绝不自动重复扣款**。
5. **订单状态不变。** 仍是 `pending_payment` / `paid` / `gifted` / `cancelled`，
   不新增状态，避免前端与已有订单数据迁移。履约失败保持 `paid`，可重试。
6. **库存副本只用于履约，不用于售卖。** 服务账号库存仍是 Steam 赠送的唯一载体，
   但不再对外暴露数量、不再作为下单门槛；`gift_id` 字段与赠送接口保持不变。
7. **旧订单继续可用。** 迁移只加列，不回填、不改状态；老订单没有预扣快照
   （`reserved_cents = 0`）不占用余额，按原 `gift_id` 继续赠送。

## 1. 现状与问题

`backend/app/game_orders.py` 当前流程：

- `create_order()`：同步服务账号礼物库存（`sync_service_gifts`），创建订单后用
  `_reserve_gift()` 原子锁定一份同 appid 的副本；没有副本返回 409 `out_of_stock`。
- `deliver_order()`：`_ensure_gift_for_delivery()` 重新同步并锁定副本，再调用
  `steam_service.send_service_gift()` 走 `checkout/sendgift/<gift_id>`。
- 取消、超时、解绑通过 `_release_gift()` 把副本放回 `available`。

问题与本次目标：

| 现状 | 目标 |
| --- | --- |
| 下单要求库存有对应礼物副本 | 下单只要求余额足够；库存不参与 |
| 库存是“份数”，与服务的余额口径冲突 | 删除份数语义，余额预扣 |
| 余额只在浏览时展示，下单不校验 | 下单强制校验可用余额并预扣 |
| 付款后才发现没副本，用户体验割裂 | 付款即承诺可履约，副本在赠送时匹配 |
| 取消/超时释放的是副本 | 释放预扣余额 |
| 并发下可能超卖余额 | 进程锁 + 预扣快照求和，避免同一余额被多单占用 |

## 2. 目标模型

### 2.1 可用余额

```text
可用余额(服务账号, 币种)
  = 实时钱包余额(balance_cents)
  − Σ 未释放订单的 reserved_cents（同服务账号、同币种、状态 ∈ {pending_payment, paid}）
```

- 钱包余额通过 `service_accounts.cached_wallet_balance(account, refresh=True)` 读取，
  **下单必须强制回源**，不使用 60 秒缓存，避免余额已被上一单占用却仍放行。
- 币种以钱包页解析结果为准；钱包币种与游戏价格币种都已知且不一致时拒绝下单。
- 余额未知（`balance_status != ready` 或 `balance_cents is None`）时拒绝下单。
- 可用余额小于订单价格时拒绝下单。

### 2.2 预扣生命周期

| 事件 | `reserved_cents` | `reservation_released_at` | 说明 |
| --- | --- | --- | --- |
| 创建订单 | 价格快照 | `NULL` | 占用立即生效 |
| 取消订单 | 不变 | 写入当前时间 | 释放 |
| 支付超时 | 不变 | 写入当前时间 | 释放 |
| 解绑 Steam | 不变 | 写入当前时间 | 释放在途未支付单 |
| 支付成功 | 不变 | `NULL` | 继续占用，等待采购/赠送 |
| 赠送成功 | 不变 | 写入当前时间 | 钱包已实际扣款或副本已消耗，占用结束 |
| 赠送失败 | 不变 | `NULL` | 保持 `paid`，占用继续，避免同一余额被下一单重复承诺 |

预扣不修改任何“余额字段”，不写负数；可用余额始终由钱包余额与未释放预扣实时算出。

### 2.3 履约（支付之后）

`deliver_order()` 按以下顺序执行，任何一步失败都保持 `paid` 并把原因写回 `order.error`：

1. 校验绑定账号未变更、服务账号仍是好友、好友时长仍满足（保持现状）。
2. 若订单已有 `gift_id` 且副本处于 `reserved` / `sent`，直接使用。
3. 否则同步服务账号库存，尝试原子锁定一份同 appid 的 `available` 副本。
4. 有副本：调用 `send_service_gift()` 赠送；成功后订单 `gifted`，释放预扣。
5. 无副本：尝试自动购买（见第 10 节）；关闭自动购买或扣款失败时返回具体错误，
   订单保持 `paid` 与预扣，可人工采购后重试赠送。
6. 用户在 Steam 完成购买（购买时勾选作为礼物）后，副本进入服务账号库存；
   用户点「重试赠送」或再次进入订单列表时重试，即可走第 4 步送出。

这条链路保证：下单不再被库存卡住；余额被正确预扣；付款后不会因为“没库存”直接失败，
而是进入一个可解释、可重试的等待采购状态。

## 3. 接口契约变化

### 3.1 `POST /steam/orders`

请求体不变。新增失败响应：

| HTTP | `code` | `detail`（英文，前端做映射） | 场景 |
| --- | --- | --- | --- |
| 503 | `balance_unavailable` | `The service account wallet balance is unavailable; try again later` | 余额读取失败/会话失效 |
| 409 | `insufficient_balance` | `The service account wallet balance is not enough for this order` | 可用余额不足 |
| 409 | `balance_currency_mismatch` | `The service account wallet currency does not match the game price` | 币种不一致 |

移除失败响应：`out_of_stock`（不再因库存拒绝下单）。

### 3.2 `GET /steam/orders`、支付、取消、重试

路径与响应结构不变；`GameOrderOut` 新增可选字段：

```json
{
  "reserved_cents": 9900,
  "reserved_currency": "CNY",
  "reservation_released_at": null
}
```

前端现有组件不读取这些字段，新增不会破坏契约。

### 3.3 `POST /steam/orders/{id}/gift`

无副本时先尝试自动购买。自动购买关闭时返回：

| HTTP | `code` | `detail` |
| --- | --- | --- |
| 409 | `purchase_required` | `The service account has not purchased this game yet; the order stays paid until a gift copy is available` |

自动购买失败时返回对应具体错误（见第 10.3 节），订单保持 `paid`，`purchase_status`
记录 `failed` / `unconfirmed` / `purchased` / `dry_run`。`out_of_stock` 不再出现。

### 3.4 浏览接口的可购判断

`GET /steam/games/featured`、`/steam/games`、`/steam/games/{app_id}` 的
`purchasable` / `purchase_block_reason` 改为按**可用余额**计算（钱包余额减未释放预扣）。
`balance_cents` 仍返回钱包原始余额，不改成可用余额，避免前端展示语义漂移。

## 4. 数据模型与迁移

`backend/app/models.py` 的 `GameOrder` 增加三列：

| 列 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `reserved_cents` | `Integer NOT NULL` | `0` | 创建订单时的价格快照，最小货币单位 |
| `reserved_currency` | `String(8)` | `NULL` | 预扣币种；钱包币种未知时用价格币种 |
| `reservation_released_at` | `DateTime(timezone=True)` | `NULL` | 非空即不再占用余额 |

`backend/app/database.py` 的 `ensure_schema_updates()` 补齐 SQLite 列：

- 保留已有 `service_steam_id` 迁移。
- 逐列检查 `PRAGMA table_info(game_orders)`，缺哪列补哪列，不再“看到 service_steam_id
  就整体 return”。
- `reserved_cents` 用 `INTEGER NOT NULL DEFAULT 0`，保证老数据可读。

`ServiceGift` / `ServiceGiftSync` 表保留：履约仍要读服务账号库存，但不再承担“库存份数”
语义；本次不删表、不迁移历史数据。

## 5. 代码改动清单

### 5.1 `backend/app/game_orders.py`

- 新增模块级 `_lock = threading.Lock()`，`create_order()` 全程持锁。
- 新增 `reserved_cents(db, service_steam_id, currency)`：按未释放、状态 ∈
  {pending_payment, paid} 求和。
- 新增 `_wallet_available(db, account, price_currency)`：强制回源钱包，校验状态与币种，
  返回 `(balance, available_cents)`。
- 新增 `_release_reservation(order, now)`：幂等写入 `reservation_released_at`。
- `create_order()`：
  - 开头 `expire_pending_orders(db, user_id=user_id)`，先释放本用户超时占用。
  - 删除 `sync_service_gifts()` 与 `_reserve_gift()` 调用。
  - 加入余额校验；创建订单时写 `reserved_cents` / `reserved_currency`；
    `gift_id` 保持 `None`。
  - 删除 `_OUT_OF_STOCK_ERROR` 与 409 `out_of_stock`。
- `deliver_order()`：
  - 保留绑定/好友/资格校验。
  - `_ensure_gift_for_delivery()` 改为“找不到就返回 `None`”，不再抛缺货。
  - 无副本时写入 `purchase_required` 文案，保持 `paid`，发布失败事件后抛 409。
  - 赠送成功后调用 `_release_reservation()`。
- `cancel_order()`、`expire_pending_orders()`、`cancel_pending_orders_for_user()`：
  用 `_release_reservation()` 取代 `_release_gift()`。
- `mark_paid()` 的超时分支同样释放预扣。
- `_publish_order_event()` 增加 `reserved_cents` / `reserved_currency`，便于对账。

### 5.2 `backend/app/models.py`、`schemas.py`、`database.py`

按第 4 节加列与 Pydantic 字段；`GameOrderOut` 的时间字段 validator 增加
`reservation_released_at`。

### 5.3 `backend/app/routers/steam.py`

- `_balance_for(db, provider_steam_id)` 增加 `db` 参数，返回体附加
  `reserved_cents` / `available_cents`。
- `_purchase_state()` 优先使用 `available_cents`，缺失时回退 `balance_cents`。
- 更新三处 `_balance_for()` 调用（推荐、列表、详情）。
- 下单路由 docstring 从“锁定礼物副本”改为“预扣余额”。
- 取消路由 docstring 从“释放礼物副本”改为“释放预扣余额”。

### 5.4 `backend/app/steam_service.py`

- `fetch_game_details()` 增加 `packages`（`package_id` / `final_cents` / 币种），
  自动购买按订单价格选择 package。
- 新增 `purchase_gift_copy()` 与结账助手：清空购物车、加购（`isgift=1`）、读取账户购物车、
  `inittransaction`（`steamaccount`）、`getfinalprice`、`finalizetransaction`、
  `gettransactionstatus`。详见第 10 节。

### 5.5 `README.md`

更新「Steam 游戏大全与下单赠送」章节：

- 删除“从库存原子锁定礼物副本 / 库存不足返回 409”的描述。
- 改为“下单按服务账号钱包余额预扣；余额未知或不足返回 503/409”。
- 说明支付后先匹配库存副本，没有副本时尝试自动购买；失败时订单保持 `paid` 并可重试。
- 增加自动购买配置块（单笔/日限额、dry-run、超时、等待副本时间）。
- 配置项注释把 `STEAM_ORDER_HOLD_SECONDS` 从“礼物锁定时间”改为“余额预扣保留时间”。

### 5.6 前端错误文案（最小同步）

`SteamNestFrontEnd/src/api/http.ts` 的 `BACKEND_MESSAGES` 增加四条：

- `The service account wallet balance is unavailable; try again later`
  → `暂时无法读取服务账号的 Steam 钱包余额，请稍后重试。`
- `The service account wallet balance is not enough for this order`
  → `所选服务账号的 Steam 钱包余额不足，请切换服务账号或稍后再试。`
- `The service account wallet currency does not match the game price`
  → `服务账号钱包币种与游戏价格币种不一致，暂时无法下单。`
- `The service account has not purchased this game yet; the order stays paid until a gift copy is available`
  → `服务账号尚未购买该游戏，订单已支付并保留；采购完成后可重试赠送。`

同时删除已不会再出现的 `No gift copy of this game is available...` 映射（可保留无害，
但按“删除库存口径”一并清掉）。

### 5.7 `backend/app/game_cli.py`（新增）

供运维完成“人工采购”闭环：

- `python -m app.game_cli list-paid`：列出 `paid` 订单的 appid、游戏名、服务账号、
  价格与预扣，用于知道该买哪些游戏。
- `python -m app.game_cli retry <order_id>`：采购完成后手动触发一次赠送；只接受
  `paid` 订单，失败时打印原因并保留订单状态。
- `python -m app.game_cli clear-unconfirmed <order_id>`：人工核对 Steam 未扣款后，
  把 `unconfirmed` 订单放回可重试状态；确认已扣款时应等待副本出现后直接 `retry`。
- `python -m app.game_cli reset-purchase <order_id>`：对 `purchased` / `unconfirmed` /
  `failed` 订单做人工重置（清零尝试次数）；仅在确认没有扣款或副本确实不存在时使用。

## 6. 验收清单

- `python -m compileall app` 通过，`python -c "import app.main"` 通过。
- 新建订单不再读取/锁定服务账号库存；无库存副本也能创建待支付订单（余额足够时）。
- 余额未知返回 503 `balance_unavailable`；余额不足返回 409 `insufficient_balance`。
- 同一服务账号并发/连续下单时，第二单按第一单预扣后的可用余额判断。
- 取消、超时、解绑后，可用余额恢复；订单 `reservation_released_at` 非空。
- 支付成功但无库存副本：开启自动购买时先扣款再赠送；失败时订单保持 `paid`，
  记录 `purchase_status` 并保留预扣。
- 服务账号购买后（库存出现副本），点「重试赠送」成功，订单 `gifted`，预扣释放。
- 已有 `gift_id` 的老订单仍可直接重试赠送。
- `GET /steam/orders` 返回新增字段，旧前端不报错。
- 浏览接口的 `purchasable` 会随未释放预扣变化（余额被占用后显示不可购）。

## 7. 明确不做

- 不使用 Playwright/Selenium；自动购买直接复用商店网页的内部 HTTP 结账接口。
- 不删除 `ServiceGift` / `ServiceGiftSync` 表，不做历史库存清理。
- 不改订单状态机，不新增 `purchasing` / `refunded` 等状态。
- 不做自动退款；赠送失败保持 `paid`，由后续退款流程另行处理。
- 不改前端界面；只同步四条错误文案。

## 8. 后续（另立文档）

1. 自动购买对账：用 `purchase_reference` / `purchased_at` 与 Steam 交易状态定期核对，
   发现长期 `purchasing` / `unconfirmed` 时告警。
2. 退款：`paid` 且长时间无法履约的订单自动退款并释放预扣。
3. 预扣对账：定时用钱包余额与未释放预扣核对，发现漂移时告警。

## 9. 实施记录（2026-11-29）

已按本文落地：

- `models.py`：`GameOrder` 新增 `reserved_cents` / `reserved_currency` /
  `reservation_released_at`；`database.py` 的 SQLite 迁移改为逐列补齐。
- `game_orders.py`：
  - 新增 `_lock`、`reserved_cents()`、`_wallet_available()`、`_release_reservation()`。
  - `create_order()` 删除库存同步与副本锁定，改为强制回源钱包余额并按可用余额预扣；
    新增 503 `balance_unavailable`、409 `insufficient_balance`、409
    `balance_currency_mismatch`。
  - `deliver_order()` 无副本时尝试自动购买；关闭或失败时写回具体错误并保持 `paid`，
    赠送成功释放预扣。
  - 取消、超时、解绑、支付时发现超时都释放预扣；旧 `gift_id` 仍会一并释放。
- `schemas.py`：`GameOrderOut` 增加三个字段，时间字段补 UTC。
- `routers/steam.py`：`_balance_for()` 增加 `db` 参数并附带
  `reserved_cents` / `available_cents`；`_purchase_state()` 优先用可用余额。
- 前端 `src/api/http.ts` 增加四条错误文案，删除旧 `out_of_stock` 文案；
  `SteamNestFrontEnd/README.md` 与后端 README 同步口径。
- 新增 `backend/app/game_cli.py`（`list-paid` / `retry`），补齐人工采购后的运维闭环。
- 币种先经 `currency_code()` 收敛为三位 ISO 代码（兼容 `¥` / `CN¥` / `RMB`），
  避免钱包页符号写法导致误判币种不一致。
- `steam_service.py` 新增自动购买：`fetch_game_details()` 返回 `packages`，
  `purchase_gift_copy()` 完成加购、init、最终价、finalize 与交易校验；结果码 25/26/73
  映射为可读文案；整笔结账共享时间预算，finalize 后异常抛 `SteamPurchaseUnconfirmed`。
- `GameOrder` 新增 `purchase_status` / `purchase_reference` / `purchase_cents` /
  `purchase_currency` / `purchased_at` / `purchase_error`；SQLite 迁移同步补齐。
- `_auto_purchase_gift()` 负责限额、频率、原子领取、采购与库存轮询；支付回调改为
  `BackgroundTasks` 后台履约，mock 支付与重试保持同步。
- 前端 `http.ts` 补齐自动购买的失败文案。
- 第二轮加固：`finalizetransaction` 只对 404/405 回退，401/403/5xx/超时转 `unconfirmed`；
  新增部分唯一索引 `uq_game_orders_active_purchase` 与 `purchase_attempts` 上限；
  `getfinalprice` 复核含税总额；`main.py` 启动 `game_orders.maintenance_loop()`
  补偿回调丢失；新增 `reset-purchase`；自动购买后重新取时间戳。

验证：

- `python3 -m compileall app`、`import app.main` 通过。
- 临时 SQLite 单测覆盖：余额不足、余额未知、币种不一致、预扣、连续下单拒绝、
  取消释放、超时释放、解绑释放、支付后 `purchase_required`、采购后重试成功、
  旧订单不占余额、`_balance_for` / `_purchase_state` 扣除预扣。
- 在 `app.db` 副本上执行 `ensure_schema_updates()`，三列均补齐且历史订单可读。
- 前端 `npm run type-check` 通过。
- 自动购买单测覆盖：关闭、单笔上限、上限为 0 不限、dry-run、成功、明确失败、
  结果未确认不重购、价格变化、日限额、扣款成功但副本未出现、后台 `deliver=False`、
  并发 `purchasing` / 中断转 `unconfirmed`。
- 结账流程单测覆盖：加购参数、init/finalize 表单、价格变化、余额不足（26）、
  外部支付、finalize 网络异常转 `unconfirmed`、404 回退、500 不回退、含税总额超标。
- 并发与补偿单测覆盖：同一账号已有 `purchasing` 时拒绝、尝试次数用尽、
  `retry_paid_orders_once()` 能把 `paid` 订单履约。

未验证：真实 Steam 会话下的余额读取、自动购买与赠送（需要有效 Cookie、钱包余额与
服务账号），这些属于部署环境验收。

## 10. 自动购买（Steam 钱包结账）

### 10.1 流程

`deliver_order()` 在库存中没有对应 appid 的可用副本、且 `STEAM_GAME_AUTO_PURCHASE`
开启时，调用 `game_orders._auto_purchase_gift()`，内部执行：

1. 复核订单与状态：`paid`、`purchase_status ∈ {none, failed, dry_run}`。
2. 校验单笔上限、日限额、最小间隔。
3. 原子领取扣款权：`UPDATE game_orders SET purchase_status='purchasing'
   WHERE purchase_status IN ('none','failed','dry_run')`，`rowcount=1` 才继续。
4. `steam_service.fetch_game_details(app_id)`，复核实时价格仍等于订单价格，
   按价格选择 `packages[].package_id`；`getfinalprice` 返回的
   `base + tax + shipping + importfee − discount` 也必须不高于订单价格。
5. `steam_service.purchase_gift_copy()`：
   - 清空账户购物车（避免把无关商品一起结账）；
   - `POST /cart/addtocart`：`subid=<package_id>`、`quantity=1`、`isgift=1`；
   - `GET /api/getcart/`：读取 `cart.gid` 与购物车价格，复核金额/币种；
   - `POST /checkout/inittransaction`：`PaymentMethod=steamaccount`、`Country`、
     `bUseRemainingSteamAccount=1`、`bIsGift=1`、`abortPendingTransactions=1`，
     返回 `transid`；
   - `GET /checkout/getfinalprice/`：确认可钱包支付（`requirecvv=0`、
     `useexternalredirect=0`、`hitminprovideramount=0`）；
   - `POST /checkout/finalizetransaction`：完成扣款；
   - `GET /api/gettransactionstatus/`：校验交易状态（校验失败不影响「已扣款」判断）。
6. 扣款成功后写入 `purchase_status=purchased`、`purchase_reference=transid`、
   `purchase_cents`、`purchased_at`，在 `STEAM_GAME_AUTO_PURCHASE_GIFT_WAIT_SECONDS`
   内轮询库存，找到副本后继续原有 `sendgift` 流程。
7. 订单赠送成功后释放余额预扣。

### 10.2 幂等与不重复扣款

- `purchasing` 是原子领取状态；多进程同时到达时只有一个能更新成功。
- 数据库还有部分唯一索引 `uq_game_orders_active_purchase`：同一服务账号只允许一个
  `purchasing` 订单，跨进程并发由数据库兜底。
- 每条订单记录 `purchase_attempts`，达到 `STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS`
  后停止自动尝试，需运维核对后用 `reset-purchase` 重置。
- `purchased` / `unconfirmed` 永不再次自动扣款：
  - `purchased`：等库存出现副本，重试只走赠送；
  - `unconfirmed`：结账已提交但结果不明，必须人工到 Steam 核对。
- `purchasing` 超过 10 分钟视为上次进程中断，转为 `unconfirmed`，不自动重试。
- 库存副本是「已经买过」的最终证据：重试时先匹配库存，有副本就不会再次购买。
- 若 `purchased` 长时间没有副本，且人工确认 Steam 侧礼物不存在，可用
  `python -m app.game_cli reset-purchase <order_id>` 清零尝试次数后重试。
- `finalizetransaction` 的网络错误、超时、401/403、5xx 一律视为 `unconfirmed`；
  只有 404/405（入口不存在）才允许安全回退到另一个结账入口。

### 10.3 失败语义

| 场景 | 订单 | `purchase_status` | 是否可自动重试 |
| --- | --- | --- | --- |
| 单笔/日限额、频率限制 | `paid` | 不变 | 调整配置后可重试 |
| 购物车/价格/币种不一致、Steam 拒绝 | `paid` | `failed` | 是 |
| 钱包余额不足、地区/币种不匹配、需外部支付 | `paid` | `failed` | 充值/调整后可重试 |
| 结账超时（尚未 finalize） | `paid` | `failed` | 是（下次会 abort 挂起交易） |
| finalize 后网络异常/结果不明 | `paid` | `unconfirmed` | **否**，需人工核对 |
| 扣款成功但副本未出现 | `paid` | `purchased` | 只重试赠送，不重复扣款 |
| 尝试次数用尽 | `paid` | `failed` | 需 `reset-purchase` |
| dry-run | `paid` | `dry_run` | 关闭 dry-run 后可重试 |

### 10.4 配置

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `STEAM_GAME_AUTO_PURCHASE` | `true` | 自动购买总开关 |
| `STEAM_GAME_AUTO_PURCHASE_DRY_RUN` | `false` | 只核对购物车价格，不扣款 |
| `STEAM_GAME_AUTO_PURCHASE_MAX_CENTS` | `0` | 单笔上限；0 = 不限 |
| `STEAM_GAME_AUTO_PURCHASE_DAILY_LIMIT_CENTS` | `0` | 每账号每日上限；0 = 不限 |
| `STEAM_GAME_AUTO_PURCHASE_MIN_INTERVAL_SECONDS` | `5` | 同账号两次扣款最小间隔 |
| `STEAM_GAME_AUTO_PURCHASE_COUNTRY` | 商店地区 | 结账国家 |
| `STEAM_GAME_AUTO_PURCHASE_TIMEOUT_SECONDS` | `45` | 单笔结账总时间预算 |
| `STEAM_GAME_AUTO_PURCHASE_GIFT_WAIT_SECONDS` | `10` | 扣款后等待副本入库 |
| `STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS` | `3` | 单笔最大自动尝试次数；0 = 不限 |
| `STEAM_GAME_AUTO_PURCHASE_RETRY_INTERVAL_SECONDS` | `60` | 后台补偿扫描间隔 |

### 10.5 支付回调

`POST /steam/orders/payment-callback` 只落 `paid` 并立即返回，使用 FastAPI
`BackgroundTasks` 在后台执行 `deliver_order_by_id()`；结账耗时不会阻塞支付方。
mock 支付与用户点「重试赠送」仍是同步执行，便于验收时立即看到结果。

进程启动时还会运行 `game_orders.maintenance_loop()`：按
`STEAM_GAME_AUTO_PURCHASE_RETRY_INTERVAL_SECONDS` 扫描 `paid` 且状态为
`none / failed / dry_run / purchased` 的订单，调用 `deliver_order_by_id()`。
这样即使支付回调的后台任务丢失、进程在履约前重启，订单仍会自动完成；
`unconfirmed` 与正在 `purchasing` 的订单不会被扫描。

### 10.6 已知限制

- 结账接口是 Steam 商店网页的内部接口，不属于官方 API；Steam 改版时可能失效，
  失败会保留订单与预扣，不会误判成功。
- 新设备/新地区可能触发 Steam Guard 邮件或验证码；当前无法自动完成人工验证，
  会以具体错误保留订单。
- 钱包地区、币种与收礼人地区不一致时，Steam 会拒绝礼物购买；错误码 25/73 已映射为
  可读文案。
- 自动购买只负责「买成礼物副本」，实际赠送仍走 `checkout/sendgift`，需要双方是好友
  且满足好友时长限制。
