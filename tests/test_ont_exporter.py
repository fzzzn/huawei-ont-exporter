import json
import logging
import math
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock, PropertyMock, patch

import pexpect
from prometheus_client import REGISTRY

import ont_exporter

ONT = "192.168.100.1"


def sample_value(metric_name: str, labels: dict | None = None):
    return REGISTRY.get_sample_value(metric_name, labels or {})


class TestConfigAndLogging(unittest.TestCase):
    def test_parse_targets_default(self):
        self.assertEqual(
            ont_exporter.parse_targets("", "192.168.100.1", "root", "pw"),
            [("192.168.100.1", "root", "pw")],
        )

    def test_parse_targets_multiple_with_overrides(self):
        parsed = ont_exporter.parse_targets(
            "192.168.100.1, admin@192.168.100.2, root:p@ss:1@10.0.0.1",
            "192.168.100.1",
            "root",
            "defaultpw",
        )
        self.assertEqual(
            parsed,
            [
                ("192.168.100.1", "root", "defaultpw"),
                ("192.168.100.2", "admin", "defaultpw"),
                ("10.0.0.1", "root", "p@ss:1"),
            ],
        )

    def test_json_formatter(self):
        formatter = ont_exporter.JsonFormatter()
        record = logging.LogRecord(
            "ont_exporter", logging.INFO, __file__, 1, "hello %s", ("world",), None
        )
        parsed = json.loads(formatter.format(record))
        self.assertEqual(parsed["level"], "INFO")
        self.assertEqual(parsed["logger"], "ont_exporter")
        self.assertEqual(parsed["message"], "hello world")
        self.assertIn("timestamp", parsed)


