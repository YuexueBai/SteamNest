# Steam 好友与游戏赠送 · AI 参考记录

> **Status: Archived（历史记录，已过时）**  
> 本文档记录的是 2026-11-13 早期版本实现，其中旧购物车（`/cart/addtocart`）、库存副本、`/pay` 接口、`clientjstoken`、`free_mode` 与旧路由文件名（`routers/steam.py`）均已下线或重构。  
> 现行权威实现请直接查阅 `backend/app/steam_service.py`（`IAccountCartService` 直发礼物）、`backend/app/service_accounts.py`、`backend/app/routers/steam_*.py`、`backend/app/routers/payments.py` 与前端独立仓库 `SteamNestFrontEnd`。

> 生成时间：2026-11-13
> 关联项目：SteamNest（需求 4）
> 用途：记录本次 Steam 好友、钱包结账与游戏赠送逻辑的参考实现，供后续复用/对照。
>
> 说明：本记录原计划保存到 `E:\projects\AutoTrade`，但当前会话没有该目录的读写权限，
> 因此暂存于 SteamNest 仓库；获得权限后可直接复制到 AutoTrade。

## 1. 能力范围

| 能力 | Steam 侧实现方式 | 说明 |
| --- | --- | --- |
| 好友列表 | `ISteamUser/GetFriendList/v1` | 需要 Steam Web API Key；好友列表私密时上游返回 401/403 |
| 好友资料 | `ISteamUser/GetPlayerSummaries/v2` | 单次最多 100 个 SteamID，需分批 |
| 服务账号好友 | `GET /profiles/<steamid>/friends/` + 社区 Cookie | 复用 AutoTrade 的登录 Cookie；无需 API Key |
| 礼物库存 | `GET /inventory/<steamid>/753/1` | 未拆开的礼物副本在 app 753、context 1；详情中带 `checkout/sendgift/<gift_id>` |
| 游戏赠送 | `POST /checkout/sendgift/<gift_id>` | Steam 无公开赠送 API，必须复用已登录商店会话（Cookie） |

## 2. Steam Web API：好友

### 2.1 获取好友列表

```http
GET https://api.steampowered.com/ISteamUser/GetFriendList/v1/?key=<API_KEY>&steamid=<SteamID64>&relationship=friend
```

响应：

```json
{
  "friendslist": {
    "friends": [
      {"steamid": "76561198000000000", "relationship": "friend", "friend_since": 1700000000}
    ]
  }
}
```

要点：

- `friend_since` 是 Unix 秒，需要转换为 UTC 时间。
- 好友列表/个人资料为私密时，Steam 返回 401 或 403，应提示用户把资料设为公开。
- API Key 在 <https://steamcommunity.com/dev/apikey> 申请。

### 2.2 获取玩家资料

```http
GET https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/?key=<API_KEY>&steamids=id1,id2,...
```

常用字段：`personaname`、`profileurl`、`avatarfull`、`personastate`、
`gameid`、`gameextrainfo`。

- `personastate`：0 离线、1 在线、2 忙碌、3 离开、4 打盹、5 想交易、6 想玩游戏。
- 单次最多 100 个 ID，超过需要分批请求后合并。

### 2.3 通过服务账号 Cookie 读取好友（复用 AutoTrade 登录态）

目标服务账号的好友也可以不依赖 API Key，直接用该账号已登录的社区 Cookie 抓取：

```http
GET https://steamcommunity.com/profiles/<SteamID64>/friends/?l=english
Cookie: sessionid=...; steamLoginSecure=<SteamID64>||<token>
```

- 好友块为 `<div class="friend_block_v2" data-steamid="<SteamID64>">`，
  昵称在 `friend_block_name` 中，头像与主页链接也在块内。
- 页面重定向到 `/login/` 说明 Cookie 失效；出现 `profile_private_info` 说明资料/好友列表私密。
- 服务账号 SteamID64 优先取配置，否则从 `steamLoginSecure` 的前半段解析。
- Cookie 可直接复用 AutoTrade 保存的值（支持原始串、JSON、Netscape cookies.txt），
  只保存在服务端，不下发前端。

读取到的好友 ID 与 `steam_accounts.steam_id` 做匹配，即可得到「服务账号好友 → 站点账号」映射。

### 2.4 发起与取消好友请求（需求 6）

Steam 没有公开的好友请求 Web API，社区页面使用以下 AJAX 动作（均需登录 Cookie 中的
`sessionid`，请求头带 `X-Requested-With: XMLHttpRequest`）：

