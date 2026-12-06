# 游戏赠送演进调研与架构留档：链接解析、多购买项选择与捆绑包去重报价

> **Status: Archived（已落地实现，仅作设计背景留档）**  
> 现行代码位于 `backend/app/routers/steam_games.py`、`backend/app/game_orders.py`、`backend/app/steam_service.py` 与前端 `src/composables/useGameOptionPicker.ts`。
>
> 记录时间：2026-12-02
>
> 关联代码：
> - 后端：`SteamNest/backend/app/routers/steam.py`、`steam_service.py`、`game_orders.py`、`models.py`
> - 前端：`SteamNestFrontEnd/src/components/games/GameSelectionPanel/`、`GamePurchaseDialog/`、`composables/useGameShop.ts`
> - 历史文档：`SteamNest/design/game-gifting-balance-fulfillment.md`

---

## 1. 背景与目标流程

本地全量游戏目录（「全部」/ `ISteamApps/GetAppList/v2`）已于本轮精简移除。后续游戏赠送的主流程调整为：

1. **搜索或粘贴 Steam 商店链接**：用户输入游戏名搜索，或直接粘贴 Steam 商店链接（支持 `/app/`、`/sub/`、`/bundle/`）。
2. **多购买项选择**：同一款游戏在 Steam 商店页往往有多个购买项（标准版、豪华版、季票、DLC、合集 Package、捆绑包 Bundle），用户需先选定具体购买项。
3. **捆绑包扣除客户已有项后再报价付费**：当用户选择「凑齐一套（Complete the Set）」类捆绑包时，需结合客户（收礼人）Steam 库中已拥有的项目，先在 Steam 侧核算出扣除已有项后的实际价格，再向用户展示付费金额并进入支付流程。

---

## 2. Steam 机制与接口查证结论

### 2.1 Steam 商店三类购买实体

| URL 形态 | 实体类型 | 标识字段 | 说明 |
| --- | --- | --- | --- |
| `store.steampowered.com/app/<id>/...` | App（游戏 / DLC / 原声带等） | `app_id` | 展示主体，本身不可直接加购，商店页下挂载 1 个或多个 `package_id` / `bundle_id` |
| `store.steampowered.com/sub/<id>/...` | Package（固定套餐 / 订阅包） | `package_id` (`subid`) | 固定价格，可赠送；**不会**扣除收礼人已拥有的子项（重复项通常不补发副本） |
| `store.steampowered.com/bundle/<id>/...` | Bundle（捆绑包） | `bundle_id` | 分为 **Complete the Set**（动态去重定价）和 **Must Purchase Together**（全买固定折扣）两类 |

### 2.2 捆绑包（Bundle）赠送与去重规则

经查证 Steamworks 官方捆绑包文档及 Steam 现行商店策略：

1. **Complete the Set（凑齐一套 / 个性化捆绑包）**
   - **支持赠送**：Steam 已支持将 Complete the Set 捆绑包作为礼物赠送给好友（历史上曾限制不可赠送，Valve 已更新支持）。
   - **动态扣除机制**：在购物车/结账阶段选定收礼好友后，Steam 会检查**收礼人**账号已拥有的条目，自动剔除已拥有内容并按剩余项目重算捆绑包折扣后的实付价格。
   - **核心限制与前提**：
     - **隐私可见性**：若收礼人的 Steam「游戏详情（Game details）」设为私密（服务账号不可见），Steam 无法可靠识别其已有内容，可能导致无法扣除（显示全价或校验失败）。
     - **已全部拥有**：若收礼人已拥有捆绑包内的全部项目，无法赠送。
     - **跨区差价 / 区域锁**：服务账号与收礼账号商店区域不一致时，可能触发跨区补差价（按较高区价格结算）或因发行商区域限制无法赠送。

2. **Must Purchase Together（必须一起购买捆绑包）**
   - **不支持扣除已有项**：全有或全无模式。
   - 若收礼人已拥有包内任意一项，Steam 会阻止赠送；只有在收礼人一项都未拥有时才可整包赠送。

### 2.3 获取全部购买项的接口对比

| 接口 | 是否需 API Key | 覆盖范围 | 局限性 |
| --- | --- | --- | --- |
| `store.steampowered.com/api/appdetails?appids=<id>`（现有） | 否 | `package_groups[].subs[]` 中的 `packageid` | **不返回**挂在该游戏商店页上的 `bundleid`（捆绑包）；批量能力差 |
| `api.steampowered.com/IStoreBrowseService/GetItems/v1/` | 否 | 同时支持 `ids: [{appid}, {packageid}, {bundleid}]`，开启 `include_all_purchase_options`、`include_included_items`、`include_assets` 后返回 `purchase_options`（覆盖 `packageid` 与 `bundleid`）、价格、折扣、`is_giftable`、内含子项 | 属 Steam Store WebUI 内部服务接口，字段可能随 Steam 前端微调；需实测确认对 `appid` 是否返回商店页全部关联 bundle |
| 商店页 HTML（`store.steampowered.com/app/<id>/`、`/bundle/<id>/`） | 否 | 与用户浏览器看到的购买块 100% 一致（含 `data-ds-bundleid`、`data-ds-bundle-data`、购买项文案） | 解析成本略高，易受年龄验证 Cookie（`birthtime` / `wants_mature_content`）和 HTML 结构调整影响，适合作为补全或兜底 |

