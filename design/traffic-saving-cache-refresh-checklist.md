# SteamNest 全站流量节约与统一拉取调度改造清单

> 本文档作为本次全面改造的权威追踪清单，所有改造完成后将由空上下文审查代理逐项核验。

## 0. 已确认核心业务规则

1. **下单瞬间余额 / 点数校验（方案 A）**：
   - 下单默认直接信任「缓存快照 + 本地实时预占 / 乐观扣减」，**不**同步回源 Steam；
   - 订单创建 / 支付 / 交付 / 取消时标记对应服务账号为脏（`dirty_at`），由后台调度器按 **30 秒最小间隔合并节流**主动回源对账；
   - 仅当**缓存缺失 / 不可用**，或**本地估算可用余量吃紧**（`< 订单所需 × STEAM_ORDER_TIGHT_BALANCE_RATIO`，默认 `1.2`）时，才触发一次兜底同步刷新防超卖。
2. **每日定时拉取窗口**：
   - 默认北京时间 **04:00**（`STEAM_DAILY_REFRESH_HOUR=4`，`STEAM_DAILY_REFRESH_TIMEZONE=Asia/Shanghai`），避开 Steam 凌晨特惠切换。
3. **无 Redis 单机部署强保障**：
   - 彻底消除对 `REDIS_URL` 的强依赖，所有长周期/周期性快照支持 **L1 进程内存 → L2 Redis（可选）→ L3 SQLite (`cache_snapshots`)** 三级缓存。

---

## 1. 基础底座改造

- [x] **1.1 统一拉取与缓存配置项** (`backend/app/config.py`)
  - 每日定时配置：`STEAM_DAILY_REFRESH_HOUR` (4)、`STEAM_DAILY_REFRESH_TIMEZONE` (`Asia/Shanghai`)
  - 商店缓存：`STEAM_FEATURED_CACHE_TTL_SECONDS` (86400)、`STEAM_STORE_SEARCH_CACHE_TTL_SECONDS` (1800)、`STEAM_STORE_ITEM_CACHE_TTL_SECONDS` (3600)、`STEAM_QUOTE_CACHE_TTL_SECONDS` (300)、`STEAM_QUOTE_BLOCKED_CACHE_TTL_SECONDS` (60)
  - 服务账号额度：`STEAM_SERVICE_BALANCE_CACHE_TTL_SECONDS` (默认改为 1800)、`STEAM_SERVICE_BALANCE_DIRTY_INTERVAL_SECONDS` (30)、`STEAM_AWARD_POINTS_CACHE_TTL_SECONDS` (默认改为 1800)、`STEAM_AWARD_POINTS_DIRTY_INTERVAL_SECONDS` (30)、`STEAM_ORDER_TIGHT_BALANCE_RATIO` (1.2)
  - 社区奖励与资料：`STEAM_REACTION_CONFIG_CACHE_TTL_SECONDS` (86400)、`STEAM_PROVIDER_PROFILE_CACHE_TTL_SECONDS` (86400)、`STEAM_USER_PROFILE_CACHE_TTL_SECONDS` (1800)、`STEAM_USER_PROFILE_NEGATIVE_TTL_SECONDS` (60)、`STEAM_TARGET_REACTIONS_CACHE_TTL_SECONDS` (300)
  - 好友同步与手动刷新冷却：`STEAM_SERVICE_FRIEND_CACHE_TTL_SECONDS` (默认改为 1800)、`STEAM_SERVICE_FRIEND_ACTIVE_TTL_SECONDS` (30)、`STEAM_MANUAL_REFRESH_COOLDOWN_SECONDS` (30)、`STEAM_USER_FRIENDS_REFRESH_COOLDOWN_SECONDS` (60)
- [x] **1.2 SQLite L3 快照表 `cache_snapshots`** (`backend/app/models.py`、`backend/app/database.py`)
  - 新增 `CacheSnapshot` ORM 模型，含 `cache_key`、`category`、`payload_json`、`fetched_at`、`expires_at`、`stale_until`、`dirty_at`、`dirty_reason`、`last_error`、`last_error_at`、`backoff_until`、`updated_at`
  - 兼容存量 SQLite 数据库（自动建表与索引）
