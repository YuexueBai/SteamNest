from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
from urllib.parse import urlsplit


def _has_empty_port(netloc: str) -> bool:
    """判断 `host:` 形式（用户漏填端口）是否出现，避免 urlsplit 把它当成无端口。"""

    host_port = netloc.rsplit("@", 1)[-1]
    if host_port.startswith("["):
        closing = host_port.find("]")
        return host_port[closing + 1 :] == ":"
    return host_port.endswith(":")


def _parse_cors_origins(raw: str) -> tuple[str, ...]:
    """把逗号分隔的配置解析为规范化 origin 白名单。

    浏览器发送的 Origin 不含路径且大小写不敏感，配置必须按同一口径归一化，
    否则线上看起来配了却永远匹配不上；非法值在导入期直接抛错，避免带病启动。
    """

    origins: list[str] = []
    seen: set[str] = set()
    for item in raw.split(","):
        candidate = item.strip()
        if not candidate:
            continue
        try:
            parts = urlsplit(candidate)
            port = parts.port
        except ValueError as exc:
            raise ValueError(f"invalid CORS origin: {candidate!r}") from exc
        scheme = parts.scheme.lower()
        host = parts.hostname
        if (
            scheme not in ("http", "https")
            or not host
            or "*" in host
            or any(char.isspace() for char in host)
            or any(ord(char) < 0x20 or ord(char) == 0x7F for char in host)
            or parts.path not in ("", "/")
            or parts.query
            or parts.fragment
            or parts.username is not None
            or parts.password is not None
            or port == 0
            or (port is None and _has_empty_port(parts.netloc))
        ):
            raise ValueError(f"invalid CORS origin: {candidate!r}")
        if not host.isascii():
            try:
                host = host.encode("idna").decode("ascii")
            except UnicodeError as exc:
                raise ValueError(f"invalid CORS origin: {candidate!r}") from exc
        display_host = f"[{host}]" if ":" in host else host
        if port is None or (scheme == "http" and port == 80) or (
            scheme == "https" and port == 443
        ):
            origin = f"{scheme}://{display_host}"
        else:
            origin = f"{scheme}://{display_host}:{port}"
        if origin not in seen:
            seen.add(origin)
            origins.append(origin)
    return tuple(origins)


def _load_dotenv() -> None:
    """读取仓库根目录的 .env。

    docker compose 用 env_file 传变量，但本地直接 uvicorn 启动时没人读 .env，
    所以这里补一层：只填进程里还没有的键，不覆盖已显式设置的环境变量。
    """

    env_path = Path(__file__).resolve().parents[3] / ".env"
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return

    for line in lines:
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, _, value = text.partition("=")
        key = key.strip()
        if not key or key in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ[key] = value


_load_dotenv()

# 生产默认留空：只允许同源，不启用任何跨域；需要跨域时逐项填写精确 origin。
CORS_ALLOWED_ORIGINS = _parse_cors_origins(os.getenv("CORS_ALLOWED_ORIGINS", ""))

# 初期项目默认使用当前目录下的 SQLite 文件；部署时可通过环境变量覆盖。
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./app.db")
ACCESS_TOKEN_EXPIRE_DAYS = int(os.getenv("ACCESS_TOKEN_EXPIRE_DAYS", "7"))

if ACCESS_TOKEN_EXPIRE_DAYS <= 0:
    raise ValueError("ACCESS_TOKEN_EXPIRE_DAYS must be greater than zero")

# --- Steam 集成 ---
# Steam Web API Key（https://steamcommunity.com/dev/apikey），用于读取好友列表与玩家资料。
STEAM_API_KEY = os.getenv("STEAM_API_KEY", "").strip()
STEAM_WEB_API_BASE = os.getenv("STEAM_WEB_API_BASE", "https://api.steampowered.com").rstrip("/")
STEAM_COMMUNITY_BASE = os.getenv("STEAM_COMMUNITY_BASE", "https://steamcommunity.com").rstrip("/")
STEAM_STORE_BASE = os.getenv("STEAM_STORE_BASE", "https://store.steampowered.com").rstrip("/")

STEAM_HTTP_TIMEOUT_SECONDS = float(os.getenv("STEAM_HTTP_TIMEOUT_SECONDS", "10"))
# 仅针对被阻断的 Steam 域名（默认仅 steamcommunity.com）走可选 HTTP 代理，
# 避免影响支付宝网关、QQ 邮箱以及可直连的 store/checkout/api.steampowered.com。
STEAM_HTTP_PROXY = os.getenv("STEAM_HTTP_PROXY", "").strip()
STEAM_PROXY_HOSTS = tuple(
    host
    for host in (
        item.strip().lower().lstrip(".")
        for item in os.getenv("STEAM_PROXY_HOSTS", "steamcommunity.com").split(",")
    )
    if host
)

