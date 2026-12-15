"""QR pairing with stale ADB discovery and existing USB / TLS transports."""

import itertools
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from adbpilot.client import AdbClient
from adbpilot.errors import AdbCommandError, AdbPairingError, DeviceSelectionError
from adbpilot.models import AdbWifiCapabilities, CommandResult, Device, WirelessPairingResult
from adbpilot.platform_adapter import PlatformAdapter


PAIR = "studio-test _adb-tls-pairing._tcp 192.0.2.8:37000\n"
PAIR_CONFLICT = "studio-test (2) _adb-tls-pairing._tcp 192.0.2.8:37100\n"
TARGET = "adb-target _adb-tls-connect._tcp 192.0.2.8:38000\n"
TARGET_CONFLICT = "adb-target (2) _adb-tls-connect._tcp 192.0.2.8:33961\n"
OTHER = "adb-other _adb-tls-connect._tcp 192.0.2.9:38000\n"


class QrDiscoveryTests(unittest.TestCase):
    def setUp(self):
        with patch.object(PlatformAdapter, "resolve_adb", return_value=Path("/test/adb")):
            client = self.client = AdbClient()
        client.platform_adapter = Mock(system="darwin")
        self.resolve = client.platform_adapter.resolve_qr_service
        self.resolve.return_value = None
        client.mdns_services = Mock(return_value="")
        client.wifi_capabilities = Mock(return_value=AdbWifiCapabilities("adb", "", supports_pair=True))
        client._run_with_input = Mock(return_value=CommandResult((), 0, "Successfully paired [guid=adb-target]", ""))
        client.devices = Mock(return_value=[Device("usb-tablet", "device")])
        client.connect = Mock(return_value="connected")
        client.run = Mock(side_effect=AssertionError("unexpected ADB command"))
        client._record = Mock()
        self.progress = []
        self.cancel = threading.Event()

    def scan(self, timeout=30):
        with patch("adbpilot.client.time.monotonic", side_effect=itertools.count()), patch("adbpilot.client.time.sleep"):
            return self.client.pair_by_qr(
                "studio-test", "private-password", timeout=timeout,
                progress=self.progress.append, cancelled=self.cancel.is_set,
            )

    def test_bonjour_pairs_then_connects_without_restarting_server(self):
        self.resolve.side_effect = ["192.0.2.8:37000", "192.0.2.8:38000"]
        self.assertIn("connected", self.scan())
        self.assertEqual([c.args for c in self.resolve.call_args_list], [
            ("studio-test", "_adb-tls-pairing._tcp"),
            ("adb-target", "_adb-tls-connect._tcp"),
        ])
        self.assertEqual(self.client._run_with_input.call_args.args[0], ["pair", "192.0.2.8:37000"])
        self.client.connect.assert_called_once_with("192.0.2.8:38000")
        self.client.run.assert_not_called()
        logs = str(self.progress) + str(self.client._record.call_args_list)
        self.assertIn("Bonjour", logs)
        for secret in ("studio-test", "private-password", "adb-target"):
            self.assertNotIn(secret, logs)

    def test_initial_address_is_valid_after_pair_and_unrelated_service_is_ignored(self):
        self.client.mdns_services.side_effect = [TARGET, PAIR + TARGET + OTHER, OTHER + TARGET]
        self.scan()
        self.client.connect.assert_called_once_with("192.0.2.8:38000")
        self.assertEqual(self.resolve.call_args.args, ("adb-target", "_adb-tls-connect._tcp"))

    def test_automatic_tls_connection_finishes_without_duplicate_connect(self):
        self.client.mdns_services.side_effect = [TARGET, TARGET + PAIR]
        target = Device("adb-target._adb-tls-connect._tcp", "device")
        self.client.devices.side_effect = [[Device("usb-tablet", "device")], [target]]
        self.assertIn("已自动连接", self.scan())
        self.assertEqual(self.client.devices.call_args_list, [call(deduplicate=False)] * 2)
        self.assertNotIn("adb-target", str(self.client._record.call_args_list))
        self.client.connect.assert_not_called()
        self.resolve.assert_not_called()

    def test_empty_adb_snapshot_does_not_hide_late_tls_arrival(self):
        self.client.mdns_services.side_effect = ["", PAIR, "", ""]
        target = Device("adb-target._adb-tls-connect._tcp", "device")
        self.client.devices.side_effect = [[], [], [], [target]]
        self.assertIn("已自动连接", self.scan())
        self.client.connect.assert_not_called()

    def test_no_guid_can_use_same_host_but_not_other_existing_phone(self):
        self.client._run_with_input.return_value = CommandResult((), 0, "Successfully paired", "")
        self.client.mdns_services.return_value = TARGET + OTHER + PAIR
        self.scan()
        self.client.connect.assert_called_once_with("192.0.2.8:38000")

    def test_cancellation_during_bonjour_aborts_before_pair(self):
        def cancel(*args, **kwargs):
            self.cancel.set()
            return "192.0.2.8:37000"

        self.resolve.side_effect = cancel
        with self.assertRaisesRegex(DeviceSelectionError, "已取消"):
            self.scan()
        self.client._run_with_input.assert_not_called()
        self.client.connect.assert_not_called()

    def test_timeout_differentiates_missing_scan_and_missing_target_without_raw_snapshot(self):
        self.client.mdns_services.return_value = OTHER
        with self.assertRaisesRegex(DeviceSelectionError, "未发现扫码配对服务"):
            self.scan()
        self.client.mdns_services.return_value = PAIR + OTHER
        with self.assertRaisesRegex(DeviceSelectionError, "配对成功.*连接地址"):
            self.scan()
        self.assertNotIn("adb-other", str(self.progress))
        self.assertNotIn("adb-other", str(self.client._record.call_args_list))
        self.client.connect.assert_not_called()

    def test_rejected_qr_prompts_for_a_new_qr_instead_of_a_numeric_code(self):
        self.client._run_with_input.return_value = CommandResult((), 1, "failed", "")
        self.client.mdns_services.return_value = PAIR
        with self.assertRaisesRegex(AdbPairingError, "重新生成二维码"):
            self.scan()
        self.client.connect.assert_not_called()

    def test_ambiguous_pair_does_not_fall_through_to_connect(self):
        self.client._run_with_input.return_value = CommandResult((), 0, "", "")
        self.client.mdns_services.return_value = PAIR + TARGET
        with self.assertRaisesRegex(DeviceSelectionError, "配对结果无法确认"):
            self.scan()
        self.client.connect.assert_not_called()

    def test_conflict_suffixed_pairing_service_still_pairs_and_connects(self):
        self.client.mdns_services.return_value = (
            "studio-test (2) _adb-tls-pairing._tcp 192.0.2.8:37000\n" + TARGET
        )
        self.scan()
        self.assertEqual(self.client._run_with_input.call_args.args[0], ["pair", "192.0.2.8:37000"])
        self.client.connect.assert_called_once_with("192.0.2.8:38000")
        self.assertIn("冲突后缀", str(self.progress))

    def test_empty_adb_discovery_restarts_current_server_and_continues(self):
        self.client.devices.return_value = []
        restarted = False

        def restart():
            nonlocal restarted
            restarted = True

        def mdns():
            return PAIR + TARGET if restarted else ""

        self.client.restart_current_server = Mock(side_effect=restart)
        self.client.mdns_services.side_effect = mdns
        self.scan()
        self.client.restart_current_server.assert_called_once()
        self.client.run.assert_not_called()
        self.assertIn("重启 ADB Server", str(self.progress))
        self.client.connect.assert_called_once_with("192.0.2.8:38000")

    def test_existing_devices_skip_qr_server_restart(self):
        self.client.restart_current_server = Mock()
        with self.assertRaisesRegex(DeviceSelectionError, "未发现扫码配对服务"):
            self.scan(timeout=15)
        self.client.restart_current_server.assert_not_called()
        self.assertIn("跳过自动重启 ADB", str(self.progress))

    def test_empty_discovery_restarts_are_bounded_when_nothing_appears(self):
        self.client.devices.return_value = []
        self.client.restart_current_server = Mock()
        with self.assertRaisesRegex(DeviceSelectionError, "未发现扫码配对服务"):
            self.scan(timeout=120)
        self.assertEqual(self.client.restart_current_server.call_count, 2)
        self.client.connect.assert_not_called()

    def test_pairing_retries_next_candidate_when_first_address_is_unreachable(self):
        self.client.mdns_services.return_value = PAIR + PAIR_CONFLICT + TARGET
        self.client.pair = Mock(side_effect=[
            AdbPairingError("unreachable", 1, "", "", category="pair_unreachable"),
            WirelessPairingResult("paired_waiting_for_connect", True, False, "192.0.2.8:37000",
                                  paired_guid="adb-target"),
        ])
        self.scan()
        self.assertEqual([call.args[0] for call in self.client.pair.call_args_list], [
            "192.0.2.8:37100", "192.0.2.8:37000",
        ])
        self.assertIn("尝试下一个地址", str(self.progress))
        self.client.connect.assert_called_once_with("192.0.2.8:38000")

    def test_rejected_pair_does_not_retry_other_pairing_candidate(self):
        self.client.mdns_services.return_value = PAIR + PAIR_CONFLICT + TARGET
        self.client.pair = Mock(side_effect=AdbPairingError(
            "rejected", 1, "", "", category="pair_rejected",
        ))
        with self.assertRaises(AdbPairingError):
            self.scan()
        self.client.pair.assert_called_once_with(
            "192.0.2.8:37100", "private-password",
            wait_for_device_seconds=2, allow_qr_secret=True,
        )
        self.client.connect.assert_not_called()

    def test_conflict_connect_instance_is_tried_before_stale_exact_instance(self):
        self.client.mdns_services.return_value = PAIR + TARGET + TARGET_CONFLICT
        self.scan()
        self.client.connect.assert_called_once_with("192.0.2.8:33961", record_failure=False)

    def test_unicast_mdns_fallback_works_when_adb_cannot_see_wireless_services(self):
        self.client.platform_adapter.system = "windows"
        self.resolve.side_effect = ["192.0.2.8:37000", "192.0.2.8:38000"]
        self.assertIn("connected", self.scan())
        self.assertEqual(self.client._run_with_input.call_args.args[0], ["pair", "192.0.2.8:37000"])
        self.client.connect.assert_called_once_with("192.0.2.8:38000")
        self.assertIn("mDNS", str(self.progress))
        for secret in ("studio-test", "private-password", "adb-target"):
            self.assertNotIn(secret, str(self.progress))

    def test_conflict_suffixed_connect_instances_stop_after_first_success(self):
        self.client.platform_adapter.system = "windows"
        self.client.platform_adapter.resolve_qr_services = Mock(side_effect=[
            ["192.0.2.8:37000"],
            ["192.0.2.8:33961", "192.0.2.8:33343"],
        ])
        result = self.scan()
        self.client.connect.assert_called_once_with("192.0.2.8:33961", record_failure=False)
        self.assertIn("192.0.2.8:33961: connected", result)
        self.assertNotIn("部分设备连接失败", result)

    def test_failed_connect_candidate_falls_back_to_next_address(self):
        self.client.platform_adapter.system = "windows"
        self.client.platform_adapter.resolve_qr_services = Mock(side_effect=[
            ["192.0.2.8:37000"],
            ["192.0.2.8:33961", "192.0.2.8:33343"],
        ])
        self.client.connect = Mock(side_effect=[AdbCommandError("refused", 1, "", ""), "connected"])
        result = self.scan()
        self.assertEqual(self.client.connect.call_args_list, [
            call("192.0.2.8:33961", record_failure=False),
            call("192.0.2.8:33343", record_failure=False),
        ])
        self.assertIn("192.0.2.8:33343: connected", result)
        self.assertNotIn("部分设备连接失败", result)


