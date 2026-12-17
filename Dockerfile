FROM docker.m.daocloud.io/library/python:3.12-alpine
ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    YSP_DATA_DIR=/app/data \
    NODE_OPTIONS=--max-old-space-size=256
RUN apk add --no-cache nodejs ffmpeg tzdata ca-certificates && \
    cp /usr/share/zoneinfo/Asia/Shanghai /etc/localtime && \
    echo "Asia/Shanghai" > /etc/timezone && \
    mkdir -p /app /app/data
WORKDIR /app
COPY ysp-live-v20261125.py /app/ysp-live-v20261125.py
COPY ysp-engine.js /app/ysp-engine.js
COPY check_v20261125_startup.py /app/check_v20261125_startup.py
COPY providers /app/providers
RUN ln -sf /app/ysp-live-v20261125.py /app/ysp-live.py
EXPOSE 8767
VOLUME ["/app/data"]
HEALTHCHECK --interval=60s --timeout=5s --start-period=45s --retries=3 \
    CMD wget -qO- "http://127.0.0.1:${YSP_PORT:-8767}/health" >/dev/null 2>&1 || exit 1
CMD ["sh", "-c", "mkdir -p /app/data && chmod -R 777 /app/data 2>/dev/null || true; exec python3 /app/ysp-live-v20261125.py ${YSP_PORT:-8767}"]
