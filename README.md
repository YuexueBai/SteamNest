# SteamNest

## 账号验收页面

启动 FastAPI 后访问 <http://127.0.0.1:8000/>，即可在页面上完成账号注册、登录和退出验收。
前端文件位于 `frontend/`（`index.html`、`app.js`、`styles.css`），由后端同源托管。

## Steam 账号绑定

登录后可在账号中心绑定一个 Steam 账号（`/steam/binding`）：

- `GET /steam/binding`：查询当前账号的绑定状态。
- `POST /steam/binding`：绑定 Steam 账号，请求体为 `{"steam_id": "..."}`；支持 17 位 SteamID64、`steamcommunity.com/profiles/<SteamID64>` 个人资料链接、STEAM_0 或 `[U:1:...]` 格式。
- `DELETE /steam/binding`：解绑当前账号的 Steam 账号。

每个站点账号最多绑定一个 Steam 账号，同一个 Steam 账号也不能被多个站点账号绑定。

## Steam 好友

绑定 Steam 账号后，可读取该账号的好友列表：

- `GET /steam/friends`：实时调用 Steam Web API 同步好友列表并写入本地缓存。
- `GET /steam/friends?refresh=false`：只读取上一次同步的本地缓存。
- 好友缓存会在解绑 Steam 账号时清理。

需要配置 Steam Web API Key：

```bash
STEAM_API_KEY=你的Key
```

好友列表与玩家资料通过 `ISteamUser/GetFriendList/v1` 和
`ISteamUser/GetPlayerSummaries/v2` 获取；个人资料或好友列表为私密时接口会返回 403。

## 服务账号好友与账号匹配

需求 5 复用 AutoTrade 使用的 Steam 社区登录 Cookie 读取目标服务账号的好友列表，
再与本站各账号绑定的 SteamID64 做匹配：

- `GET /steam/service/friends`：读取服务账号好友并返回匹配结果。
  每个好友带上 `user_id` / `username`（该 Steam 已绑定站点账号时），
  顶层返回 `service_steam_id`、`friend_count`、`matched_count`、`synced_at`。
- 该接口只依赖服务账号 Cookie，不要求当前登录账号已绑定 Steam。

Cookie 配置（二选一，均支持原始 Cookie 串、JSON 导出和 Netscape cookies.txt）：

```bash
# 直接把 AutoTrade 使用的 Cookie 字符串（或 STEAM_COOKIE 变量）配置进来
STEAM_SERVICE_COOKIE=sessionid=...; steamLoginSecure=<SteamID64>||<token>; ...

# 或者指向 AutoTrade 目录中的 Cookie 文件，服务端每次请求时读取
STEAM_SERVICE_COOKIE_FILE=E:\projects\AutoTrade\<cookie 文件>
```

如果 Cookie 中没有 `steamLoginSecure`，需要额外配置服务账号的 SteamID64：

```bash
STEAM_SERVICE_STEAM_ID=7656119xxxxxxxxxx
```

未配置 `STEAM_SERVICE_COOKIE` / `STEAM_SERVICE_COOKIE_FILE` 时，会回退使用
`STEAM_STORE_SESSION_ID` + `STEAM_STORE_LOGIN_SECURE`（Steam 商店会话）。
服务账号的个人资料与好友列表必须公开，否则 Steam 会拒绝返回好友页。

## 游戏赠送

赠送记录与 Steam 库存礼物副本：

- `GET /steam/gifts/inventory`：列出绑定账号 Steam 库存（app 753 / context 1）中
  未拆开的礼物副本，`gift_id` 来自礼物详情里的 `checkout/sendgift/<gift_id>` 链接。
- `POST /steam/gifts`：把礼物副本赠送给 Steam 好友，请求体为
  `{"gift_id": "...", "recipient_steam_id": "...", "message": "...", "signature": "..."}`。
  `recipient_steam_id` 支持 SteamID64 / 个人资料链接 / STEAM_0 / `[U:1:...]`；
  收礼人必须是绑定账号的 Steam 好友（已同步好友列表时可校验）。
- `GET /steam/gifts`：当前账号的赠送记录（`pending` / `sent` / `failed`）。

Steam 没有公开的赠送 API，实际赠送复用已登录 Steam 商店的会话，调用
`POST /checkout/sendgift/<gift_id>`。请在服务器上配置：

```bash
STEAM_STORE_SESSION_ID=浏览器 Cookie 中的 sessionid
STEAM_STORE_LOGIN_SECURE=浏览器 Cookie 中的 steamLoginSecure（形如 <SteamID64>||<token>）
```

其他可选配置：`STEAM_WEB_API_BASE`、`STEAM_COMMUNITY_BASE`、`STEAM_STORE_BASE`、
`STEAM_HTTP_TIMEOUT_SECONDS`（默认 10 秒）。

注意：商店会话等同于账号登录态，请仅部署在可信环境并妥善保管；赠送失败时记录会保留
`failed` 状态和错误原因，可据此排查礼物 ID、好友关系或会话是否过期。
服务端还会解析 `steamLoginSecure` 中的 SteamID64，确保商店会话属于当前绑定的 Steam 账号，
避免用服务器账号给任意绑定账号的好友送礼。

## 参考记录

`docs/steam-ai-reference.md` 记录了本次 Steam 好友、库存礼物与游戏赠送逻辑所参考的
接口细节、实现映射和已知限制。