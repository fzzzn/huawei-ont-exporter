FROM alpine:3.25 AS builder

RUN apk add --no-cache python3 py3-pip

WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir --no-compile --break-system-packages --target=/opt/deps -r requirements.txt

FROM alpine:3.25

RUN apk add --no-cache python3 openssh-client \
    && adduser -D -H -u 10001 -h /tmp exporter

WORKDIR /app
COPY --from=builder /opt/deps /opt/deps
COPY ont_exporter.py .

ENV HOME=/tmp \
    PYTHONPATH=/opt/deps \
    ONT_HOST=192.168.100.1 \
    ONT_USER=root \
    ONT_TARGETS="" \
    POLL_INTERVAL=60 \
    EXPORTER_PORT=9105 \
    SSH_TIMEOUT=15 \
    LOG_LEVEL=INFO \
    LOG_FORMAT=text \
    COLLECT_INFO=true \
    COLLECT_ACL_SERVICES=true \
    COLLECT_PON=true \
    COLLECT_LAN_PORTS=true \
    COLLECT_WAN=true \
    COLLECT_CWMP=true \
    COLLECT_WIFI=true \
    LAN_PORTS=""

USER exporter

EXPOSE 9105

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python3", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.getenv('EXPORTER_PORT', '9105') + '/healthz', timeout=3)"]

CMD ["python3", "-u", "ont_exporter.py"]
