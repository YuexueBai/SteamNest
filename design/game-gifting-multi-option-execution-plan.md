# Steam 商店单页全内容购买与多购买项选择：最终执行文档（空上下文可执行版）

> **用途**：供全新空上下文代理（或开发者）直接按步骤完成端到端开发与验证，无需依赖历史对话。
> **制定日期**：2026-12-05（已基于真实 Steam 接口与服务账号完成全链路干跑实测）
> **涉及仓库**：
> - 后端：`E:\projects2\SteamNest`（FastAPI + SQLAlchemy + SQLite/PostgreSQL + Redis）
> - 前端：`E:\projects2\SteamNestFrontEnd`（Vue 3 + TypeScript + Pinia + Vite）
> **历史参考**：[game-gifting-url-options-bundle-research.md](file:///e:/projects2/SteamNest/design/game-gifting-url-options-bundle-research.md)

---

## 0. 背景、目标与硬性约束

### 0.1 问题现状
当前游戏赠送链路按「单 `app_id` = 单一商品」建模，导致以下问题：
1. 搜索仅调 `/api/storesearch/` 且丢弃 `type != "app"`（见 `backend/app/steam_service.py`），无法覆盖商店页内的多版本（如《龙之信条 2》标准版 vs Dark Arisen 版）、捆绑包（Bundle）与 DLC。
2. 点击左侧游戏卡片（`GameCard.vue`）只把单一 `GameSummary` 赋值给 `selectedGame`，若服务账号余额低于主游戏默认价，整张卡片被 `:disabled` 锁死，用户甚至无法点进选择低价 DLC。
3. 下单接口 `POST /steam/orders` 只收 `app_id`，硬拦截 `type != "game"`（拒绝 DLC/原声带），且履约时靠比对订单金额去反猜 `package_id`。
4. 底层自动购买已升级为现代 Steam 账户购物车直发礼物流（`IAccountCartService` + `checkout/inittransaction` + `getfinalprice` + `finalizetransaction`，见 `steam_service.py` L1647-L2139），但 `purchase_gift_copy()` 尚未放开 `bundle_id`，且缺少「下单前试算报价 & 拥有状态校验」。

### 0.2 目标能力（端到端闭环）
1. **搜索框增强**：既支持关键词搜索，也支持直接粘贴 Steam 商店链接（`/app/<id>`、`/sub/<id>`、`/bundle/<id>`）或纯数字 ID 解析定位。
2. **单页全内容发现与细化选择**：
   - 点击游戏卡片后拉取该商店页全部可购项（主版本 `Package`、捆绑包 `Bundle [CTS/MPT]`、页内全部 `DLC`）。
   - **单购买项游戏**：原地选中唯一可购项（零多余步骤）。
   - **多购买项游戏**：左侧 `GameSelectionPanel` 内联下钻进入「购买项视图」（顶部带 `← 返回结果` 面包屑，内容按 **游戏版本 / 捆绑包 / 可折叠可搜索的 DLC** 分组单选），右侧结算栏与服务账号余额实时联动。
   - **解除整卡余额锁死**：列表卡片始终可点击进入查看版本与 DLC，余额不足的拦截下沉到具体购买项与最终下单按钮。
3. **捆绑包动态试算与下单前资格预检（统一 `POST /steam/games/quote`）**：
   - 对 **Complete the Set（CTS）捆绑包**：调用服务账号购物车实时试算扣除收礼人已有项后的权威价格，并返回本次实际补齐的子包清单；
   - 对 **DLC / MPT 捆绑包 / 本体**：下单前（选中试算或确认弹层阶段）前置校验收礼人是否缺本体（`detail=24`）或已拥有（`detail=70`），避免用户支付支付宝后才在 Steam 侧履约失败。
4. **精准锁定标的下单与直发履约**：
   - 订单持久化 `item_type`（`package` / `bundle`）、`package_id`、`bundle_id`、`target_app_id`、`option_name`，**彻底废弃按金额反猜 `package_id`**；
   - 放开合法 DLC / 原声带等 `package` 及 `bundle` 的下单与现代购物车直发赠送；
   - 完全向后兼容历史仅含 `app_id` 的旧订单。

### 0.3 安全与工程硬性约束（执行时必须严守）
- **绝不在任何自动化测试或干跑脚本中调用 `finalizetransaction`**；任何试算操作必须在 `finally` 中调用 `delete_account_cart()` 清空购物车。
- **绝不打印、记录或向前端暴露任何 Cookie、`sessionid`、`steamLoginSecure` 或 `access_token`**。
- **前端错误文案守则**：前端 `src/api/http.ts` 不直接展示未翻译的后端英文 `detail`，后端新增的所有错误 `detail` **必须同步在 `BACKEND_MESSAGES` 中补齐中文映射**。
- **跨平台/环境命令**：
  - 后端 Python 虚拟环境：`E:\projects2\SteamNest\.venv\Scripts\python.exe`
  - 后端单测命令：`cd E:\projects2\SteamNest\backend` 后执行 `E:\projects2\SteamNest\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"`
  - 前端校验命令：`cd E:\projects2\SteamNestFrontEnd` 后执行 `npm run build`（内含 `vue-tsc --noEmit && vite build`）

---

## 1. 已实测验证的 Steam 接口事实（2026-12-05 实测定稿）

以下结论均已在真实 Steam 线上接口验证，**严禁偏离这些已确认字段**：

### 1.1 `IStoreBrowseService/GetItems/v1/`（无需 API Key）
- **URL**：`GET https://api.steampowered.com/IStoreBrowseService/GetItems/v1/?input_json=<json>`
- **请求负载**：
  ```json
  {
    "ids": [{ "appid": 2054970 }],
    "context": { "language": "schinese", "country_code": "CN", "steam_realm": 1 },
    "data_request": {
      "include_basic_info": true,
      "include_assets": true,
      "include_all_purchase_options": true,
      "include_included_items": true,
      "include_release": true
    }
  }
  ```
- **实测已确认行为**：
  1. `ids` 支持混传 `{"appid": int}`、`{"packageid": int}`、`{"bundleid": int}`，单次批量支持 ≤ 80 个 ID（DLC 批量查价仅需 1 次 HTTP 请求，~700ms）。
  2. 对 `2054970`（Dragon's Dogma 2）、`400`（Portal）、`1091500`（赛博朋克 2077）、`292030`（巫师 3）实测，`purchase_options[]` 与商店页 HTML 购买区 **100% 一致，零遗漏 Package、零遗漏 Bundle**。**不需要 HTML 抓取。**
  3. `purchase_options[]` 核心字段（注意金额字段可能是数字字符串！必须用 `_as_int` 解析）：
     - `packageid`: `int | None`
     - `bundleid`: `int | None`
     - `purchase_option_name`: `str`（精确中文/官方版本名）
     - `final_price_in_cents`: `str | int`（分）
     - `original_price_in_cents`: `str | int | None`（普通折扣前原价，分）
     - `price_before_bundle_discount`: `str | int | None`（捆绑包折前价，分）
     - `formatted_final_price`: `str`
     - `formatted_original_price` / `formatted_price_before_bundle_discount`: `str | None`
     - `discount_pct`: `int | None`
     - `bundle_discount_pct`: `int | None`
     - `combined_discount_pct`: `int | None`
     - `user_can_purchase_as_gift`: `bool`
     - `must_purchase_as_set`: `bool`（对 Bundle：`false` = Complete the Set 凑齐一套，`true` = Must Purchase Together 整套购买）
     - `included_game_count`: `int | None`
  4. `item_type` / `type`：`appid` 返回 `item_type=0`（其中 `type=0` 为游戏、`type=4` 为 DLC、`type=12` 为原声带等），`packageid` 返回 `item_type=1`，`bundleid` 返回 `item_type=2`。
  5. **图片拼接**：`assets` 中 `asset_url_format`（如 `https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/2054970/${FILENAME}`）与 `small_capsule` / `header` / `main_capsule` 组合可得到标准封面 URL。
  6. **DLC 去重陷阱**：查询 DLC 的 `appid` 时，其 `purchase_options` 往往既包含该 DLC 自己的独立 `packageid`，也包含涵盖它的主游戏豪华版/合集 `packageid`（如 DD2 资料片 `2593290` 返回 `pkgs=[930779, 1686532]`，而 `1686532` 是主游戏 Dark Arisen 版）。因此提取页内 DLC 购买项时，**只取该 DLC 的独立 `packageid`（优先 `best_purchase_option` 且排除已在主游戏 `editions`/`bundles` 中出现过的 `packageid`）**。

### 1.2 页内 DLC AppID 列表获取
- `IStoreBrowseService/GetDLCForAppsSolr/v1` 公开调用返回 `rows=0`（不可用）。
- **唯一可靠来源**：`store.steampowered.com/api/appdetails?appids=<id>&cc=CN&l=schinese` 返回的 `data.dlc: list[int]`（与商店页 HTML `.game_area_dlc_row` 100% 一致）。可与主页 `GetItems` 并发请求（或在 `fetch_store_page_options` 内并行执行）。

### 1.3 现代账户购物车 & 直发结账实测事实
1. **`IAccountCartService/GetCart/v1/`** 为 `GET`（POST 会 405），但 `AddItemsToCart` 的响应直接返回完整 `cart`，**无需调用 `GetCart`**。
2. **`IAccountCartService/AddItemsToCart/v1/`**（POST）：
   - `items` 元素同时支持 `packageid`（返回 `line_items[i].type == 1`）和 `bundleid`（返回 `line_items[i].type == 2`）。
   - **CTS 捆绑包已在 `AddItemsToCart` 阶段完成按收礼人库扣减**（实测 L4D Bundle 对已拥有 L4D2 的收礼人立刻从 `¥52.50` 扣减为 `¥26.25`；Valve Complete Pack 从 `¥417.60` 扣减为 `¥386.10`）。
   - **注意**：`AddItemsToCart` **不校验**「DLC 缺本体」「收礼人已拥有游戏」「MPT 捆绑包部分拥有」，这些场景均会返回 `is_valid: true`！**必须推进到 `checkout/inittransaction` 才能检出错误！**
3. **`checkout/inittransaction`** 错误码（实测已确认）：
   - `success == 2`, `purchaseresultdetail == 24`：**收礼人未拥有前置基础游戏**（DLC 场景）。响应含 `packagewitherror`、`appcausingerror`（缺失的主游戏 AppID）以及带 HTML `<a>` 标签的 `specificerrortext`（须清理 HTML 标签后再记录/使用）。
   - `success == 2`, `purchaseresultdetail == 70`：**收礼人已拥有该游戏/DLC，或已拥有 MPT 捆绑包中的任意一项（或已拥有 CTS 捆绑包全部项）**。响应中 `specificerrortext` 为空（`None`），必须靠 `purchaseresultdetail == 70` 精准映射错误码！
4. **`checkout/getfinalprice/`** 字段差异（**极其关键**）：
   - 对 **Package**（`packageid`）：返回 **`lineitems: [...]`**，元素含 `packageid`、`base`、`discount`、`accountidgiftee`。
   - 对 **Bundle**（`bundleid`）：**`lineitems` 为 `null` / 缺失，改由 `alllineitems: [...]` 返回**！其中既包含本次真正会被购买发货的子包条目（含 `parentbundleid`、`packageid`、`base`、`discount`、`accountidgiftee`，**已自动剔除收礼人已拥有的子包**），也包含一条汇总条目（含 `bundleid`、`base`、`discount`、`accountidgiftee`）。
   - 因此校验收礼人与读取明细时，**必须同时兼容 `price_payload.get("lineitems") or price_payload.get("alllineitems")`**！

---

## 2. 后端架构与文件级改动清单（`E:\projects2\SteamNest\backend`）

### Milestone B1：数据库模型与兼容迁移
涉及文件：
- `backend/app/models.py`（`GameOrder`，L247-L328）
- `backend/app/database.py`（`ensure_schema_updates()`，L36-L93）

**具体改动**：
1. 在 `GameOrder` 新增以下字段（全部带默认值或可空，100% 兼容存量订单）：
   - `item_type: Mapped[str]` = `String(16), nullable=False, default="package"`（取值 `"package"` | `"bundle"`）
   - `package_id: Mapped[int | None]` = `Integer, nullable=True`
   - `bundle_id: Mapped[int | None]` = `Integer, nullable=True`
   - `target_app_id: Mapped[int | None]` = `Integer, nullable=True`（买 DLC 时存 DLC 自身 `app_id`，买主游戏版本时同 `app_id`，买纯捆绑包时可为 `None` 或关联主游戏 `app_id`）
   - `option_name: Mapped[str | None]` = `String(512), nullable=True`（精确购买项名称快照，如 `"Dragon's Dogma 2: Dark Arisen"`、`"Dragon's Dogma 2 露营套装..."`）
   - **约束**：`GameOrder.app_id` 保持 `Integer, nullable=False`（对于通过 `/sub/` 或 `/bundle/` 链接直购、无明确主 `app_id` 的情形，可回退取包内首个 `app_id` 或 `0`，避免破坏现有非空列与索引）。
2. 在 `database.py` 的 `ensure_schema_updates()` 中给 `game_orders` 表的 `additions` 字典补充上述 5 列的 `ALTER TABLE` 语句：
   ```python
   "item_type": "VARCHAR(16) NOT NULL DEFAULT 'package'",
   "package_id": "INTEGER",
   "bundle_id": "INTEGER",
   "target_app_id": "INTEGER",
   "option_name": "VARCHAR(512)",
   ```

---

### Milestone B2：Steam 商店目录聚合、URL 解析与现代购物车升级
涉及文件：`backend/app/steam_service.py`

**具体改动**：
1. **新增 URL / 输入解析器** `parse_store_input(raw: str) -> tuple[str, int] | None`：
   - 识别：
     - `https?://store\.steampowered\.com/app/(\d+)` → `("app", int(id))`
     - `https?://store\.steampowered\.com/sub/(\d+)` → `("package", int(id))`
     - `https?://store\.steampowered\.com/bundle/(\d+)` → `("bundle", int(id))`
     - `^(?:app|sub|package|bundle)[:/\s]+(\d+)$` → 对应类型
   - 非链接的普通关键词返回 `None`。
2. **新增 `IStoreBrowseService/GetItems/v1` 封装** `fetch_store_browse_items(...) -> list[dict]`：
   - 常量：`_STORE_BROWSE_GET_ITEMS_URL = f"{STEAM_WEB_API_BASE}/IStoreBrowseService/GetItems/v1/"`
   - 自动按每批 ≤ 80 个分片请求，带 `context={"language": STEAM_STORE_LANGUAGE, "country_code": STEAM_STORE_COUNTRY, "steam_realm": 1}` 与可配置的 `data_request`。
   - 统一价格解析辅助：兼容 `final_price_in_cents`、`original_price_in_cents`、`price_before_bundle_discount`、`discount_pct`、`combined_discount_pct`、`bundle_discount_pct`，币种按 `STEAM_STORE_COUNTRY` 映射（如 `CN -> CNY`, `US -> USD` 等，或从 `formatted_final_price` 符号推断回退），输出与 `_normalize_price()` 一致的价格字典。
3. **新增商店页全购买项聚合函数**：
   - `fetch_store_page_options(app_id: int) -> dict`：
     - 并发（`ThreadPoolExecutor(max_workers=2)`）拉取：
       1. `fetch_store_browse_items([{"appid": app_id}], include_all_purchase_options=True, include_included_items=True)`
       2. `fetch_game_details(app_id)`（或轻量 `appdetails?appids=<id>&cc=...&l=...` 获取 `dlc` 列表与 `short_description`）
     - 拿到 `dlc_ids` 后，若非空则 1 次批量调用 `fetch_store_browse_items([{"appid": d} for d in dlc_ids], include_all_purchase_options=True, include_included_items=False)`。
     - 若主项 `purchase_options` 含有 `bundleid`，批量调用一次 `fetch_store_browse_items([{"bundleid": b} for b in bundle_ids], include_all_purchase_options=True, include_included_items=True, included_data_request={"include_basic_info": True})` 以补充每个捆绑包的 `included_items`（包含子项名称列表，便于前端展示）。
     - **分组与过滤规则**：
       - `editions`：主页 `purchase_options` 中 `packageid is not None` 且 `final_price_in_cents > 0` 的项（保留 `is_giftable = bool(po.get("user_can_purchase_as_gift", True))`，`option_kind = "game_edition"`）。
       - `bundles`：主页 `purchase_options` 中 `bundleid is not None` 的项（`bundle_type = "must_purchase_together" if po.get("must_purchase_as_set") else "complete_the_set"`，`option_kind = "bundle_mpt" | "bundle_cts"`，`requires_recipient_quote = True`）。
       - `dlcs`：遍历批量查回的 DLC 项：
         - 跳过免费项（`is_free == True`）或无任何有效定价 `purchase_options` 的项；
         - 取该 DLC 的独立 `packageid`：先排除 `packageid` 已出现在主页 `editions` 集合中的项，优先取 `best_purchase_option`（若其 `packageid` 合法且不在主页 `editions` 中），否则取剩余 `purchase_options` 中首个带 `packageid` 且 `final_price_in_cents > 0` 的项；
         - 标记 `option_kind = "dlc"`, `target_app_id = dlc_appid`, `parent_app_id = app_id`, `requires_base_game = True`。
       - 计算 `total_options = len(editions) + len(bundles) + len(dlcs)`、`is_multi_option = total_options > 1`、`default_option_key`（优先首个可赠的 `edition`，其次首个可赠 `bundle`，再其次首个可赠 `dlc`）。
   - `fetch_store_entity_options(entity_type: str, entity_id: int) -> dict`：
     - `entity_type == "app"` → 直接调用 `fetch_store_page_options(entity_id)`；
     - `entity_type == "package"` → 调 `GetItems([{"packageid": entity_id}])` 返回单选项目录并设 `preselected_option_key = f"package:{entity_id}"`；若该 package 只包含单一主游戏且想展开整页，可选保留单包精确定位，避免偏离用户粘贴的 `/sub/` 链接；
     - `entity_type == "bundle"` → 调 `GetItems([{"bundleid": entity_id}], include_included_items=True, included_data_request={"include_basic_info": True})` 返回单捆绑包目录并设 `preselected_option_key = f"bundle:{entity_id}"`。
4. **更新 `_PURCHASE_RESULT_MESSAGES` 与错误提取**（`steam_service.py` L1474-L1496）：
   - 新增精确结果码映射：
     - `24`: `"Recipient does not own the required base game for this DLC"`（对应 `code="missing_base_game"`，并在 `params={"required_app_id": app_causing_error}` 中透传 `appcausingerror`）
     - `70`: `"Recipient already owns this item or part of this bundle"`（对应 `code="recipient_already_owns"`）
   - 在 `_purchase_detail()` 中若取用 `specificerrortext`，使用 `_html_text()` 剥离其中的 HTML `<a>` 标签，绝不透传原始 HTML。
   - 新增辅助 `_classify_checkout_error(payload, fallback)`：当 `purchaseresultdetail == 24` 返回 `status_code=409, code="missing_base_game"`；当 `purchaseresultdetail == 70` 返回 `status_code=409, code="recipient_already_owns"`；当 `purchaseresultdetail == 10` 返回 `status_code=409, code="not_giftable"`；当 `purchaseresultdetail == 26` 返回 `status_code=409, code="insufficient_balance"`。
5. **升级 `purchase_gift_copy()` 支持 `package_id` 与 `bundle_id`**（`steam_service.py` L1744-L2139）：
   - 签名改为兼容旧调用：
     ```python
     def purchase_gift_copy(
         app_id: int,
         package_id: int | None = None,
         *,
         bundle_id: int | None = None,
         ...
     ) -> dict:
     ```
     校验 `(package_id is None) == (bundle_id is None)` 时抛 `purchase_item_required`（400）。
   - `AddItemsToCart` 传入 `package_id=package_id, bundle_id=bundle_id`。
   - `line_items` 匹配改为：
     - 若 `package_id is not None`：匹配 `_as_int(item.get("packageid")) == package_id`
     - 若 `bundle_id is not None`：匹配 `_as_int(item.get("bundleid")) == bundle_id`
   - `getfinalprice` 收礼人核验改为读取：
     ```python
     quoted_items = price_payload.get("lineitems") or price_payload.get("alllineitems")
     ```
     并校验至少有一条记录的 `_as_int(item.get("accountidgiftee")) == giftee_account_id`。
   - 对 `inittransaction` 和 `getfinalprice` 的非成功分支调用 `_classify_checkout_error()`，确保 `detail=24/70` 抛出语义化的 409 错误码而非笼统 502。
   - **返回结构增强**：在 `dry_run=True` 与正式返回中额外附带 `quoted_packages: list[dict]`（从 `alllineitems` 或 `lineitems` 中提取带有 `packageid` 的条目，含 `package_id`、`base_cents`、`discount_cents`、`final_cents`），供试算接口向前端展示 CTS 捆绑包实际补齐项！
6. **新增专用试算函数 `quote_gift_item(...) -> dict`**：
   - 可直接封装复用 `purchase_gift_copy(..., expected_cents=None, dry_run=True)` 的核心逻辑（注意：试算模式不要求 `expected_cents`，因为它本身就是用来**获取**权威 `total_cents` 与 `base_cents` / `discount_cents` 的！）。
   - 流程严格为：`DeleteCart → AddItemsToCart(带 package_id 或 bundle_id 及收礼人) → inittransaction → getfinalprice → (finally) DeleteCart`。
   - **绝不触碰 `finalizetransaction`**。
   - 返回：`{"item_type", "package_id", "bundle_id", "total_cents", "base_cents", "discount_cents", "currency", "formatted_total", "quoted_packages", "cart_subtotal_cents"}`。

---

### Milestone B3：购物车互斥锁、实时试算服务与订单改造
涉及文件：
- `backend/app/game_orders.py`
- `backend/app/schemas.py`
- `backend/app/routers/steam_games.py`
- `backend/app/routers/payments.py`

**具体改动**：
1. **服务账号级购物车互斥锁**（`game_orders.py`）：
   - Steam 服务账号同一时刻只有一个全局购物车；新增按 `service_steam_id` 维度的锁工厂 `_cart_lock_for(service_steam_id: str) -> threading.Lock`（以及若项目后续多进程部署，保留注释说明替换为 Redis 分布式锁）。
   - **关键约束**：`quote_gift_option()`（试算）与 `_auto_purchase_gift()`（正式自动扣款）**必须共用同一个 `_cart_lock_for(service_steam_id)`**，保证试算和正式扣款绝对不会同时操作同一服务账号的购物车！
2. **新增 `quote_gift_option(...)` 与短缓存/报价快照**（`game_orders.py`）：
   - 校验用户已绑定 Steam、服务账号有效且具备商店会话、以及好友赠送资格（`gift_eligibility.ensure_service_gift_eligibility`）。
   - 缓存键：`steamnest:cache:steam:quote:{service_steam_id}:{recipient_steam_id}:{item_type}:{item_id}`，TTL = **60 秒**（只缓存成功结果，或短缓存 15 秒不可购状态；允许 `refresh=True` 跳过缓存）。
   - 持 `_cart_lock_for(service_steam_id)` 调 `steam_service.quote_gift_item(...)`。
   - 计算站内折后客户实付价（`game_pricing.enrich_game_price`）以及当前服务账号可用余额可购状态（`_evaluate_purchasable_state`）。
   - 为成功报价签发一个随机 `quote_id`（存入 Redis，key `steamnest:quote:{quote_id}`，TTL = **600 秒 / 10 分钟**，内容绑定 `user_id`、`recipient_steam_id`、`service_steam_id`、`item_type`、`package_id`、`bundle_id`、`app_id`、`target_app_id`、`option_name`、`steam_price_cents`、`currency`、`expires_at`）。
   - 若 Steam 返回 `missing_base_game`（`detail=24`）或 `recipient_already_owns`（`detail=70`）或 `not_giftable`（`detail=10`），试算接口返回 **HTTP 200** 且 `giftable=False` + `block_reason`（稳定 code）+ `block_message` + `required_app_id`（便于前端温和内联展示原因，不报红错）。
3. **改造 `create_order()`**（`game_orders.py` L858-L945）：
   - 参数扩展为：
     ```python
     def create_order(
         db: Session,
         user_id: int,
         *,
         app_id: int | None = None,
         item_type: str = "package",
         package_id: int | None = None,
         bundle_id: int | None = None,
         target_app_id: int | None = None,
         option_name: str | None = None,
         quote_id: str | None = None,
         service_steam_id: str | None = None,
     ) -> GameOrder:
     ```
   - **解析与定价策略**：
     - **情况 1：传入 `quote_id`（所有 Bundle 强制要求，DLC/多版本推荐携带）**：
       - 从 Redis 取出报价快照，严格校验 `user_id`、`recipient_steam_id`、`service_steam_id`、`item_type`、`package_id`/`bundle_id` 与当前请求一致且未过期（过期抛 409 `quote_expired`）；
       - 直接使用权威试算价 `steam_price_cents` 与 `currency`。
     - **情况 2：`item_type == "bundle"` 但未传 `quote_id`**：
       - 后端自动现场执行一次 `quote_gift_option()` 拿权威价与可赠校验（若不可赠直接抛 409 对应错误码）。
     - **情况 3：`item_type == "package"` 且传入 `package_id`（无 `quote_id`）**：
       - 通过 `fetch_store_browse_items([{"packageid": package_id}])` 获取该 `package_id` 的实时价格、`user_can_purchase_as_gift` 和名称（**不再走 `type != "game"` 拦截！** 拦截的是 `is_free`、`final_cents <= 0` 或 `user_can_purchase_as_gift == False`）。
       - **强烈建议**：若未带 `quote_id`，下单前也调用一次试算（复用 60 秒缓存，几乎零耗时）拦截 `detail=24`（DLC 缺本体）与 `detail=70`（已拥有），杜绝付款后必败订单！
     - **情况 4：兼容旧前端仅传 `app_id`（`package_id` 和 `bundle_id` 均为空）**：
       - 按原有逻辑从 `fetch_store_page_options(app_id)` / `fetch_game_details(app_id)` 选取默认可赠 `package_id` 并写入订单。
   - **订单落库字段**：
     - `app_id` = 主游戏 `app_id`（无则取 `target_app_id` 或包内首 `app_id` 或 `0`）
     - `game_name` = 精确商品展示名（即 `option_name`[:512]，确保支付宝标题 `payments.py` L178、订单通知与历史列表天然显示精确版本/DLC/捆绑包名称！）
     - `option_name` = 精确购买项名称[:512]
     - `item_type` = `"package"` | `"bundle"`
     - `package_id` / `bundle_id` / `target_app_id` = 锁定值
4. **改造履约 `_resolve_order_target()` 与 `_auto_purchase_gift()`**（`game_orders.py`）：
   - 新增 `_resolve_order_target(order: GameOrder) -> tuple[int | None, int | None]`：
     - 若 `order.item_type == "bundle"` 且 `order.bundle_id` 非空 → 直接返回 `(None, int(order.bundle_id))`；
     - 若 `order.package_id` 非空 → 直接返回 `(int(order.package_id), None)`；
     - 仅当历史旧订单 `package_id is None and bundle_id is None` 时，才回退到旧的 `_resolve_order_package_id(order)`。
   - **防止旧 753/1 库存副本误发**：在 `deliver_order()`（L1043）中，若 `order.item_type == "bundle"` 或 `order.package_id is not None`，跳过 `_ensure_gift_for_delivery()` 的库存匹配（因为 753/1 库存仅记录 `app_id`，无法区分标准版/豪华版/DLC/捆绑包），直接进入 `_auto_purchase_gift()`。
   - 在 `_auto_purchase_gift()` 内：持 `_cart_lock_for(service_steam_id)` 调用 `steam_service.purchase_gift_copy(order.app_id, package_id=package_id, bundle_id=bundle_id, ...)`。
   - **CTS 捆绑包防降价误杀**：注意现有 `steam_service.py` L1894 写的是 `if total_cents != expected_cents`（涨跌都拒），L2041 写的是 `if quoted_total > expected_cents`（只拒涨价）。对于 `AddItemsToCart` 阶段同样建议改为 `if total_cents > expected_cents`（涨价中止 `purchase_price_changed`，若因促销或客户期间新买项导致更便宜则允许继续并如实记录实际扣款 `purchase_cents`）。
5. **新增 / 扩展 API 路由与 Pydantic Schema**（`schemas.py` & `routers/steam_games.py`）：
   - `GET /steam/games/{app_id}/options?provider_steam_id=...` → `SteamStorePageOptionsOut`
   - `POST /steam/games/resolve`（入参 `SteamStoreResolveIn(input: str, provider_steam_id: str | None = None)`）→ `SteamStorePageOptionsOut`（额外带 `preselected_option_key: str | None`）
   - `POST /steam/games/quote`（入参 `SteamGiftQuoteIn(item_type, package_id, bundle_id, app_id, target_app_id, option_name, provider_steam_id, refresh=False)`）→ `SteamGiftQuoteOut`（含 `giftable`, `block_reason`, `block_message`, `required_app_id`, `quote_id`, `expires_at`, `price: SteamGamePriceOut | None`, `base_cents`, `discount_cents`, `list_price_cents`, `deducted_cents`, `included_packages`, `purchasable`, `purchase_block_reason`）
   - `GameOrderCreate` 扩展可选字段：`app_id: int | None = Field(default=None, gt=0)`、`item_type: Literal["package", "bundle"] = "package"`、`package_id: int | None = Field(default=None, gt=0)`、`bundle_id: int | None = Field(default=None, gt=0)`、`target_app_id: int | None = Field(default=None, gt=0)`、`option_name: str | None = Field(default=None, max_length=512)`、`quote_id: str | None = Field(default=None, max_length=64)`（校验至少提供 `app_id` / `package_id` / `bundle_id` 之一）。
   - `GameOrderOut` 增加 `item_type`、`package_id`、`bundle_id`、`target_app_id`、`option_name`。
   - `routers/payments.py` L178：`_order_subject` 使用 `order.option_name or order.game_name`。

---

## 3. 前端架构与文件级改动清单（`E:\projects2\SteamNestFrontEnd`）

### Milestone F1：类型、API 封装与错误文案
1. **`src/types/games.ts`**：
   - 新增 `GamePrice` 补充后端已返回字段：`payable_cents?: number | null`、`payable_formatted?: string | null`、`discount_rate_bps?: number | null`（注：前端 `utils/games.ts` 已有 `gamePayablePriceText`）。
   - 新增类型：
     - `PurchaseItemType = 'package' | 'bundle'`
     - `PurchaseOptionKind = 'game_edition' | 'bundle_cts' | 'bundle_mpt' | 'dlc' | 'package'`
     - `BundleIncludedItem { app_id: number | null; package_id?: number | null; name: string }`
     - `GamePurchaseOption`: `option_key`, `item_type`, `option_kind`, `package_id`, `bundle_id`, `target_app_id`, `parent_app_id`, `name`, `image_url`, `price`, `is_giftable`, `requires_base_game`, `requires_recipient_quote`, `bundle_type?: 'complete_the_set' | 'must_purchase_together' | null`, `bundle_discount_pct?: number | null`, `included_items?: BundleIncludedItem[]`, `purchasable`, `purchase_block_reason`
     - `GameStorePageOptions`: `app_id`, `name`, `header_image`, `short_description`, `store_url`, `is_multi_option`, `default_option_key`, `preselected_option_key?`, `groups: { editions: GamePurchaseOption[]; bundles: GamePurchaseOption[]; dlcs: GamePurchaseOption[] }`
     - `GameGiftQuote`: `giftable`, `block_reason`, `block_message`, `required_app_id`, `quote_id`, `expires_at`, `price`, `list_price_cents`, `deducted_cents`, `included_packages`, `purchasable`, `purchase_block_reason`
2. **`src/types/orders.ts`**：
   - `GameOrder` 新增可选字段 `item_type?`, `package_id?`, `bundle_id?`, `target_app_id?`, `option_name?`。
3. **`src/api/games.ts`**：
   - 新增 `fetchGameOptions(token, appId, providerId)` → `GET /steam/games/${appId}/options`
   - 新增 `resolveStoreInput(token, input, providerId)` → `POST /steam/games/resolve`
   - 新增 `quoteGameOption(token, payload)` → `POST /steam/games/quote`
4. **`src/api/orders.ts`** & **`src/composables/useGameOrders.ts`**：
   - `createGameOrder()` 支持传入 `{ appId?, itemType, packageId?, bundleId?, targetAppId?, optionName?, quoteId?, providerSteamId? }`（同时兼容旧调用）。
5. **`src/api/http.ts`**（`BACKEND_MESSAGES`）：
   - 补齐所有新增后端英文 `detail` 译文，包括但不限于：
     - `'Recipient does not own the required base game for this DLC'` → `'收礼账号尚未拥有该 DLC 所需的主游戏本体，无法赠送。'`
     - `'Recipient already owns this item or part of this bundle'` → `'收礼账号已拥有该内容（或已拥有整套捆绑包中的部分项目），无法重复赠送。'`
     - `'Steam does not allow this game to be purchased as a gift'` → `'Steam 商店限制该项暂不支持作为礼物赠送。'`
     - `'The quote has expired; please refresh the price and try again'` → `'报价已过期，请重新核算价格后再下单。'`
     - `'Invalid Steam store link or item identifier'` → `'无法识别该 Steam 商店链接，请粘贴 /app/、/sub/ 或 /bundle/ 页面链接。'`

---

### Milestone F2：左侧面板内联下钻交互（核心 UI）
设计原则：严格遵循现有 Graphite 极简风格（`src/styles/graphite.css` 及各组件既有样式规范），同时兼容 `CommunityAwardsPage`（`embedded` 模式）与 `GameGiftingPage` 两处宿主页面。

1. **解除 `GameCard` 的整卡余额禁用**：
   - 文件：`src/components/games/GameCard/GameCard.ts` & `.vue`
   - 改动：`GameCard` 不再因为 `game.purchasable === false` 而设置 `:disabled="true"`；点击始终触发 `select`。余额不足时仅保留轻量提示文本（如 `默认版余额不足`），用户依然可以点进查看该游戏更便宜的 DLC 或其它版本。
2. **新增组合式状态管理 `src/composables/useGameOptionPicker.ts`**（供 `CommunityAwardsPage` 和 `GameGiftingPage` 共用，避免两页重复逻辑！）：
   - 管理：
     - `activeStorePage: Ref<GameStorePageOptions | null>`（当前下钻的商店页）
     - `storePageStatus: Ref<ListStatus>` & `storePageError: Ref<string>`
     - `selectedOptionKey: Ref<string | null>` & `selectedOption: ComputedRef<GamePurchaseOption | null>`
     - `isInOptionsView: ComputedRef<boolean>`（当 `activeStorePage.is_multi_option` 或通过 URL 解析直达时为 `true`）
     - `quote: Ref<GameGiftQuote | null>`、`quoteStatus: Ref<ListStatus>`、`quoteError: Ref<string>`
   - **核心行为**：
     - `inspectGame(game: GameSummary)`：
       - 先拉 `GET /steam/games/{app_id}/options?provider_steam_id=...`（带请求代次防竞态）；
       - 若返回 `is_multi_option === false`（仅 1 个可购项）：不切走列表，直接把这 1 个 `option` 设为 `selectedOption`（零多余步骤！）；
       - 若返回 `is_multi_option === true`：切入左侧「购买项视图」，自动预选 `default_option_key`。
     - `resolveUrl(input: string)`：
       - 当搜索框输入匹配 `store.steampowered.com/(app|sub|bundle)/` 时，直接调 `POST /steam/games/resolve` 切入「购买项视图」并预选 `preselected_option_key`。
     - `selectOption(option: GamePurchaseOption)`：
       - 选中该项；若用户已绑定 Steam 且选中的服务账号满足赠送资格，并且 `option.requires_recipient_quote === true`（CTS 捆绑包）或 `option.option_kind === 'bundle_mpt'`，**自动触发 `POST /steam/games/quote`** 拉取按收礼人库扣减后的权威实付价与可赠状态；
       - 切换服务账号（`providerId` 变更）时自动重新刷新当前 `activeStorePage` 余额状态，并清理/重算当前 `quote`。
     - `exitOptionsView()`：返回游戏列表（保留搜索关键词与滚动位置）。
3. **新增子组件 `src/components/games/GameOptionsView/`（`.vue` / `.ts` / `.css`）**：
   - 嵌入 `GameSelectionPanel.vue` 的滚动区内（当 `isInOptionsView === true` 时替换列表网格展示）：
     - **顶部栏**：`← 返回列表` 按钮 + 主游戏小封面与标题 + 外链 `在 Steam 查看`。
     - **分组 1：游戏版本**（`groups.editions`）：单选卡片列表，展示版本名、原价/折后价/折扣角标、不可赠或余额不足标签。
     - **分组 2：捆绑包**（`groups.bundles`）：单选卡片列表，展示捆绑包名、类型徽标（`凑齐一套 · 按库扣减` / `整套购买`）、可展开的「查看包含内容（N 项）」列表；选中 CTS 捆绑包且试算完成后，行内展示「满价 ¥X → 按你的库实付 ¥Y（已扣减已拥有项）」或不可赠原因。
     - **分组 3：可下载内容（DLC）**（`groups.dlcs`）：
       - 分组头部带提示文案：`赠送 DLC 需收礼账号已拥有主游戏本体`；
       - 当 DLC 数量 > 5 时展示**本地实时过滤输入框**（按名称筛选），默认展示前 6 项 + `展开全部 N 个 DLC` 按钮。
     - 每一行独立展示该选项的 `purchasable` 余额状态（余额不足灰显且标注「余额不足」，`is_giftable === false` 灰显且标注「不可赠送」）。
4. **更新 `GameSelectionPanel.vue` & `.ts`**：
   - 搜索框 `placeholder` 改为：`搜索 Steam 游戏或粘贴商店链接`；`maxlength` 从 `120` 放宽至 `256`（Steam 商店链接常超 120 字符！）。
   - 接收 `optionsView` 相关 props / emits，在加载某游戏购买项时在卡片上或面板内展示平滑 loading 状态，多选项时切换渲染 `GameOptionsView`。

---

### Milestone F3：结算栏、确认弹层与订单历史联动
1. **右侧结算栏（`CommunityAwardsPage.ts/.vue` & `GameSettlePanel.ts/.vue`）**：
   - 结算价格、原价划线、折扣角标与余额校验改为以 **当前有效标的（`selectedOption` + 若有 `quote` 则优先 `quote.price`）** 为准；
   - 在结算区/提示区清晰显示当前选中项名称（如已选版本名或 DLC 名），以及试算中（`正在按你的 Steam 库核算价格…`）或不可赠阻断原因（`收礼账号未拥有主游戏本体` / `收礼账号已拥有该内容`）。
   - 当选中 CTS 捆绑包且尚未试算完成或试算返回 `giftable === false` 时，禁用购买按钮并展示原因。
2. **确认弹层（`GamePurchaseDialog.vue` & `.ts`）**：
   - 改为接收 `option: GamePurchaseOption | null` 与 `quote: GameGiftQuote | null`（不再只靠 `GET /steam/games/{app_id}` 取单一默认价！）；
   - 打开弹层时：若已有未过期的 `quote` 直接展示，否则触发一次 `POST /steam/games/quote` 实时核验最终价格与收礼人拥有状态（同时拦截 DLC 缺本体与已拥有！）；
   - 展示：精确购买项名称（`option.name`）、标的标签（游戏版本 / DLC / 捆绑包）、收礼账号、服务账号、Steam 原价 & 站内实付价（若为 CTS 扣减则标注扣减明细与本次补齐子包数）；
   - 若试算返回 `giftable === false`，在弹层内以清晰提示卡片展示原因并禁用「确认下单」。
3. **订单列表（`GameOrderItem.vue` & `.ts`）**：
   - 标题优先展示 `order.option_name || order.game_name`；在展开明细里可选展示标的标识（如 `Package #1686532` / `Bundle #233`）。

---

## 4. 建议执行顺序（逐步可验证）

按以下 5 步依次执行，每步结束后立刻跑对应检查：

1. **Step 1（后端基础与商店目录）**：
   - 完成 Milestone B1（`models.py` + `database.py`）与 B2 的 URL 解析 + `fetch_store_browse_items` + `fetch_store_page_options` + `fetch_store_entity_options`；
   - 挂载 `GET /steam/games/{app_id}/options` 与 `POST /steam/games/resolve`；
   - 编写单元测试覆盖：URL 解析、DLC 去重过滤主版本包、CTS/MPT 分类、余额独立判定。
2. **Step 2（后端现代购物车 Bundle 支持 + 互斥锁 + 试算 + 下单改造）**：
   - 升级 `purchase_gift_copy()`（支持 `bundle_id`、`alllineitems`、`detail=24/70`、清理 HTML 错误文本）并新增 `quote_gift_item()`；
   - 在 `game_orders.py` 实现 `_cart_lock_for(service_steam_id)`、`quote_gift_option()`、`create_order()` 扩展、`deliver_order()` 跳过 753/1 误匹配；
   - 挂载 `POST /steam/games/quote`，更新 `POST /steam/orders` 与 `payments.py` 标题；
   - 编写完整单元测试（mock Steam 响应，**严禁调用真实 `finalizetransaction`**）并跑通后端全部单测。
3. **Step 3（前端类型、API、文案与共享 composable）**：
   - 更新 `types/games.ts`、`types/orders.ts`、`api/games.ts`、`api/orders.ts`、`api/http.ts`、`useGameOrders.ts`；
   - 实现 `src/composables/useGameOptionPicker.ts`。
4. **Step 4（前端 UI 组件与两页接入）**：
   - 解除 `GameCard` 整卡禁用；实现 `GameOptionsView`；更新 `GameSelectionPanel`（搜索框 256 字符 + URL 解析 + 下钻态）；
   - 更新 `GamePurchaseDialog`、`GameSettlePanel`、`GameOrderItem`，接入 `CommunityAwardsPage` 与 `GameGiftingPage`。
5. **Step 5（全量验证）**：
   - 后端全量单测 + 1 次安全的干跑集成校验（仅验证 `/options`、`/resolve`、`/quote`，绝不扣款）；
   - 前端 `npm run build`（`vue-tsc --noEmit && vite build`）零报错；
   - 检查旧订单兼容（无 `package_id`/`bundle_id`/`option_name` 时页面与后端均不报错）。

---

## 5. 验收测试清单（Definition of Done）

### 后端单元测试（`backend/tests/`）
- [ ] `test_store_multi_options.py`（新增）：
  - `parse_store_input` 正确解析 `/app/2054970/Dragons_Dogma_2/`、`/sub/1686532/`、`/bundle/234/` 及普通关键词；
  - `fetch_store_page_options` 正确聚合 editions / bundles（区分 `complete_the_set` vs `must_purchase_together`）/ dlcs，且 DLC 列表不重复混入主游戏大版本 `packageid`；
  - `purchase_gift_copy` 同时支持 `package_id` 与 `bundle_id`（`dry_run=True` 与 `dry_run=False`），对 Bundle 正确校验 `alllineitems[].accountidgiftee`；
  - `quote_gift_item` 正确识别 `detail=24`（`missing_base_game` + `required_app_id` + HTML 标签剥离）与 `detail=70`（`recipient_already_owns`），且异常时必调 `DeleteCart`；
  - `create_order` 支持 DLC `package_id`、多版本 `package_id`、CTS/MPT `bundle_id`（绑定 `quote_id`）及兼容旧版仅传 `app_id`；
  - `deliver_order` 对带显式 `package_id` 或 `bundle_id` 的订单跳过旧 753/1 库存副本，直接按锁定标的调用现代购物车直发；
  - 同一 `service_steam_id` 的并发试算与自动购买受同一把购物车互斥锁串行保护。
- [ ] 原有全部测试（`test_modern_cart_checkout.py`、`test_semantic_contracts.py`、`test_alipay_payment.py` 等）全部通过，零回归。

### 前端构建与功能验证
- [ ] `npm run build`（`vue-tsc --noEmit && vite build`）通过，零类型错误与构建警告。
- [ ] 搜索 `Dragon's Dogma 2` 或直接粘贴 `https://store.steampowered.com/app/2054970/Dragons_Dogma_2/`：
  - 可见全部版本（标准版、Dark Arisen 版）与页内 DLC，且可分别选中下单；
  - 服务账号余额低于本体但高于 DLC 时，主游戏卡片依然可点击进入并选购 DLC。
- [ ] 搜索或粘贴含捆绑包的游戏（如 `https://store.steampowered.com/app/400/` 或 `.../app/1091500/`）：
  - CTS 捆绑包选中后自动试算并展示扣除已有项后的实付价与补齐子包数；
  - 收礼人已拥有本体/MPT 冲突/DLC 缺本体时，在支付前即给出清晰中文提示并阻断下单。
- [ ] 单购买项游戏点击卡片不进入二级视图，保持原地选中与极简购买体验。
- [ ] 订单中心（`GameOrderItem`）与支付宝支付标题均展示精确的 `option_name`（老订单回退 `game_name` 正常渲染）。
