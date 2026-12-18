FROM alpine:3.22 AS builder

RUN apk add --no-cache python3 py3-pip

WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir --no-compile --break-system-packages --target=/opt/deps -r requirements.txt

FROM alpine:3.22

RUN apk add --no-cache python3 openssh-client \
    && adduser -D -H -u 10001 -h /tmp exporter

WORKDIR /app
COPY --from=builder /opt/deps /opt/deps
COPY ont_exporter.py .

ENV HOME=/tmp \
    PYTHONPATH=/opt/deps \
    ONT_HOST=192.168.100.1 \
    ONT_USER=root \
    POLL_INTERVAL=60 \
    EXPORTER_PORT=9105 \
    SSH_TIMEOUT=15 \
    LOG_LEVEL=INFO

USER exporter

EXPOSE 9105

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python3", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.getenv('EXPORTER_PORT', '9105') + '/metrics', timeout=3)"]

CMD ["python3", "-u", "ont_exporter.py"]
