FROM alpine:3 AS builder

RUN apk add --no-cache python3 py3-pip

WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir --no-compile --break-system-packages --target=/opt/deps -r requirements.txt

FROM alpine:3

RUN apk add --no-cache python3 openssh-client

WORKDIR /app
COPY --from=builder /opt/deps /opt/deps
COPY ont_exporter.py .

ENV PYTHONPATH=/opt/deps \
    ONT_HOST=192.168.100.1 \
    ONT_USER=root \
    POLL_INTERVAL=60 \
    EXPORTER_PORT=9105

EXPOSE 9105

CMD ["python3", "-u", "ont_exporter.py"]