- [x] **1.3 `TieredCache` 增强与统一刷新编排器 `RefreshCoordinator`** (`backend/app/framework/cache.py`、`backend/app/framework/refresh.py`、`backend/app/framework/__init__.py`)
  - `TieredCache` 支持 `ttl_fn` 动态 TTL、L3 持久化读写钩子与只读缓存/旧快照兜底模式
  - `SnapshotStore` 封装 L3 读写、脏标记 (`mark_dirty` / `clear_dirty`)、指数退避 (`60s -> 180s -> 600s`) 与状态汇总
  - `RefreshCoordinator` 实现每日 04:00 窗口判定 (`is_daily_due`) 与「30m 保底 + 30s 脏标记合并节流」判定 (`should_refresh_periodic_or_dirty`)

---

## 2. 游戏商店类拉取改造

- [x] **2.1 游戏推荐 (`GET /steam/games/featured`)** (`backend/app/routers/steam_games.py`、`backend/app/steam_store_cache.py`)
  - 迁出裸 `redis_store`，改用 L1+L2+L3 持久化快照 + `DailySchedule`（每日 04:00 后台刷新）
  - 用户访问直接读缓存，仅冷启动完全无快照时通过 Singleflight 首拉一次
- [x] **2.2 游戏搜索 (`GET /steam/games`)** (`backend/app/routers/steam_games.py`、`backend/app/steam_store_cache.py`)
  - 迁出裸 `redis_store`，改用 `app_cache`（L1+L2 + Singleflight + SWR，30 分钟 TTL / 2h SWR，空结果短缓存 5 分钟），无 Redis 时同样生效
- [x] **2.3 游戏详情 / 可购项 / 链接解析及下单复用** (`backend/app/routers/steam_games.py`、`backend/app/steam_service.py`、`backend/app/game_orders.py`、`backend/app/steam_store_cache.py`)
  - `/games/{app_id}`、`/games/{app_id}/options`、`/games/resolve` 全部迁入 `app_cache`（1h TTL + 6h SWR + Singleflight）
  - `fetch_store_page_options`、`_lookup_package_catalog_info`、`_resolve_order_package_id`、`create_order` 复用底层 `appdetails` / `browse_item` 缓存
- [x] **2.4 收礼人实时试算 (`POST /steam/games/quote`)** (`backend/app/game_orders.py`)
  - 报价缓存升级为可配置 300s（成功）/ 60s（不可赠）并接入 `app_cache` + Singleflight
  - `refresh=True` 增加 15s 单用户+标的冷却节流

---

## 3. 服务账号额度类改造（钱包余额 & Steam 点数）

- [x] **3.1 服务账号钱包余额** (`backend/app/service_accounts.py`、`backend/app/game_orders.py`、`backend/app/routers/steam_games.py`、`backend/app/routers/steam_friends.py`)
  - 淘汰手写 `_balance_cache`，迁入 `app_cache` + L3 `cache_snapshots` + Singleflight
  - 常规周期 **30 分钟**，订单事件触发 `mark_wallet_balance_dirty` 后由后台按 **30 秒节流**主动刷新
  - 浏览页（`/games/featured`、`/games`、`/games/{id}/options`、`/gift-providers`、`/gift-eligibility`）走缓存优先（不主动阻塞回源）
  - 游戏订单创建 / 支付确认 / 自动购买交付成功 / 取消均触发脏标记；自动购买扣款成功后立即乐观扣减本地缓存余额
  - 下单余额校验实施**方案 A**：默认信任「缓存余额 - 本地预扣」，仅缓存缺失/异常或可用余量 `< steam_price_cents * 1.2` 时兜底同步刷新
- [x] **3.2 服务账号 Steam 点数** (`backend/app/award_service.py`、`backend/app/award_orders.py`)
  - `fetch_points` 接入 L3 `cache_snapshots` + 30 分钟常规周期 + 30 秒订单脏刷新节流
  - `build_showcase` / `build_offer` 走缓存优先，不触发同步回源
  - 奖励订单创建 / 支付确认 / 交付完成 / 取消均触发脏标记；交付完成取消硬编码 `force=True`，改为按已交付项乐观扣减本地缓存点数 + `mark_points_dirty` 交由后台 30s 窗口对账
  - 下单点数校验实施**方案 A**：默认信任「缓存点数 - 本地预占」，仅缓存缺失/异常或可用点数 `< required_points * 1.2` 时兜底同步刷新

---

## 4. 社区奖励、玩家资料、好友关系与会话 Token 优化

