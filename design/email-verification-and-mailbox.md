# 注册邮箱绑定验证与统一邮箱基础设施（设计说明）

> 状态：已锁定，一期立即执行。
> 仓库：`SteamNest`（FastAPI + SQLAlchemy + SQLite WAL + Pydantic v2）。
> 本期只改后端；前端可按第 4 节契约平滑接入，存量老用户与现有登录接口保持 100% 兼容。

## 0. 结论先行（决策已锁定）

1. **本期只做注册邮箱绑定验证，用于限制注册。** `POST /auth/login` 暂不引入登录邮箱验证码，保持原有「用户名 + 密码」登录；存量老用户 `email = NULL` 继续正常登录，不强制迁移。
2. **注册采用前置 6 位数字验证码。** 用户先调用 `POST /auth/register/email-code` 获取 6 位数字验证码，再携码一次性调用 `POST /auth/register` 完成建号与邮箱绑定；不产生未激活僵尸账号，不依赖外网回调激活链接。
3. **站点注册发信邮箱与 Steam 服务账号绑定邮箱严格隔离。**
   - `MAIL_DEFAULT_*` 专用于站点对外发信（当前负责注册验证码发送）；
   - `STEAM_SERVICE_MAIL_*` 专用于所有 Steam 服务账号共用的绑定邮箱（二期辅助校验时填写）；`ServiceAccount.json` 预留可选 `mail` 字段供后续按服务账号拆分；
   - 未配置 `STEAM_SERVICE_MAIL_*` 与单账号 `mail` 时，`resolve_service_mailbox(steam_id)` 返回 `None`，**绝不错误回落到站点注册发信邮箱**；仅当显式设置 `allow_outbound=true` 时，服务账号邮箱才会参与对外发信池分流。
4. **当前对邮箱发信量与频控默认不设硬上限。** 鉴于当前用户数少于 10 位、月均购买 1~3 次，默认设置：
   - 发信邮箱日配额 `MAIL_DEFAULT_DAILY_LIMIT = 0`（不限）
   - 同邮箱每日发码上限 `EMAIL_CODE_DAILY_LIMIT_PER_EMAIL = 0`（不限）
   - 同 IP 每小时发码上限 `EMAIL_CODE_HOURLY_LIMIT_PER_IP = 0`（不限）
   - 保留基础防误点与防暴破保护：重发冷却 `60s`（可配 `0` 关闭）、验证码有效期 `600s`、单码最大输错 `5` 次。
   - 仍完整落库 `mail_daily_quotas` 统计表与多邮箱路由接口，后续业务增长时仅通过环境变量和 `ServiceAccount.json` 即可零代码开启日配额与多邮箱分流。
5. **二期协议预留（SMTP 发信 + IMAP 收信辅助校验）。** SMTP 仅能发信、不能读收件箱；后续使用服务账号绑定邮箱读取 Steam 回执邮件来辅助核验结果（如 `game_orders.purchase_status = unconfirmed`、礼物送达确认）需走 **IMAP**（QQ 邮箱为 `imap.qq.com:993` SSL，与 SMTP 共用同一个邮箱地址和 16 位授权码）。因此一期在 `MailAccount` 与配置中预留 `imap_host` / `imap_port` 与 `resolve_service_mailbox(steam_id)` 入口。
6. **零新增第三方依赖。** 发信直接使用 Python 标准库 `smtplib` + `ssl` + `email.message.EmailMessage`；验证码和发信计数均以 SQLite 为事实来源，不强依赖 Redis/Kafka。

---

## 1. 整体架构与一期/二期演进

```mermaid
flowchart LR
    A["POST /auth/register/email-code"] --> B["email_verification.py<br/>防误点冷却 / 6位码哈希落库"]
    B --> C["mail_accounts.py<br/>默认邮箱加载 / 服务账号映射 / 发信池路由"]
    C --> D["mail_service.py<br/>QQ SMTP SSL 发信 / 日计数 & 异常冷却"]
    D --> E["SQLite: mail_daily_quotas<br/>(按发信邮箱 + Asia/Shanghai 自然日)"]

    F["ServiceAccount.json"] -.->|"一期: 省略 mail，全部回落默认邮箱<br/>二期: 按服务账号填独立 mail"| C
    G["二期: mail_inbox.py (IMAP)<br/>读取 Steam 回执辅助核验"] -.->|"resolve_service_mailbox(steam_id)"| C
```

