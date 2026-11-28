import os
from pathlib import Path


def _load_dotenv() -> None:
    """读取仓库根目录的 .env。

    docker compose 用 env_file 传变量，但本地直接 uvicorn 启动时没人读 .env，
    所以这里补一层：只填进程里还没有的键，不覆盖已显式设置的环境变量。
    """

    env_path = Path(__file__).resolve().parents[2] / ".env"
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

# Steam 商店会话 Cookie：赠送游戏没有公开 API，必须复用已登录商店的会话。
# sessionid 可在浏览器 Cookie 中获取；steamLoginSecure 形如 "<SteamID64>||<token>"。
STEAM_STORE_SESSION_ID = os.getenv("STEAM_STORE_SESSION_ID", "").strip()
STEAM_STORE_LOGIN_SECURE = os.getenv("STEAM_STORE_LOGIN_SECURE", "").strip()

# --- 目标服务账号 Cookie（从 AutoTrade 拷贝）---
# 直接把 AutoTrade 里使用的 Steam 社区 Cookie 字符串配置到这里即可：
#   sessionid=...; steamLoginSecure=<SteamID64>||<token>; ...
# 兼容 AutoTrade 可能使用的 STEAM_COOKIE 变量名；值可以是原始 Cookie 字符串、
# JSON（{"cookies": [...]} 或 {name: value}）或 Netscape cookies.txt 内容。
STEAM_SERVICE_COOKIE = (
    os.getenv("STEAM_SERVICE_COOKIE") or os.getenv("STEAM_COOKIE") or ""
).strip()
# 也可以不在环境变量里粘贴 Cookie，而是指向从 AutoTrade 复制出来的 Cookie 文件。
STEAM_SERVICE_COOKIE_FILE = os.getenv("STEAM_SERVICE_COOKIE_FILE", "").strip()
# 目标服务账号的 SteamID64；留空时从 Cookie 的 steamLoginSecure 中解析。
STEAM_SERVICE_STEAM_ID = os.getenv("STEAM_SERVICE_STEAM_ID", "").strip()

STEAM_HTTP_TIMEOUT_SECONDS = float(os.getenv("STEAM_HTTP_TIMEOUT_SECONDS", "10"))

# 服务账号的 Steam 商店会话（用于以服务账号身份赠送游戏）。
# 未配置时回退到服务账号社区 Cookie 中的 sessionid / steamLoginSecure。
STEAM_SERVICE_STORE_SESSION_ID = os.getenv("STEAM_SERVICE_STORE_SESSION_ID", "").strip()
STEAM_SERVICE_STORE_LOGIN_SECURE = os.getenv("STEAM_SERVICE_STORE_LOGIN_SECURE", "").strip()

# --- Steam 游戏目录与下单赠送 ---
# appdetails / storesearch / featuredcategories 使用的商店地区与语言。
STEAM_STORE_COUNTRY = os.getenv("STEAM_STORE_COUNTRY", "CN").strip().upper()
STEAM_STORE_LANGUAGE = os.getenv("STEAM_STORE_LANGUAGE", "schinese").strip()
# 本地游戏目录（ISteamApps/GetAppList）的刷新周期，默认 7 天。
STEAM_GAME_CATALOG_TTL_SECONDS = float(
    os.getenv("STEAM_GAME_CATALOG_TTL_SECONDS", str(7 * 24 * 3600))
)
# 服务账号礼物库存缓存周期；下单时会强制回源确认库存。
STEAM_SERVICE_GIFT_CACHE_TTL_SECONDS = float(
    os.getenv("STEAM_SERVICE_GIFT_CACHE_TTL_SECONDS", "300")
)
# 未支付订单的礼物锁定时间；超时后释放礼物副本。
STEAM_ORDER_HOLD_SECONDS = float(os.getenv("STEAM_ORDER_HOLD_SECONDS", "900"))
# 支付模式：mock（验收环境模拟支付）/ callback（由外部支付系统回调确认）。
STEAM_PAYMENT_MODE = os.getenv("STEAM_PAYMENT_MODE", "mock").strip().lower()
STEAM_PAYMENT_CALLBACK_SECRET = os.getenv("STEAM_PAYMENT_CALLBACK_SECRET", "").strip()

# --- 赠送资格（需求 8）---
# Steam 对新加好友的礼物发送有限制（经验值为成为好友满 1 个月），且没有公开接口
# 可以查询某个收礼人是否满足限制。这里以下单/赠送前的好友时长判断作为保守策略；
# 设为 0 可关闭检查。
STEAM_GIFT_MIN_FRIEND_DAYS = int(os.getenv("STEAM_GIFT_MIN_FRIEND_DAYS", "30"))
# 无法从 Steam API 或项目记录确认成为好友时间时，是否仍然允许下单/赠送。
STEAM_GIFT_ALLOW_UNKNOWN_FRIEND_SINCE = os.getenv(
    "STEAM_GIFT_ALLOW_UNKNOWN_FRIEND_SINCE", ""
).strip().lower() in ("1", "true", "yes", "on")

