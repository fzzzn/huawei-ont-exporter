#!/usr/bin/env python3
import logging
import os
import re
import signal
import threading
import time

import pexpect
from prometheus_client import Counter, Gauge, start_http_server

ONT_HOST = os.getenv("ONT_HOST", "192.168.100.1")
ONT_USER = os.getenv("ONT_USER", "root")
ONT_PASS = os.getenv("ONT_PASS", "ROOT_ONT_PASSWORD")
INTERVAL = int(os.getenv("POLL_INTERVAL", "60"))
PORT = int(os.getenv("EXPORTER_PORT", "9105"))
SSH_TIMEOUT = int(os.getenv("SSH_TIMEOUT", "15"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

logger = logging.getLogger("ont_exporter")

# Scrape health & telemetry
g_up = Gauge("huawei_ont_up", "1 if last SSH scrape succeeded, 0 otherwise")
g_scrape_duration = Gauge(
    "huawei_ont_scrape_duration_seconds",
    "Duration of the last ONT SSH scrape in seconds",
)
g_last_scrape = Gauge(
    "huawei_ont_last_scrape_timestamp_seconds",
    "Unix timestamp of the last successful ONT scrape",
)
g_scrapes_total = Counter(
    "huawei_ont_scrapes_total",
    "Total number of ONT scrape attempts",
    ["result"],
)
g_scrapes_total.labels(result="success")
g_scrapes_total.labels(result="error")

# Optical metrics
g_rx = Gauge("huawei_ont_optic_rx_power_dbm", "Optical RX power in dBm")
g_tx = Gauge("huawei_ont_optic_tx_power_dbm", "Optical TX power in dBm")
g_temp = Gauge("huawei_ont_optic_temperature_celsius", "Optical module temperature in C")
g_volt = Gauge("huawei_ont_optic_voltage_mv", "Optical module supply voltage in mV")
g_bias = Gauge("huawei_ont_optic_bias_current_ma", "Optical laser bias current in mA")

# CPU & Memory metrics
g_cpu_pct = Gauge("huawei_ont_cpu_usage_percent", "CPU utilization percentage")
g_mem_pct = Gauge("huawei_ont_memory_usage_percent", "Memory utilization percentage")
g_mem_total = Gauge("huawei_ont_memory_total_bytes", "Total RAM in bytes")
g_mem_used = Gauge("huawei_ont_memory_used_bytes", "Used RAM in bytes")
g_mem_free = Gauge("huawei_ont_memory_free_bytes", "Free RAM in bytes")

# Board temperatures (labeled per sensor)
g_board_temp = Gauge(
    "huawei_ont_board_temperature_celsius",
    "Board/chip temperature in C",
    ["sensor"],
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
)

OPTIC_PATTERNS = {
    g_rx: r"RxPower\s*:\s*([-\d.]+)",
    g_tx: r"TxPower\s*:\s*([-\d.]+)",
    g_temp: r"Temperature\s*:\s*([-\d.]+)",
    g_volt: r"Voltage\s*:\s*([-\d.]+)",
    g_bias: r"Bias(?:Current)?\s*:\s*([-\d.]+)",
}


def clear_stale_metrics() -> None:
    """Mark data gauges as NaN/empty so outages do not serve stale readings."""
    nan = float("nan")
    for gauge in STALE_GAUGES:
        gauge.set(nan)
    g_board_temp.clear()


def run_cmd(child: pexpect.spawn, cmd: str) -> str:
    """Send a command on an open SU_WAP> session and return its output."""
    child.sendline(cmd)
    child.expect("SU_WAP>")
    return child.before


def parse_optic(out: str) -> None:
    """Extract optical transceiver metrics from `display optic` output."""
    for gauge, pattern in OPTIC_PATTERNS.items():
        m = re.search(pattern, out)
        if m:
            gauge.set(float(m.group(1)))


def parse_sysinfo(out: str) -> None:
    """Extract CPU and memory percentage from `display sysinfo` output."""
    cpu = re.search(r"CpuUsed\s*=\s*([\d.]+)", out)
    mem = re.search(r"MemUsed\s*=\s*([\d.]+)", out)
    if cpu:
        g_cpu_pct.set(float(cpu.group(1)))
    if mem:
        g_mem_pct.set(float(mem.group(1)))


def parse_memory(out: str) -> None:
    """Extract RAM sizes in bytes from `free`-style `display memory info` output."""
    m = re.search(r"Mem:\s+(\d+)\s+(\d+)\s+(\d+)", out)
    if m:
        g_mem_total.set(int(m.group(1)) * 1024)
        g_mem_used.set(int(m.group(2)) * 1024)
        g_mem_free.set(int(m.group(3)) * 1024)


def parse_board_temps(out: str) -> None:
    """Extract per-sensor temperatures from `display board-temperatures` output."""
    for line in out.splitlines():
        m = re.match(r"^\s*([A-Za-z0-9_\-\s]+?)\s*[:=]\s*([-\d.]+)", line)
        if m:
            sensor = re.sub(r"[^a-z0-9]+", "_", m.group(1).strip().lower()).strip("_")
            if sensor and sensor not in ("success", "retcode"):
                g_board_temp.labels(sensor=sensor).set(float(m.group(2)))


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


def scrape_ont() -> None:
    """Connect to the ONT via SSH, collect metrics, and update Prometheus gauges."""
    started = time.monotonic()
    env = os.environ.copy()
    # Needed on distros (e.g. Fedora/RHEL) whose OpenSSL disables SHA-1 signatures by default.
    env["OPENSSL_ENABLE_SHA1_SIGNATURES"] = "1"
    ssh_args = build_ssh_args(ONT_HOST, ONT_USER, SSH_TIMEOUT)
    child = pexpect.spawn("ssh", ssh_args, env=env, encoding="utf-8", timeout=SSH_TIMEOUT)
    try:
        idx = child.expect([r"[Pp]assword:", "Login:", "WAP>"])
        if idx == 0:
            child.sendline(ONT_PASS)
            idx = child.expect(["Login:", "WAP>"]) + 1
        if idx == 1:
            child.sendline(ONT_USER)
            child.expect(r"[Pp]assword:")
            child.sendline(ONT_PASS)
            child.expect("WAP>")

        child.sendline("su")
        child.expect("SU_WAP>")
        parse_optic(run_cmd(child, "display optic"))
        parse_sysinfo(run_cmd(child, "display sysinfo"))
        parse_memory(run_cmd(child, "display memory info"))
        parse_board_temps(run_cmd(child, "display board-temperatures"))

        close_ssh_session(child)
        g_up.set(1)
        g_last_scrape.set(time.time())
        g_scrapes_total.labels(result="success").inc()
    except Exception as exc:
        summary = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        logger.warning("Scrape failed for %s: %s", ONT_HOST, summary)
        logger.debug("Scrape exception details", exc_info=True)
        g_up.set(0)
        g_scrapes_total.labels(result="error").inc()
        clear_stale_metrics()
        child.close(force=True)
    finally:
        g_scrape_duration.set(time.monotonic() - started)


def poll_loop(stop_event: threading.Event) -> None:
    """Poll the ONT at fixed intervals without cumulative scrape-time drift."""
    while not stop_event.is_set():
        started = time.monotonic()
        scrape_ont()
        elapsed = time.monotonic() - started
        stop_event.wait(max(0.0, INTERVAL - elapsed))


def main() -> None:
    """Start the metrics HTTP server and poll loop until SIGTERM/SIGINT."""
    logging.basicConfig(
        level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    stop_event = threading.Event()

    def handle_signal(signum, _frame):
        logger.info("Received signal %s, shutting down", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    start_http_server(PORT)
    logger.info("Listening on :%d (polling %s every %ds)", PORT, ONT_HOST, INTERVAL)
    worker = threading.Thread(target=poll_loop, args=(stop_event,), daemon=True)
    worker.start()

    stop_event.wait()
    worker.join(timeout=SSH_TIMEOUT + 2)


if __name__ == "__main__":
    main()