### 2.4 捆绑包去重报价与结账接口（与现有实现的根本差异）

#### 现有代码 (`backend/app/steam_service.py`) 的缺口

1. **商品粒度太粗**：`fetch_game_details()` 只按 `app_id` 取单一 `price_overview`，虽提取了 `package_groups` 里的 `package_id`，但丢弃了 `option_text`、`percent_savings_text`、`is_free_license` 等选项信息，也完全没有 `bundle_id`。
2. **下单模型写死单品游戏**：`POST /steam/orders` 只接收 `app_id`，`game_orders.py` 硬性拦截 `type != "game"`（会拒绝 DLC / 套餐 / 捆绑包），履约时靠比对订单金额去反猜 `package_id`。
3. **加购与结账接口已过时且未绑定收礼人**：
   - `purchase_gift_copy()` 当前调用旧版 `/cart/addtocart`（仅传 `subid`、`isgift=1`，无 `bundleid`、无收礼人 ID）+ `/api/getcart/` + `/checkout/inittransaction`（无 `GifteeAccountID`），并假设买完后进入服务账号 753/1 库存再调用 `checkout/sendgift/<gift_id>`。
   - **关键事实**：Complete the Set 捆绑包（以及 Steam 现行直发礼物流）**必须指定收礼人（`accountid_giftee` / `GifteeAccountID`）**，由 Steam 按该收礼人动态算价并直接发送礼物，不会变成通用库存副本。

#### 现代 Steam 购物车与结账接口（待实测验证）

1. **加购 / 查车（`IAccountCartService`）**
   - `POST https://api.steampowered.com/IAccountCartService/AddItemsToCart/v1/?access_token=<store_token>`
     - `input_json` 支持 `items: [{ packageid, bundleid, is_gift: true, gift_info: { accountid_giftee, gift_message, gifteename, ... } }]`（`access_token` 可复用现有 `award_orders` 已跑通的商店 JWT 提取/刷新链路）。
   - `GET https://api.steampowered.com/IAccountCartService/GetCart/v1/?access_token=<store_token>`
   - 移除/清空：`IAccountCartService/RemoveItemFromCart/v1` 或 `DeleteCart/v1`。
2. **结账试算与扣款（`checkout`）**
   - `checkout/inittransaction`（携带 `gidShoppingCart`、`bUseAccountCart=1`、`bIsGift=1`、`GifteeAccountID`、`GifteeName`、`GiftMessage`、`GiftSignature`、`PaymentMethod=steamaccount`）
   - `checkout/getfinalprice` → 返回 Steam 最终实扣金额（已包含收礼人已有项扣除、跨区调价、税费等）以及不可购原因码。
   - `checkout/finalizetransaction` → 实际钱包扣款并直接发送礼物给收礼人。

---

## 3. 架构设计与关键问题（留档待拍板）

### 3.1 为什么不能只靠后端自己算捆绑包扣除价？

本地公式估算（`总价 - 已拥有子项单价` 再乘捆绑包折扣）存在多处与 Steam 实际结算不一致的边缘情况：
- 子项可能属于多级包或含免费/不可单买条目；
- Steam 存在地区最低售价限制（折后低于最低价阈值时 Steam 会自动抬价或禁止购买）；
- 跨区赠送时 Steam 会动态匹配较高区价格；
- 客户临时在 Steam 购入了某项或促销刚好变更。

**结论**：
- **展示明细（辅助）**：可用 `IStoreBrowseService/GetItems/v1` 拉取捆绑包内含子项清单，结合收礼人已拥有游戏列表标注「客户已拥有 / 本次补齐」。
- **最终应付金额（权威）**：必须由**服务账号走 Steam 购物车/结账试算**（`AddItemsToCart` + `GetCart` / `getfinalprice`，不执行 `finalizetransaction`）拿到 Steam 原生实付价，再呈现给用户确认支付。

### 3.2 服务账号购物车互斥（高优先级工程风险）

一个 Steam 服务账号在同一时刻只有 **1 个全局购物车**：
- 若用户 A 正在对某捆绑包试算报价，同时用户 B 使用同一个服务账号发起试算或自动购买扣款，两者会互相污染购物车（甚至误把 A 试算的商品一起结账）。
- **必须约束**：
  1. 为每个 `service_steam_id` 维护独立的**购物车互斥锁**（进程内锁 + 多进程时需 Redis 分布式锁）。
  2. 报价试算流程严格遵循：`加锁 → 清空购物车 → 加入目标项（带收礼人）→ 读取 Steam 试算价格 → 立即移出购物车 → 释放锁`。
  3. 报价接口加短缓存（例如按 `(service_steam_id, recipient_steam_id, item_type, item_id)` 缓存 30~60 秒），减少高频重复操作 Steam 购物车并降低风控概率。
  4. 自动购买扣款前依然执行「清空购物车 + 核对最终价格与订单快照一致」，价格上涨或币种变化立即中止（沿用现有 `purchase_price_changed` 保护）。

