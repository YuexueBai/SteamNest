# 社区奖励「服务账号可赠送集合」落地设计

> 本文是给**无上下文执行者**的完整实现说明。按顺序做完 Part A（后端）和 Part B（前端）即可，
> 不需要再参考其他文档。所有决策已锁定，执行时不要再加兼容分支、默认值或旧逻辑回退。

## 0. 仓库与前置

| 仓库 | 路径 | 技术栈 |
| --- | --- | --- |
| 后端 | `E:\projects2\SteamNest` | FastAPI + SQLAlchemy + Pydantic v2 |
| 前端 | `E:\projects2\SteamNestFrontEnd` | Vue 3 + TypeScript + Pinia |

本文只涉及 `GET /steam/awards/offer` 的 `providers[]` 契约，以及前端对它的消费。
没有数据库迁移，没有新增依赖。

---

## 1. 背景（执行者必读）

Steam 社区奖励（Community Awards）由服务账号用自己的 Cookie + webapi token 调用
`ILoyaltyRewardsService` 内部接口赠送：

- `GetSummary` → 服务账号当前 Steam 点数。
- `GetReactionConfig` → 当前可购买的荣誉目录（`reactionid` / `points_cost`）。
- `GetReactions`（带 `targetid`）→ **某个个人资料已经获得的 reactionid 集合**。
- `AddReaction`（带 `targetid`）→ 赠送。不可撤销，以回查 `GetReactions` 确认为准。

Steam 没有「按收礼人返回可赠送列表」的接口。所谓「可赠送」是站内合成出来的：

```
该账号对当前收礼人可赠送 = 目录 − 收礼人已获得 − 本站该账号已确认赠送 − 该账号点数买不起
```

现状（后端 `backend/app/award_orders.py`）：

- `build_offer()`（约 473 行）是所有逻辑的入口：读取收礼人资料、拉目录和已获得集合、
  逐账号读点数、计算价格，返回 `AwardOfferOut`。
- `_read_target_awards()`（约 451 行）用第一个可用服务账号调用
  `award_service.fetch_target_reactions()`，得到收礼人已获得集合。
- `remaining = 目录 − 已获得`（约 486 行）。`offer["awards"]` = `remaining`，
  `offer["award_catalog"]` = 全目录并带 `obtained` 标记。
- 每个 provider 目前只有点数、`reserved_points`、`selectable`、`reason`。

现状（前端 `SteamNestFrontEnd`）：

- `src/composables/useCommunityAwards.ts` 在本地用「目录 − obtained − 点数预算 −
  localStorage 赠送历史」推算可赠送集合。
- `src/stores/awardGiftHistory.ts` 用 `steamnest.awards.giftHistory.v1` 记录已赠送项，
  换设备即丢失，且不是权威数据。
- 结果是：服务账号不可赠送时只能显示灰色 `unknown`，无法表达「该收礼人已全有」。

本次目标：后端在 `providers[]` 中直接给出**权威的两份集合**，前端删除本地推算与本地历史。

---

## 2. 最终 API 契约（锁定）

`GET /steam/awards/offer` 的每个 `providers[]` 元素新增两个**必填**字段：

```json
{
  "steam_id": "7656119...",
  "nickname": "服务账号 A",
  "avatar_url": "https://...",
  "points": 12000,
  "reserved_points": 0,
  "available_points": 12000,
  "selectable": true,
  "reason": "ok",

  "giftable_reactionids": ["123", "456"],
  "gifted_reactionids": ["789"]
}
```

### `giftable_reactionids`

- 语义：**该服务账号、对当前收礼人、按满额 `available_points`，现在能成功赠送的荣誉 ID**。
- 计算：`remaining` 中满足 `points_cost <= available_points` 且不在该账号
  `gifted_reactionids` 里的项。
- 顺序：跟随 `offer["awards"]`（按 `points_cost`、`reactionid` 升序）。
- 以下情况必须为 `[]`：
  - 点数读取失败（`cookie_expired` / `points_unavailable`）；
  - 服务账号就是收礼人本人（`target_is_provider`）。
  - 注意：`reason == "insufficient_points"` 但仍有部分便宜荣誉买得起时，
    **不是空数组**，只包含买得起的那些。

### `gifted_reactionids`