# --- Steam 社区奖励（需求 10）---
# 服务账号配置文件路径。兼容参考脚本的 [{nickname, steamid, cookie: [...]}] 列表格式，
# 也兼容 AutoTrade 的 {steamid: [cookie...]} 字典格式；Cookie 属敏感凭据，只放服务器文件。
STEAM_AWARD_ACCOUNT_CONFIG = os.getenv("STEAM_AWARD_ACCOUNT_CONFIG", "").strip()
# 启用作为社区奖励服务账号的 SteamID64 列表（逗号分隔）；为空时启用配置文件中的全部账号。
STEAM_AWARD_PROVIDER_STEAM_IDS = os.getenv("STEAM_AWARD_PROVIDER_STEAM_IDS", "").strip()
# offer 展示的服务账号点数缓存周期；下单与交付会强制回源刷新。
STEAM_AWARD_POINTS_CACHE_TTL_SECONDS = float(
    os.getenv("STEAM_AWARD_POINTS_CACHE_TTL_SECONDS", "60")
)
# 未支付奖励订单占用点数的保留时间。
STEAM_AWARD_ORDER_HOLD_SECONDS = float(os.getenv("STEAM_AWARD_ORDER_HOLD_SECONDS", "900"))
# 已弃用：并发交付不再按固定间隔 sleep，仅为兼容旧配置保留（正数校验仍在）。
STEAM_AWARD_DELIVERY_INTERVAL_SECONDS = float(
    os.getenv("STEAM_AWARD_DELIVERY_INTERVAL_SECONDS", "1.5")
)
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
# 奖励价格与免费开关的管理 API 共享密钥（X-Admin-Token）；为空时管理接口返回 503。
STEAM_ADMIN_TOKEN = os.getenv("STEAM_ADMIN_TOKEN", "").strip()

# --- 服务账号好友请求与长期缓存 ---
# 服务账号发出的好友请求会占用好友位；超过该时间未处理就自动取消。
STEAM_FRIEND_REQUEST_TIMEOUT_SECONDS = float(
    os.getenv("STEAM_FRIEND_REQUEST_TIMEOUT_SECONDS", "300")
)
# 服务账号好友缓存的后台刷新周期；期间接口直接读数据库缓存。
STEAM_SERVICE_FRIEND_CACHE_TTL_SECONDS = float(
    os.getenv("STEAM_SERVICE_FRIEND_CACHE_TTL_SECONDS", "300")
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
if STEAM_GAME_CATALOG_TTL_SECONDS <= 0:
    raise ValueError("STEAM_GAME_CATALOG_TTL_SECONDS must be greater than zero")
if STEAM_SERVICE_GIFT_CACHE_TTL_SECONDS <= 0:
    raise ValueError("STEAM_SERVICE_GIFT_CACHE_TTL_SECONDS must be greater than zero")
if STEAM_ORDER_HOLD_SECONDS <= 0:
    raise ValueError("STEAM_ORDER_HOLD_SECONDS must be greater than zero")
if STEAM_GIFT_MIN_FRIEND_DAYS < 0:
    raise ValueError("STEAM_GIFT_MIN_FRIEND_DAYS must be zero or greater")
if STEAM_AWARD_POINTS_CACHE_TTL_SECONDS <= 0:
    raise ValueError("STEAM_AWARD_POINTS_CACHE_TTL_SECONDS must be greater than zero")
if STEAM_AWARD_ORDER_HOLD_SECONDS <= 0:
    raise ValueError("STEAM_AWARD_ORDER_HOLD_SECONDS must be greater than zero")
if STEAM_AWARD_DELIVERY_INTERVAL_SECONDS <= 0:
    raise ValueError("STEAM_AWARD_DELIVERY_INTERVAL_SECONDS must be greater than zero")
if STEAM_AWARD_DELIVERY_CONCURRENCY < 1:
    raise ValueError("STEAM_AWARD_DELIVERY_CONCURRENCY must be at least 1")
if STEAM_AWARD_DELIVERY_RETRIES < 0:
    raise ValueError("STEAM_AWARD_DELIVERY_RETRIES must be zero or greater")
if STEAM_AWARD_REQUEST_TIMEOUT_SECONDS <= 0:
    raise ValueError("STEAM_AWARD_REQUEST_TIMEOUT_SECONDS must be greater than zero")
if STEAM_PAYMENT_MODE not in ("mock", "callback"):
    raise ValueError("STEAM_PAYMENT_MODE must be 'mock' or 'callback'")
if STEAM_PAYMENT_MODE == "callback" and not STEAM_PAYMENT_CALLBACK_SECRET:
    raise ValueError("STEAM_PAYMENT_CALLBACK_SECRET is required when STEAM_PAYMENT_MODE=callback")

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
