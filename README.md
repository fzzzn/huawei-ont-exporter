# Huawei ONT Prometheus Exporter

Prometheus exporter for Huawei ONTs. It connects to the ONT over SSH using password authentication (`pexpect`) and exposes optical transceiver, GPON, LAN port, WAN, CPU/memory, board temperature, uptime, and security ACL metrics on `/metrics`.

## Tested hardware

| Model | Hardware version | Main software version | U-Boot version | Profile |
| --- | --- | --- | --- | --- |
| Huawei EchoLife `HG8145V5` | `15AD.A` | `V5R019C10S385` (`V500R019C10SPC385A2106070293`) | `2017.07` | `COMMON` |

Other Huawei V5/V3 GPON ONTs exposing `WAP>` / `SU_WAP>` should work similarly, and individual command groups can be toggled with `COLLECT_*` flags if a firmware omits specific commands.

## How it works

On each poll cycle, `ont_exporter.py` opens an SSH session to each configured ONT with password authentication (`-o PubkeyAuthentication=no`) and legacy SSH options (`ssh-rsa`, `diffie-hellman-group14-sha1`, 1024-bit RSA, and `OPENSSL_ENABLE_SHA1_SIGNATURES=1`) required by older Huawei ONT firmware.

After logging in, it switches to superuser mode (`su` -> `SU_WAP>`) and runs:

- `display optic`
- `display sysinfo`
- `display memory info`
- `display board-temperatures`
- `display version` and `display deviceInfo` (when `COLLECT_INFO=true`)
- `display aclservicesrule` and `display ssh authentication-type` (when `COLLECT_ACL_SERVICES=true`)
- `display onu info` and `display pon statistics` (when `COLLECT_PON=true`)
- `display lanport workmode` and `display port statistics portid <id>` (when `COLLECT_LAN_PORTS=true`)
- `display waninfo all` (when `COLLECT_WAN=true`)
- `display cwmp status` (when `COLLECT_CWMP=true`)
- `display wifi radio` (when `COLLECT_WIFI=true`)

Multi-page output (`-- More --`) is handled automatically, and if a scrape fails for a target, `huawei_ont_up` is set to `0` and that target's data gauges are cleared to `NaN` so stale readings are not served during outages.

HTTP endpoints:

- `/metrics`: Prometheus metrics endpoint
- `/healthz`: JSON liveness/status endpoint (`{"status": "ok", "targets": ...}`)

## ONT prerequisites

SSH password access (`ssh authentication-type mode 0`) must be enabled on the ONT, and any interactive Telnet/SSH session must be closed (`quit`) since Huawei ONTs only allow one CLI session at a time.

