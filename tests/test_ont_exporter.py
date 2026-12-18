import math
import unittest
from unittest.mock import MagicMock, patch

import pexpect
from prometheus_client import REGISTRY

import ont_exporter


def sample_value(metric_name: str, labels: dict | None = None):
    return REGISTRY.get_sample_value(metric_name, labels or {})


class TestParsers(unittest.TestCase):
    def setUp(self):
        ont_exporter.clear_stale_metrics()

    def test_parse_optic_bias_current_and_negative_rx(self):
        output = """
        RxPower      : -18.42 (dBm)
        TxPower      : 2.15 (dBm)
        Temperature  : 46.5 (C)
        Voltage      : 3310 (mV)
        BiasCurrent  : 14.2 (mA)
        """
        ont_exporter.parse_optic(output)
        self.assertAlmostEqual(sample_value("huawei_ont_optic_rx_power_dbm"), -18.42)
        self.assertAlmostEqual(sample_value("huawei_ont_optic_tx_power_dbm"), 2.15)
        self.assertAlmostEqual(sample_value("huawei_ont_optic_temperature_celsius"), 46.5)
        self.assertAlmostEqual(sample_value("huawei_ont_optic_voltage_mv"), 3310.0)
        self.assertAlmostEqual(sample_value("huawei_ont_optic_bias_current_ma"), 14.2)

    def test_parse_optic_short_bias_key(self):
        ont_exporter.parse_optic("Bias : 11.8")
        self.assertAlmostEqual(sample_value("huawei_ont_optic_bias_current_ma"), 11.8)

    def test_parse_sysinfo(self):
        output = "CpuUsed = 12.5 %\nMemUsed = 48.2 %\n"
        ont_exporter.parse_sysinfo(output)
        self.assertAlmostEqual(sample_value("huawei_ont_cpu_usage_percent"), 12.5)
        self.assertAlmostEqual(sample_value("huawei_ont_memory_usage_percent"), 48.2)

    def test_parse_memory(self):
        output = "             total       used       free     shared    buffers\nMem:        256000     128000     128000       1024       8192\n"
        ont_exporter.parse_memory(output)
        self.assertEqual(sample_value("huawei_ont_memory_total_bytes"), 256000 * 1024)
        self.assertEqual(sample_value("huawei_ont_memory_used_bytes"), 128000 * 1024)
        self.assertEqual(sample_value("huawei_ont_memory_free_bytes"), 128000 * 1024)

    def test_parse_board_temps_ignores_status_fields(self):
        output = """
        CPU Temp : 58
        BoardTemperature = 52.5 (C)
        success : 1
        retcode = 0
        """
        ont_exporter.parse_board_temps(output)
        self.assertEqual(
            sample_value("huawei_ont_board_temperature_celsius", {"sensor": "cpu_temp"}),
            58.0,
        )
        self.assertEqual(
            sample_value(
                "huawei_ont_board_temperature_celsius", {"sensor": "boardtemperature"}
            ),
            52.5,
        )
        self.assertIsNone(
            sample_value("huawei_ont_board_temperature_celsius", {"sensor": "success"})
        )
        self.assertIsNone(
            sample_value("huawei_ont_board_temperature_celsius", {"sensor": "retcode"})
        )

    def test_clear_stale_metrics(self):
        ont_exporter.parse_optic("RxPower : -19.0")
        ont_exporter.parse_board_temps("CPU Temp : 55")
        ont_exporter.clear_stale_metrics()

        self.assertTrue(math.isnan(sample_value("huawei_ont_optic_rx_power_dbm")))
        self.assertIsNone(
            sample_value("huawei_ont_board_temperature_celsius", {"sensor": "cpu_temp"})
        )


class TestSshScrape(unittest.TestCase):
    def test_build_ssh_args(self):
        args = ont_exporter.build_ssh_args("192.168.100.1", "root", 15)
        self.assertEqual(args[-1], "root@192.168.100.1")
        self.assertIn("PubkeyAuthentication=no", args)
        self.assertIn("ConnectTimeout=10", args)
        self.assertIn("HostKeyAlgorithms=ssh-rsa", args)

    def test_scrape_ont_success_with_ssh_password_and_login_prompt(self):
        child = MagicMock()
        # 0: SSH password prompt, 0: Login prompt, then Password:/WAP>/SU_WAP> + 4 cmds + quit EOF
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
            0,  # quit -> EOF
        ]
        type(child).before = unittest.mock.PropertyMock(
            side_effect=[
                "RxPower : -20.1\nTxPower : 2.3\n",
                "CpuUsed = 9.0\nMemUsed = 40.0\n",
                "Mem: 1000 400 600\n",
                "CPU Temp : 51\n",
            ]
        )

        before_ok = sample_value("huawei_ont_scrapes_total", {"result": "success"}) or 0.0

        with patch("ont_exporter.pexpect.spawn", return_value=child) as mock_spawn:
            ont_exporter.scrape_ont()

        mock_spawn.assert_called_once()
        self.assertEqual(mock_spawn.call_args[0][0], "ssh")
        self.assertEqual(sample_value("huawei_ont_up"), 1.0)
        self.assertAlmostEqual(sample_value("huawei_ont_optic_rx_power_dbm"), -20.1)
        self.assertAlmostEqual(sample_value("huawei_ont_cpu_usage_percent"), 9.0)
        self.assertEqual(sample_value("huawei_ont_memory_total_bytes"), 1000 * 1024)
        self.assertEqual(
            sample_value("huawei_ont_board_temperature_celsius", {"sensor": "cpu_temp"}),
            51.0,
        )
        self.assertGreater(sample_value("huawei_ont_last_scrape_timestamp_seconds"), 0.0)
        self.assertGreaterEqual(sample_value("huawei_ont_scrape_duration_seconds"), 0.0)
        self.assertEqual(
            sample_value("huawei_ont_scrapes_total", {"result": "success"}),
            before_ok + 1.0,
        )
        child.close.assert_called_once_with()

    def test_scrape_ont_failure_clears_stale_metrics(self):
        ont_exporter.parse_optic("RxPower : -17.5")
        ont_exporter.parse_board_temps("CPU Temp : 50")

        child = MagicMock()
        child.expect.side_effect = pexpect.TIMEOUT("timed out waiting for prompt")
        before_err = sample_value("huawei_ont_scrapes_total", {"result": "error"}) or 0.0

        with patch("ont_exporter.pexpect.spawn", return_value=child):
            ont_exporter.scrape_ont()

        self.assertEqual(sample_value("huawei_ont_up"), 0.0)
        self.assertTrue(math.isnan(sample_value("huawei_ont_optic_rx_power_dbm")))
        self.assertIsNone(
            sample_value("huawei_ont_board_temperature_celsius", {"sensor": "cpu_temp"})
        )
        self.assertEqual(
            sample_value("huawei_ont_scrapes_total", {"result": "error"}),
            before_err + 1.0,
        )
        child.close.assert_called_once_with(force=True)


if __name__ == "__main__":
    unittest.main()
