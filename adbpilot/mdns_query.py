"""Bounded mDNS lookup that asks responders for unicast replies.

ADB's own mDNS client cannot discover services when inbound multicast is
blocked (for example a Windows Public network profile or firewall rule).
Standard mDNS supports a QU bit that lets the responder answer directly to the
querying socket; the resulting address can still be used for adb pair/connect.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import struct
import time
from dataclasses import dataclass
from typing import Callable

MDNS_MULTICAST = ("224.0.0.251", 5353)
TLS_SERVICE_TYPES = ("_adb-tls-pairing._tcp", "_adb-tls-connect._tcp")
INSTANCE_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}")


@dataclass(frozen=True)
class MdnsRecord:
    kind: str
    name: str
    value: object


def _normalize_name(name: str) -> str:
    return name.rstrip(".").lower()


def _encode_name(name: str) -> bytes:
    encoded = bytearray()
    for label in name.strip(".").split("."):
        raw = label.encode("ascii")
        encoded.append(len(raw))
        encoded.extend(raw)
    encoded.append(0)
    return bytes(encoded)


def _read_name(data: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    end = offset
    jumped = False
    for _ in range(64):
        if offset >= len(data):
            break
        length = data[offset]
        if length == 0:
            offset += 1
            if not jumped:
                end = offset
            break
        if length & 0xC0 == 0xC0:
            if offset + 1 >= len(data):
                break
            pointer = struct.unpack("!H", data[offset:offset + 2])[0] & 0x3FFF
            if pointer >= len(data):
                break
            if not jumped:
                end = offset + 2
                jumped = True
            offset = pointer
            continue
        offset += 1
        if offset + length > len(data):
            break
        labels.append(data[offset:offset + length].decode("utf-8", "replace"))
        offset += length
        if not jumped:
            end = offset
    return ".".join(labels), end


def parse_mdns_records(data: bytes) -> list[MdnsRecord]:
    """Parse the answer/authority/additional records of one mDNS message."""
    if len(data) < 12:
        return []
    question_count, answer_count, authority_count, additional_count = struct.unpack("!HHHH", data[4:12])
    offset = 12
    for _ in range(question_count):
        _, offset = _read_name(data, offset)
        offset += 4
    records: list[MdnsRecord] = []
    for _ in range(answer_count + authority_count + additional_count):
        name, offset = _read_name(data, offset)
        if offset + 10 > len(data):
            break
        rtype, _rclass, _ttl, rdlength = struct.unpack("!HHIH", data[offset:offset + 10])
        offset += 10
        end = offset + rdlength
        if end > len(data):
            break
        if rtype == 12:  # PTR
            target, _ = _read_name(data, offset)
            records.append(MdnsRecord("PTR", _normalize_name(name), _normalize_name(target)))
        elif rtype == 33 and rdlength >= 6:  # SRV
            _priority, _weight, port = struct.unpack("!HHH", data[offset:offset + 6])
            target, _ = _read_name(data, offset + 6)
            records.append(MdnsRecord("SRV", _normalize_name(name), (_normalize_name(target), port)))
        elif rtype == 1 and rdlength == 4:  # A
            address = str(ipaddress.IPv4Address(data[offset:offset + 4]))
            records.append(MdnsRecord("A", _normalize_name(name), address))
        elif rtype == 28 and rdlength == 16:  # AAAA
            address = str(ipaddress.IPv6Address(data[offset:offset + 16]))
            records.append(MdnsRecord("AAAA", _normalize_name(name), address))
        offset = end
    return records


def _build_query(name: str, qtype: int, ident: int) -> bytes:
    header = struct.pack("!HHHHHH", ident, 0, 1, 0, 0, 0)
    # QCLASS IN with the QU (unicast response) bit.
    question = _encode_name(name) + struct.pack("!HH", qtype, 0x8001)
    return header + question


def _resolved_address(services: dict[str, int], addresses: dict[str, set[str]]) -> str | None:
    pairs: set[tuple[str, int]] = set()
    for host, port in services.items():
        for text in addresses.get(host, ()):
            try:
                address = ipaddress.IPv4Address(text)
            except ValueError:
                continue
            if (address.is_loopback or address.is_unspecified or address.is_multicast
                    or address.is_link_local or address.is_reserved):
                continue
            pairs.add((str(address), port))
    if len(pairs) != 1:
        return None
    host, port = pairs.pop()
    return f"{host}:{port}"


def resolve_service_instance(
    instance_name: str,
    service_type: str,
    *,
    timeout: float = 1.2,
    cancelled: Callable[[], bool] = lambda: False,
    socket_factory: Callable[..., socket.socket] | None = None,
) -> str | None:
    """Resolve one exact mDNS instance to an IPv4 `host:port` address."""
    if (service_type not in TLS_SERVICE_TYPES or not INSTANCE_NAME.fullmatch(instance_name)
            or cancelled()):
        return None
    factory = socket_factory or socket.socket
    try:
        sock = factory(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    except OSError:
        return None
    try:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        except OSError:
            pass
        try:
            sock.bind(("", 5353))
        except OSError:
            try:
                sock.bind(("", 0))
            except OSError:
                return None

        deadline = time.monotonic() + max(0.1, min(timeout, 5))
        target = _normalize_name(f"{instance_name}.{service_type}.local")
        pending_hosts: set[str] = set()
        services: dict[str, int] = {}
        addresses: dict[str, set[str]] = {}
        next_send = 0.0
        ident = 0x4D44

        def send_queries() -> None:
            nonlocal ident
            queries = [(f"{service_type}.local", 12), (target, 33)]
            queries.extend((host, 1) for host in pending_hosts)
            for qname, qtype in queries:
                sock.sendto(_build_query(qname, qtype, ident), MDNS_MULTICAST)
                ident = (ident + 1) & 0xFFFF

        while time.monotonic() < deadline:
            if cancelled():
                return None
            now = time.monotonic()
            if now >= next_send:
                try:
                    send_queries()
                except OSError:
                    return None
                next_send = now + max(0.25, max(0.1, min(timeout, 5)) / 3)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                sock.settimeout(min(0.2, max(remaining, 0.01)))
            except OSError:
                pass
            try:
                data, _address = sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                return None
            for record in parse_mdns_records(data):
                if record.kind == "SRV" and record.name == target:
                    host, port = record.value  # type: ignore[misc]
                    if host and 1 <= int(port) <= 65535:
                        services[str(host)] = int(port)
                        pending_hosts.add(str(host))
                elif record.kind in {"A", "AAAA"}:
                    addresses.setdefault(record.name, set()).add(str(record.value))
            found = _resolved_address(services, addresses)
            if found:
                return found
        return _resolved_address(services, addresses)
    finally:
        try:
            sock.close()
        except OSError:
            pass