See [docs/ont-ssh-setup.md](docs/ont-ssh-setup.md) for step-by-step instructions on Telnet access, default credentials, permitting SSH in the Web UI, changing the default `root` password, and testing SSH manually.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `ONT_HOST` | `192.168.100.1` | IP address or hostname of the ONT |
| `ONT_USER` | `root` | SSH username |
| `ONT_PASS` | `ROOT_ONT_PASSWORD` | SSH password |
| `ONT_TARGETS` | _(empty)_ | Optional comma-separated list of targets (`host` or `user:pass@host`) overriding `ONT_HOST` |
| `POLL_INTERVAL` | `60` | Scrape interval in seconds |
| `EXPORTER_PORT` | `9105` | HTTP port for `/metrics` and `/healthz` |
| `SSH_TIMEOUT` | `15` | Timeout in seconds for SSH login and CLI commands |
| `LOG_LEVEL` | `INFO` | Python logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `LOG_FORMAT` | `text` | Log output format (`text` or `json`) |
| `COLLECT_INFO` | `true` | Collect firmware labels, model info, and uptime (`display version`, `display deviceInfo`) |
| `COLLECT_ACL_SERVICES` | `true` | Collect ACL service flags and SSH auth mode |
| `COLLECT_PON` | `true` | Collect GPON registration status and PON counters |
| `COLLECT_LAN_PORTS` | `true` | Collect LAN port modes and per-port packet/drop counters |
| `COLLECT_WAN` | `true` | Collect WAN interface states (`display waninfo all`) |
| `COLLECT_CWMP` | `true` | Collect TR-069 CWMP ACS/inform status |
| `COLLECT_WIFI` | `true` | Collect Wi-Fi radio enable flags (`display wifi radio`) |
| `LAN_PORTS` | _(empty)_ | Optional comma-separated port IDs/names to poll (e.g. `1` or `lan1,lan2`); empty scrapes all |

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
| `huawei_ont_up` | Gauge | `ont` | `1` if last SSH scrape succeeded, `0` otherwise |
| `huawei_ont_scrape_duration_seconds` | Gauge | `ont` | Duration of the last ONT SSH scrape in seconds |
| `huawei_ont_last_scrape_timestamp_seconds` | Gauge | `ont` | Unix timestamp of the last successful ONT scrape |
| `huawei_ont_scrapes_total` | Counter | `ont`, `result` | Total number of ONT scrape attempts (`success` or `error`) |
| `huawei_ont_info` | Gauge | `ont`, `hardware_version`, `main_software_version`, `standby_software_version`, `uboot_version` | Static device and firmware metadata (value `1`) |
| `huawei_ont_optic_rx_power_dbm` | Gauge | `ont` | Optical RX power in dBm |
| `huawei_ont_optic_tx_power_dbm` | Gauge | `ont` | Optical TX power in dBm |
| `huawei_ont_optic_temperature_celsius` | Gauge | `ont` | Optical module temperature in C |
| `huawei_ont_optic_voltage_mv` | Gauge | `ont` | Optical module supply voltage in mV |
| `huawei_ont_optic_bias_current_ma` | Gauge | `ont` | Optical laser bias current in mA |
| `huawei_ont_cpu_usage_percent` | Gauge | `ont` | CPU utilization percentage |
| `huawei_ont_memory_usage_percent` | Gauge | `ont` | Memory utilization percentage |
| `huawei_ont_memory_total_bytes` | Gauge | `ont` | Total RAM in bytes |
| `huawei_ont_memory_used_bytes` | Gauge | `ont` | Used RAM in bytes |
| `huawei_ont_memory_free_bytes` | Gauge | `ont` | Free RAM in bytes |
| `huawei_ont_board_temperature_celsius` | Gauge | `ont`, `sensor` | Board/chip temperature in C |
| `huawei_ont_service_enabled` | Gauge | `ont`, `service` | Whether a management service is enabled in ACL rules (`1` or `0`) |
| `huawei_ont_ssh_auth_mode` | Gauge | `ont` | ONT SSH authentication mode (`0` = password, `1` = password-publickey) |
| `huawei_ont_onu_online` | Gauge | `ont` | `1` if ONT GPON registration status is `O5`, `0` otherwise |
| `huawei_ont_onu_info` | Gauge | `ont`, `onuid`, `reg_status`, `xpon_module` | ONT GPON registration details (value `1`) |
| `huawei_ont_pon_bytes_total` | Counter | `ont`, `direction` | GPON cumulative octets counter (`rx`, `tx`) |
| `huawei_ont_pon_packets_total` | Counter | `ont`, `direction`, `type` | GPON cumulative packets (`total`, `unicast`, `multicast`, `broadcast`) |
| `huawei_ont_pon_errors_total` | Counter | `ont`, `type` | GPON cumulative errors/drops (`dropped`, `bip`, `ploam_wrong`, `ploam_drop`, `undersize`, `omci_overflow`) |
| `huawei_ont_uptime_seconds` | Gauge | `ont` | ONT uptime in seconds |
| `huawei_ont_device_info` | Gauge | `ont`, `manufacturer`, `model` | ONT manufacturer and model metadata (value `1`) |
| `huawei_ont_lan_port_info` | Gauge | `ont`, `port`, `mode` | LAN port work mode metadata (value `1`) |
| `huawei_ont_lan_port_packets_total` | Counter | `ont`, `port`, `direction`, `type` | LAN port cumulative packets (`unicast`, `multicast`, `broadcast`) |
| `huawei_ont_lan_port_dropped_packets_total` | Counter | `ont`, `port` | LAN port cumulative dropped packets |
| `huawei_ont_wan_enabled` | Gauge | `ont`, `index`, `name`, `service_type`, `protocol`, `acquisition_mode` | WAN interface enabled state (`1` = Enable, `0` = Disable) |
| `huawei_ont_cwmp_acs_connected` | Gauge | `ont` | TR-069 CWMP ACS connection status (`AcsConStatus`) |
| `huawei_ont_cwmp_inform_status` | Gauge | `ont` | TR-069 CWMP inform status (`InformStatus`) |
| `huawei_ont_wifi_radio_enabled` | Gauge | `ont`, `band` | Wi-Fi radio enable flag per band (`2.4G`, `5G`) |

## License

[MIT](LICENSE)
