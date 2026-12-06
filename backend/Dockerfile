FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# 非 root 运行；/data 用于挂载 SQLite 数据卷。
RUN groupadd --system --gid 10001 steamnest \
    && useradd --system --uid 10001 --gid steamnest --create-home steamnest \
    && mkdir -p /data \
    && chown steamnest:steamnest /data

WORKDIR /app
ARG PIP_INDEX_URL=https://pypi.org/simple
COPY backend/requirements.txt ./backend/requirements.txt
RUN pip install --no-cache-dir -i "${PIP_INDEX_URL}" -r backend/requirements.txt

# 保留仓库相对路径：app/main.py 通过 parents[2]/frontend 定位静态页面。
COPY backend ./backend
COPY frontend ./frontend

USER steamnest
WORKDIR /app/backend

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=*"]