### 一期与二期边界

| 能力 | 一期（本次实现） | 二期（后续平滑演进） |
| --- | --- | --- |
| 服务账号邮箱绑定 | 所有账号回落 `.env` 全局默认 QQ 邮箱 | `ServiceAccount.json` 按账号填写独立 `mail` 块 |
| 外部发信路由 | 候选池仅含默认邮箱；`daily_send_limit=0` 不设限 | 候选池按 `address` 去重聚合多邮箱；开启日配额后按剩余配额轮换与冷却切源 |
| 注册邮箱验证 | `POST /auth/register/email-code` + `POST /auth/register` | 可复用 `email_verification_codes` 扩展 `bind_email` / `reset_password` / 登录验证 |
| 辅助校验 Steam 结果 | 预留 `MailAccount.imap_host/imap_port` 与 `resolve_service_mailbox(steam_id)` | 新增 `mail_inbox.py`（标准库 `imaplib.IMAP4_SSL`）按服务账号查收 `noreply@steampowered.com` 回执 |

---

## 2. 配置规范

### 2.1 环境变量（`app/config.py` & `.env.example`）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AUTH_EMAIL_VERIFICATION_REQUIRED` | `true` | 是否强制要求注册提供邮箱与验证码；`false` 时退回旧注册兼容模式 |
| `EMAIL_CODE_TTL_SECONDS` | `600` | 6 位验证码有效期（秒） |
| `EMAIL_CODE_COOLDOWN_SECONDS` | `60` | 同一邮箱两次发码最小间隔（秒），`0` 表示不限制 |
| `EMAIL_CODE_MAX_ATTEMPTS` | `5` | 单个验证码最大输错次数，达到即作废 |
| `EMAIL_CODE_DAILY_LIMIT_PER_EMAIL` | `0` | 单收件邮箱每日最多发码次数，`0` 表示暂不设限 |
| `EMAIL_CODE_HOURLY_LIMIT_PER_IP` | `0` | 单 IP 每小时最多发码次数，`0` 表示暂不设限 |
| `EMAIL_CODE_RETENTION_DAYS` | `7` | 已过期/已核销历史验证码保留天数（后台维护定期清理） |
| `TRUST_PROXY_HEADERS` | `false` | 处于 Nginx 反代后可设为 `true` 以读取 `X-Real-IP` / `X-Forwarded-For` |
| `MAIL_MODE` | `disabled` | `disabled`（关闭）/ `console`（仅打印验证码日志，用于本地联调）/ `smtp`（真实 SMTP 发信） |
| `MAIL_SMTP_TIMEOUT_SECONDS` | `15` | 单次 SMTP 连接/发信超时（秒） |
| `MAIL_SMTP_MIN_INTERVAL_SECONDS` | `1` | 同一发信邮箱连续发信最小间隔（秒），避免并发触发 QQ 连接数限制 |
| `MAIL_QUOTA_TIMEZONE` | `Asia/Shanghai` | 发信日统计时区（对齐 QQ 邮箱北京时间 0 点重置） |
| `MAIL_ERROR_COOLDOWN_SECONDS` | `0` | 遇到 QQ SMTP 限流/认证错误时的自动冷却秒数；`0` 表示暂不自动冷却（二期多邮箱可设为 `1200`） |
| `MAIL_DEFAULT_ADDRESS` | 空 | 站点对外发信邮箱地址（如注册验证码发件箱） |
| `MAIL_DEFAULT_AUTH_CODE` | 空 | 站点发信邮箱 16 位授权码（敏感凭据，严禁写日志或响应） |
| `MAIL_DEFAULT_FROM_NAME` | `SteamNest` | 发件人显示名称 |
| `MAIL_DEFAULT_SMTP_HOST` | `smtp.qq.com` | 默认 SMTP 主机 |
| `MAIL_DEFAULT_SMTP_PORT` | `465` | 默认 SMTP 端口 |
| `MAIL_DEFAULT_SMTP_SECURITY` | `ssl` | `ssl` 或 `starttls` |
| `MAIL_DEFAULT_DAILY_LIMIT` | `0` | 默认发信邮箱每日发送上限；`0` 表示暂不设限 |
| `MAIL_DEFAULT_IMAP_HOST` | `imap.qq.com` | 默认 IMAP 主机 |
| `MAIL_DEFAULT_IMAP_PORT` | `993` | 默认 IMAP 端口 |
| `STEAM_SERVICE_MAIL_ADDRESS` | 空 | Steam 服务账号共用绑定邮箱（独立于 `MAIL_DEFAULT_ADDRESS`，未填不回落） |
| `STEAM_SERVICE_MAIL_AUTH_CODE` | 空 | Steam 服务账号共用邮箱授权码 |
| `STEAM_SERVICE_MAIL_IMAP_HOST` / `_PORT` | `imap.qq.com` / `993` | 服务账号邮箱 IMAP 主机/端口（二期收信校验用） |
| `STEAM_SERVICE_MAIL_ALLOW_OUTBOUND` | `false` | 是否允许服务账号共用邮箱参与对外发信池分流（默认 `false`） |

