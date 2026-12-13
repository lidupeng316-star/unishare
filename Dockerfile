FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/
COPY web/ ./web/
COPY assets/ ./assets/
COPY scripts/ ./scripts/
COPY run_daily.py run_guarded.py ./
RUN pip install --no-cache-dir pillow && python scripts/make_icons.py

# 数据目录（数据库/缓存）：挂卷持久化，首次启动自动建空库
RUN mkdir -p /app/data
VOLUME ["/app/data"]

EXPOSE 8765
CMD ["python", "-m", "uvicorn", "app.server:app", "--host", "0.0.0.0", "--port", "8765"]
