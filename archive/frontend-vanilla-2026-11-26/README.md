# 旧版原生前端存档（2026-11-26）

SteamNest 旧前端（无框架 HTML/CSS/JS）的冻结快照。非管理页面将逐步迁移到
`E:\projects2\SteamNestFrontEnd`（Vue 3 + Vite），本目录用于迁移期间对照页面结构、
交互细节和后端契约；不再更新。

## 快照信息

- 来源目录：`E:\projects2\SteamNest\frontend`
- 来源分支：`test`
- 基线提交：`b7e5cb2`（工作区包含未提交的前端改动，快照以工作区实际文件为准）
- 备份时间：2026-11-26
- 快照后原目录仍由 FastAPI 同源托管（`backend/app/main.py` 挂载 `frontend/`），
  管理后台 `admin.html` / `admin.js` 继续在原目录维护。

## 文件清单

| 文件 | 字节 | SHA-256 |
| --- | ---: | --- |
| `index.html` | 25951 | `091453a97ad7e249a1de363a8237817f159261f0da1927412879165e2a626137` |
| `app.js` | 116507 | `9b1e6e46903fbaf8fc723a3d6712e70a671ec8d891d0cffda55e66bd9d4298f6` |
| `styles.css` | 30645 | `5c2fed176bf42e157953e314208fff80592f27cb7a410bab3ef2acbd72349450` |
| `tokens.css` | 1715 | `6b3316cb48a423fe3ddf22fd374c126492c911714b10968ccd9ec47abe63ec42` |
| `admin.html` | 3195 | `187b0dab4ca650f7cfd12d1f0a792bc8f32ca1f3211e06f65c789ea84d4d64b4` |
| `admin.js` | 10327 | `01abe495e1516fb852dc4fc008888ed00adb04763a78609d9d59ab568f339819` |

## 页面结构

哈希路由（`#/hub`、`#/friends`、`#/awards`、`#/shop`、`#/account`）：

1. **未登录**：登录 / 注册双 Tab。
2. **服务（hub）**：社区荣誉、Steam 游戏两张服务入口卡。
3. **社区荣誉（awards）**：服务账号点数选择、荣誉网格多选、确认/成功弹层、我的荣誉订单
   （支付 / 取消 / 重试）。
4. **游戏（shop）**：赠送资格提示、搜索 / 推荐 / 大全、分页、下单留言、我的订单
   （支付 / 取消 / 重试赠送）。
5. **好友（friends）**：服务账号好友请求（发起 / 刷新 / 取消）、服务账号好友长期缓存、
   Steam 好友同步、礼物库存、库存礼物赠送记录与发送。
6. **账号（account）**：Steam 绑定（预览 → 确认 → 写入）、解绑、退出登录，以及嵌在用户页的
   「荣誉定价管理」（`X-Admin-Token`，`GET/PUT /admin/awards/pricing`）。
7. **管理后台**：`admin.html` + `admin.js`，管理员独立登录与功能开关
   （`/admin/login`、`/admin/me`、`/admin/features`），不属于本次 Vue 迁移范围。

## 使用的后端接口

```text
GET    /features
POST   /auth/login   POST /auth/register   GET /auth/me   POST /auth/logout

GET    /steam/binding                 POST /steam/binding
GET    /steam/binding/preview         DELETE /steam/binding

GET    /steam/friends?refresh=
GET    /steam/service/friends?refresh=
GET    /steam/friend-requests         POST /steam/friend-requests
DELETE /steam/friend-requests

GET    /steam/gift-eligibility?refresh=
GET    /steam/gifts                   POST /steam/gifts
GET    /steam/gifts/inventory

GET    /steam/games/featured          GET /steam/games?query=&page=&page_size=
GET    /steam/orders                  POST /steam/orders
POST   /steam/orders/{id}/pay         POST /steam/orders/{id}/cancel
POST   /steam/orders/{id}/gift

GET    /steam/awards/offer            GET /steam/awards/orders
POST   /steam/awards/orders
POST   /steam/awards/orders/{id}/pay /cancel /retry

GET    /admin/awards/pricing          PUT  /admin/awards/pricing   (X-Admin-Token)
```

## 迁移状态（截至存档时）

已迁移到 `SteamNestFrontEnd`：

- 登录 / 注册卡片与登录遮罩（`LoginCard`、`LoginDialog`、auth store、Token 持久化）。
- 社区荣誉页内容区（公开目录、个人化 offer、选择、结算守卫、确认/成功弹层、我的订单）。
- 荣誉图标 / 服务账号头像本地化与同步脚本。

未迁移：见本次迁移清单（服务 hub、游戏商店、好友与礼物、账号中心、功能开关接入、
应用骨架与路由）。荣誉定价管理属于管理能力，建议迁入 `admin.html` 管理后台而不是用户端。