class BonjourResolverTests(unittest.TestCase):
    lookup = ("11:12:11.442 studio-test._adb-tls-pairing._tcp.local. can be reached at "
              "Android-4.local.:37000 (interface 18) Flags: 1\n")
    address = "11:12:14.446 Add 40000002 18 Android-4.local. 192.0.2.8 120\n"

    def setUp(self):
        self.adapter = PlatformAdapter()
        self.adapter.system = "darwin"
        self.adapter._dns_sd = Mock()
        self.adapter._resolve_qr_services_unicast = Mock(return_value=[])

    def resolve(self):
        return self.adapter.resolve_qr_service("studio-test", "_adb-tls-pairing._tcp", cancelled=lambda: False)

    def test_lookup_is_scoped_to_instance_host_and_interface(self):
        unrelated = self.address.replace(" 18 ", " 8 ").replace(".8 ", ".9 ")
        self.adapter._dns_sd.side_effect = [[self.lookup], [self.address + unrelated]]
        self.assertEqual(self.resolve(), "192.0.2.8:37000")
        self.assertEqual(self.adapter._dns_sd.call_args_list[1].args[0], [["-G", "v4", "Android-4.local."]])

    def test_reject_unrelated_instances_invalid_ports_and_ambiguous_or_removed_addresses(self):
        for lookup, address in (
            (self.lookup.replace("studio-test", "studio-other"), self.address),
            (self.lookup.replace("37000", "65536"), self.address),
            (self.lookup, self.address.replace("Android-4", "other")),
            (self.lookup, self.address + self.address.replace("Add", "Rmv")),
            (self.lookup, self.address + self.address.replace(".8 ", ".9 ")),
            (self.lookup, self.address.replace("192.0.2.8", "127.0.0.1")),
        ):
            with self.subTest(lookup=lookup, address=address):
                self.adapter._dns_sd.side_effect = [[lookup], [address]]
                self.assertIsNone(self.resolve())

    def test_unsupported_bonjour_platform_uses_unicast_mdns_fallback(self):
        self.adapter.system = "windows"
        self.adapter._resolve_qr_services_unicast.return_value = ["192.0.2.8:37000", "192.0.2.8:33961"]
        self.assertEqual(
            self.adapter.resolve_qr_services("studio-test", "_adb-tls-pairing._tcp", cancelled=lambda: False),
            ["192.0.2.8:37000", "192.0.2.8:33961"],
        )
        self.assertEqual(self.resolve(), "192.0.2.8:37000")
        self.adapter._dns_sd.assert_not_called()
        self.assertEqual(self.adapter._resolve_qr_services_unicast.call_count, 2)

    def test_darwin_uses_unicast_fallback_when_dns_sd_returns_nothing(self):
        self.adapter._dns_sd.return_value = [""]
        self.adapter._resolve_qr_services_unicast.return_value = ["192.0.2.8:37000"]
        self.assertEqual(self.resolve(), "192.0.2.8:37000")
        self.adapter._resolve_qr_services_unicast.assert_called_once()

    def test_darwin_prefers_conflict_variants_over_stale_dns_sd_address(self):
        self.adapter._dns_sd.side_effect = [[self.lookup], [self.address]]
        self.adapter._resolve_qr_services_unicast.return_value = [
            "192.0.2.8:33961", "192.0.2.8:37000",
        ]
        self.assertEqual(
            self.adapter.resolve_qr_services("studio-test", "_adb-tls-connect._tcp", cancelled=lambda: False),
            ["192.0.2.8:33961", "192.0.2.8:37000"],
        )