# --- Steam 游戏目录与下单赠送 ---
# appdetails / storesearch / featuredcategories 使用的商店地区与语言。
STEAM_STORE_COUNTRY = os.getenv("STEAM_STORE_COUNTRY", "CN").strip().upper()
STEAM_STORE_LANGUAGE = os.getenv("STEAM_STORE_LANGUAGE", "schinese").strip()
# 服务账号 Steam 钱包余额的常规缓存周期（30 分钟）；订单活跃期按脏标记 30 秒节流刷新。
STEAM_SERVICE_BALANCE_CACHE_TTL_SECONDS = float(
    os.getenv("STEAM_SERVICE_BALANCE_CACHE_TTL_SECONDS", "1800")
)
STEAM_SERVICE_BALANCE_DIRTY_INTERVAL_SECONDS = float(
    os.getenv("STEAM_SERVICE_BALANCE_DIRTY_INTERVAL_SECONDS", "30")
)
# 下单余额/点数校验（方案 A）：本地估算可用余量低于「订单所需 × 该系数」时兜底同步回源防超卖。
STEAM_ORDER_TIGHT_BALANCE_RATIO = float(
    os.getenv("STEAM_ORDER_TIGHT_BALANCE_RATIO", "1.2")
)
# 每日定时拉取（游戏推荐 / 奖励目录 / 服务账号资料）的基准时区与整点（默认北京时间 04:00）。
STEAM_DAILY_REFRESH_HOUR = int(os.getenv("STEAM_DAILY_REFRESH_HOUR", "4"))
STEAM_DAILY_REFRESH_TIMEZONE = (
    os.getenv("STEAM_DAILY_REFRESH_TIMEZONE", "Asia/Shanghai").strip()
    or "Asia/Shanghai"
)
# 游戏推荐、商店搜索、单页详情/可购项、收礼人报价缓存周期。
STEAM_FEATURED_CACHE_TTL_SECONDS = float(
    os.getenv("STEAM_FEATURED_CACHE_TTL_SECONDS", "86400")
)
STEAM_STORE_SEARCH_CACHE_TTL_SECONDS = float(
    os.getenv("STEAM_STORE_SEARCH_CACHE_TTL_SECONDS", "1800")
)
STEAM_STORE_ITEM_CACHE_TTL_SECONDS = float(
    os.getenv("STEAM_STORE_ITEM_CACHE_TTL_SECONDS", "3600")
)
STEAM_QUOTE_CACHE_TTL_SECONDS = float(
    os.getenv("STEAM_QUOTE_CACHE_TTL_SECONDS", "300")
)
STEAM_QUOTE_BLOCKED_CACHE_TTL_SECONDS = float(
    os.getenv("STEAM_QUOTE_BLOCKED_CACHE_TTL_SECONDS", "60")
)
# 未支付订单的余额预扣保留时间；超时后释放预扣余额。
STEAM_ORDER_HOLD_SECONDS = float(os.getenv("STEAM_ORDER_HOLD_SECONDS", "900"))
# 支付模式：alipay（官方电脑/手机网站支付，支持沙箱与正式环境）/ callback（外部支付回调）。
STEAM_PAYMENT_MODE = os.getenv("STEAM_PAYMENT_MODE", "alipay").strip().lower()
STEAM_PAYMENT_CALLBACK_SECRET = os.getenv("STEAM_PAYMENT_CALLBACK_SECRET", "").strip()
# 游戏实收折扣系数（相对服务账号 Steam 下单价的比例，例如 0.81 表示八一折，最多保留 4 位小数）。
_STEAM_GAME_DISCOUNT_RATE_RAW = os.getenv("STEAM_GAME_DISCOUNT_RATE", "0.81").strip()
try:
    _STEAM_GAME_DISCOUNT_RATE_DECIMAL = Decimal(_STEAM_GAME_DISCOUNT_RATE_RAW)
except InvalidOperation as exc:
    raise ValueError(
        "STEAM_GAME_DISCOUNT_RATE must be a valid decimal number between 0 and 1"
    ) from exc
_STEAM_GAME_DISCOUNT_RATE_SCALED = _STEAM_GAME_DISCOUNT_RATE_DECIMAL * Decimal(10000)
if (
    _STEAM_GAME_DISCOUNT_RATE_DECIMAL <= 0
    or _STEAM_GAME_DISCOUNT_RATE_DECIMAL > 1
    or _STEAM_GAME_DISCOUNT_RATE_SCALED != int(_STEAM_GAME_DISCOUNT_RATE_SCALED)
):
    raise ValueError(
        "STEAM_GAME_DISCOUNT_RATE must be in (0, 1] with at most 4 decimal places"
    )
STEAM_GAME_DISCOUNT_RATE_BPS = int(_STEAM_GAME_DISCOUNT_RATE_SCALED)
STEAM_GAME_DISCOUNT_RATE = float(_STEAM_GAME_DISCOUNT_RATE_DECIMAL)

# --- 最终交货开关（本地沙箱调试用）---
# 设为 false 时，支付宝付款仍正常入账，但跳过最后一步 Steam 实际交货（订单保留在 paid 状态），
# 方便本地全流程调试支付而不消耗服务账号 Steam 钱包余额或点数；正式上线请保持 true。
STEAM_GAME_DELIVERY_ENABLED = os.getenv(
    "STEAM_GAME_DELIVERY_ENABLED", "true"
).strip().lower() in ("1", "true", "yes", "on")
STEAM_AWARD_DELIVERY_ENABLED = os.getenv(
    "STEAM_AWARD_DELIVERY_ENABLED", "true"
).strip().lower() in ("1", "true", "yes", "on")

