import os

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

STEAM_HTTP_TIMEOUT_SECONDS = float(os.getenv("STEAM_HTTP_TIMEOUT_SECONDS", "10"))

if STEAM_HTTP_TIMEOUT_SECONDS <= 0:
    raise ValueError("STEAM_HTTP_TIMEOUT_SECONDS must be greater than zero")
