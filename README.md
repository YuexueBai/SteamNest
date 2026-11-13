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