- 语义：**本站已确认由该服务账号交付给当前收礼人的荣誉 ID**。
- 数据源：站内订单台账，不是 Steam。
- 过滤条件：
  - `award_orders.provider_steam_id` = 该账号；
  - `award_orders.target_steam_id` = 当前收礼人；
  - `award_orders.status IN ('delivered', 'partially_delivered')`；
  - `award_order_items.status = 'sent'`。
- 顺序：按 `reactionid` 字符串升序。
- 待支付（`pending_payment`）、已支付未交付（`paid`）、取消（`cancelled`）、
  全部失败（`failed`）的订单**不进入**。`failed` 的定义就是没有任何 `sent` 条目。
- 与 `giftable_reactionids` 可能短暂重叠：Steam 的 `GetReactions` 有生效延迟时，
  交付成功的项可能还没出现在 `obtained` 里。前端判断可点时以 `giftable` 为准。

### 不新增的字段

- **不返回 `gift_status` / `gift_status_updated_at`**。`/offer` 是全同步接口：
  要么带着数据返回，要么抛错，没有「先返回快照、后台刷新」的机制，
  这两个字段只能是永远 `ready` 的死数据。前端的「读取中」用请求生命周期
  （`offerLoading && !offer`）表达。
- **公开目录 `PublicAwardProviderOut` 不变**。公开目录按 `PRODUCT_KEY` 全局缓存 5 分钟，
  所有匿名用户共享，不能混入任何依赖收礼人的字段。无 offer 时前端显示 `unknown`。

### 锁定决策

1. **仍然禁止同一荣誉重复赠送**：收礼人已获得即从 `remaining` 移除，这是现有产品语义，
   本次不改。`gifted_reactionids` 的「按账号独立」只影响归属展示，不改变这一点。
2. `selectable` / `reason` 语义保持现状（`selectable = available_points >= total_points`），
   本次不动。
3. 收礼人侧仍然依赖 `GetReactions`：能去掉的是前端的本地推算，不是后端对已获得集合的查询。
4. 不做向后兼容：`giftable_reactionids` / `gifted_reactionids` 在 schema 中是必填字段，
   不提供默认值；前端删除本地历史与本地可赠送计算，不保留旧逻辑回退。

---

## 3. Part A：后端实现

### A1. `backend/app/schemas.py`

修改 `AwardProviderOut`（约 408 行），在 `reason` 后追加两个必填字段：

```python
class AwardProviderOut(BaseModel):
    steam_id: str
    nickname: str | None = None
    # Steam 公开头像；未配置 Web API Key 或读取失败时为空，前端回退到首字母头像。
    avatar_url: str | None = None
    # Cookie 失效或查询失败时点数相关字段为空。
    points: int | None = None
    reserved_points: int
    available_points: int | None = None
    selectable: bool
    reason: Literal[
        "ok",
        "insufficient_points",
        "target_is_provider",
        "cookie_expired",
        "points_unavailable",
    ]
    # 当前收礼人、当前可用点数下该账号能成功赠送的荣誉（已排除收礼人已获得、
    # 本站该账号已赠送、点数买不起的项）。查询失败或 target_is_provider 时为空。
    giftable_reactionids: list[str]
    # 本站已确认由该账号交付给当前收礼人的荣誉（delivered / partially_delivered
    # 订单中的 sent 条目）。
    gifted_reactionids: list[str]
```

`PublicAwardProviderOut` 不动。

### A2. `backend/app/award_orders.py`：台账查询

在 `reserved_points()`（约 391 行）之后新增：

```python
def gifted_reactionids_by_provider(
    db: Session, target_steam_id: str, provider_steam_ids: list[str]
) -> dict[str, set[str]]:
    """本站已确认交付给该收礼人的奖励，按服务账号分组。

    只看 delivered / partially_delivered 订单中 sent 的条目：待支付、已支付未交付、
    取消、全部失败的订单都不算。返回的每个 provider 一定有 key（可能是空集合）。
    """

    result: dict[str, set[str]] = {steam_id: set() for steam_id in provider_steam_ids}
    if not result:
        return result

    rows = db.execute(
        select(AwardOrder.provider_steam_id, AwardOrderItem.reactionid)
        .join(AwardOrderItem, AwardOrderItem.order_id == AwardOrder.id)
        .where(
            AwardOrder.target_steam_id == target_steam_id,
            AwardOrder.provider_steam_id.in_(list(result)),
            AwardOrder.status.in_((DELIVERED, PARTIALLY_DELIVERED)),
            AwardOrderItem.status == ITEM_SENT,
        )
    ).all()
    for provider_steam_id, reactionid in rows:
        result[provider_steam_id].add(str(reactionid))
    return result
```