### 2.2 `ServiceAccount.json` 预留结构

一期保持原文件无需改动；二期按需在单个服务账号对象下增加 `mail`：

```json
{
  "76561190000000001": {
    "nickname": "服务账号示例",
    "cookie": [],
    "api-key": "",
    "mail": null
  }
}
```

当 `mail` 为对象时支持字段：
- `address`（必填）
- `auth_code`（必填，兼容别名 `password` / `smtp_password`）
- `from_name`（缺省回落 `MAIL_DEFAULT_FROM_NAME`）
- `smtp_host` / `smtp_port` / `smtp_security`（缺省回落 `MAIL_DEFAULT_SMTP_*`）
- `imap_host` / `imap_port`（缺省回落 `MAIL_DEFAULT_IMAP_*`）
- `daily_send_limit`（缺省 `0`）
- `allow_outbound`（缺省 `false`，仅显式设为 `true` 时允许该服务账号邮箱参与站点对外发信池）

---

## 3. 数据库 Schema 与 SQLite 迁移

### 3.1 `users` 表增量列
- `email: VARCHAR(255) NULL`，建唯一索引 `uq_users_email`（存规范化小写邮箱；老用户允许多个 `NULL`）。
- `email_verified_at: DATETIME(tz) NULL`。
- `database.py::ensure_schema_updates()` 检查 `PRAGMA table_info(users)` 自动 `ALTER TABLE` 补齐两列与唯一索引。

### 3.2 `email_verification_codes` 表
- `id`（PK）、`purpose`（`register`，后续扩展 `bind_email` / `reset_password`）
- `email`（规范化小写）、`code_salt`（32 hex）、`code_hash`（SHA-256 64 hex，不存明文）
- `sender_address`（实际使用的发信邮箱）、`request_ip`
- `status`（`sending` / `active` / `consumed` / `superseded` / `expired` / `send_failed`）
- `failed_attempts`（默认 `0`）、`max_attempts`（默认 `5`）、`error`
- `created_at`、`expires_at`、`consumed_at`
- 复合索引：
  - `ix_email_codes_purpose_email_created (purpose, email, created_at)`
  - `ix_email_codes_ip_created (request_ip, created_at)`
  - `ix_email_codes_status_expires (status, expires_at)`

### 3.3 `mail_daily_quotas` 表
- 联合主键 `(sender_address, quota_date)`，其中 `quota_date` 按 `MAIL_QUOTA_TIMEZONE`（默认 `Asia/Shanghai`）生成 `YYYY-MM-DD`。
- 字段：`sent_count`、`failed_count`、`last_sent_at`、`cooldown_until`、`last_error`、`updated_at`。
- 即使 `daily_send_limit = 0`（不设限），每次真实发信仍递增统计，方便管理后台随时观察 QQ 邮箱日发信趋势。

---

## 4. HTTP 接口契约

### 4.1 `GET /auth/config`（公开只读）
```json
{
  "email_verification_required": true,
  "code_length": 6,
  "code_ttl_seconds": 600,
  "cooldown_seconds": 60
}
```

### 4.2 `POST /auth/register/email-code`
- 请求：`{"email": "player@qq.com"}`
- 成功 `200 OK`：
  ```json
  {
    "email": "player@qq.com",
    "expires_in_seconds": 600,
    "cooldown_seconds": 60
  }
  ```
