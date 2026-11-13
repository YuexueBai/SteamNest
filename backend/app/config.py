import os

# 初期项目默认使用当前目录下的 SQLite 文件；部署时可通过环境变量覆盖。
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./app.db")
ACCESS_TOKEN_EXPIRE_DAYS = int(os.getenv("ACCESS_TOKEN_EXPIRE_DAYS", "7"))

if ACCESS_TOKEN_EXPIRE_DAYS <= 0:
    raise ValueError("ACCESS_TOKEN_EXPIRE_DAYS must be greater than zero")