```http
POST https://steamcommunity.com/actions/AddFriendAjax
Cookie: sessionid=...; steamLoginSecure=...
Content-Type: application/x-www-form-urlencoded

sessionid=<sessionid>&steamid=<目标 SteamID64>&accept_invite=0
```

```http
POST https://steamcommunity.com/actions/RemoveFriendAjax
Cookie: sessionid=...; steamLoginSecure=...
Content-Type: application/x-www-form-urlencoded

sessionid=<sessionid>&steamid=<目标 SteamID64>
```

- 成功时返回 JSON `{"success": true}`；失败时读取 `message` / `errmsg`。
- `AddFriendAjax` 的常见失败原因：已是好友、好友位已满、请求过于频繁。
- 发出去但未被接受的好友请求也占用好友位，因此本项目把 pending 请求持久化，
  超过 5 分钟未处理时调用 `RemoveFriendAjax` 撤回；撤回前先实时读取服务账号好友页，
  若对方已经接受则记为 accepted，避免误删好友。
- 好友页与服务账号好友列表持久化到 `service_friends` 表（含同步状态），
  API 默认读缓存，后台任务按 TTL 刷新。

## 3. 礼物库存

### 3.1 库存接口

```http
GET https://steamcommunity.com/inventory/<SteamID64>/753/1?l=schinese&count=2000
```

- `753` 是 Steam 平台 appid，`1` 是礼物 context。
- 返回 `assets` 与 `descriptions`，按 `appid_classid_instanceid` 关联。
- 分页字段：`more_items`、`last_assetid`，使用 `start_assetid` 继续请求。

### 3.2 识别礼物与 gift_id

在礼物描述中搜索以下任一形式的链接/字段：

```text
https://store.steampowered.com/checkout/sendgift/<gift_id>
gift_id=<gift_id>
```

`gift_id` 即后续赠送接口路径中的数字。礼物名称通常形如 `Gift: 游戏名`
（中文库存为 `礼物：游戏名`），展示前可去掉前缀。

`market_fee_app` 可作为礼物对应的游戏 appid（不是 `appid`，礼物条目的 appid 是 753）。

## 4. 游戏赠送

### 4.1 前置条件

1. 赠送账号库存中存在未拆开的礼物副本（通过库存接口获得 `gift_id`）。
2. 收礼人必须是赠送账号的 Steam 好友。
3. 服务器持有该账号已登录 Steam 商店的 Cookie：
   - `sessionid`
   - `steamLoginSecure`（形如 `<SteamID64>||<token>`）

### 4.2 请求

```http
POST https://store.steampowered.com/checkout/sendgift/<gift_id>
Content-Type: application/x-www-form-urlencoded
Cookie: sessionid=<sessionid>; steamLoginSecure=<steamLoginSecure>

GiftRecipient=<收礼人 SteamID64>
GiftRecipientName=<收礼人昵称>
GiftRecipientEmail=
GiftMessage=<留言>
GiftSignature=<签名>
GiftSentiment=0
sessionid=<sessionid>
```

### 4.3 结果判定

- 成功：最终 URL 包含 `sendgiftsuccess`，或页面出现 “gift has been sent” / “礼物已送出”。
- 登录失效：被重定向到 `/login/` 或 `login.steampowered.com`，应提示更新 Cookie。
- 失败：页面包含 “There was a problem” / “unable to send” / “无法赠送”等文案。
- **无法确认成功时不要当作成功处理**，避免重复赠送；应记录失败并提示用户到 Steam 库存核对。

## 4.4 自动购买（钱包结账，内部接口）

Steam 没有公开的「购买游戏」Web API，自动购买复用商店网页的结账链路（非官方接口，
页面改版时可能失效）。服务账号需要已登录的商店会话与足够钱包余额。

```http
POST https://store.steampowered.com/cart/addtocart
Content-Type: application/x-www-form-urlencoded

action=add_to_cart
subid=<package_id>
quantity=1
isgift=1
sessionid=<sessionid>
```

```http
GET https://store.steampowered.com/api/getcart/?cc=CN&l=english
```

- 返回 `cart.gid`（64 位购物车 ID）与 `packages[].price.final` / `currency`；
  加购后必须用它复核金额与币种，与订单快照不一致时立即中止。