### 3.3 报价有效期与下单后变价处理

用户看到扣除后价格 → 下单 → 完成站点支付之间存在时间窗（当前预扣超时为 15 分钟）：
- 在此期间，若用户在 Steam 自己买了包内某项、收到别人赠送、或 Steam 促销结束，实际扣款价格可能变化。
- **处理策略**：
  - 报价接口返回 `quote_price_cents`、`quote_currency`、`expires_at`（建议 5~10 分钟）。
  - 下单时以权威试算价作为订单快照并预扣服务账号余额；支付后自动购买前再次校验 Steam 实付价：
    - 实付价 > 订单价：中止扣款，保持 `paid` 并提示价格已变动（走退款或补差流程）；
    - 实付价 <= 订单价：可继续履约并如实记录 `purchase_cents`（或按业务策略决定是否退差价）。

---

## 4. 联调前必须实测验证的清单（Verification Checklist）

在正式写代码之前，需要用真实服务账号 Cookie + 测试收礼账号在 Steam 实测以下 6 项并记录原始 JSON 响应：

- [ ] **实测 1**：`IStoreBrowseService/GetItems/v1` 传入 `appid` + `include_all_purchase_options: true`，确认返回体是否同时包含该商店页的 `packageid` 和 `bundleid`，以及是否含中文文案与 `is_giftable` 字段。
- [ ] **实测 2**：`IStoreBrowseService/GetItems/v1` 传入 `bundleid` + `include_included_items: true`，确认如何区分 `Complete the Set` 与 `Must Purchase Together`（字段名及取值）。
- [ ] **实测 3**：使用服务账号的 `store_token` 调用 `IAccountCartService/AddItemsToCart/v1`（传入 `bundleid`、`is_gift: true`、`gift_info.accountid_giftee`）和 `GetCart/v1`，验证：
  - `GetCart/v1` 返回的 line item 价格是否**已经扣除了收礼人已拥有的项目**？
  - 如果 `GetCart/v1` 未扣除，走到 `checkout/inittransaction` + `checkout/getfinalprice` 时是否完成扣除？
- [ ] **实测 4**：将收礼人 Steam 隐私「游戏详情」分别设为 **公开 / 仅好友可见 / 私密**，观察 Steam 试算接口的返回值与错误码差异，确定给用户的前端引导文案。
- [ ] **实测 5**：测试收礼人已拥有 **全部项目**（CTS）和 **部分项目**（MPT）时，Steam 试算接口返回的具体错误码，做好错误分类映射。
- [ ] **实测 6**：验证带 `GifteeAccountID` 的 `checkout/finalizetransaction` 直发赠送成功后，是否直接送达收礼人（不落 753/1 库存），以及 `purchase_status=unconfirmed` 时的对账方式（如查交易历史或已发送礼物记录）。

---

## 5. 建议分期实现路线

### Phase 1：链接解析 + 多购买项（Package / Sub）选择

- **后端**
  - 新增解析接口（如 `POST /steam/games/resolve`）：识别 `app` / `sub` / `bundle` 链接或纯 ID，返回目标基础信息及可选购买项列表（`option_type`、`package_id` / `bundle_id`、`title`、`price`、`is_giftable`、`bundle_type`）。
  - 扩展 `GameOrder` 数据模型：新增 `item_type`（`package` / `bundle`）、`package_id`、`bundle_id`、`option_name` 字段（兼容旧订单 `app_id`）；放开合理的 DLC / 套餐类型校验。
  - `POST /steam/orders` 支持传入明确的 `item_type` + `package_id`（Phase 1 暂对 `bundle` 提示即将支持或进入 Phase 2）。
- **前端**
  - 搜索框支持直接粘贴 Steam 商店链接（前端自动识别或统一透传给后端解析）。
  - 选中游戏/链接后，在购买项区域或确认弹层展示该游戏的全部可购买项（版本名称、原价、折后价、折扣标签），由用户单选后再展示应付价格并下单。

### Phase 2：捆绑包（Bundle）按收礼人去重报价 + 直发结账

- **后端**
  - 新增实时试算报价接口（如 `POST /steam/games/quote`）：按 `(service_steam_id, recipient_steam_id, item_type, item_id)` 加服务账号购物车互斥锁，向 Steam 试算扣除收礼人已有项后的真实应付金额，同时返回已拥有/待补齐子项摘要与不可购原因。
  - 升级 `steam_service.py` 自动购买链路至 `IAccountCartService` + 直发 `checkout`（支持 `packageid` 与 `bundleid` 绑定 `GifteeAccountID` 直接结账赠送），履约成功直接流转 `gifted`，不再强依赖 753/1 库存中转。
- **前端**
  - 选择捆绑包后自动触发（或点击触发）「按我的 Steam 库核算实际价格」，清晰展示：捆绑包原价、已拥有项扣除明细、最终应付金额、报价有效期；若收礼人游戏库私密导致无法扣除，给出明确提示与 Steam 隐私设置指引。