- 结构化错误（`AppError`）：
  | HTTP | `code` | 场景 |
  | --- | --- | --- |
  | `422` | Pydantic 校验失败 | 邮箱格式非法 |
  | `409` | `email_already_registered` | 邮箱已绑定其他用户 |
  | `429` | `email_code_cooldown` | 距离上次发码未满冷却时间（`params.retry_after_seconds`） |
  | `429` | `email_code_rate_limited` | 触发邮箱日上限或 IP 小时上限（当对应上限 > 0 时） |
  | `503` | `mail_not_configured` | `MAIL_MODE=disabled` 或缺少默认邮箱地址/授权码 |
  | `503` | `mail_daily_quota_exceeded` | 所有可用发信邮箱当日配额已满或处于冷却期 |
  | `502` | `mail_send_failed` | 上游 SMTP 投递失败 |

### 4.3 `POST /auth/register`
- 请求（`RegisterRequest`）：
  ```json
  {
    "username": "alice",
    "password": "********",
    "email": "player@qq.com",
    "verification_code": "123456"
  }
  ```
  - `AUTH_EMAIL_VERIFICATION_REQUIRED = true` 时：`email` 与 6 位 `verification_code` 必填；若只传其中一个或均未传，返回 `400 email_verification_required`。
  - `AUTH_EMAIL_VERIFICATION_REQUIRED = false` 时：允许省略 `email` / `verification_code`（若同时传了两者仍按正常流程校验并落库）。
- 原子核销：
  1. 查找 `(purpose='register', email=email, status='active')` 最新记录；不存在或已过期 → `400 email_code_invalid_or_expired`。
  2. `failed_attempts >= max_attempts` → 置 `expired` 并返回 `429 email_code_too_many_attempts`。
  3. 常量时间比对哈希：不匹配则 `failed_attempts += 1`（达上限则置 `expired`），提交并返回 `400 email_code_invalid`（`params.remaining_attempts`）。
  4. 匹配则执行条件更新 `WHERE id = ? AND status = 'active'`（检查 `rowcount == 1` 防并发重放），同一事务插入 `User(username, password_hash, email, email_verified_at)` 并提交。
- 冲突错误：`409 username_already_exists`、`409 email_already_registered`。
- 响应 `201 Created`：`UserOut` 新增可选字段 `email`、`email_verified_at`。

### 4.4 `GET /auth/me`
- 从数据库读取完整 `User` 与 `SteamAccount`（避免 `TokenAuthService` 轻量缓存对象缺失 `email` / `email_verified_at`），返回完整 `UserOut`。

### 4.5 `GET /admin/mail/status`（管理员鉴权）
- 返回当前 `mail_mode`、今日日期（按配额时区）、默认邮箱与各服务账号邮箱解析结果（地址脱敏，绝不返回 `auth_code`）以及当日 `sent_count` / `failed_count` / `daily_send_limit` / `cooldown_until`。

---

## 5. 发信事务、安全与运维约定

1. **两阶段短事务，绝不在 SQLite 写锁内调 SMTP**：
   - 短事务 1：校验邮箱未注册 + 频控 + 选择发信邮箱 + 原子预占日计数 + 将同邮箱旧 `active` 码标记 `superseded` + 插入新码（`status='sending'`）并 `commit`。
   - 事务外：按发信邮箱粒度持轻量节流锁，通过 `smtplib.SMTP_SSL`（或 `STARTTLS`）发信，`From` 头强制与登录邮箱地址一致。
   - 短事务 2：成功则将验证码置为 `active`；失败则置为 `send_failed`、写脱敏错误并记录 `failed_count`（若配置了 `MAIL_ERROR_COOLDOWN_SECONDS > 0` 且命中 `451`/`454`/`535`/`550`，写入 `cooldown_until`）。
2. **后台定期维护（`app/maintenance.py`）**：
   - `run_steam_maintenance_once()` 自动把已过期的 `active` / 僵死 `sending` 记录收敛为 `expired`，并删除超过 `EMAIL_CODE_RETENTION_DAYS` 天的历史非活跃验证码。
3. **敏感信息脱敏**：
   - 日志与异常中对收件人/发件人做脱敏（`ab***@qq.com`）；严禁输出 `auth_code`；仅在 `MAIL_MODE=console` 调试模式于服务端日志输出验证码便于联调。