```http
POST https://checkout.steampowered.com/checkout/inittransaction
Content-Type: application/x-www-form-urlencoded

gidShoppingCart=<cart.gid>
gidReplayOfTransID=-1
bUseAccountCart=1
PaymentMethod=steamaccount
Country=CN
bUseRemainingSteamAccount=1
bIsGift=1
abortPendingTransactions=1
sessionid=<sessionid>
```

- `success=1` 时返回 `transid`；`purchaseresultdetail` 非 0 表示失败。
- 常见结果码：25 钱包地区不一致、26 余额不足、73 钱包币种不一致。

```http
GET https://store.steampowered.com/checkout/getfinalprice/?count=1&transid=<transid>&purchasetype=gift&microtxnid=-1&cart=<cart.gid>&gidReplayOfTransID=-1
```

- `requirecvv` / `useexternalredirect` / `hitminprovideramount` 非 0 时说明当前会话
  不能用钱包直接完成，应在 finalize 前中止。

```http
POST https://checkout.steampowered.com/checkout/finalizetransaction
Content-Type: application/x-www-form-urlencoded

sessionid=<sessionid>
transid=<transid>
```

- 成功后游戏以礼物副本进入服务账号库存，再按第 4.2 节赠送。
- finalize 的网络错误/5xx 无法判断是否已扣款，必须按「未确认」处理，禁止自动重试扣款；
  1 分钟后再用 `GET /api/gettransactionstatus/?cc=CN&l=english&transid=<transid>`
  核对交易状态。
- 加购前应清空账户购物车，避免把无关商品一起结账；`abortPendingTransactions=1`
  会撤销上一笔未完成的挂起交易。

## 5. 安全与工程约束

- `steamLoginSecure` 等同于账号登录态，只能存放在服务端环境变量/密钥管理中，不能下发给前端。
- 赠送接口不是官方 API，Steam 页面结构可能变化；应把解析失败视为失败并保留错误记录。
- 好友列表与库存缓存要绑定到具体的站点账号 + SteamID64；解绑时清理好友缓存，赠送历史保留。
- 所有 SteamID 输入先统一换算为 SteamID64 再入库；支持 17 位 ID、`/profiles/<id>` 链接、
  `STEAM_0:x:y`、`[U:1:z]`。

## 6. SteamNest 实现映射

| 文件 | 内容 |
| --- | --- |
| `backend/app/steam_service.py` | Steam Web API 好友/资料、库存解析、sendgift 表单赠送、AddFriendAjax / RemoveFriendAjax |
| `backend/app/service_friends.py` | 服务账号好友长期缓存、成为好友时间记录与同步状态 |
| `backend/app/gift_eligibility.py` | 需求 8：好友时长与赠送资格判断 |
| `backend/app/friend_requests.py` | 好友请求发起/取消、5 分钟超时清理、后台维护循环 |
| `backend/app/models.py` | `SteamFriend`、`ServiceFriend`、`ServiceFriendship`、`ServiceFriendSync`、`ServiceFriendRequest`、`GameOrder` |
| `backend/app/schemas.py` | 好友/好友请求/赠送资格/游戏订单的请求与响应模型 |
| `backend/app/routers/steam.py` | `/steam/friends`、`/steam/service/friends`、`/steam/friend-requests`、`/steam/gift-eligibility`、`/steam/games`、`/steam/orders` |
| `backend/app/main.py` | 应用生命周期内启动/停止好友缓存、请求与订单维护任务 |
| `backend/app/config.py` | API Key、服务账号 Cookie、商店会话、好友请求超时、赠送资格、自动购买、缓存 TTL 等环境变量 |
| `frontend/` | 游戏选择与余额结算、服务账号好友匹配、好友请求状态、赠送资格与订单展示 |

对外接口：

- `GET /steam/friends?refresh=true|false`
- `GET /steam/service/friends?refresh=true|false`（默认读长期缓存；实时回源后更新缓存）
- `GET/POST/DELETE /steam/friend-requests`（服务账号 → 绑定账号的好友请求）
- `GET /steam/gift-eligibility?refresh=true|false`（赠送资格、好友时长与钱包余额）
- `GET /steam/gift-providers`（可选服务账号、资格与钱包余额）
- `GET /steam/games/featured`、`GET /steam/games`、`GET /steam/games/{app_id}`
- `GET/POST /steam/orders`、`POST /steam/orders/{id}/pay|cancel|gift`

## 7. 已知限制