class TestParsers(unittest.TestCase):
    def setUp(self):
        ont_exporter.clear_stale_metrics(ONT)

    def test_parse_optic_bias_current_and_negative_rx(self):
        output = """
        RxPower      : -18.42 (dBm)
        TxPower      : 2.15 (dBm)
        Temperature  : 46.5 (C)
        Voltage      : 3310 (mV)
        BiasCurrent  : 14.2 (mA)
        """
        ont_exporter.parse_optic(ONT, output)
        self.assertAlmostEqual(
            sample_value("huawei_ont_optic_rx_power_dbm", {"ont": ONT}), -18.42
        )
        self.assertAlmostEqual(
            sample_value("huawei_ont_optic_tx_power_dbm", {"ont": ONT}), 2.15
        )
        self.assertAlmostEqual(
            sample_value("huawei_ont_optic_temperature_celsius", {"ont": ONT}), 46.5
        )
        self.assertAlmostEqual(
            sample_value("huawei_ont_optic_voltage_mv", {"ont": ONT}), 3310.0
        )
        self.assertAlmostEqual(
            sample_value("huawei_ont_optic_bias_current_ma", {"ont": ONT}), 14.2
        )

    def test_parse_optic_short_bias_key(self):
        ont_exporter.parse_optic(ONT, "Bias : 11.8")
        self.assertAlmostEqual(
            sample_value("huawei_ont_optic_bias_current_ma", {"ont": ONT}), 11.8
        )

    def test_parse_sysinfo(self):
        ont_exporter.parse_sysinfo(ONT, "CpuUsed = 12.5 %\nMemUsed = 48.2 %\n")
        self.assertAlmostEqual(
            sample_value("huawei_ont_cpu_usage_percent", {"ont": ONT}), 12.5
        )
        self.assertAlmostEqual(
            sample_value("huawei_ont_memory_usage_percent", {"ont": ONT}), 48.2
        )

    def test_parse_memory(self):
        output = "             total       used       free     shared    buffers\nMem:        256000     128000     128000       1024       8192\n"
        ont_exporter.parse_memory(ONT, output)
        self.assertEqual(
            sample_value("huawei_ont_memory_total_bytes", {"ont": ONT}), 256000 * 1024
        )
        self.assertEqual(
            sample_value("huawei_ont_memory_used_bytes", {"ont": ONT}), 128000 * 1024
        )
        self.assertEqual(
            sample_value("huawei_ont_memory_free_bytes", {"ont": ONT}), 128000 * 1024
        )

    def test_parse_board_temps_ignores_status_fields(self):
        output = """
        CPU Temp : 58
        BoardTemperature = 52.5 (C)
        success : 1
        retcode = 0
        """
        ont_exporter.parse_board_temps(ONT, output)
        self.assertEqual(
            sample_value(
                "huawei_ont_board_temperature_celsius",
                {"ont": ONT, "sensor": "cpu_temp"},
            ),
            58.0,
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_board_temperature_celsius",
                {"ont": ONT, "sensor": "boardtemperature"},
            ),
            52.5,
        )
        self.assertIsNone(
            sample_value(
                "huawei_ont_board_temperature_celsius",
                {"ont": ONT, "sensor": "success"},
            )
        )

    def test_parse_version_and_replaces_old_labelset(self):
        ont_exporter.parse_version(
            ONT,
            """
            hardware version = 15AD.A
            main software version = V5R019C10S385
            standby software version = V5R019C10S385
            uboot version = 2017.07
            """,
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_info",
                {
                    "ont": ONT,
                    "hardware_version": "15AD.A",
                    "main_software_version": "V5R019C10S385",
                    "standby_software_version": "V5R019C10S385",
                    "uboot_version": "2017.07",
                },
            ),
            1.0,
        )

        ont_exporter.parse_version(
            ONT,
            "hardware version = 15AD.A\nmain software version = V5R019C10S400\n",
        )
        self.assertIsNone(
            sample_value(
                "huawei_ont_info",
                {
                    "ont": ONT,
                    "hardware_version": "15AD.A",
                    "main_software_version": "V5R019C10S385",
                    "standby_software_version": "V5R019C10S385",
                    "uboot_version": "2017.07",
                },
            )
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_info",
                {
                    "ont": ONT,
                    "hardware_version": "15AD.A",
                    "main_software_version": "V5R019C10S400",
                    "standby_software_version": "",
                    "uboot_version": "",
                },
            ),
            1.0,
        )

    def test_parse_acl_services_and_ssh_auth_mode(self):
        ont_exporter.parse_acl_services(
            ONT,
            """
            HTTPLanEnable =1
            HTTPWanEnable =0
            TELNETLanEnable =0
            SSHLanEnable =1
            HTTPWifiEnable =0
            success!
            """,
        )
        self.assertEqual(
            sample_value("huawei_ont_service_enabled", {"ont": ONT, "service": "http_lan"}),
            1.0,
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_service_enabled", {"ont": ONT, "service": "telnet_lan"}
            ),
            0.0,
        )
        self.assertEqual(
            sample_value("huawei_ont_service_enabled", {"ont": ONT, "service": "ssh_lan"}),
            1.0,
        )

        ont_exporter.parse_ssh_auth_mode(ONT, "authentication-type mode 0\nsuccess!\n")
        self.assertEqual(sample_value("huawei_ont_ssh_auth_mode", {"ont": ONT}), 0.0)

    def test_parse_onu_info_o5_and_offline(self):
        ont_exporter.parse_onu_info(
            ONT, "onuid:2 reg status:O5 xpon module:1\n\nsuccess!\n"
        )
        self.assertEqual(sample_value("huawei_ont_onu_online", {"ont": ONT}), 1.0)
        self.assertEqual(
            sample_value(
                "huawei_ont_onu_info",
                {
                    "ont": ONT,
                    "onuid": "2",
                    "reg_status": "O5",
                    "xpon_module": "1",
                },
            ),
            1.0,
        )

        ont_exporter.parse_onu_info(
            ONT, "onuid:2 reg status:O1 xpon module:1\n\nsuccess!\n"
        )
        self.assertEqual(sample_value("huawei_ont_onu_online", {"ont": ONT}), 0.0)
        self.assertIsNone(
            sample_value(
                "huawei_ont_onu_info",
                {
                    "ont": ONT,
                    "onuid": "2",
                    "reg_status": "O5",
                    "xpon_module": "1",
                },
            )
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_onu_info",
                {
                    "ont": ONT,
                    "onuid": "2",
                    "reg_status": "O1",
                    "xpon_module": "1",
                },
            ),
            1.0,
        )

    def test_parse_pon_statistics(self):
        output = """
        GPON statistic as follow:
        Rx unicast packets    : 45972534
        Tx unicast packets    : 28628065
        Rx broadcast packets  : 14098
        Tx broadcast packets  : 13894
        Rx multicast packets  : 29736939
        Tx multicast packets  : 68667
        Dropped packets       : 0

        Bip err               : 3
        Rx ploam wrong        : 1
        Rx ploam drop         : 0
        Rx omci overflow      : 0
        Tx octets             : 3965237800
        Tx packets            : 28710626
        Rx oversize           : 15652257
        Rx octets             : 1703218730
        Rx packets            : 75723571
        Rx undersize          : 0

        success!
        """
        ont_exporter.parse_pon_statistics(ONT, output)
        self.assertEqual(
            sample_value("huawei_ont_pon_bytes_total", {"ont": ONT, "direction": "rx"}),
            1703218730.0,
        )
        self.assertEqual(
            sample_value("huawei_ont_pon_bytes_total", {"ont": ONT, "direction": "tx"}),
            3965237800.0,
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_pon_packets_total",
                {"ont": ONT, "direction": "rx", "type": "total"},
            ),
            75723571.0,
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_pon_packets_total",
                {"ont": ONT, "direction": "tx", "type": "unicast"},
            ),
            28628065.0,
        )
        self.assertEqual(
            sample_value("huawei_ont_pon_errors_total", {"ont": ONT, "type": "bip"}),
            3.0,
        )
        self.assertEqual(
            sample_value("huawei_ont_pon_errors_total", {"ont": ONT, "type": "ploam_wrong"}),
            1.0,
        )
        self.assertIsNone(
            sample_value("huawei_ont_pon_errors_total", {"ont": ONT, "type": "oversize"})
        )

    def test_parse_device_info_uptime_and_subday(self):
        ont_exporter.parse_device_info(
            ONT,
            """
            Manufacturer     = Huawei Technologies Co., Ltd
            ModelName        = HG8145V5
            UpTime           = 1 day(s) 14:13:57
            """,
        )
        self.assertEqual(
            sample_value("huawei_ont_uptime_seconds", {"ont": ONT}),
            1 * 86400 + 14 * 3600 + 13 * 60 + 57,
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_device_info",
                {
                    "ont": ONT,
                    "manufacturer": "Huawei Technologies Co., Ltd",
                    "model": "HG8145V5",
                },
            ),
            1.0,
        )

        ont_exporter.parse_device_info(ONT, "UpTime = 00:05:10\n")
        self.assertEqual(
            sample_value("huawei_ont_uptime_seconds", {"ont": ONT}), 310.0
        )

    def test_parse_lan_ports_and_stats(self):
        workmode = """
        Index    Name      PortWorkMode
        --------------------------------
        1        lan1      HG port
        2        lan2      HG port
        Total: 2
        """
        ports = ont_exporter.parse_lan_port_workmode(ONT, workmode)
        self.assertEqual(ports, [("1", "lan1"), ("2", "lan2")])
        self.assertEqual(
            sample_value(
                "huawei_ont_lan_port_info",
                {"ont": ONT, "port": "lan1", "mode": "HG port"},
            ),
            1.0,
        )

        outputs = {
            "lan1": """
            Ethernet portid = 1
            Rx unicast packets     : 28650143
            Tx unicast packets     : 45370517
            Rx broadcast packets   : 13894
            Tx broadcast packets   : 94
            Rx multicast packets   : 68886
            Tx multicast packets   : 12158
            Dropped packets        : 2
            """,
            "lan2": "Dropped packets : 0\n",
        }
        ont_exporter.collect_lan_port_stats(ONT, ports, outputs)
        self.assertEqual(
            sample_value(
                "huawei_ont_lan_port_packets_total",
                {"ont": ONT, "port": "lan1", "direction": "rx", "type": "unicast"},
            ),
            28650143.0,
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_lan_port_packets_total",
                {"ont": ONT, "port": "lan1", "direction": "tx", "type": "unicast"},
            ),
            45370517.0,
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_lan_port_dropped_packets_total",
                {"ont": ONT, "port": "lan1"},
            ),
            2.0,
        )

    def test_parse_wan_cwmp_and_wifi(self):
        ont_exporter.parse_wan_info(
            ONT,
            """
            1        IPTV      Enable    IPTV                     IPv4             DHCP(IPv4)
            2        MGMT-ONT  Enable    TR069                    IPv4             DHCP(IPv4)
            3        Internet  Disable   INTERNET                 IPv4             PPPoE(IPv4)
            4        wan3      Enable    INTERNET                 IPv4&IPv6        -
            """,
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_wan_enabled",
                {
                    "ont": ONT,
                    "index": "3",
                    "name": "Internet",
                    "service_type": "INTERNET",
                    "protocol": "IPv4",
                    "acquisition_mode": "PPPoE(IPv4)",
                },
            ),
            0.0,
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_wan_enabled",
                {
                    "ont": ONT,
                    "index": "4",
                    "name": "wan3",
                    "service_type": "INTERNET",
                    "protocol": "IPv4&IPv6",
                    "acquisition_mode": "-",
                },
            ),
            1.0,
        )

        ont_exporter.parse_cwmp_status(
            ONT, "Status:99\nInformStatus:0\nAcsConStatus:1\n"
        )
        self.assertEqual(
            sample_value("huawei_ont_cwmp_acs_connected", {"ont": ONT}), 1.0
        )
        self.assertEqual(
            sample_value("huawei_ont_cwmp_inform_status", {"ont": ONT}), 0.0
        )

        ont_exporter.parse_wifi_radio(
            ONT,
            """
            Band:                              2.4G                5G
            -------------------------------------------------------------------
            Enable:                            0                   1
            """,
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_wifi_radio_enabled", {"ont": ONT, "band": "2.4G"}
            ),
            0.0,
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_wifi_radio_enabled", {"ont": ONT, "band": "5G"}
            ),
            1.0,
        )

    def test_clear_stale_metrics_only_clears_target_ont(self):
        other = "192.168.100.2"
        ont_exporter.parse_optic(ONT, "RxPower : -19.0")
        ont_exporter.parse_board_temps(ONT, "CPU Temp : 55")
        ont_exporter.parse_optic(other, "RxPower : -21.0")
        ont_exporter.parse_board_temps(other, "CPU Temp : 52")

        ont_exporter.clear_stale_metrics(ONT)

        self.assertTrue(math.isnan(sample_value("huawei_ont_optic_rx_power_dbm", {"ont": ONT})))
        self.assertIsNone(
            sample_value(
                "huawei_ont_board_temperature_celsius",
                {"ont": ONT, "sensor": "cpu_temp"},
            )
        )
        self.assertAlmostEqual(
            sample_value("huawei_ont_optic_rx_power_dbm", {"ont": other}), -21.0
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_board_temperature_celsius",
                {"ont": other, "sensor": "cpu_temp"},
            ),
            52.0,
        )
        ont_exporter.clear_stale_metrics(other)