依赖的常量和模型都已经 import 过（`DELIVERED`、`PARTIALLY_DELIVERED`、`ITEM_SENT`、
`AwardOrder`、`AwardOrderItem`），不需要加 import。

### A3. `backend/app/award_orders.py`：`build_offer()` 填充字段

**第一步**：在 `awards, obtained = _read_target_awards(...)`（约 486 行）之后、provider
循环之前，查一次台账：

```python
gifted_by_provider = gifted_reactionids_by_provider(
    db, binding.steam_id, [account.steam_id for account in accounts]
)
```

**第二步**：失败分支（点数读取异常，约 510-527 行）。在 `providers.append(...)` 的 dict
里补上：

```python
"giftable_reactionids": [],
"gifted_reactionids": sorted(gifted_by_provider[account.steam_id]),
```

**第三步**：成功分支（约 538-549 行）。在 append 前计算：

```python
gifted = gifted_by_provider[account.steam_id]
giftable = (
    []
    if account.steam_id == binding.steam_id
    else [
        award["reactionid"]
        for award in remaining
        if award["reactionid"] not in gifted
        and award["points_cost"] <= available
    ]
)
```

并在 dict 中补上：

```python
"giftable_reactionids": giftable,
"gifted_reactionids": sorted(gifted),
```

不要改 `selectable` / `reason` 的现有计算。`target_is_provider` 时虽然点数能读到，
`giftable` 仍然是 `[]`。

### A4. `backend/app/award_orders.py`：`create_order()` 用同一份权威集合校验

`build_offer()` 已经返回了 `giftable_reactionids`，下单时不要再单独拼一套判断。

把目前的：

```python
        awards_by_id = {award["reactionid"]: award for award in offer["awards"]}
        if any(reactionid not in awards_by_id for reactionid in selected):
            raise SteamServiceError(
                "Some selected community awards are no longer available",
                status_code=409,
                code="award_unavailable",
            )
```

改成：

```python
        awards_by_id = {award["reactionid"]: award for award in offer["awards"]}
        giftable = set(provider["giftable_reactionids"])
        if any(reactionid not in giftable for reactionid in selected):
            raise SteamServiceError(
                "Some selected community awards are no longer available",
                status_code=409,
                code="award_unavailable",
            )
```

`awards_by_id` 仍保留，用于后面取 `points_cost`。其余逻辑（`required_points` 校验、
`_has_incomplete_order`、点数预留）不变。

### A5. 不做的后端改动

- 不新增数据库列/表；`gifted_reactionids` 完全由现有订单表计算。
- 不改 `build_showcase()` / `_build_showcase_uncached()` / `PublicAwardProviderOut`。
- 不新增 `gift_status`。
- 不引入 async/后台刷新机制。

---

## 4. Part B：前端实现（`E:\projects2\SteamNestFrontEnd`）

目标：删除本地可赠送推算与 localStorage 历史，全部使用后端字段；只保留「公开目录没有收礼人」
这一状态下的预算预览。

### B1. `src/types/awards.ts`

```ts
/** 个人化 offer 的服务账号：比公开目录多出已占用点数与两份权威集合。 */
export interface AwardProvider extends PublicAwardProvider {
  reserved_points: number
  giftable_reactionids: string[]
  gifted_reactionids: string[]
}

/**
 * 组件层统一视图。公开目录没有收礼人，两份集合为 null（未知）。
 */
export interface AwardProviderView extends PublicAwardProvider {
  reserved_points: number | null
  personalized: boolean
  giftable_reactionids: string[] | null
  gifted_reactionids: string[] | null
}
```

### B2. `src/utils/awards.ts`

1. **删除** `providerHasGivable()`（约 114-125 行）。圆点状态改由 composable 直接读后端字段。
2. `AwardAvailabilityInput` 增加 `giftableIds: ReadonlySet<string>`，并把 `giftedIds` 保留。
3. `awardAvailability()` 改为：

```ts
export function awardAvailability(input: AwardAvailabilityInput): AwardAvailability {
  const { award, provider, selected, giftedIds, giftableIds, remaining } = input
  // 本站记录优先于 Steam 的 obtained：同一项既已赠送又已获得时显示“已赠送”。
  if (giftedIds.has(award.reactionid)) return 'gifted'
  if (award.obtained) return 'obtained'
  if (selected.has(award.reactionid)) return 'enabled'
  if (!provider || providerHardBlocked(provider)) return 'blocked'
  // 不在后端权威集合里：已获得/已赠送已在上面处理，这里只可能是买不起。
  if (!giftableIds.has(award.reactionid)) return 'insufficient'
  if (remaining !== null && award.points_cost > remaining) return 'insufficient'
  return 'enabled'
}
```

