# 社区奖励「服务账号可赠送集合」语义（ADR）

> 状态：已落地。现行实现：`backend/app/domains/awards/orders.py`（`gifted_reactionids_by_provider` / `build_offer`）、`backend/app/core/schemas.py`（`AwardProviderOut`）。
> 本文只锁定语义，不保留施工步骤；代码与测试是事实来源。

## 背景

Steam 没有「按收礼人返回可赠送奖励」的接口。可赠送集合由站内合成：

```text
某服务账号对当前收礼人可赠送
  = 奖励目录 − 收礼人已获得（GetReactions）
            − 本站该账号已确认赠送（订单台账）
            − 该账号可用点数买不起的项
```

## API 契约

`GET /steam/awards/offer` 的每个 `providers[]` 必含：

| 字段 | 语义 |
| --- | --- |
| `giftable_reactionids` | 该服务账号、对当前收礼人、按满额 `available_points` 现在能成功赠送的 ID |
| `gifted_reactionids` | 本站已确认由该账号交付给当前收礼人的 ID |

`giftable_reactionids`：

- 顺序跟随 `offer["awards"]`（`points_cost`、`reactionid` 升序）。
- 点数读取失败（`cookie_expired` / `points_unavailable`）或服务账号就是收礼人（`target_is_provider`）时为 `[]`。
- `reason == "insufficient_points"` 但仍有便宜项买得起时，**不是空数组**，只含买得起的项。

`gifted_reactionids`：

- 仅取 `award_orders.provider_steam_id = 该账号`、`target_steam_id = 当前收礼人`、订单 `delivered/partially_delivered`、条目 `sent` 的记录。
- 待支付、已支付未交付、取消、全部失败的订单不计入。
- 与 `giftable` 可能短暂重叠：Steam `GetReactions` 有生效延迟；前端可点性以 `giftable` 为准。

公开目录 `GET /steam/awards/catalog` 不返回上述字段（目录按 5 分钟全局缓存，不能混入收礼人相关数据）。

## 锁定决策

1. 同一荣誉不可重复赠送：收礼人已获得即从 `remaining` 移除。
2. `selectable = available_points >= total_points` 保持不变。
3. 不新增数据库表/列；`gifted` 完全由现有订单与条目台账计算。
4. 不提供 `gift_status` 等永远 `ready` 的字段；前端「读取中」用请求生命周期表达。
5. 下单 `POST /steam/awards/orders` 复用同一份集合校验：不在 `remaining` 或已在本站赠送的项返回 `409 award_unavailable`；点数不足返回 `409 insufficient_points`。

## 已知边界

- 点数默认缓存 30 分钟；订单活跃期由脏标记按 30 秒节流刷新，因此 `giftable` 最长可能滞后约 30 分钟（活跃期约 30 秒）。
- `gifted_reactionids` 只覆盖本站订单；在别处获得的荣誉只体现为 `award_catalog[].obtained`。
- 点数预占与并发下单依赖 `BEGIN IMMEDIATE` + 进程内锁；多实例部署需数据库/分布式锁。
