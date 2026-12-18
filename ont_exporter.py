#!/usr/bin/env python3
import json
import logging
import os
import re
import signal
import threading
import time
from http.server import ThreadingHTTPServer

import pexpect
from prometheus_client import REGISTRY, Counter, Gauge, MetricsHandler
from prometheus_client.core import CounterMetricFamily


def _env_bool(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def parse_targets(
    targets_raw: str,
    default_host: str,
    default_user: str,
    default_pass: str,
) -> list[tuple[str, str, str]]:
    """Parse ONT_TARGETS entries ([user[:pass]@]host,...) or fall back to ONT_HOST."""
    if not targets_raw.strip():
        return [(default_host, default_user, default_pass)]

    targets: list[tuple[str, str, str]] = []
    for entry in targets_raw.split(","):
        item = entry.strip()
        if not item:
            continue
        if "@" in item:
            creds, host = item.rsplit("@", 1)
            if ":" in creds:
                user, password = creds.split(":", 1)
            else:
                user, password = creds, default_pass
        else:
            host, user, password = item, default_user, default_pass
        targets.append((host, user, password))
    return targets or [(default_host, default_user, default_pass)]


ONT_HOST = os.getenv("ONT_HOST", "192.168.100.1")
ONT_USER = os.getenv("ONT_USER", "root")
ONT_PASS = os.getenv("ONT_PASS", "ROOT_ONT_PASSWORD")
ONT_TARGETS = os.getenv("ONT_TARGETS", "")
INTERVAL = int(os.getenv("POLL_INTERVAL", "60"))
PORT = int(os.getenv("EXPORTER_PORT", "9105"))
SSH_TIMEOUT = int(os.getenv("SSH_TIMEOUT", "15"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
LOG_FORMAT = os.getenv("LOG_FORMAT", "text").strip().lower()

COLLECT_INFO = _env_bool("COLLECT_INFO", True)
COLLECT_ACL_SERVICES = _env_bool("COLLECT_ACL_SERVICES", True)
COLLECT_PON = _env_bool("COLLECT_PON", True)
COLLECT_LAN_PORTS = _env_bool("COLLECT_LAN_PORTS", True)
COLLECT_WAN = _env_bool("COLLECT_WAN", True)
COLLECT_CWMP = _env_bool("COLLECT_CWMP", True)
COLLECT_WIFI = _env_bool("COLLECT_WIFI", True)
LAN_PORTS_FILTER = {
    p.strip() for p in os.getenv("LAN_PORTS", "").split(",") if p.strip()
}

logger = logging.getLogger("ont_exporter")

# Scrape health & telemetry
g_up = Gauge("huawei_ont_up", "1 if last SSH scrape succeeded, 0 otherwise", ["ont"])
g_scrape_duration = Gauge(
    "huawei_ont_scrape_duration_seconds",
    "Duration of the last ONT SSH scrape in seconds",
    ["ont"],
)
g_last_scrape = Gauge(
    "huawei_ont_last_scrape_timestamp_seconds",
    "Unix timestamp of the last successful ONT scrape",
    ["ont"],
)
g_scrapes_total = Counter(
    "huawei_ont_scrapes_total",
    "Total number of ONT scrape attempts",
    ["ont", "result"],
)

# Device & firmware metadata
g_info = Gauge(
    "huawei_ont_info",
    "Static device and firmware version info (value 1)",
    [
        "ont",
        "hardware_version",
        "main_software_version",
        "standby_software_version",
        "uboot_version",
    ],
)

# Optical metrics
g_rx = Gauge("huawei_ont_optic_rx_power_dbm", "Optical RX power in dBm", ["ont"])
g_tx = Gauge("huawei_ont_optic_tx_power_dbm", "Optical TX power in dBm", ["ont"])
g_temp = Gauge(
    "huawei_ont_optic_temperature_celsius", "Optical module temperature in C", ["ont"]
)
g_volt = Gauge(
    "huawei_ont_optic_voltage_mv", "Optical module supply voltage in mV", ["ont"]
)
g_bias = Gauge(
    "huawei_ont_optic_bias_current_ma", "Optical laser bias current in mA", ["ont"]
)

# CPU & Memory metrics
g_cpu_pct = Gauge("huawei_ont_cpu_usage_percent", "CPU utilization percentage", ["ont"])
g_mem_pct = Gauge(
    "huawei_ont_memory_usage_percent", "Memory utilization percentage", ["ont"]
)
g_mem_total = Gauge("huawei_ont_memory_total_bytes", "Total RAM in bytes", ["ont"])
g_mem_used = Gauge("huawei_ont_memory_used_bytes", "Used RAM in bytes", ["ont"])
g_mem_free = Gauge("huawei_ont_memory_free_bytes", "Free RAM in bytes", ["ont"])

# Board temperatures (labeled per sensor)
g_board_temp = Gauge(
    "huawei_ont_board_temperature_celsius",
    "Board/chip temperature in C",
    ["ont", "sensor"],
)

# Security / management service ACL & SSH auth metrics
g_service_enabled = Gauge(
    "huawei_ont_service_enabled",
    "Whether a management service is enabled in ACL rules (1=enabled, 0=disabled)",
    ["ont", "service"],
)
g_ssh_auth_mode = Gauge(
    "huawei_ont_ssh_auth_mode",
    "ONT SSH authentication mode (0=password, 1=password-publickey)",
    ["ont"],
)

# GPON ONU registration & PON statistics
g_onu_online = Gauge(
    "huawei_ont_onu_online",
    "1 if ONT GPON registration status is O5, 0 otherwise",
    ["ont"],
)
g_onu_info = Gauge(
    "huawei_ont_onu_info",
    "ONT GPON registration details (value 1)",
    ["ont", "onuid", "reg_status", "xpon_module"],
)

# Device uptime & hardware model metadata
g_uptime = Gauge("huawei_ont_uptime_seconds", "ONT uptime in seconds", ["ont"])
g_device_info = Gauge(
    "huawei_ont_device_info",
    "ONT manufacturer and model metadata (value 1)",
    ["ont", "manufacturer", "model"],
)

# LAN port mode metadata
g_lan_port_info = Gauge(
    "huawei_ont_lan_port_info",
    "LAN port work mode metadata (value 1)",
    ["ont", "port", "mode"],
)

COUNTER_SPECS = {
    "pon_bytes": (
        "huawei_ont_pon_bytes",
        "GPON cumulative octets counter",
        ["ont", "direction"],
    ),
    "pon_packets": (
        "huawei_ont_pon_packets",
        "GPON cumulative packets counter",
        ["ont", "direction", "type"],
    ),
    "pon_errors": (
        "huawei_ont_pon_errors",
        "GPON cumulative error and drop counters",
        ["ont", "type"],
    ),
    "lan_packets": (
        "huawei_ont_lan_port_packets",
        "LAN port cumulative packet counters",
        ["ont", "port", "direction", "type"],
    ),
    "lan_dropped": (
        "huawei_ont_lan_port_dropped_packets",
        "LAN port cumulative dropped packets",
        ["ont", "port"],
    ),
}


class HardwareCounterCollector:
    """Expose monotonic ONT hardware counters as true Prometheus Counter families."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: dict[str, dict[str, dict[tuple[str, ...], float]]] = {
            key: {} for key in COUNTER_SPECS
        }

    def set_group(
        self, group: str, ont: str, values: dict[tuple[str, ...], float]
    ) -> None:
        with self._lock:
            self._data[group][ont] = dict(values)

    def clear_ont(self, ont: str) -> None:
        with self._lock:
            for group_data in self._data.values():
                group_data.pop(ont, None)

    def describe(self):
        for name, doc, labels in COUNTER_SPECS.values():
            yield CounterMetricFamily(name, doc, labels=labels)

    def collect(self):
        with self._lock:
            snapshot = {
                group: {ont: dict(vals) for ont, vals in onts.items()}
                for group, onts in self._data.items()
            }
        for group, (name, doc, labels) in COUNTER_SPECS.items():
            family = CounterMetricFamily(name, doc, labels=labels)
            for ont, vals in snapshot[group].items():
                for label_tuple, val in vals.items():
                    family.add_metric([ont, *label_tuple], val)
            yield family


counter_collector = HardwareCounterCollector()
REGISTRY.register(counter_collector)

# WAN interfaces
g_wan_enabled = Gauge(
    "huawei_ont_wan_enabled",
    "Whether a WAN interface is enabled (1=Enable, 0=Disable)",
    ["ont", "index", "name", "service_type", "protocol", "acquisition_mode"],
)

# TR-069 / CWMP & Wi-Fi radio status
g_cwmp_acs_connected = Gauge(
    "huawei_ont_cwmp_acs_connected",
    "TR-069 CWMP ACS connection status (AcsConStatus)",
    ["ont"],
)
g_cwmp_inform_status = Gauge(
    "huawei_ont_cwmp_inform_status",
    "TR-069 CWMP inform status (InformStatus)",
    ["ont"],
)
g_wifi_radio_enabled = Gauge(
    "huawei_ont_wifi_radio_enabled",
    "Whether Wi-Fi radio is enabled per band (1=enabled, 0=disabled)",
    ["ont", "band"],
)

STALE_GAUGES = (
    g_rx,
    g_tx,
    g_temp,
    g_volt,
    g_bias,
    g_cpu_pct,
    g_mem_pct,
    g_mem_total,
    g_mem_used,
    g_mem_free,
    g_ssh_auth_mode,
    g_onu_online,
    g_uptime,
    g_cwmp_acs_connected,
    g_cwmp_inform_status,
)

OPTIC_PATTERNS = {
    g_rx: r"RxPower\s*:\s*([-\d.]+)",
    g_tx: r"TxPower\s*:\s*([-\d.]+)",
    g_temp: r"Temperature\s*:\s*([-\d.]+)",
    g_volt: r"Voltage\s*:\s*([-\d.]+)",
    g_bias: r"Bias(?:Current)?\s*:\s*([-\d.]+)",
}

PON_BYTE_KEYS = {
    "Rx octets": ("rx",),
    "Tx octets": ("tx",),
}

ETHERNET_PACKET_KEYS = {
    "Rx unicast packets": ("rx", "unicast"),
    "Tx unicast packets": ("tx", "unicast"),
    "Rx multicast packets": ("rx", "multicast"),
    "Tx multicast packets": ("tx", "multicast"),
    "Rx broadcast packets": ("rx", "broadcast"),
    "Tx broadcast packets": ("tx", "broadcast"),
}

PON_PACKET_KEYS = {
    "Rx packets": ("rx", "total"),
    "Tx packets": ("tx", "total"),
    **ETHERNET_PACKET_KEYS,
}

PON_ERROR_KEYS = {
    "Dropped packets": ("dropped",),
    "Bip err": ("bip",),
    "Rx ploam wrong": ("ploam_wrong",),
    "Rx ploam drop": ("ploam_drop",),
    "Rx undersize": ("undersize",),
    "Rx omci overflow": ("omci_overflow",),
}

PAGER_PATTERNS = [r"SU_WAP>", r"--+\s*More.*?--+", r"Press 'Q' to break"]

_active_sensors: dict[str, set[tuple[str, ...]]] = {}
_active_services: dict[str, set[tuple[str, ...]]] = {}
_active_lan_info: dict[str, set[tuple[str, ...]]] = {}
_active_wan: dict[str, set[tuple[str, ...]]] = {}
_active_wifi: dict[str, set[tuple[str, ...]]] = {}
_active_info: dict[str, tuple[str, ...]] = {}
_active_onu_info: dict[str, tuple[str, ...]] = {}
_active_device_info: dict[str, tuple[str, ...]] = {}
_target_status: dict[str, bool] = {}
_status_lock = threading.Lock()


class JsonFormatter(logging.Formatter):
    """Emit single-line JSON log records for structured log pipelines."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        return json.dumps(payload)


def configure_logging() -> None:
    """Configure root logging in either text or JSON format."""
    level = getattr(logging, LOG_LEVEL.upper(), logging.INFO)
    handler = logging.StreamHandler()
    if LOG_FORMAT == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        )
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)


def _camel_to_snake(name: str) -> str:
    step1 = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", step1).lower()


def _sync_dynamic_labels(
    gauge: Gauge,
    registry_map: dict[str, set[tuple[str, ...]]],
    ont: str,
    values: dict[tuple[str, ...], float],
) -> None:
    previous = registry_map.get(ont, set())
    for stale in previous - values.keys():
        gauge.remove(ont, *stale)
    for label_tuple, val in values.items():
        gauge.labels(ont, *label_tuple).set(val)
    registry_map[ont] = set(values.keys())


def _set_singleton_info(
    gauge: Gauge,
    registry_map: dict[str, tuple[str, ...]],
    ont: str,
    new_tuple: tuple[str, ...],
) -> None:
    prev = registry_map.get(ont)
    if prev and prev != new_tuple:
        gauge.remove(ont, *prev)
    gauge.labels(ont, *new_tuple).set(1.0)
    registry_map[ont] = new_tuple


def clear_stale_metrics(ont: str) -> None:
    """Mark data gauges as NaN/empty for a target so outages do not serve stale readings."""
    nan = float("nan")
    for gauge in STALE_GAUGES:
        gauge.labels(ont=ont).set(nan)
    counter_collector.clear_ont(ont)
    for gauge, registry_map in (
        (g_board_temp, _active_sensors),
        (g_service_enabled, _active_services),
        (g_lan_port_info, _active_lan_info),
        (g_wan_enabled, _active_wan),
        (g_wifi_radio_enabled, _active_wifi),
    ):
        for label_tuple in registry_map.pop(ont, set()):
            gauge.remove(ont, *label_tuple)
    for gauge, info_map in (
        (g_info, _active_info),
        (g_onu_info, _active_onu_info),
        (g_device_info, _active_device_info),
    ):
        if prev_info := info_map.pop(ont, None):
            gauge.remove(ont, *prev_info)


def run_cmd(child: pexpect.spawn, cmd: str, max_pages: int = 20) -> str:
    """Send a command on SU_WAP> and return its full output, advancing any pager."""
    child.sendline(cmd)
    chunks: list[str] = []
    for _ in range(max_pages):
        idx = child.expect(PAGER_PATTERNS)
        chunks.append(child.before)
        if idx == 0:
            return "".join(chunks)
        child.send(" ")
    child.send("q")
    child.expect("SU_WAP>")
    chunks.append(child.before)
    return "".join(chunks)


def parse_optic(ont: str, out: str) -> None:
    """Extract optical transceiver metrics from `display optic` output."""
    for gauge, pattern in OPTIC_PATTERNS.items():
        m = re.search(pattern, out)
        if m:
            gauge.labels(ont=ont).set(float(m.group(1)))


def parse_sysinfo(ont: str, out: str) -> None:
    """Extract CPU and memory percentage from `display sysinfo` output."""
    cpu = re.search(r"CpuUsed\s*=\s*([\d.]+)", out)
    mem = re.search(r"MemUsed\s*=\s*([\d.]+)", out)
    if cpu:
        g_cpu_pct.labels(ont=ont).set(float(cpu.group(1)))
    if mem:
        g_mem_pct.labels(ont=ont).set(float(mem.group(1)))


def parse_memory(ont: str, out: str) -> None:
    """Extract RAM sizes in bytes from `free`-style `display memory info` output."""
    m = re.search(r"Mem:\s+(\d+)\s+(\d+)\s+(\d+)", out)
    if m:
        g_mem_total.labels(ont=ont).set(int(m.group(1)) * 1024)
        g_mem_used.labels(ont=ont).set(int(m.group(2)) * 1024)
        g_mem_free.labels(ont=ont).set(int(m.group(3)) * 1024)


def parse_board_temps(ont: str, out: str) -> None:
    """Extract per-sensor temperatures from `display board-temperatures` output."""
    readings: dict[tuple[str, ...], float] = {}
    for line in out.splitlines():
        m = re.match(r"^\s*([A-Za-z0-9_\-\s]+?)\s*[:=]\s*([-\d.]+)", line)
        if m:
            sensor = re.sub(r"[^a-z0-9]+", "_", m.group(1).strip().lower()).strip("_")
            if sensor and sensor not in ("success", "retcode"):
                readings[(sensor,)] = float(m.group(2))
    _sync_dynamic_labels(g_board_temp, _active_sensors, ont, readings)


def parse_version(ont: str, out: str) -> None:
    """Extract hardware/firmware version labels from `display version` output."""
    hw = re.search(r"hardware\s+version\s*=\s*(\S+)", out, re.I)
    main_sw = re.search(r"main\s+software\s+version\s*=\s*(\S+)", out, re.I)
    standby_sw = re.search(r"standby\s+software\s+version\s*=\s*(\S+)", out, re.I)
    uboot = re.search(r"uboot\s+version\s*=\s*(\S+)", out, re.I)
    if not (hw or main_sw):
        return

    new_tuple = (
        hw.group(1) if hw else "",
        main_sw.group(1) if main_sw else "",
        standby_sw.group(1) if standby_sw else "",
        uboot.group(1) if uboot else "",
    )
    _set_singleton_info(g_info, _active_info, ont, new_tuple)


def parse_acl_services(ont: str, out: str) -> None:
    """Extract service ACL flags from `display aclservicesrule` output."""
    services: dict[tuple[str, ...], float] = {}
    for line in out.splitlines():
        m = re.match(r"^\s*([A-Za-z0-9_]+)Enable\s*=\s*([01])\s*$", line)
        if m:
            services[(_camel_to_snake(m.group(1)),)] = float(int(m.group(2)))
    _sync_dynamic_labels(g_service_enabled, _active_services, ont, services)


def parse_ssh_auth_mode(ont: str, out: str) -> None:
    """Extract SSH auth mode from `display ssh authentication-type` output."""
    m = re.search(r"authentication-type\s+mode\s+(\d+)", out, re.I)
    if m:
        g_ssh_auth_mode.labels(ont=ont).set(float(int(m.group(1))))


def parse_onu_info(ont: str, out: str) -> None:
    """Extract GPON ONU registration state from `display onu info` output."""
    m_id = re.search(r"\bonuid\s*:\s*(\S+)", out, re.I)
    m_status = re.search(r"\breg\s+status\s*:\s*(\S+)", out, re.I)
    m_mod = re.search(r"\bxpon\s+module\s*:\s*(\S+)", out, re.I)
    if not m_status:
        return

    reg_status = m_status.group(1)
    g_onu_online.labels(ont=ont).set(1.0 if reg_status.upper() == "O5" else 0.0)
    _set_singleton_info(
        g_onu_info,
        _active_onu_info,
        ont,
        (
            m_id.group(1) if m_id else "",
            reg_status,
            m_mod.group(1) if m_mod else "",
        ),
    )


def _extract_colon_counters(out: str) -> dict[str, float]:
    values: dict[str, float] = {}
    for line in out.splitlines():
        m = re.match(r"^\s*([A-Za-z0-9\s]+?)\s*:\s*(\d+)\s*$", line)
        if m:
            values[m.group(1).strip()] = float(int(m.group(2)))
    return values


def parse_pon_statistics(ont: str, out: str) -> None:
    """Extract GPON traffic and error counters from `display pon statistics` output."""
    byte_vals: dict[tuple[str, ...], float] = {}
    packet_vals: dict[tuple[str, ...], float] = {}
    error_vals: dict[tuple[str, ...], float] = {}

    for key, val in _extract_colon_counters(out).items():
        if key in PON_BYTE_KEYS:
            byte_vals[PON_BYTE_KEYS[key]] = val
        elif key in PON_PACKET_KEYS:
            packet_vals[PON_PACKET_KEYS[key]] = val
        elif key in PON_ERROR_KEYS:
            error_vals[PON_ERROR_KEYS[key]] = val

    counter_collector.set_group("pon_bytes", ont, byte_vals)
    counter_collector.set_group("pon_packets", ont, packet_vals)
    counter_collector.set_group("pon_errors", ont, error_vals)


def parse_device_info(ont: str, out: str) -> None:
    """Extract uptime and device model metadata from `display deviceInfo` output."""
    uptime = re.search(
        r"UpTime\s*=\s*(?:(\d+)\s*day\(s\)\s*)?(\d+):(\d+):(\d+)", out, re.I
    )
    if uptime:
        days = int(uptime.group(1) or 0)
        hours, mins, secs = int(uptime.group(2)), int(uptime.group(3)), int(uptime.group(4))
        g_uptime.labels(ont=ont).set(float(days * 86400 + hours * 3600 + mins * 60 + secs))

    mfr = re.search(r"Manufacturer\s*=\s*(.+?)\s*$", out, re.M)
    model = re.search(r"ModelName\s*=\s*(\S+)", out)
    if mfr or model:
        _set_singleton_info(
            g_device_info,
            _active_device_info,
            ont,
            (
                mfr.group(1).strip() if mfr else "",
                model.group(1).strip() if model else "",
            ),
        )


def parse_lan_port_workmode(ont: str, out: str) -> list[tuple[str, str]]:
    """Extract LAN port work modes and return [(port_id, port_name), ...] to poll."""
    ports: list[tuple[str, str]] = []
    mode_vals: dict[tuple[str, ...], float] = {}
    for line in out.splitlines():
        m = re.match(r"^\s*(\d+)\s+(\S+)\s+(.+?)\s*$", line)
        if not m:
            continue
        port_id, port_name, mode = m.group(1), m.group(2), m.group(3).strip()
        mode_vals[(port_name, mode)] = 1.0
        if not LAN_PORTS_FILTER or port_id in LAN_PORTS_FILTER or port_name in LAN_PORTS_FILTER:
            ports.append((port_id, port_name))

    _sync_dynamic_labels(g_lan_port_info, _active_lan_info, ont, mode_vals)
    return ports


def collect_lan_port_stats(
    ont: str,
    ports: list[tuple[str, str]],
    outputs: dict[str, str],
) -> None:
    """Parse `display port statistics portid <id>` outputs for discovered LAN ports."""
    packet_vals: dict[tuple[str, ...], float] = {}
    dropped_vals: dict[tuple[str, ...], float] = {}
    for _, port_name in ports:
        out = outputs.get(port_name, "")
        for key, val in _extract_colon_counters(out).items():
            if key in ETHERNET_PACKET_KEYS:
                packet_vals[(port_name, *ETHERNET_PACKET_KEYS[key])] = val
            elif key == "Dropped packets":
                dropped_vals[(port_name,)] = val

    counter_collector.set_group("lan_packets", ont, packet_vals)
    counter_collector.set_group("lan_dropped", ont, dropped_vals)


def parse_wan_info(ont: str, out: str) -> None:
    """Extract WAN interface states from `display waninfo all` output."""
    wan_vals: dict[tuple[str, ...], float] = {}
    for line in out.splitlines():
        m = re.match(
            r"^\s*(\d+)\s+(\S+)\s+(Enable|Disable)\s+(\S+)\s+(\S+)\s+(\S+)\s*$",
            line,
        )
        if m:
            labels = (m.group(1), m.group(2), m.group(4), m.group(5), m.group(6))
            wan_vals[labels] = 1.0 if m.group(3) == "Enable" else 0.0
    _sync_dynamic_labels(g_wan_enabled, _active_wan, ont, wan_vals)


def parse_cwmp_status(ont: str, out: str) -> None:
    """Extract TR-069 CWMP connection and inform status from `display cwmp status`."""
    acs = re.search(r"AcsConStatus\s*:\s*(\d+)", out)
    inform = re.search(r"InformStatus\s*:\s*(\d+)", out)
    if acs:
        g_cwmp_acs_connected.labels(ont=ont).set(float(int(acs.group(1))))
    if inform:
        g_cwmp_inform_status.labels(ont=ont).set(float(int(inform.group(1))))


def parse_wifi_radio(ont: str, out: str) -> None:
    """Extract Wi-Fi radio enable flags per band from `display wifi radio` output."""
    bands: list[str] = []
    states: list[str] = []
    for line in out.splitlines():
        if m := re.match(r"^\s*Band\s*:\s*(.+)$", line):
            bands = m.group(1).split()
        elif m := re.match(r"^\s*Enable\s*:\s*(.+)$", line):
            states = m.group(1).split()
    radio_vals = {
        (band,): float(int(state))
        for band, state in zip(bands, states)
        if state in ("0", "1")
    }
    _sync_dynamic_labels(g_wifi_radio_enabled, _active_wifi, ont, radio_vals)


def build_ssh_args(host: str, user: str, timeout: int) -> list[str]:
    """Build SSH arguments compatible with legacy Huawei ONT firmware."""
    return [
        "-o", "PubkeyAuthentication=no",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", f"ConnectTimeout={min(timeout, 10)}",
        "-o", "ServerAliveInterval=5",
        "-o", "ServerAliveCountMax=2",
        "-o", "HostKeyAlgorithms=ssh-rsa",
        "-o", "PubkeyAcceptedAlgorithms=+ssh-rsa",
        "-o", "KexAlgorithms=+diffie-hellman-group14-sha1",
        "-o", "RequiredRSASize=1024",
        f"{user}@{host}",
    ]


def close_ssh_session(child: pexpect.spawn) -> None:
    """Exit SU_WAP>/WAP> cleanly before closing the pty."""
    child.sendline("quit")
    try:
        idx = child.expect([pexpect.EOF, "WAP>"], timeout=3)
        if idx == 1:
            child.sendline("quit")
            child.expect([pexpect.EOF, "y/n"], timeout=3)
    except pexpect.TIMEOUT:
        pass
    child.close()


def scrape_ont(
    host: str | None = None,
    user: str | None = None,
    password: str | None = None,
) -> None:
    """Connect to an ONT via SSH, collect metrics, and update Prometheus gauges."""
    target_host = host or ONT_HOST
    target_user = user or ONT_USER
    target_pass = ONT_PASS if password is None else password

    g_scrapes_total.labels(ont=target_host, result="success")
    g_scrapes_total.labels(ont=target_host, result="error")

    started = time.monotonic()
    env = os.environ.copy()
    # Needed on distros (e.g. Fedora/RHEL) whose OpenSSL disables SHA-1 signatures by default.
    env["OPENSSL_ENABLE_SHA1_SIGNATURES"] = "1"
    ssh_args = build_ssh_args(target_host, target_user, SSH_TIMEOUT)
    child = pexpect.spawn("ssh", ssh_args, env=env, encoding="utf-8", timeout=SSH_TIMEOUT)
    try:
        idx = child.expect([r"[Pp]assword:", "Login:", "WAP>"])
        if idx == 0:
            child.sendline(target_pass)
            idx = child.expect(["Login:", "WAP>"]) + 1
        if idx == 1:
            child.sendline(target_user)
            child.expect(r"[Pp]assword:")
            child.sendline(target_pass)
            child.expect("WAP>")

        child.sendline("su")
        child.expect("SU_WAP>")
        parse_optic(target_host, run_cmd(child, "display optic"))
        parse_sysinfo(target_host, run_cmd(child, "display sysinfo"))
        parse_memory(target_host, run_cmd(child, "display memory info"))
        parse_board_temps(target_host, run_cmd(child, "display board-temperatures"))
        if COLLECT_INFO:
            parse_version(target_host, run_cmd(child, "display version"))
            parse_device_info(target_host, run_cmd(child, "display deviceInfo"))
        if COLLECT_ACL_SERVICES:
            parse_acl_services(target_host, run_cmd(child, "display aclservicesrule"))
            parse_ssh_auth_mode(
                target_host, run_cmd(child, "display ssh authentication-type")
            )
        if COLLECT_PON:
            parse_onu_info(target_host, run_cmd(child, "display onu info"))
            parse_pon_statistics(target_host, run_cmd(child, "display pon statistics"))
        if COLLECT_LAN_PORTS:
            lan_ports = parse_lan_port_workmode(
                target_host, run_cmd(child, "display lanport workmode")
            )
            port_outputs = {
                port_name: run_cmd(child, f"display port statistics portid {port_id}")
                for port_id, port_name in lan_ports
            }
            collect_lan_port_stats(target_host, lan_ports, port_outputs)
        if COLLECT_WAN:
            parse_wan_info(target_host, run_cmd(child, "display waninfo all"))
        if COLLECT_CWMP:
            parse_cwmp_status(target_host, run_cmd(child, "display cwmp status"))
        if COLLECT_WIFI:
            parse_wifi_radio(target_host, run_cmd(child, "display wifi radio"))

        close_ssh_session(child)
        g_up.labels(ont=target_host).set(1)
        g_last_scrape.labels(ont=target_host).set(time.time())
        g_scrapes_total.labels(ont=target_host, result="success").inc()
        with _status_lock:
            _target_status[target_host] = True
    except Exception as exc:
        summary = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        logger.warning("Scrape failed for %s: %s", target_host, summary)
        logger.debug("Scrape exception details", exc_info=True)
        g_up.labels(ont=target_host).set(0)
        g_scrapes_total.labels(ont=target_host, result="error").inc()
        clear_stale_metrics(target_host)
        with _status_lock:
            _target_status[target_host] = False
        child.close(force=True)
    finally:
        g_scrape_duration.labels(ont=target_host).set(time.monotonic() - started)


class ExporterHandler(MetricsHandler):
    """Serve Prometheus metrics on /metrics and exporter health on /healthz."""

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] == "/healthz":
            with _status_lock:
                targets = dict(_target_status)
            payload = json.dumps({"status": "ok", "targets": targets}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        super().do_GET()

    def log_message(self, format: str, *args) -> None:
        logger.debug("HTTP %s", format % args)


def poll_loop(
    stop_event: threading.Event,
    targets: list[tuple[str, str, str]] | None = None,
) -> None:
    """Poll configured ONT targets sequentially without cumulative drift."""
    resolved = targets or parse_targets(ONT_TARGETS, ONT_HOST, ONT_USER, ONT_PASS)
    while not stop_event.is_set():
        started = time.monotonic()
        for host, user, password in resolved:
            if stop_event.is_set():
                break
            scrape_ont(host, user, password)
        elapsed = time.monotonic() - started
        stop_event.wait(max(0.0, INTERVAL - elapsed))


def main() -> None:
    """Start the HTTP server (/metrics, /healthz) and poll loop until shutdown."""
    configure_logging()
    targets = parse_targets(ONT_TARGETS, ONT_HOST, ONT_USER, ONT_PASS)
    stop_event = threading.Event()

    server = ThreadingHTTPServer(("0.0.0.0", PORT), ExporterHandler)
    http_thread = threading.Thread(target=server.serve_forever, daemon=True)
    http_thread.start()

    def handle_signal(signum, _frame):
        logger.info("Received signal %s, shutting down", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    logger.info(
        "Listening on :%d (polling %d target(s) every %ds)",
        PORT,
        len(targets),
        INTERVAL,
    )
    worker = threading.Thread(
        target=poll_loop, args=(stop_event, targets), daemon=True
    )
    worker.start()

    stop_event.wait()
    server.shutdown()
    server.server_close()
    worker.join(timeout=SSH_TIMEOUT + 2)


if __name__ == "__main__":
    main()
