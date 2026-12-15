"""Unicast-response mDNS fallback used when ADB cannot receive multicast."""

import itertools
import socket
import struct
import unittest
from unittest.mock import Mock, patch

from adbpilot.mdns_query import (
    MdnsRecord,
    _conflict_order,
    _encode_name,
    _resolved_addresses,
    parse_mdns_records,
    resolve_service_instance,
)


def mdns_response() -> tuple[bytes, dict[str, int]]:
    """Build PTR + SRV + compressed A records for studio-test on 192.0.2.8:37000."""
    service = "_adb-tls-pairing._tcp.local"
    instance = "studio-test._adb-tls-pairing._tcp.local"
    host = "Phone.local"

    body = bytearray(b"\x12\x34\x84\x00\x00\x00\x00\x03\x00\x00\x00\x00")
    # PTR record
    body += _encode_name(service) + struct.pack("!HHIH", 12, 1, 120, len(_encode_name(instance)))
    body += _encode_name(instance)
    # SRV record
    body += _encode_name(instance)
    host_offset = len(body) + 10 + 6
    srv_target = _encode_name(host)
    body += struct.pack("!HHIH", 33, 1, 120, 6 + len(srv_target))
    body += struct.pack("!HHH", 0, 0, 37000) + srv_target
    # A record using a compression pointer to the SRV target name.
    assert host_offset < 0x3FFF
    body += struct.pack("!H", 0xC000 | host_offset)
    body += struct.pack("!HHIH", 1, 1, 120, 4) + bytes([192, 0, 2, 8])
    return bytes(body), {"host_offset": host_offset}


class FakeSocket:
    def __init__(self, packets):
        self.packets = list(packets)
        self.sent = []
        self.closed = False

    def setsockopt(self, *args):
        pass

    def bind(self, address):
        self.bound = address

    def settimeout(self, timeout):
        pass

    def sendto(self, data, address):
        self.sent.append((data, address))
        return len(data)

    def recvfrom(self, size):
        if self.packets:
            return self.packets.pop(0), ("192.0.2.8", 5353)
        raise socket.timeout()

    def close(self):
        self.closed = True


class MdnsQueryTests(unittest.TestCase):
    def test_parses_ptr_srv_and_compressed_a_records(self):
        packet, details = mdns_response()
        records = parse_mdns_records(packet)
        self.assertIn(MdnsRecord("PTR", "_adb-tls-pairing._tcp.local",
                                 "studio-test._adb-tls-pairing._tcp.local"), records)
        self.assertIn(MdnsRecord("SRV", "studio-test._adb-tls-pairing._tcp.local",
                                 ("phone.local", 37000)), records)
        self.assertIn(MdnsRecord("A", "phone.local", "192.0.2.8"), records)

    def test_resolves_instance_with_unicast_response_queries(self):
        packet, _ = mdns_response()
        fake = FakeSocket([packet])

        def ready(readers, _writers, _errors, _timeout):
            return ([socket for socket in readers if socket.packets], [], [])

        with patch("adbpilot.mdns_query.time.monotonic", side_effect=itertools.count(0, 0.1)):
            address = resolve_service_instance(
                "studio-test", "_adb-tls-pairing._tcp",
                socket_factory=lambda *args: fake,
                interfaces=["192.0.2.8"],
                select_func=ready,
            )
        self.assertEqual(address, "192.0.2.8:37000")
        self.assertEqual(fake.bound, ("192.0.2.8", 5353))
        self.assertTrue(fake.closed)
        self.assertGreaterEqual(len(fake.sent), 2)
        for data, target in fake.sent:
            self.assertEqual(target, ("224.0.0.251", 5353))
            qtype, qclass = struct.unpack("!HH", data[-4:])
            self.assertIn(qtype, {1, 12, 33})
            self.assertEqual(qclass, 0x8001)

    def test_rejects_invalid_input_without_opening_a_socket(self):
        factory = Mock(side_effect=AssertionError("socket should not be opened"))
        self.assertIsNone(resolve_service_instance("studio-test", "bad._tcp", socket_factory=factory))
        self.assertIsNone(resolve_service_instance("../secret", "_adb-tls-pairing._tcp", socket_factory=factory))
        self.assertIsNone(resolve_service_instance(
            "studio-test", "_adb-tls-pairing._tcp", cancelled=lambda: True, socket_factory=factory,
        ))
        factory.assert_not_called()

    def test_conflict_suffix_instances_are_preferred_newest_first(self):
        self.assertEqual(_conflict_order("studio-test._adb-tls-pairing._tcp.local", "studio-test", "_adb-tls-pairing._tcp"), 0)
        self.assertEqual(_conflict_order("studio-test (2)._adb-tls-pairing._tcp.local", "studio-test", "_adb-tls-pairing._tcp"), 2)
        self.assertIsNone(_conflict_order("studio-test (1)._adb-tls-pairing._tcp.local", "studio-test", "_adb-tls-pairing._tcp"))
        self.assertIsNone(_conflict_order("studio-other._adb-tls-pairing._tcp.local", "studio-test", "_adb-tls-pairing._tcp"))
        services = {
            "studio-test._adb-tls-connect._tcp.local": ("phone.local", 33343, 0),
            "studio-test (2)._adb-tls-connect._tcp.local": ("phone.local", 33961, 2),
        }
        self.assertEqual(
            _resolved_addresses(services, {"phone.local": {"192.0.2.8"}}),
            ["192.0.2.8:33961", "192.0.2.8:33343"],
        )

    def test_ignores_unrelated_instances_and_missing_records(self):
        packet, _ = mdns_response()
        fake = FakeSocket([packet])
        clock = [0.0]

        def now():
            clock[0] += 0.05
            return clock[0]

        def ready(readers, _writers, _errors, _timeout):
            return ([socket for socket in readers if socket.packets], [], [])

        with patch("adbpilot.mdns_query.time.monotonic", side_effect=now):
            address = resolve_service_instance(
                "studio-other", "_adb-tls-pairing._tcp", timeout=0.3,
                socket_factory=lambda *args: fake,
                interfaces=["192.0.2.8"],
                select_func=ready,
            )
        self.assertIsNone(address)
        self.assertTrue(fake.packets == [])
        self.assertTrue(fake.closed)