- Steam Web API Key 只用于好友/资料读取，不能用于赠送；服务账号好友页改用 Cookie 读取，
  不受 API Key 限制，但 Cookie 过期后需要重新从 AutoTrade 同步。
- 服务账号好友页返回的是公开昵称/头像，站点账号匹配只依据 SteamID64。
- 赠送为同步调用（支付回调走后台任务），受 `STEAM_HTTP_TIMEOUT_SECONDS` 限制；生产环境可改造为异步任务队列。
- 未实现礼物退款、撤销、批量赠送；失败重试可通过订单重试接口发起。
- 好友请求使用 Steam 社区内部 AJAX 接口，不是官方 API，页面/接口变化时解析可能失效；
  撤回时若无法读取服务账号好友页，会保留 pending 并交给下一轮后台任务重试，避免误删已接受的好友。
- 后台维护任务按进程运行；多 worker 部署时每个进程都会执行，建议只启用一个维护实例或改用外部任务队列。

## 8. 赠送资格判断（需求 8）

### 8.1 背景与结论

Steam 对「新加好友」赠送礼物存在时间限制（用户侧经验为成为好友满 1 个月），
目的是防止新账号利用好友赠送转移礼物。Steam 没有公开的官方接口可以查询
「当前账号能否给某个好友赠送礼物」。

可用的判断信号按可靠性排序：

| 信号 | 来源 | 说明 |
| --- | --- | --- |
| `friend_since` | `ISteamUser/GetFriendList/v1` | 精确的成为好友时间；要求目标账号好友列表公开 |
| 用户侧 `friend_since` | 需求 3 的 `steam_friends` 缓存 | 绑定账号好友列表里服务账号的成为好友时间，与上一项等价 |
| 好友请求接受时间 | `service_friend_requests.resolved_at` | 项目内记录；检测到接受的时间不早于真实成为好友时间 |
| 首次观察到好友 | `service_friendships.first_seen_at` | 项目第一次在服务账号好友缓存中看到该好友 |
| 赠送接口返回文案 | `checkout/sendgift/<gift_id>` | 只有真正提交赠送时才校验，属于事后判断 |

Steam 社区好友页（`/profiles/<steamid>/friends/`）不展示成为好友时间，因此项目
新增 `service_friendships` 表记录项目内观察到的好友关系时间，并在刷新服务账号
好友缓存时尝试通过 Steam Web API 补齐 `friend_since`。

### 8.2 赠送前判断

`gift_eligibility.check_service_gift_eligibility()` 的规则：

1. 双方必须仍是好友（服务账号好友缓存中有目标 SteamID64）；
2. `STEAM_GIFT_MIN_FRIEND_DAYS <= 0` 时关闭时长检查；
3. 优先使用 `friend_since`（Steam API / 用户好友缓存）；
4. 否则取项目记录时间中最晚的一个作为「成为好友时间上界」，估算出的好友时长
   只会偏短，不会把不满足条件的账号误判为满足；
5. 无法确认时间时，默认阻止；配置 `STEAM_GIFT_ALLOW_UNKNOWN_FRIEND_SINCE=true`
   可放行；
6. 下单（`POST /steam/orders`）与赠送（`deliver_order`）前都会调用，未满足时
   返回 409 且不锁定/不赠送礼物。

`GET /steam/gift-eligibility?refresh=true` 会实时刷新服务账号好友缓存并补齐
`friend_since`，供前端展示还需等待多少天。

### 8.3 赠送接口侧判断

`POST /checkout/sendgift/<gift_id>` 是 Steam 真正执行赠送的入口，页面没有稳定的
错误码。`steam_service` 会按中英文案识别好友时长限制（如 friends for at least /
30 days / 成为好友满 30 天），命中时返回
`SteamServiceError(code="friend_duration_restricted")`。业务层会：

- 将订单保留在 `paid` 状态，写入统一的「好友时长不足」错误；
- 不把失败当作成功，避免重复赠送；
- 等待好友时长满足后由用户重试，或交给后续退款流程。

### 8.4 付费与退款扩展

需求 7 的支付接口（`/steam/orders/{id}/pay`、`/steam/orders/payment-callback`）
保持不变，属于「先付款、后赠送」的入口。当前不在支付前强制要求 Steam 接口确认，
因为无法可靠预检；后续如果服务支持免费退款，可以在 `deliver_order` 返回
`friendship_too_recent` / `friend_duration_restricted` 时自动把 `paid` 订单转为
退款，而不需要改动现有支付接口。