- [x] **4.1 社区奖励目录 (`GetReactionConfig`)** (`backend/app/award_service.py`)
  - 升级为 `DailySchedule`（24h + L3 持久化 + 每日 04:00 后台刷新）
- [x] **4.2 公开奖励聚合页 (`build_showcase`)** (`backend/app/award_orders.py`)
  - 依赖的上游（目录/资料/点数）全部命中缓存，仅做本地 DB 聚合
- [x] **4.3 目标用户公开性校验 & 绑定预览 (`GetPlayerSummaries`)** (`backend/app/award_orders.py`、`backend/app/routers/steam_binding.py`、`backend/app/service_accounts.py`)
  - 接入 `app_cache`（L1+L2 + Singleflight），公开资料缓存 **30 分钟**，私密/未找到缓存 **60 秒**
- [x] **4.4 目标用户已得奖励 (`GetReactions`)** (`backend/app/award_service.py`、`backend/app/award_orders.py`)
  - 接入 `app_cache`（L1+L2 + Singleflight，TTL **5 分钟**）；交付前/回查与对账传 `force=True`，交付/对账完成后精准失效或回写缓存
- [x] **4.5 服务账号资料 (`resolve_service_profiles`)** (`backend/app/service_accounts.py`)
  - 升级为 `DailySchedule`（24h + L3 持久化 + Singleflight）
- [x] **4.6 服务账号好友缓存与非好友穿透 Bug 修复** (`backend/app/gift_eligibility.py`、`backend/app/service_friends.py`、`backend/app/maintenance.py`、`backend/app/routers/steam_friends.py`)
  - 修复 `gift_eligibility.check_service_gift_eligibility` 中 `friend is None` 每次必回源的 Bug：改为仅 `ServiceFriendSync` 缺失（从未同步）或显式 `refresh=True` 时回源
  - `refresh=True` 增加服务账号级 **30 秒冷却节流** + Singleflight
  - `maintenance.py` 按是否有 `pending` 好友请求分频：有 pending 时 **30 秒**核销，无 pending 时 **30 分钟**保底
- [x] **4.7 用户个人好友列表 (`GET /steam/friends`)** (`backend/app/routers/steam_binding.py`)
  - 默认参数改为 `refresh: bool = False`（首次无缓存才拉），显式 `refresh=true` 增加用户级 **60 秒冷却**
- [x] **4.8 WebAPI Token 动态 JWT TTL** (`backend/app/award_service.py`、`backend/app/service_accounts.py`)
  - 按 JWT `exp` 动态计算 TTL：`min(max(exp - now - 300, 60), 43200)`（最长 12 小时），401/403 依然立即失效重刷

---

## 5. 后台调度编排与运维接口

- [x] **5.1 后台维护循环与启动预热** (`backend/app/maintenance.py`、`backend/app/main.py`)
  - `run_steam_maintenance_once` 按功能开关编排每日任务 + 30m/30s 脏刷新任务 + 分频好友同步
  - 应用启动后异步预热 L3 快照到 L1（不阻塞启动）
- [x] **5.2 运维观测与手动刷新接口** (`backend/app/routers/admin_console.py`)
  - `GET /admin/cache/status`：查看全部快照的新鲜度、脏标记、错误退避状态
  - `POST /admin/cache/refresh`：支持按类别手动触发刷新（带冷却保护）

---

## 6. 部署配置省流、测试与空上下文审查

- [x] **6.1 代理健康检查省流** (`deploy/mihomo-community-only.yaml`)
  - `lazy: true`、`interval: 1800`、测速 URL 改为 `https://steamcommunity.com/favicon.ico`
- [x] **6.2 新增完整单测与全量回归** (`backend/tests/test_traffic_saving_cache.py`)
  - 覆盖所有新增策略、边界条件、Bug 修复与管理端接口，全套单测 100% 通过
- [x] **6.3 空上下文独立审查**
  - 首轮空上下文审查发现 3 项 Major（`deliver_order` 事务提交前写 L3 提前 `commit`、Redis L2 回填 L1 未遵守 `ttl_fn`/60s 短 TTL、`award_orders.create_order` 并发下单 `< 1.2x` 锁外竞态）与 4 项 Minor，已全部修复并补充单测。
  - 第二轮空上下文终审结论：**PASS（1.1 ~ 6.2 全部通过，0 Critical / 0 Major，89/89 单元测试通过）**。