class TestSshAndHttp(unittest.TestCase):
    def test_build_ssh_args(self):
        args = ont_exporter.build_ssh_args("192.168.100.1", "root", 15)
        self.assertEqual(args[-1], "root@192.168.100.1")
        self.assertIn("PubkeyAuthentication=no", args)
        self.assertIn("PubkeyAcceptedAlgorithms=+ssh-rsa", args)
        self.assertIn("ConnectTimeout=10", args)
        self.assertIn("HostKeyAlgorithms=ssh-rsa", args)

    def test_run_cmd_handles_pager(self):
        child = MagicMock()
        child.expect.side_effect = [1, 0]
        type(child).before = PropertyMock(side_effect=["page1\n", "page2\n"])

        out = ont_exporter.run_cmd(child, "display test")
        self.assertEqual(out, "page1\npage2\n")
        child.send.assert_called_once_with(" ")

    def test_scrape_ont_success(self):
        child = MagicMock()
        child.expect.side_effect = [
            0,  # [Pp]assword:
            0,  # Login:
            0,  # [Pp]assword:
            0,  # WAP>
            0,  # SU_WAP>
            0,  # display optic
            0,  # display sysinfo
            0,  # display memory info
            0,  # display board-temperatures
            0,  # display version
            0,  # display deviceInfo
            0,  # display aclservicesrule
            0,  # display ssh authentication-type
            0,  # display onu info
            0,  # display pon statistics
            0,  # display lanport workmode
            0,  # display port statistics portid 1
            0,  # display waninfo all
            0,  # display cwmp status
            0,  # display wifi radio
            0,  # quit -> EOF
        ]
        type(child).before = PropertyMock(
            side_effect=[
                "RxPower : -20.1\nTxPower : 2.3\n",
                "CpuUsed = 9.0\nMemUsed = 40.0\n",
                "Mem: 1000 400 600\n",
                "CPU Temp : 51\n",
                "hardware version = 15AD.A\nmain software version = V5R019C10S385\n",
                "Manufacturer = Huawei\nModelName = HG8145V5\nUpTime = 1 day(s) 01:00:00\n",
                "SSHLanEnable =1\nTELNETLanEnable =0\n",
                "authentication-type mode 0\n",
                "onuid:2 reg status:O5 xpon module:1\n",
                "Rx octets : 1000\nTx octets : 2000\nRx packets : 10\nTx packets : 20\nBip err : 0\n",
                "1 lan1 HG port\n",
                "Rx unicast packets : 77\nDropped packets : 0\n",
                "4 wan3 Enable INTERNET IPv4&IPv6 -\n",
                "InformStatus:0\nAcsConStatus:1\n",
                "Band: 2.4G 5G\nEnable: 0 0\n",
            ]
        )

        before_ok = (
            sample_value("huawei_ont_scrapes_total", {"ont": ONT, "result": "success"})
            or 0.0
        )

        with patch("ont_exporter.pexpect.spawn", return_value=child) as mock_spawn:
            ont_exporter.scrape_ont(ONT, "root", "pw")

        mock_spawn.assert_called_once()
        self.assertEqual(sample_value("huawei_ont_up", {"ont": ONT}), 1.0)
        self.assertAlmostEqual(
            sample_value("huawei_ont_optic_rx_power_dbm", {"ont": ONT}), -20.1
        )
        self.assertEqual(
            sample_value("huawei_ont_service_enabled", {"ont": ONT, "service": "ssh_lan"}),
            1.0,
        )
        self.assertEqual(sample_value("huawei_ont_ssh_auth_mode", {"ont": ONT}), 0.0)
        self.assertEqual(sample_value("huawei_ont_onu_online", {"ont": ONT}), 1.0)
        self.assertEqual(
            sample_value("huawei_ont_pon_bytes_total", {"ont": ONT, "direction": "rx"}),
            1000.0,
        )
        self.assertEqual(sample_value("huawei_ont_uptime_seconds", {"ont": ONT}), 90000.0)
        self.assertEqual(
            sample_value(
                "huawei_ont_lan_port_packets_total",
                {"ont": ONT, "port": "lan1", "direction": "rx", "type": "unicast"},
            ),
            77.0,
        )
        self.assertEqual(
            sample_value("huawei_ont_cwmp_acs_connected", {"ont": ONT}), 1.0
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_wifi_radio_enabled", {"ont": ONT, "band": "2.4G"}
            ),
            0.0,
        )
        self.assertEqual(
            sample_value("huawei_ont_scrapes_total", {"ont": ONT, "result": "success"}),
            before_ok + 1.0,
        )
        child.close.assert_called_once_with()

    def test_scrape_ont_failure_clears_stale_metrics(self):
        ont_exporter.parse_optic(ONT, "RxPower : -17.5")
        ont_exporter.parse_board_temps(ONT, "CPU Temp : 50")

        child = MagicMock()
        child.expect.side_effect = pexpect.TIMEOUT("timed out waiting for prompt")
        before_err = (
            sample_value("huawei_ont_scrapes_total", {"ont": ONT, "result": "error"})
            or 0.0
        )

        with patch("ont_exporter.pexpect.spawn", return_value=child):
            ont_exporter.scrape_ont(ONT, "root", "pw")

        self.assertEqual(sample_value("huawei_ont_up", {"ont": ONT}), 0.0)
        self.assertTrue(
            math.isnan(sample_value("huawei_ont_optic_rx_power_dbm", {"ont": ONT}))
        )
        self.assertIsNone(
            sample_value(
                "huawei_ont_board_temperature_celsius",
                {"ont": ONT, "sensor": "cpu_temp"},
            )
        )
        self.assertEqual(
            sample_value("huawei_ont_scrapes_total", {"ont": ONT, "result": "error"}),
            before_err + 1.0,
        )
        child.close.assert_called_once_with(force=True)

    def test_http_healthz_and_metrics_endpoints(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), ont_exporter.ExporterHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            health = json.loads(
                urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz")
                .read()
                .decode()
            )
            self.assertEqual(health["status"], "ok")
            metrics_body = (
                urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics")
                .read()
                .decode()
            )
            self.assertIn("huawei_ont_up", metrics_body)
            self.assertIn("# TYPE huawei_ont_pon_bytes_total counter", metrics_body)
            self.assertIn("# TYPE huawei_ont_lan_port_packets_total counter", metrics_body)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