### 8.5 已知限制

- 服务账号好友列表不公开或未配置 `STEAM_API_KEY` 时，只能依赖项目内记录；
  项目首次部署前就已存在的好友会被当作「刚刚观察到」，需要等待一个完整周期。
- 如果好友关系在两次缓存同步之间被删除并重新添加，且 Steam API 不可用，
  项目记录可能沿用旧时间；配置 API Key 并保持服务账号好友列表公开可避免。
- Steam 页面文案变化会导致 `friend_duration_restricted` 识别失效；此时仍会作为
  普通赠送失败处理，订单保持 `paid`，不会误报成功。

## 9. Steam 社区奖励（需求 10）

### 9.1 接口与 token

社区奖励走 Steam 内部的 `ILoyaltyRewardsService`（基础地址
`https://api.steampowered.com/ILoyaltyRewardsService`），需要服务账号的
`access_token`（webapi token）与 SteamID64：

| 接口 | 用途 | 关键参数 |
| --- | --- | --- |
| `GetSummary/v1` | 服务账号当前 Steam 点数 | `access_token`、`steamid` |
| `GetReactionConfig/v1` | 当前可购买的奖励配置 | 同上 |
| `GetReactions/v1` | 目标资料已获得的奖励 | `target_type=3`、`targetid=<SteamID64>` |
| `AddReaction/v1` | 赠送一个奖励（POST） | `reactionid`、`target_type=3`、`targetid` |

`target_type=3` 表示个人资料。奖励配置里只保留 `purchaseable=true`、
`valid_target_types` 含 3、`available_until` 为 0 或未来的条目。

webapi token 优先从商店页面
`https://store.steampowered.com/points/shop/c/awards/` 的
`data-loyaltystore="{...webapi_token...}"` 解析（HTML 实体反转义后 JSON 解析）；
失败时回退 `https://steamcommunity.com/chat/clientjstoken`。两种方式都失效或页面
重定向到登录页时，视为服务账号 Cookie 失效。

### 9.2 SteamNest 实现映射

| 文件 | 内容 |
| --- | --- |
| `backend/app/award_service.py` | 账号配置解析、token 获取与缓存、点数/奖励查询、AddReaction |
| `backend/app/award_orders.py` | 定价、点数占用、offer、订单创建、交付对账与重试、超时取消 |
| `backend/app/routers/awards.py` | `/steam/awards` 用户接口 |
| `backend/app/routers/admin.py` | `/admin/awards/pricing` 管理接口（X-Admin-Token） |
| `backend/app/models.py` | `AwardPricing`、`AwardOrder`、`AwardOrderItem` |
| `frontend/` | 奖励勾选、服务账号选择、订单进度/重试与定价管理面板 |

### 9.3 交付与一致性

1. 下单在进程内 `RLock` 内复核绑定、服务账号、目标公开、奖励剩余、点数与未完成订单。
2. 可用点数 = 实时点数 − 未完成订单（`pending_payment` / `paid` /
   `partially_delivered` / `failed`）中 `pending` / `failed` 项的点数之和。
3. 免费订单创建即 `paid` 并同步交付；收费订单 900 秒未支付自动取消并释放占用。
4. 交付前 `GetReactions` 对账，目标已获得的项直接标记 `sent`，避免重复赠送。
5. `AddReaction` 成功后不直接信任返回值；交付后再次 `GetReactions`，只有确认出现的
   `reactionid` 才标记 `sent`。部分成功为 `partially_delivered`，全部失败为 `failed`。
6. 重试只处理 `pending` / `failed` 项，已 `sent` 项永不重复赠送。

### 9.4 已知限制

- `ILoyaltyRewardsService` 是内部接口，token 提取与字段可能变化；代码集中在
  `award_service.py`，便于快速修复。
- `AddReaction` 不可撤销，部分失败没有自动退款；订单快照与逐项结果用于审计。
- 点数在预览、下单、交付之间可能变化；单进程锁与交付前复核可降低超卖风险，
  多进程部署需要数据库行锁或分布式锁。
- 免费期可能被滥用消耗点数；本期用「收礼人必须与站点绑定账号一致」降低刷号风险，
  后续可增加每账号每日限购。
- 同步交付 12 项约 18 秒，网关超时较短时需改为后台任务 + 轮询。
- 本期只支持人民币（CNY）与每 1000 点计价，海外渠道与整套美元定价未实现。
