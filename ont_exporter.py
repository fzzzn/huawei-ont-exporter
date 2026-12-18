#!/usr/bin/env python3
import os
import re
import time
import threading
import pexpect
from prometheus_client import Gauge, start_http_server

ONT_HOST = os.getenv("ONT_HOST", "192.168.100.1")
ONT_USER = os.getenv("ONT_USER", "root")
ONT_PASS = os.getenv("ONT_PASS", "ROOT_ONT_PASSWORD")
INTERVAL = int(os.getenv("POLL_INTERVAL", "60"))
PORT     = int(os.getenv("EXPORTER_PORT", "9105"))

# Scrape health
g_up = Gauge("huawei_ont_up", "1 if last SSH scrape succeeded, 0 otherwise")

# Optical metrics
g_rx   = Gauge("huawei_ont_optic_rx_power_dbm", "Optical RX power in dBm")
g_tx   = Gauge("huawei_ont_optic_tx_power_dbm", "Optical TX power in dBm")
g_temp = Gauge("huawei_ont_optic_temperature_celsius", "Optical module temperature in C")
g_volt = Gauge("huawei_ont_optic_voltage_mv", "Optical module supply voltage in mV")
g_bias = Gauge("huawei_ont_optic_bias_current_ma", "Optical laser bias current in mA")

# CPU & Memory metrics
g_cpu_pct   = Gauge("huawei_ont_cpu_usage_percent", "CPU utilization percentage")
g_mem_pct   = Gauge("huawei_ont_memory_usage_percent", "Memory utilization percentage")
g_mem_total = Gauge("huawei_ont_memory_total_bytes", "Total RAM in bytes")
g_mem_used  = Gauge("huawei_ont_memory_used_bytes", "Used RAM in bytes")
g_mem_free  = Gauge("huawei_ont_memory_free_bytes", "Free RAM in bytes")

# Board temperatures (labeled per sensor)
g_board_temp = Gauge(
    "huawei_ont_board_temperature_celsius",
    "Board/chip temperature in C",
    ["sensor"],
)

OPTIC_PATTERNS = {
    g_rx:   r"RxPower\s*:\s*([-\d.]+)",
    g_tx:   r"TxPower\s*:\s*([-\d.]+)",
    g_temp: r"Temperature\s*:\s*([-\d.]+)",
    g_volt: r"Voltage\s*:\s*([-\d.]+)",
    g_bias: r"Bias(?:Current)?\s*:\s*([-\d.]+)",
}

def run_cmd(child, cmd):
    child.sendline(cmd)
    child.expect("SU_WAP>")
    return child.before

def parse_optic(out):
    for gauge, pattern in OPTIC_PATTERNS.items():
        m = re.search(pattern, out)
        if m:
            gauge.set(float(m.group(1)))

def parse_sysinfo(out):
    cpu = re.search(r"CpuUsed\s*=\s*([\d.]+)", out)
    mem = re.search(r"MemUsed\s*=\s*([\d.]+)", out)
    if cpu:
        g_cpu_pct.set(float(cpu.group(1)))
    if mem:
        g_mem_pct.set(float(mem.group(1)))

def parse_memory(out):
    # Matches `free`-style output: Mem: <total> <used> <free> ... (in kB)
    m = re.search(r"Mem:\s+(\d+)\s+(\d+)\s+(\d+)", out)
    if m:
        g_mem_total.set(int(m.group(1)) * 1024)
        g_mem_used.set(int(m.group(2)) * 1024)
        g_mem_free.set(int(m.group(3)) * 1024)

def parse_board_temps(out):
    # Matches lines like "CPU Temp : 58", "BoardTemperature = 52 (C)", etc.
    for line in out.splitlines():
        m = re.match(r"^\s*([A-Za-z0-9_\-\s]+?)\s*[:=]\s*([-\d.]+)", line)
        if m:
            sensor = re.sub(r"[^a-z0-9]+", "_", m.group(1).strip().lower()).strip("_")
            if sensor and sensor not in ("success", "retcode"):
                g_board_temp.labels(sensor=sensor).set(float(m.group(2)))

def scrape_ont():
    env = os.environ.copy()
    env["OPENSSL_ENABLE_SHA1_SIGNATURES"] = "1"
    cmd = (
        f"ssh -o PubkeyAuthentication=no -o StrictHostKeyChecking=no "
        f"-o UserKnownHostsFile=/dev/null "
        f"-o HostKeyAlgorithms=ssh-rsa "
        f"-o KexAlgorithms=+diffie-hellman-group14-sha1 -o RequiredRSASize=1024 "
        f"{ONT_USER}@{ONT_HOST}"
    )
    child = pexpect.spawn(cmd, env=env, encoding="utf-8", timeout=15)
    try:
        idx = child.expect(["password:", "Login:", "WAP>"])
        if idx == 0:
            child.sendline(ONT_PASS)
            idx = child.expect(["Login:", "WAP>"]) + 1
        if idx == 1:
            child.sendline(ONT_USER)
            child.expect("Password:")
            child.sendline(ONT_PASS)
            child.expect("WAP>")

        child.sendline("su")
        child.expect("SU_WAP>")
        parse_optic(run_cmd(child, "display optic"))
        parse_sysinfo(run_cmd(child, "display sysinfo"))
        parse_memory(run_cmd(child, "display memory info"))
        parse_board_temps(run_cmd(child, "display board-temperatures"))

        child.sendline("quit")
        child.close()
        g_up.set(1)
    except Exception as e:
        print(f"Scrape failed: {e}", flush=True)
        g_up.set(0)
        child.close(force=True)

def poll_loop():
    while True:
        scrape_ont()
        time.sleep(INTERVAL)

if __name__ == "__main__":
    start_http_server(PORT)
    threading.Thread(target=poll_loop, daemon=True).start()
    while True:
        time.sleep(3600)