4. `pickAffordableAwards()` 改为按后端集合 + 动态预算贪心：

```ts
export function pickAffordableAwards(
  catalog: readonly AwardCatalogItem[],
  giftableIds: ReadonlySet<string>,
  budget: number | null,
  preferred?: ReadonlySet<string>,
): Set<string> {
  const result = new Set<string>()
  let remaining = budget
  for (const award of catalog) {
    if (!giftableIds.has(award.reactionid)) continue
    if (preferred && !preferred.has(award.reactionid)) continue
    if (remaining !== null && award.points_cost > remaining) continue
    result.add(award.reactionid)
    if (remaining !== null) remaining -= award.points_cost
  }
  return result
}
```

### B3. `src/composables/useCommunityAwards.ts`

1. 删除 `import { useAwardGiftHistoryStore } ...`、`giftHistory` 常量，以及
   `import { providerHasGivable }`。
2. `providers` computed：

```ts
const providers = computed<AwardProviderView[]>(() => {
  if (offer.value) {
    return offer.value.providers.map((provider) => ({
      ...provider,
      reserved_points: provider.reserved_points ?? null,
      personalized: true,
    }))
  }
  return (showcase.value?.providers ?? []).map((provider) => ({
    ...provider,
    reserved_points: null,
    personalized: false,
    giftable_reactionids: null,
    gifted_reactionids: null,
  }))
})
```

3. 替换 `giftedIds` 与 `givableIds`：

```ts
/** 当前服务账号 + 收礼人下，后端记录的已赠送集合。 */
const giftedIds = computed<ReadonlySet<string>>(() => {
  const provider = currentProvider.value
  if (!provider?.gifted_reactionids) return EMPTY_IDS
  return new Set(provider.gifted_reactionids)
})

/**
 * 当前服务账号的可赠送集合。
 * - 有 offer：完全使用后端 giftable_reactionids。
 * - 无 offer（公开目录/未登录）：没有收礼人，只按公开点数和目录做预算预览，
 *   不推断任何“已获得/已赠送”。
 */
const giftableIds = computed<ReadonlySet<string>>(() => {
  const provider = currentProvider.value
  if (!provider) return EMPTY_IDS
  if (provider.giftable_reactionids !== null) {
    return new Set(provider.giftable_reactionids)
  }
  if (providerHardBlocked(provider) || provider.available_points === null) {
    return EMPTY_IDS
  }
  const budget = provider.available_points
  return new Set(
    available.value
      .filter((award) => award.points_cost <= budget)
      .map((award) => award.reactionid),
  )
})
```

4. `providerStates` 改为：

```ts
const providerStates = computed<Record<string, ProviderDotState>>(() => {
  const states: Record<string, ProviderDotState> = {}
  const hasOffer = offer.value !== null

  for (const provider of providers.value) {
    if (dotPending.value) {
      states[provider.steam_id] = 'pending'
      continue
    }
    if (!hasOffer) {
      states[provider.steam_id] = 'unknown'
      continue
    }
    const giftable = provider.giftable_reactionids ?? []
    states[provider.steam_id] =
      giftable.length > 0 && !providerHardBlocked(provider)
        ? 'available'
        : 'unavailable'
  }
  return states
})
```

5. `awardStates` 传入 `giftableIds: giftableIds.value`（替换原来的 `giftedIds` 位置，两者都要传）。
6. `selectionValid` 中把 `const givable = givableIds.value` 改为 `giftableIds.value`。
7. `seedSelection` / `pruneSelection` / `selectAll` 三处调用改为：

```ts
pickAffordableAwards(
  catalog.value,
  giftableIds.value,
  currentProvider.value?.available_points ?? null,
)
```

`pruneSelection` 额外传第四个参数 `preferred`。
8. `confirmOrder` 中删除 `giftHistory.recordOrder(order)`；成功后的数据刷新由
   `refreshOffer({ silent: true })` 完成。
9. 返回的 `givableIds` 更名为 `giftableIds`（如果组件在用，一并改名；当前没有组件用它）。

### B4. `src/components/account/AccountCenterPage.vue`