# --- 支付宝支付（电脑网站支付 alipay.trade.page.pay / 手机网站支付 alipay.trade.wap.pay）---
ALIPAY_APP_ID = os.getenv("ALIPAY_APP_ID", "").strip()
ALIPAY_SELLER_ID = os.getenv("ALIPAY_SELLER_ID", "").strip()
ALIPAY_GATEWAY_URL = os.getenv(
    "ALIPAY_GATEWAY_URL",
    "https://openapi-sandbox.dl.alipaydev.com/gateway.do",
).strip()
ALIPAY_APP_PRIVATE_KEY = os.getenv("ALIPAY_APP_PRIVATE_KEY", "").strip()
ALIPAY_PUBLIC_KEY = os.getenv("ALIPAY_PUBLIC_KEY", "").strip()
ALIPAY_SIGN_TYPE = os.getenv("ALIPAY_SIGN_TYPE", "RSA2").strip().upper() or "RSA2"
# PC 端展示模式：redirect（默认，新标签页打开支付宝官方收银台，原页保留深色等待弹窗同步结果）/ embed（在站点深色弹窗内嵌 qr_pay_mode=4 纯二维码）
ALIPAY_PC_MODE = os.getenv("ALIPAY_PC_MODE", "redirect").strip().lower() or "redirect"
# 是否已签约手机网站支付（alipay.trade.wap.pay）；开启后移动端浏览器自动走 H5 唤起支付宝 App。
ALIPAY_WAP_ENABLED = os.getenv("ALIPAY_WAP_ENABLED", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
# 异步通知地址（公网可访问或内网穿透时配置；本地联调可留空，依靠同步回跳 + 主动查单闭环）。
ALIPAY_NOTIFY_URL = os.getenv("ALIPAY_NOTIFY_URL", "").strip()
# 同步回跳地址（浏览器付完款跳转回本站的后端入口，经前端同源代理或直连后端）。
ALIPAY_RETURN_URL = os.getenv(
    "ALIPAY_RETURN_URL",
    "http://127.0.0.1:5173/payments/alipay/return",
).strip()
# 同步回跳校验完成后重定向到的前端基础地址（不含尾部斜杠）。
ALIPAY_FRONTEND_URL = os.getenv(
    "ALIPAY_FRONTEND_URL",
    "http://127.0.0.1:5173",
).strip().rstrip("/")
ALIPAY_TIMEOUT_SECONDS = float(os.getenv("ALIPAY_TIMEOUT_SECONDS", "15"))
# 游戏订单因 Steam 涨价中止自动采购时，是否自动调用 alipay.trade.refund 原路全额退款。
ALIPAY_AUTO_REFUND_ON_PRICE_CHANGE = os.getenv(
    "ALIPAY_AUTO_REFUND_ON_PRICE_CHANGE", "true"
).strip().lower() in ("1", "true", "yes", "on")
# 取消或超时关闭未支付订单时，是否尽力调用 alipay.trade.close 关闭支付宝侧待支付交易。
ALIPAY_CLOSE_ON_CANCEL = os.getenv("ALIPAY_CLOSE_ON_CANCEL", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
_ALIPAY_SANDBOX_RAW = os.getenv("ALIPAY_IS_SANDBOX", "").strip().lower()
ALIPAY_IS_SANDBOX = (
    _ALIPAY_SANDBOX_RAW in ("1", "true", "yes", "on")
    if _ALIPAY_SANDBOX_RAW
    else ("sandbox" in ALIPAY_GATEWAY_URL.lower() or "alipaydev.com" in ALIPAY_GATEWAY_URL.lower())
)
# 沙箱支付模式下默认禁止真实 Steam 钱包扣款/点数发放，防止误用沙箱款项换取真实商品；
# 仅当显式设置 STEAM_ALLOW_SANDBOX_REAL_DELIVERY=true 时才允许放行。
STEAM_ALLOW_SANDBOX_REAL_DELIVERY = os.getenv(
    "STEAM_ALLOW_SANDBOX_REAL_DELIVERY", "false"
).strip().lower() in ("1", "true", "yes", "on")
# 支付宝付款时间相对本地订单 expires_at 的宽限秒数（覆盖异步通知延迟与轻微时钟偏差）。
ALIPAY_LATE_PAYMENT_GRACE_SECONDS = float(
    os.getenv("ALIPAY_LATE_PAYMENT_GRACE_SECONDS", "300")
)
# 退款失败后的持久化重试上限与退避基数（秒）。
ALIPAY_REFUND_RETRY_MAX_ATTEMPTS = int(
    os.getenv("ALIPAY_REFUND_RETRY_MAX_ATTEMPTS", "10")
)
ALIPAY_REFUND_RETRY_BASE_SECONDS = float(
    os.getenv("ALIPAY_REFUND_RETRY_BASE_SECONDS", "30")
)
# 是否允许 localhost/127.0.0.1 作为 return_origin / quit_url（生产默认关闭，仅沙箱或显式开启时放行）。
_ALIPAY_LOCALHOST_RAW = os.getenv("ALIPAY_ALLOW_LOCALHOST_ORIGINS", "").strip().lower()
ALIPAY_ALLOW_LOCALHOST_ORIGINS = (
    _ALIPAY_LOCALHOST_RAW in ("1", "true", "yes", "on")
    if _ALIPAY_LOCALHOST_RAW
    else ALIPAY_IS_SANDBOX
)
# 支付公共接口防滥用与速率限制配置（0 表示不限流）。
ALIPAY_NOTIFY_MAX_BODY_BYTES = int(
    os.getenv("ALIPAY_NOTIFY_MAX_BODY_BYTES", "65536")
)
ALIPAY_CHECKOUT_RATE_LIMIT_PER_MINUTE = int(
    os.getenv("ALIPAY_CHECKOUT_RATE_LIMIT_PER_MINUTE", "30")
)
ALIPAY_SYNC_RATE_LIMIT_PER_MINUTE = int(
    os.getenv("ALIPAY_SYNC_RATE_LIMIT_PER_MINUTE", "60")
)
ALIPAY_SYNC_MIN_INTERVAL_SECONDS = float(
    os.getenv("ALIPAY_SYNC_MIN_INTERVAL_SECONDS", "1.5")
)
ALIPAY_RETURN_RATE_LIMIT_PER_MINUTE = int(
    os.getenv("ALIPAY_RETURN_RATE_LIMIT_PER_MINUTE", "60")
)
ALIPAY_NOTIFY_RATE_LIMIT_PER_MINUTE = int(
    os.getenv("ALIPAY_NOTIFY_RATE_LIMIT_PER_MINUTE", "300")
)
# 后台异步关单线程池并发数，避免取消/过期关单阻塞主请求或维护循环。
ALIPAY_CLOSE_WORKERS = int(os.getenv("ALIPAY_CLOSE_WORKERS", "2"))
# T+1 支付宝每日账单自动对账（生产默认开启，沙箱默认关闭；北京时间整点触发）。
_ALIPAY_BILL_RECONCILE_RAW = os.getenv("ALIPAY_BILL_RECONCILE_ENABLED", "").strip().lower()
ALIPAY_BILL_RECONCILE_ENABLED = (
    _ALIPAY_BILL_RECONCILE_RAW in ("1", "true", "yes", "on")
    if _ALIPAY_BILL_RECONCILE_RAW
    else (not ALIPAY_IS_SANDBOX)
)
ALIPAY_BILL_RECONCILE_HOUR = int(os.getenv("ALIPAY_BILL_RECONCILE_HOUR", "10"))

# --- 自动购买（服务账号 Steam 钱包扣款）---
# 默认开启：支付成功后如果没有可赠送的库存副本，后端会用服务账号钱包自动购买。
# 关闭时退化为「人工采购后重试赠送」。单笔与日限额为 0 表示不设上限。
STEAM_GAME_AUTO_PURCHASE = os.getenv(
    "STEAM_GAME_AUTO_PURCHASE", "true"
).strip().lower() in ("1", "true", "yes", "on")
# 演练模式：只加购并核对价格，随后移除购物车商品，不创建交易、不扣款。
STEAM_GAME_AUTO_PURCHASE_DRY_RUN = os.getenv(
    "STEAM_GAME_AUTO_PURCHASE_DRY_RUN", "false"
).strip().lower() in ("1", "true", "yes", "on")
# 单笔自动扣款上限（最小货币单位）；0 表示不设上限。
STEAM_GAME_AUTO_PURCHASE_MAX_CENTS = int(
    os.getenv("STEAM_GAME_AUTO_PURCHASE_MAX_CENTS", "0")
)
# 每个服务账号每自然日（UTC）的自动扣款总额上限；0 表示不设额外日限额。
STEAM_GAME_AUTO_PURCHASE_DAILY_LIMIT_CENTS = int(
    os.getenv("STEAM_GAME_AUTO_PURCHASE_DAILY_LIMIT_CENTS", "0")
)
# 同一服务账号两次自动扣款之间的最小间隔，避免并发/连点造成连续下单。
STEAM_GAME_AUTO_PURCHASE_MIN_INTERVAL_SECONDS = float(
    os.getenv("STEAM_GAME_AUTO_PURCHASE_MIN_INTERVAL_SECONDS", "5")
)
# 自动购买使用的结账国家与语言；留空时沿用商店地区。
STEAM_GAME_AUTO_PURCHASE_COUNTRY = (
    os.getenv("STEAM_GAME_AUTO_PURCHASE_COUNTRY", "") or STEAM_STORE_COUNTRY
).strip().upper()
# 单笔自动购买的总时间预算（秒）；超时前未完成结账时按「未确认」处理，避免重复扣款。
STEAM_GAME_AUTO_PURCHASE_TIMEOUT_SECONDS = float(
    os.getenv("STEAM_GAME_AUTO_PURCHASE_TIMEOUT_SECONDS", "45")
)
# 同一订单自动扣款的最大尝试次数；默认严格为 1，达到后需人工核对并重置。0 表示不限制。
STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS = int(
    os.getenv("STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS", "1")
)
# 后台补偿扫描 paid 订单的间隔（秒）；覆盖回调后台任务丢失、进程重启等情况。
STEAM_GAME_AUTO_PURCHASE_RETRY_INTERVAL_SECONDS = float(
    os.getenv("STEAM_GAME_AUTO_PURCHASE_RETRY_INTERVAL_SECONDS", "60")
)

# --- 游戏赠送资格（好友时长限制）---
# Steam 对新加好友的礼物发送有限制（经验值为成为好友满 1 个月），且没有公开接口
# 可以查询某个收礼人是否满足限制。这里以下单/赠送前的好友时长判断作为保守策略；
# 设为 0 可关闭检查。
STEAM_GIFT_MIN_FRIEND_DAYS = int(os.getenv("STEAM_GIFT_MIN_FRIEND_DAYS", "30"))
# 无法从 Steam API 或项目记录确认成为好友时间时，是否仍然允许下单/赠送。
STEAM_GIFT_ALLOW_UNKNOWN_FRIEND_SINCE = os.getenv(
    "STEAM_GIFT_ALLOW_UNKNOWN_FRIEND_SINCE", ""
).strip().lower() in ("1", "true", "yes", "on")

# --- Steam 社区奖励与共享服务账号配置 ---
# 服务账号配置文件路径。兼容参考脚本的 [{nickname, steamid, cookie: [...]}] 列表格式，
# 也兼容 AutoTrade 的 {steamid: [cookie...]} 字典格式；Cookie 属敏感凭据，只放服务器文件。
STEAM_AWARD_ACCOUNT_CONFIG = os.getenv("STEAM_AWARD_ACCOUNT_CONFIG", "").strip()
# 启用作为社区奖励服务账号的 SteamID64 列表（逗号分隔）；为空时启用配置文件中的全部账号。
STEAM_AWARD_PROVIDER_STEAM_IDS = os.getenv("STEAM_AWARD_PROVIDER_STEAM_IDS", "").strip()
# 服务账号点数常规缓存周期（30 分钟）；订单活跃期按脏标记 30 秒节流刷新。
STEAM_AWARD_POINTS_CACHE_TTL_SECONDS = float(
    os.getenv("STEAM_AWARD_POINTS_CACHE_TTL_SECONDS", "1800")
)
STEAM_AWARD_POINTS_DIRTY_INTERVAL_SECONDS = float(
    os.getenv("STEAM_AWARD_POINTS_DIRTY_INTERVAL_SECONDS", "30")
)
# 社区奖励目录与服务账号资料每日定时拉取；用户资料与目标已得奖励按需缓存。
STEAM_REACTION_CONFIG_CACHE_TTL_SECONDS = float(
    os.getenv("STEAM_REACTION_CONFIG_CACHE_TTL_SECONDS", "86400")
)
STEAM_PROVIDER_PROFILE_CACHE_TTL_SECONDS = float(
    os.getenv("STEAM_PROVIDER_PROFILE_CACHE_TTL_SECONDS", "86400")
)
STEAM_USER_PROFILE_CACHE_TTL_SECONDS = float(
    os.getenv("STEAM_USER_PROFILE_CACHE_TTL_SECONDS", "1800")
)
STEAM_USER_PROFILE_NEGATIVE_TTL_SECONDS = float(
    os.getenv("STEAM_USER_PROFILE_NEGATIVE_TTL_SECONDS", "60")
)
STEAM_TARGET_REACTIONS_CACHE_TTL_SECONDS = float(
    os.getenv("STEAM_TARGET_REACTIONS_CACHE_TTL_SECONDS", "300")
)
# 未支付奖励订单占用点数的保留时间。
STEAM_AWARD_ORDER_HOLD_SECONDS = float(os.getenv("STEAM_AWARD_ORDER_HOLD_SECONDS", "900"))
# 交付并发：同时在进行的 AddReaction 数量，有空位就补下一个。
STEAM_AWARD_DELIVERY_CONCURRENCY = int(
    os.getenv("STEAM_AWARD_DELIVERY_CONCURRENCY", "2")
)
# 单项交付失败后的重试次数（不含首次尝试）。
STEAM_AWARD_DELIVERY_RETRIES = int(os.getenv("STEAM_AWARD_DELIVERY_RETRIES", "3"))
# Steam Loyalty 内部接口的单次请求超时。
STEAM_AWARD_REQUEST_TIMEOUT_SECONDS = float(
    os.getenv("STEAM_AWARD_REQUEST_TIMEOUT_SECONDS", "30")
)
# 是否启用社区奖励异步履约（默认开启：下单/支付/重试立即返回，交由 Kafka Worker 或后台线程池交付）。
STEAM_AWARD_ASYNC_DELIVERY = os.getenv(
    "STEAM_AWARD_ASYNC_DELIVERY", "true"
).strip().lower() in ("1", "true", "yes", "on")
# 社区奖励异步履约有界线程池并发数（本地降级执行与 Worker 消费共用）。
STEAM_AWARD_DELIVERY_WORKERS = int(
    os.getenv("STEAM_AWARD_DELIVERY_WORKERS", "4")
)
# 订单停留在 delivering 状态超过该时长后视为异常中断，允许后台补偿或重试重新领取。
STEAM_AWARD_DELIVERY_STALE_SECONDS = float(
    os.getenv("STEAM_AWARD_DELIVERY_STALE_SECONDS", "300")
)
# 奖励交付执行期间定期刷新租约心跳的间隔（秒），防止长耗时订单被误判僵死并重复发放。
STEAM_AWARD_DELIVERY_HEARTBEAT_SECONDS = float(
    os.getenv("STEAM_AWARD_DELIVERY_HEARTBEAT_SECONDS", "30")
)
# 奖励价格与免费开关的管理 API 共享密钥（X-Admin-Token）；为空时管理接口返回 503。
STEAM_ADMIN_TOKEN = os.getenv("STEAM_ADMIN_TOKEN", "").strip()

# --- 服务账号好友请求与长期缓存 ---
# 服务账号发出的好友请求会占用好友位；超过该时间未处理就自动取消。
STEAM_FRIEND_REQUEST_TIMEOUT_SECONDS = float(
    os.getenv("STEAM_FRIEND_REQUEST_TIMEOUT_SECONDS", "300")
)
# 服务账号好友缓存的后台刷新周期：无 pending 请求时 30 分钟保底，有 pending 请求时 30 秒核销。
STEAM_SERVICE_FRIEND_CACHE_TTL_SECONDS = float(
    os.getenv("STEAM_SERVICE_FRIEND_CACHE_TTL_SECONDS", "1800")
)
STEAM_SERVICE_FRIEND_ACTIVE_TTL_SECONDS = float(
    os.getenv("STEAM_SERVICE_FRIEND_ACTIVE_TTL_SECONDS", "30")
)
# 手动触发强制刷新的节流冷却窗口（秒），避免高频点击反复穿透上游。
STEAM_MANUAL_REFRESH_COOLDOWN_SECONDS = float(
    os.getenv("STEAM_MANUAL_REFRESH_COOLDOWN_SECONDS", "30")
)
# 后台维护任务的检查间隔（过期请求取消、缓存刷新）。
STEAM_MAINTENANCE_INTERVAL_SECONDS = float(
    os.getenv("STEAM_MAINTENANCE_INTERVAL_SECONDS", "30")
)

if STEAM_HTTP_TIMEOUT_SECONDS <= 0:
    raise ValueError("STEAM_HTTP_TIMEOUT_SECONDS must be greater than zero")
if STEAM_FRIEND_REQUEST_TIMEOUT_SECONDS <= 0:
    raise ValueError("STEAM_FRIEND_REQUEST_TIMEOUT_SECONDS must be greater than zero")
if STEAM_SERVICE_FRIEND_CACHE_TTL_SECONDS <= 0:
    raise ValueError("STEAM_SERVICE_FRIEND_CACHE_TTL_SECONDS must be greater than zero")
if STEAM_MAINTENANCE_INTERVAL_SECONDS <= 0:
    raise ValueError("STEAM_MAINTENANCE_INTERVAL_SECONDS must be greater than zero")
if STEAM_SERVICE_BALANCE_CACHE_TTL_SECONDS <= 0:
    raise ValueError("STEAM_SERVICE_BALANCE_CACHE_TTL_SECONDS must be greater than zero")
if STEAM_SERVICE_BALANCE_DIRTY_INTERVAL_SECONDS <= 0:
    raise ValueError("STEAM_SERVICE_BALANCE_DIRTY_INTERVAL_SECONDS must be greater than zero")
if STEAM_ORDER_TIGHT_BALANCE_RATIO < 1.0:
    raise ValueError("STEAM_ORDER_TIGHT_BALANCE_RATIO must be 1.0 or greater")
if STEAM_DAILY_REFRESH_HOUR < 0 or STEAM_DAILY_REFRESH_HOUR > 23:
    raise ValueError("STEAM_DAILY_REFRESH_HOUR must be between 0 and 23")
if STEAM_FEATURED_CACHE_TTL_SECONDS <= 0:
    raise ValueError("STEAM_FEATURED_CACHE_TTL_SECONDS must be greater than zero")
if STEAM_STORE_SEARCH_CACHE_TTL_SECONDS <= 0:
    raise ValueError("STEAM_STORE_SEARCH_CACHE_TTL_SECONDS must be greater than zero")
if STEAM_STORE_ITEM_CACHE_TTL_SECONDS <= 0:
    raise ValueError("STEAM_STORE_ITEM_CACHE_TTL_SECONDS must be greater than zero")
if STEAM_QUOTE_CACHE_TTL_SECONDS <= 0:
    raise ValueError("STEAM_QUOTE_CACHE_TTL_SECONDS must be greater than zero")
if STEAM_QUOTE_BLOCKED_CACHE_TTL_SECONDS <= 0:
    raise ValueError("STEAM_QUOTE_BLOCKED_CACHE_TTL_SECONDS must be greater than zero")
if STEAM_SERVICE_FRIEND_ACTIVE_TTL_SECONDS <= 0:
    raise ValueError("STEAM_SERVICE_FRIEND_ACTIVE_TTL_SECONDS must be greater than zero")
if STEAM_MANUAL_REFRESH_COOLDOWN_SECONDS < 0:
    raise ValueError("STEAM_MANUAL_REFRESH_COOLDOWN_SECONDS must be zero or greater")
if STEAM_ORDER_HOLD_SECONDS <= 0:
    raise ValueError("STEAM_ORDER_HOLD_SECONDS must be greater than zero")
if STEAM_GIFT_MIN_FRIEND_DAYS < 0:
    raise ValueError("STEAM_GIFT_MIN_FRIEND_DAYS must be zero or greater")
if STEAM_GAME_AUTO_PURCHASE_MAX_CENTS < 0:
    raise ValueError("STEAM_GAME_AUTO_PURCHASE_MAX_CENTS must be zero or greater")
if STEAM_GAME_AUTO_PURCHASE_DAILY_LIMIT_CENTS < 0:
    raise ValueError(
        "STEAM_GAME_AUTO_PURCHASE_DAILY_LIMIT_CENTS must be zero or greater"
    )
if STEAM_GAME_AUTO_PURCHASE_MIN_INTERVAL_SECONDS < 0:
    raise ValueError(
        "STEAM_GAME_AUTO_PURCHASE_MIN_INTERVAL_SECONDS must be zero or greater"
    )
if STEAM_GAME_AUTO_PURCHASE_TIMEOUT_SECONDS <= 0:
    raise ValueError("STEAM_GAME_AUTO_PURCHASE_TIMEOUT_SECONDS must be greater than zero")
if STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS < 0:
    raise ValueError("STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS must be zero or greater")
if STEAM_GAME_AUTO_PURCHASE_RETRY_INTERVAL_SECONDS <= 0:
    raise ValueError(
        "STEAM_GAME_AUTO_PURCHASE_RETRY_INTERVAL_SECONDS must be greater than zero"
    )
if STEAM_AWARD_POINTS_CACHE_TTL_SECONDS <= 0:
    raise ValueError("STEAM_AWARD_POINTS_CACHE_TTL_SECONDS must be greater than zero")
if STEAM_AWARD_POINTS_DIRTY_INTERVAL_SECONDS <= 0:
    raise ValueError("STEAM_AWARD_POINTS_DIRTY_INTERVAL_SECONDS must be greater than zero")
if STEAM_REACTION_CONFIG_CACHE_TTL_SECONDS <= 0:
    raise ValueError("STEAM_REACTION_CONFIG_CACHE_TTL_SECONDS must be greater than zero")
if STEAM_PROVIDER_PROFILE_CACHE_TTL_SECONDS <= 0:
    raise ValueError("STEAM_PROVIDER_PROFILE_CACHE_TTL_SECONDS must be greater than zero")
if STEAM_USER_PROFILE_CACHE_TTL_SECONDS <= 0:
    raise ValueError("STEAM_USER_PROFILE_CACHE_TTL_SECONDS must be greater than zero")
if STEAM_USER_PROFILE_NEGATIVE_TTL_SECONDS <= 0:
    raise ValueError("STEAM_USER_PROFILE_NEGATIVE_TTL_SECONDS must be greater than zero")
if STEAM_TARGET_REACTIONS_CACHE_TTL_SECONDS <= 0:
    raise ValueError("STEAM_TARGET_REACTIONS_CACHE_TTL_SECONDS must be greater than zero")
if STEAM_AWARD_ORDER_HOLD_SECONDS <= 0:
    raise ValueError("STEAM_AWARD_ORDER_HOLD_SECONDS must be greater than zero")
if STEAM_AWARD_DELIVERY_CONCURRENCY < 1:
    raise ValueError("STEAM_AWARD_DELIVERY_CONCURRENCY must be at least 1")
if STEAM_AWARD_DELIVERY_RETRIES < 0:
    raise ValueError("STEAM_AWARD_DELIVERY_RETRIES must be zero or greater")
if STEAM_AWARD_REQUEST_TIMEOUT_SECONDS <= 0:
    raise ValueError("STEAM_AWARD_REQUEST_TIMEOUT_SECONDS must be greater than zero")
if STEAM_AWARD_DELIVERY_WORKERS < 1:
    raise ValueError("STEAM_AWARD_DELIVERY_WORKERS must be at least 1")
if STEAM_AWARD_DELIVERY_STALE_SECONDS <= 0:
    raise ValueError("STEAM_AWARD_DELIVERY_STALE_SECONDS must be greater than zero")
if STEAM_AWARD_DELIVERY_HEARTBEAT_SECONDS <= 0:
    raise ValueError("STEAM_AWARD_DELIVERY_HEARTBEAT_SECONDS must be greater than zero")
if STEAM_PAYMENT_MODE not in ("alipay", "callback"):
    raise ValueError("STEAM_PAYMENT_MODE must be 'alipay' or 'callback'")
if STEAM_PAYMENT_MODE == "callback" and not STEAM_PAYMENT_CALLBACK_SECRET:
    raise ValueError("STEAM_PAYMENT_CALLBACK_SECRET is required when STEAM_PAYMENT_MODE=callback")
if ALIPAY_SIGN_TYPE != "RSA2":
    raise ValueError("ALIPAY_SIGN_TYPE must be 'RSA2'")
if ALIPAY_PC_MODE not in ("embed", "redirect"):
    raise ValueError("ALIPAY_PC_MODE must be 'embed' or 'redirect'")
if ALIPAY_TIMEOUT_SECONDS <= 0:
    raise ValueError("ALIPAY_TIMEOUT_SECONDS must be greater than zero")
if ALIPAY_LATE_PAYMENT_GRACE_SECONDS < 0:
    raise ValueError("ALIPAY_LATE_PAYMENT_GRACE_SECONDS must be zero or greater")
if ALIPAY_REFUND_RETRY_MAX_ATTEMPTS < 1:
    raise ValueError("ALIPAY_REFUND_RETRY_MAX_ATTEMPTS must be at least 1")
if ALIPAY_REFUND_RETRY_BASE_SECONDS <= 0:
    raise ValueError("ALIPAY_REFUND_RETRY_BASE_SECONDS must be greater than zero")
if ALIPAY_NOTIFY_MAX_BODY_BYTES < 1024:
    raise ValueError("ALIPAY_NOTIFY_MAX_BODY_BYTES must be at least 1024")
if ALIPAY_CHECKOUT_RATE_LIMIT_PER_MINUTE < 0:
    raise ValueError("ALIPAY_CHECKOUT_RATE_LIMIT_PER_MINUTE must be zero or greater")
if ALIPAY_SYNC_RATE_LIMIT_PER_MINUTE < 0:
    raise ValueError("ALIPAY_SYNC_RATE_LIMIT_PER_MINUTE must be zero or greater")
if ALIPAY_SYNC_MIN_INTERVAL_SECONDS < 0:
    raise ValueError("ALIPAY_SYNC_MIN_INTERVAL_SECONDS must be zero or greater")
if ALIPAY_RETURN_RATE_LIMIT_PER_MINUTE < 0:
    raise ValueError("ALIPAY_RETURN_RATE_LIMIT_PER_MINUTE must be zero or greater")
if ALIPAY_NOTIFY_RATE_LIMIT_PER_MINUTE < 0:
    raise ValueError("ALIPAY_NOTIFY_RATE_LIMIT_PER_MINUTE must be zero or greater")
if ALIPAY_CLOSE_WORKERS < 1:
    raise ValueError("ALIPAY_CLOSE_WORKERS must be at least 1")
if ALIPAY_BILL_RECONCILE_HOUR < 0 or ALIPAY_BILL_RECONCILE_HOUR > 23:
    raise ValueError("ALIPAY_BILL_RECONCILE_HOUR must be between 0 and 23")

# --- 基础设施：Redis / Kafka（Docker Compose 提供）---
# 两者均可选：留空时对应集成完全关闭，直接在本机运行 uvicorn 不受影响。
# Redis 用于外部 Steam 接口的短期缓存，以及 Kafka worker 的事件统计/去重。
REDIS_URL = os.getenv("REDIS_URL", "").strip()
REDIS_SOCKET_TIMEOUT_SECONDS = float(
    os.getenv("REDIS_SOCKET_TIMEOUT_SECONDS", "1.5")
)
# 商店搜索、推荐、游戏详情等外部接口结果的缓存周期。
REDIS_CACHE_TTL_SECONDS = float(os.getenv("REDIS_CACHE_TTL_SECONDS", "60"))
# worker 事件去重 key 的保留时间。
REDIS_EVENT_DEDUPE_TTL_SECONDS = int(
    os.getenv("REDIS_EVENT_DEDUPE_TTL_SECONDS", "86400")
)

# Kafka 领域事件总线。KAFKA_BOOTSTRAP_SERVERS 为空时不创建 producer，
# 业务流程只写库，不发布事件。
KAFKA_BOOTSTRAP_SERVERS = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "").strip()
KAFKA_EVENTS_TOPIC = os.getenv("KAFKA_EVENTS_TOPIC", "steamnest.events").strip()
KAFKA_DLQ_TOPIC = os.getenv("KAFKA_DLQ_TOPIC", "steamnest.events.dlq").strip()
KAFKA_CONSUMER_GROUP = os.getenv("KAFKA_CONSUMER_GROUP", "steamnest-worker").strip()
KAFKA_CLIENT_ID = os.getenv("KAFKA_CLIENT_ID", "steamnest-api").strip()

if REDIS_SOCKET_TIMEOUT_SECONDS <= 0:
    raise ValueError("REDIS_SOCKET_TIMEOUT_SECONDS must be greater than zero")
if REDIS_CACHE_TTL_SECONDS <= 0:
    raise ValueError("REDIS_CACHE_TTL_SECONDS must be greater than zero")
if REDIS_EVENT_DEDUPE_TTL_SECONDS <= 0:
    raise ValueError("REDIS_EVENT_DEDUPE_TTL_SECONDS must be greater than zero")
if not KAFKA_EVENTS_TOPIC:
    raise ValueError("KAFKA_EVENTS_TOPIC must not be empty")
if not KAFKA_DLQ_TOPIC:
    raise ValueError("KAFKA_DLQ_TOPIC must not be empty")
if not KAFKA_CONSUMER_GROUP:
    raise ValueError("KAFKA_CONSUMER_GROUP must not be empty")
if not KAFKA_CLIENT_ID:
    raise ValueError("KAFKA_CLIENT_ID must not be empty")

# --- 注册邮箱验证与统一邮件基础设施 ---
# 默认开启注册邮箱绑定验证；本地或灰度兼容旧无邮箱注册时可设为 false。
AUTH_EMAIL_VERIFICATION_REQUIRED = os.getenv(
    "AUTH_EMAIL_VERIFICATION_REQUIRED", "true"
).strip().lower() in ("1", "true", "yes", "on")
# 6 位注册验证码有效期（秒）。
EMAIL_CODE_TTL_SECONDS = int(os.getenv("EMAIL_CODE_TTL_SECONDS", "600"))
# 同一收件邮箱两次发码最小间隔（秒）；0 表示不限制。
EMAIL_CODE_COOLDOWN_SECONDS = int(os.getenv("EMAIL_CODE_COOLDOWN_SECONDS", "60"))
# 单个验证码最大输错次数，达到上限立即作废。
EMAIL_CODE_MAX_ATTEMPTS = int(os.getenv("EMAIL_CODE_MAX_ATTEMPTS", "5"))
# 同一收件邮箱每日最多发码次数；0 表示暂不设限。
EMAIL_CODE_DAILY_LIMIT_PER_EMAIL = int(
    os.getenv("EMAIL_CODE_DAILY_LIMIT_PER_EMAIL", "0")
)
# 同一客户端 IP 每小时最多发码次数；0 表示暂不设限。
EMAIL_CODE_HOURLY_LIMIT_PER_IP = int(
    os.getenv("EMAIL_CODE_HOURLY_LIMIT_PER_IP", "0")
)
# 已过期或已核销历史验证码的保留天数，供后台定期清理。
EMAIL_CODE_RETENTION_DAYS = int(os.getenv("EMAIL_CODE_RETENTION_DAYS", "7"))
# 处于 Nginx 等反代之后时开启，允许读取 X-Real-IP / X-Forwarded-For。
TRUST_PROXY_HEADERS = os.getenv("TRUST_PROXY_HEADERS", "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

# 邮件发信模式：disabled（关闭）/ console（仅日志输出验证码，供本地联调）/ smtp（真实发信）。
MAIL_MODE = os.getenv("MAIL_MODE", "disabled").strip().lower()
MAIL_SMTP_TIMEOUT_SECONDS = float(os.getenv("MAIL_SMTP_TIMEOUT_SECONDS", "15"))
# 同一发信邮箱两次 SMTP 发信最小间隔（秒），降低触发 QQ 连接数限制的风险。
MAIL_SMTP_MIN_INTERVAL_SECONDS = float(
    os.getenv("MAIL_SMTP_MIN_INTERVAL_SECONDS", "1")
)
# 日发信计数使用的时区（QQ 邮箱按北京时间 0 点重置）。
MAIL_QUOTA_TIMEZONE = os.getenv("MAIL_QUOTA_TIMEZONE", "Asia/Shanghai").strip()
# SMTP 返回限流/认证错误时的自动冷却秒数；0 表示暂不自动冷却。
MAIL_ERROR_COOLDOWN_SECONDS = int(os.getenv("MAIL_ERROR_COOLDOWN_SECONDS", "0"))

# 站点默认对外发信邮箱凭据（用于注册验证码等系统邮件；授权码属敏感凭据，只放 .env）。
MAIL_DEFAULT_ADDRESS = os.getenv("MAIL_DEFAULT_ADDRESS", "").strip().lower()
MAIL_DEFAULT_AUTH_CODE = os.getenv("MAIL_DEFAULT_AUTH_CODE", "").strip()
MAIL_DEFAULT_FROM_NAME = os.getenv("MAIL_DEFAULT_FROM_NAME", "SteamNest").strip() or "SteamNest"
MAIL_DEFAULT_SMTP_HOST = os.getenv("MAIL_DEFAULT_SMTP_HOST", "smtp.qq.com").strip()
MAIL_DEFAULT_SMTP_PORT = int(os.getenv("MAIL_DEFAULT_SMTP_PORT", "465"))
MAIL_DEFAULT_SMTP_SECURITY = (
    os.getenv("MAIL_DEFAULT_SMTP_SECURITY", "ssl").strip().lower()
)
# 默认发信邮箱每日发送软上限；0 表示暂不设限。
MAIL_DEFAULT_DAILY_LIMIT = int(os.getenv("MAIL_DEFAULT_DAILY_LIMIT", "0"))
# 二期 IMAP 默认主机/端口。
MAIL_DEFAULT_IMAP_HOST = os.getenv("MAIL_DEFAULT_IMAP_HOST", "imap.qq.com").strip()
MAIL_DEFAULT_IMAP_PORT = int(os.getenv("MAIL_DEFAULT_IMAP_PORT", "993"))

# Steam 服务账号共用绑定邮箱（与站点注册发信邮箱 MAIL_DEFAULT_* 独立，未配置时不回落到后者）。
# 一期所有服务账号若绑定同一个邮箱，填写此组变量；二期可在 ServiceAccount.json 按账号单独覆盖。
STEAM_SERVICE_MAIL_ADDRESS = os.getenv("STEAM_SERVICE_MAIL_ADDRESS", "").strip().lower()
STEAM_SERVICE_MAIL_AUTH_CODE = os.getenv("STEAM_SERVICE_MAIL_AUTH_CODE", "").strip()
STEAM_SERVICE_MAIL_FROM_NAME = (
    os.getenv("STEAM_SERVICE_MAIL_FROM_NAME", "").strip() or MAIL_DEFAULT_FROM_NAME
)
STEAM_SERVICE_MAIL_SMTP_HOST = (
    os.getenv("STEAM_SERVICE_MAIL_SMTP_HOST", "").strip() or MAIL_DEFAULT_SMTP_HOST
)
STEAM_SERVICE_MAIL_SMTP_PORT = int(
    os.getenv("STEAM_SERVICE_MAIL_SMTP_PORT", str(MAIL_DEFAULT_SMTP_PORT))
)
STEAM_SERVICE_MAIL_SMTP_SECURITY = (
    os.getenv("STEAM_SERVICE_MAIL_SMTP_SECURITY", MAIL_DEFAULT_SMTP_SECURITY).strip().lower()
)
STEAM_SERVICE_MAIL_IMAP_HOST = (
    os.getenv("STEAM_SERVICE_MAIL_IMAP_HOST", "").strip() or MAIL_DEFAULT_IMAP_HOST
)
STEAM_SERVICE_MAIL_IMAP_PORT = int(
    os.getenv("STEAM_SERVICE_MAIL_IMAP_PORT", str(MAIL_DEFAULT_IMAP_PORT))
)
STEAM_SERVICE_MAIL_DAILY_LIMIT = int(
    os.getenv("STEAM_SERVICE_MAIL_DAILY_LIMIT", "0")
)
# 是否允许服务账号邮箱同时参与站点对外发信池（默认 false，仅在后续需要分担发信限额时开启）。
STEAM_SERVICE_MAIL_ALLOW_OUTBOUND = os.getenv(
    "STEAM_SERVICE_MAIL_ALLOW_OUTBOUND", "false"
).strip().lower() in ("1", "true", "yes", "on")

if EMAIL_CODE_TTL_SECONDS <= 0:
    raise ValueError("EMAIL_CODE_TTL_SECONDS must be greater than zero")
if EMAIL_CODE_COOLDOWN_SECONDS < 0:
    raise ValueError("EMAIL_CODE_COOLDOWN_SECONDS must be zero or greater")
if EMAIL_CODE_MAX_ATTEMPTS < 1:
    raise ValueError("EMAIL_CODE_MAX_ATTEMPTS must be at least 1")
if EMAIL_CODE_DAILY_LIMIT_PER_EMAIL < 0:
    raise ValueError("EMAIL_CODE_DAILY_LIMIT_PER_EMAIL must be zero or greater")
if EMAIL_CODE_HOURLY_LIMIT_PER_IP < 0:
    raise ValueError("EMAIL_CODE_HOURLY_LIMIT_PER_IP must be zero or greater")
if EMAIL_CODE_RETENTION_DAYS < 1:
    raise ValueError("EMAIL_CODE_RETENTION_DAYS must be at least 1")
if MAIL_MODE not in ("disabled", "console", "smtp"):
    raise ValueError("MAIL_MODE must be 'disabled', 'console', or 'smtp'")
if MAIL_SMTP_TIMEOUT_SECONDS <= 0:
    raise ValueError("MAIL_SMTP_TIMEOUT_SECONDS must be greater than zero")
if MAIL_SMTP_MIN_INTERVAL_SECONDS < 0:
    raise ValueError("MAIL_SMTP_MIN_INTERVAL_SECONDS must be zero or greater")
if MAIL_ERROR_COOLDOWN_SECONDS < 0:
    raise ValueError("MAIL_ERROR_COOLDOWN_SECONDS must be zero or greater")
if MAIL_DEFAULT_SMTP_PORT <= 0 or MAIL_DEFAULT_SMTP_PORT > 65535:
    raise ValueError("MAIL_DEFAULT_SMTP_PORT must be between 1 and 65535")
if MAIL_DEFAULT_SMTP_SECURITY not in ("ssl", "starttls"):
    raise ValueError("MAIL_DEFAULT_SMTP_SECURITY must be 'ssl' or 'starttls'")
if MAIL_DEFAULT_DAILY_LIMIT < 0:
    raise ValueError("MAIL_DEFAULT_DAILY_LIMIT must be zero or greater")
if MAIL_DEFAULT_IMAP_PORT <= 0 or MAIL_DEFAULT_IMAP_PORT > 65535:
    raise ValueError("MAIL_DEFAULT_IMAP_PORT must be between 1 and 65535")
if STEAM_SERVICE_MAIL_SMTP_PORT <= 0 or STEAM_SERVICE_MAIL_SMTP_PORT > 65535:
    raise ValueError("STEAM_SERVICE_MAIL_SMTP_PORT must be between 1 and 65535")
if STEAM_SERVICE_MAIL_SMTP_SECURITY not in ("ssl", "starttls"):
    raise ValueError("STEAM_SERVICE_MAIL_SMTP_SECURITY must be 'ssl' or 'starttls'")
if STEAM_SERVICE_MAIL_IMAP_PORT <= 0 or STEAM_SERVICE_MAIL_IMAP_PORT > 65535:
    raise ValueError("STEAM_SERVICE_MAIL_IMAP_PORT must be between 1 and 65535")
if STEAM_SERVICE_MAIL_DAILY_LIMIT < 0:
    raise ValueError("STEAM_SERVICE_MAIL_DAILY_LIMIT must be zero or greater")
