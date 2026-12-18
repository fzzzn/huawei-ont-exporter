# Huawei ONT Prometheus Exporter

Prometheus exporter for Huawei ONTs. It connects to the ONT over SSH using password authentication (`pexpect`) and exposes optical transceiver, CPU, memory, and board temperature metrics on `/metrics`.

## How it works

On each poll cycle, `ont_exporter.py` opens an SSH session to `ONT_HOST` with password authentication (`-o PubkeyAuthentication=no`) and legacy SSH options (`ssh-rsa`, `diffie-hellman-group14-sha1`, 1024-bit RSA, and `OPENSSL_ENABLE_SHA1_SIGNATURES=1`) required by older Huawei ONT firmware.

After logging in, it switches to superuser mode (`su` -> `SU_WAP>`) and runs:

- `display optic`
- `display sysinfo`
- `display memory info`
- `display board-temperatures`

If a scrape fails, `huawei_ont_up` is set to `0` and data gauges are cleared to `NaN` so stale readings are not served during outages.

## ONT prerequisites

SSH password access (`ssh authentication-type mode 0`) must be enabled on the ONT, and any interactive Telnet/SSH session must be closed (`quit`) since Huawei ONTs only allow one CLI session at a time.

See [docs/ont-ssh-setup.md](docs/ont-ssh-setup.md) for step-by-step instructions on Telnet access, default credentials, permitting SSH in the Web UI, changing the default `root` password, and testing SSH manually.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `ONT_HOST` | `192.168.100.1` | IP address or hostname of the ONT |
| `ONT_USER` | `root` | SSH username |
| `ONT_PASS` | `ROOT_ONT_PASSWORD` | SSH password |
| `POLL_INTERVAL` | `60` | Scrape interval in seconds |
| `EXPORTER_PORT` | `9105` | HTTP port for the Prometheus `/metrics` endpoint |
| `SSH_TIMEOUT` | `15` | Timeout in seconds for SSH login and CLI commands |
| `LOG_LEVEL` | `INFO` | Python logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |

## Quick start with Docker Compose

1. Copy `.env.example` to `.env` and set your ONT password:

   ```bash
   cp .env.example .env
   ```

2. Build and start the exporter:

   ```bash
   docker compose up -d --build
   ```

   By default, [compose.yaml](compose.yaml) binds `127.0.0.1:9105:9105` and runs the container non-root (`UID 10001`) with a read-only root filesystem.

3. Check exported metrics:

   ```bash
   curl http://127.0.0.1:9105/metrics
   ```

## Using the GHCR image

Once pushed to GitHub, [.github/workflows/docker-publish.yml](.github/workflows/docker-publish.yml) runs unit tests, smoke-tests the container, and pushes multi-architecture images (`linux/amd64` and `linux/arm64`) to `ghcr.io/fzzzn/huawei-ont-exporter` on pushes to `main` and `v*` tags.

Run directly with Docker:

```bash
docker run -d \
  --name ont-exporter \
  --restart unless-stopped \
  --read-only \
  --tmpfs /tmp:size=16m,nosuid,nodev \
  --cap-drop ALL \
  --security-opt no-new-privileges:true \
  -p 127.0.0.1:9105:9105 \
  --env-file .env \
  ghcr.io/fzzzn/huawei-ont-exporter:latest
```

## Running locally and testing

Requires Python 3 and an OpenSSH client (`ssh` in `PATH`):

```bash
pip install -r requirements.txt
export ONT_HOST=192.168.100.1 ONT_USER=root ONT_PASS=your_password
python3 ont_exporter.py
```

Run unit tests:

```bash
python3 -m unittest discover -s tests -v
```

## Prometheus and Grafana

Scrape configuration:

```yaml
scrape_configs:
  - job_name: huawei-ont
    static_configs:
      - targets: ["127.0.0.1:9105"]
```

Alert rules are provided in [prometheus/alerts.yml](prometheus/alerts.yml).

For Grafana, import [grafana/huawei-ont-dashboard.json](grafana/huawei-ont-dashboard.json) (**Dashboards -> New -> Import -> Upload dashboard JSON file**) and select your Prometheus data source.

## Exported metrics

| Metric | Type | Labels | Description |
| --- | --- | --- | --- |
| `huawei_ont_up` | Gauge | | `1` if last SSH scrape succeeded, `0` otherwise |
| `huawei_ont_scrape_duration_seconds` | Gauge | | Duration of the last ONT SSH scrape in seconds |
| `huawei_ont_last_scrape_timestamp_seconds` | Gauge | | Unix timestamp of the last successful ONT scrape |
| `huawei_ont_scrapes_total` | Counter | `result` | Total number of ONT scrape attempts (`success` or `error`) |
| `huawei_ont_optic_rx_power_dbm` | Gauge | | Optical RX power in dBm |
| `huawei_ont_optic_tx_power_dbm` | Gauge | | Optical TX power in dBm |
| `huawei_ont_optic_temperature_celsius` | Gauge | | Optical module temperature in C |
| `huawei_ont_optic_voltage_mv` | Gauge | | Optical module supply voltage in mV |
| `huawei_ont_optic_bias_current_ma` | Gauge | | Optical laser bias current in mA |
| `huawei_ont_cpu_usage_percent` | Gauge | | CPU utilization percentage |
| `huawei_ont_memory_usage_percent` | Gauge | | Memory utilization percentage |
| `huawei_ont_memory_total_bytes` | Gauge | | Total RAM in bytes |
| `huawei_ont_memory_used_bytes` | Gauge | | Used RAM in bytes |
| `huawei_ont_memory_free_bytes` | Gauge | | Free RAM in bytes |
| `huawei_ont_board_temperature_celsius` | Gauge | `sensor` | Board/chip temperature in C |
