"""Bounded mDNS lookup that asks responders for unicast replies.

ADB's own mDNS client cannot discover services when inbound multicast is
blocked (for example a Windows Public network profile or firewall rule).
Standard mDNS supports a QU bit that lets the responder answer directly to the
querying socket; the resulting address can still be used for adb pair/connect.
"""

from __future__ import annotations

import ipaddress
import re
import select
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


def _resolved_addresses(
    services: dict[str, tuple[str, int, int]], addresses: dict[str, set[str]],
) -> list[str]:
    result: list[str] = []
    # A higher Android conflict suffix is newer, so try it before older instances.
    ordered = sorted(services.items(), key=lambda item: (
        -item[1][2] if item[1][2] > 0 else 0, item[1][0], item[1][1],
    ))
    for _instance, (host, port, _order) in ordered:
        for text in sorted(addresses.get(host, ())):
            try:
                address = ipaddress.IPv4Address(text)
            except ValueError:
                continue
            if (address.is_loopback or address.is_unspecified or address.is_multicast
                    or address.is_link_local or address.is_reserved):
                continue
            value = f"{address}:{port}"
            if value not in result:
                result.append(value)
    return result


def _conflict_order(record_name: str, instance_name: str, service_type: str) -> int | None:
    """Return 0 for the exact instance, Android's suffix number, or None."""
    instance = _normalize_name(instance_name)
    suffix = "." + _normalize_name(f"{service_type}.local")
    if record_name == instance + suffix:
        return 0
    match = re.fullmatch(re.escape(instance) + r"\s*\((\d+)\)" + re.escape(suffix), record_name)
    if match and int(match.group(1)) >= 2:
        return int(match.group(1))
    return None


def _candidate_ipv4_addresses() -> list[str]:
    """Local IPv4 interfaces that can carry an mDNS query, default route first."""
    addresses: list[str] = []

    def add(text: str) -> None:
        try:
            address = ipaddress.IPv4Address(text)
        except ValueError:
            return
        if (address.is_loopback or address.is_unspecified or address.is_multicast
                or address.is_link_local):
            return
        value = str(address)
        if value not in addresses:
            addresses.append(value)

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_DGRAM):
            add(info[4][0])
    except OSError:
        pass
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # UDP connect performs route selection without sending any packet.
            probe.connect(("8.8.8.8", 80))
            add(probe.getsockname()[0])
        finally:
            probe.close()
    except OSError:
        pass
    return addresses


def _open_interface_sockets(
    socket_factory: Callable[..., socket.socket], interfaces: list[str],
) -> list[socket.socket]:
    sockets: list[socket.socket] = []
    for address in interfaces:
        try:
            sock = socket_factory(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        except OSError:
            continue
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(address))
            sock.bind((address, 5353))
        except OSError:
            try:
                sock.close()
            except OSError:
                pass
            continue
        sockets.append(sock)
    if sockets:
        return sockets
    try:
        sock = socket_factory(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    except OSError:
        return []
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        try:
            sock.bind(("", 5353))
        except OSError:
            sock.bind(("", 0))
    except OSError:
        try:
            sock.close()
        except OSError:
            pass
        return []
    return [sock]


def resolve_service_instances(
    instance_name: str,
    service_type: str,
    *,
    timeout: float = 1.2,
    cancelled: Callable[[], bool] = lambda: False,
    socket_factory: Callable[..., socket.socket] | None = None,
    interfaces: list[str] | None = None,
    select_func: Callable[..., tuple[list[socket.socket], list, list]] | None = None,
) -> list[str]:
    """Resolve the instance and its Android conflict variants to IPv4 addresses."""
    if (service_type not in TLS_SERVICE_TYPES or not INSTANCE_NAME.fullmatch(instance_name)
            or cancelled()):
        return []
    factory = socket_factory or socket.socket
    candidates = interfaces if interfaces is not None else _candidate_ipv4_addresses()
    sockets = _open_interface_sockets(factory, candidates)
    if not sockets:
        return []
    selector = select_func or select.select
    try:
        deadline = time.monotonic() + max(0.1, min(timeout, 5))
        service_domain = _normalize_name(f"{service_type}.local")
        target = _normalize_name(f"{instance_name}.{service_type}.local")
        pending_instances: set[str] = set()
        pending_hosts: set[str] = set()
        services: dict[str, tuple[str, int, int]] = {}
        addresses: dict[str, set[str]] = {}
        next_send = 0.0
        ident = 0x4D44

        def send_queries() -> None:
            nonlocal ident
            queries = [(service_domain, 12)]
            queries.extend((instance, 33) for instance in {target, *pending_instances})
            queries.extend((host, 1) for host in pending_hosts)
            for sock in list(sockets):
                for qname, qtype in queries:
                    try:
                        sock.sendto(_build_query(qname, qtype, ident), MDNS_MULTICAST)
                    except OSError:
                        continue
                    ident = (ident + 1) & 0xFFFF

        while time.monotonic() < deadline:
            if cancelled():
                return []
            now = time.monotonic()
            if now >= next_send:
                send_queries()
                next_send = now + max(0.25, max(0.1, min(timeout, 5)) / 3)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                readable, _, _ = selector(list(sockets), [], [], min(0.2, max(remaining, 0.01)))
            except (OSError, ValueError):
                readable = list(sockets)
            for sock in readable:
                try:
                    data, _address = sock.recvfrom(65535)
                except socket.timeout:
                    continue
                except OSError:
                    continue
                for record in parse_mdns_records(data):
                    if record.kind == "PTR" and record.name == service_domain:
                        if _conflict_order(str(record.value), instance_name, service_type) is not None:
                            pending_instances.add(str(record.value))
                    elif record.kind == "SRV":
                        order = _conflict_order(record.name, instance_name, service_type)
                        if order is None:
                            continue
                        host, port = record.value  # type: ignore[misc]
                        if host and 1 <= int(port) <= 65535:
                            services[record.name] = (str(host), int(port), order)
                            pending_hosts.add(str(host))
                    elif record.kind in {"A", "AAAA"}:
                        addresses.setdefault(record.name, set()).add(str(record.value))
        return _resolved_addresses(services, addresses)
    finally:
        for sock in sockets:
            try:
                sock.close()
            except OSError:
                pass


def resolve_service_instance(
    instance_name: str,
    service_type: str,
    *,
    timeout: float = 1.2,
    cancelled: Callable[[], bool] = lambda: False,
    socket_factory: Callable[..., socket.socket] | None = None,
    interfaces: list[str] | None = None,
    select_func: Callable[..., tuple[list[socket.socket], list, list]] | None = None,
) -> str | None:
    """Compatibility wrapper returning the first resolved address."""
    addresses = resolve_service_instances(
        instance_name, service_type, timeout=timeout, cancelled=cancelled,
        socket_factory=socket_factory, interfaces=interfaces, select_func=select_func,
    )
    return addresses[0] if addresses else None
