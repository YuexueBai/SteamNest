# 注册邮箱验证与统一邮箱基础设施（ADR）

> 状态：一期已实现。代码：`domains/account/email_verification.py`、`infra/mail/accounts.py`、`infra/mail/sender.py`、`routers/auth.py`。
> 环境变量与默认值以 `.env.example` / `backend/app/core/config.py` 为准；表结构以 `core/models.py` 为准。

## 0. 锁定决策

1. 一期只做**注册前置 6 位验证码**，不引入登录验证码；存量 `email = NULL` 用户继续正常登录。
2. `POST /auth/register/email-code` 发码，`POST /auth/register` 携码一次性建号，不产生未激活僵尸账号。
3. 站点发信邮箱 `MAIL_DEFAULT_*` 与 Steam 服务账号绑定邮箱 `STEAM_SERVICE_MAIL_*` 严格隔离；未配置服务邮箱时 `resolve_service_mailbox()` 返回 `None`，**绝不回落**到站点邮箱。仅显式 `allow_outbound=true` 的服务邮箱可参与对外发信池。
4. 当前用户量小，发信日配额默认 0（不限）；保留基础防滥用：重发冷却 60s、验证码 600s、单码最多输错 5 次。配额表与多邮箱路由仍完整落库，后续只改配置即可启用。
5. 二期预留 IMAP（QQ `imap.qq.com:993`）读取 Steam 回执辅助核验；一期只预留 `imap_host` / `imap_port` 与 `resolve_service_mailbox(steam_id)`。
6. 零新增依赖：`smtplib` + `ssl` + `EmailMessage`；验证码与计数以 SQLite 为事实来源。

## 1. 接口契约

| 路径 | 说明 |
| --- | --- |
| `GET /auth/config` | `email_verification_required`、`code_length`、`code_ttl_seconds`、`cooldown_seconds` |
| `POST /auth/register/email-code` | 入参 `{email}`；返回 `email`、`expires_in_seconds`、`cooldown_seconds` |
| `POST /auth/register` | 入参 `{username, password, email?, verification_code?}`；强制验证时两者必填 |
| `GET /auth/me` | 返回完整 `UserOut`（含 `email` / `email_verified_at`） |
| `GET /admin/mail/status` | 管理员查看模式、脱敏地址、当日发送/失败计数与冷却状态，绝不返回 `auth_code` |

发码错误：`409 email_already_registered`、`429 email_code_cooldown`、`429 email_code_rate_limited`、`503 mail_not_configured`、`503 mail_daily_quota_exceeded`、`502 mail_send_failed`。

注册核销：

1. 取 `(purpose='register', email, status='active')` 最新记录；不存在/过期 → `400 email_code_invalid_or_expired`。
2. `failed_attempts >= max_attempts` → `429 email_code_too_many_attempts`。
3. 常量时间比对哈希；不匹配则累加失败次数并返回 `400 email_code_invalid`（含剩余次数）。
4. 匹配后条件更新 `WHERE id=? AND status='active'`（校验 `rowcount`），同一事务插入用户。

## 2. 数据与事务

- `users` 增量：`email`（规范化小写，唯一索引，老用户可 NULL）、`email_verified_at`。
- `email_verification_codes`：`purpose`、`email`、`code_salt`、`code_hash`（SHA-256，不存明文）、`sender_address`、`request_ip`、`status`、`failed_attempts`、`max_attempts`、`created_at`、`expires_at`。
- `mail_daily_quotas`：联合主键 `(sender_address, quota_date)`，按 `MAIL_QUOTA_TIMEZONE`（默认 `Asia/Shanghai`）统计发送/失败/冷却。
- **两阶段短事务，绝不在 SQLite 写锁内调 SMTP**：
  1. 校验邮箱/频控/选发信邮箱/预占日计数/作废旧 active 码/插入 `sending` 记录并提交。
  2. 事务外持发信邮箱级节流锁调用 SMTP；`From` 必须与登录邮箱一致。
  3. 短事务标记 `active` 或 `send_failed`，必要时写 `cooldown_until`。
- 后台维护把过期 `active` / 僵死 `sending` 收敛为 `expired`，并删除超过 `EMAIL_CODE_RETENTION_DAYS` 的历史记录。
- 日志与异常对地址脱敏，严禁输出授权码；仅 `MAIL_MODE=console` 时在服务端日志打印验证码供联调。

## 3. 配置入口

- 站点发信：`MAIL_MODE`、`MAIL_DEFAULT_ADDRESS`、`MAIL_DEFAULT_AUTH_CODE`、`MAIL_DEFAULT_*`。
- 验证码策略：`AUTH_EMAIL_VERIFICATION_REQUIRED`、`EMAIL_CODE_*`。
- 服务账号邮箱：`STEAM_SERVICE_MAIL_*`；二期可在 `ServiceAccount.json` 对应账号下增加 `mail` 块（`address`、`auth_code`、SMTP/IMAP、`daily_send_limit`、`allow_outbound`）。