- 删除 `import { useAwardGiftHistoryStore } ...`。
- 删除 `const giftHistory = useAwardGiftHistoryStore()`。
- 删除监听 `awardOrders` 并调用 `giftHistory.recordOrders(orders)` 的整个 `watch`。

### B5. 删除文件

- 删除 `src/stores/awardGiftHistory.ts`。
- 确认仓库内不再出现 `awardGiftHistory`、`steamnest.awards.giftHistory.v1`、
  `recordOrders`、`giftedFor`、`providerHasGivable`。

### B6. 不改的前端内容

- `src/api/awards.ts` 不变（类型来自 `types/awards.ts`）。
- `obtained_reactionids` / `award_catalog[].obtained` 继续用于卡片展示。
- 公开目录（showcase）的圆点继续是 `unknown`，卡片按预算预览可选。

---

## 5. 验收清单

### 后端

在服务账号配置有效、当前用户已绑定 Steam 的前提下，`GET /steam/awards/offer`：

1. 每个 provider 都包含 `giftable_reactionids` 和 `gifted_reactionids`，且是数组。
2. 正常账号：`giftable_reactionids` ⊆ `offer.awards`，不含 `obtained` 项，不含
   `points_cost > available_points` 的项。
3. 服务账号余额不足但买得起部分荣誉：`reason == "insufficient_points"`，
   但 `giftable_reactionids` 非空且只含买得起的项。
4. 服务账号就是收礼人：`reason == "target_is_provider"` 且 `giftable_reactionids == []`。
5. 服务账号 Cookie 失效：该 provider `points == null`、`giftable_reactionids == []`，
   `gifted_reactionids` 仍按台账返回。
6. 免费模式下一单交付成功后再拉 offer：
   - 交付项出现在该 provider 的 `gifted_reactionids`；
   - 不再出现在任何 provider 的 `giftable_reactionids`；
   - `award_catalog` 中该项 `obtained == true`。
7. 收费模式下单但未支付（`pending_payment`）：
   - 不进入 `gifted_reactionids`；
   - `reserved_points` 增加、`available_points` 减少。
8. 两个服务账号：`gifted_reactionids` 按 `provider_steam_id` 严格分组，互不串。
9. `POST /steam/awards/orders` 传一个不在该 provider `giftable_reactionids` 里的
   `reactionid`：返回 409，`code == "award_unavailable"`。
10. `GET /steam/awards/catalog` 响应与改动前一致（不出现新字段）。

### 前端

1. `npm run type-check` 通过。
2. 服务账号有可赠项：圆点绿色；没有任何可赠项：橙色；offer 读取中：`pending`；
   未登录/未绑定/只有公开目录：灰色 `unknown`。
3. 卡片状态优先级：已赠送 > 已获得 > 已选可取消 > 账号不可用 > 买不起 > 可点。
4. 勾选后按 `available_points − 已选合计` 动态禁用，取消后恢复。
5. 切换服务账号后，选择自动剪枝到新账号的 `giftable_reactionids`。
6. localStorage 不再写入 `steamnest.awards.giftHistory.v1`；刷新/换设备后「已赠送」状态
   来自后端且一致。
7. 公开目录（未登录）仍可按公开点数浏览和预选，圆点为 `unknown`。

---

## 6. 手工验证

后端（按根目录 README）：

```bash
cd E:/projects2/SteamNest/backend
uvicorn app.main:app --reload
```

前端联调：

```bash
cd E:/projects2/SteamNestFrontEnd
npm run type-check
npm run dev:joint
```

接口自检：登录后取 token，调用 `GET /steam/awards/offer`，重点看 `providers[]`。
建议至少构造两种账号：一个余额充足、一个余额只够部分荣誉。

---

## 7. 已知边界（不要顺手改）

- **同一荣誉不可重复赠送**是现有产品规则：收礼人已获得即从所有账号的 `giftable` 中排除。
  如果业务要允许重复赠送，需要同时改 `remaining` 的语义和 Steam 侧重复 `AddReaction`
  的确认逻辑，超出本次范围。
- 点数有 60 秒进程内缓存（`STEAM_AWARD_POINTS_CACHE_TTL_SECONDS`），`giftable`
  可能因此滞后最多 60 秒。
- `gifted_reactionids` 只覆盖本站订单；在别处获得的同一荣誉只体现为 `obtained`。
- 公开目录 5 分钟全局缓存，绝不加入任何依赖收礼人的字段。
