#!/usr/bin/env python3
"""
RFC-3376 IGMPv3 General Querier + explicit IGMPv2 Membership Reports for OpenWrt.

- Keeps IGMP-snooping switches (including ones without a disable toggle) populated
  for mDNS (224.0.0.251) and SSDP (239.255.255.250).
- Uses IGMPv3 General Queries (no report suppression) so every client refreshes
  its own memberships via 224.0.0.22.
- Sends explicit IGMPv2 reports from the router outside the 10 s response window
  to ensure the router port itself never ages out.
"""
import signal
import socket
import struct
import sys
import time

SO_BINDTODEVICE = getattr(socket, "SO_BINDTODEVICE", 25)
ALL_HOSTS = "224.0.0.1"
ROUTER_ALERT_OPT = b"\x94\x04\x00\x00"  # RFC 2113 Router Alert Option
MAX_RESP_CODE = 100  # 10.0 s (linear, < 128)
QRV = 2
QQIC = 60  # 60 s (linear, < 128)
STARTUP_QUERY_INTERVAL = 5.0
REPORT_AFTER_QUERY_DELAY = 12.0  # > 10 s MaxRespTime
PERIODIC_WAIT_BEFORE_QUERY = 48.0  # 48 + 12 = 60 s cycle

# Adapt to your Linux interface names and router IPs:
INTERFACES = [
    ("br-lan.10", "192.168.10.1"),
    ("br-lan.15", "192.168.15.1"),
    ("br-lan.20", "192.168.20.1"),
]
REPORT_GROUPS = [
    "224.0.0.251",
    "239.255.255.250",
]

running = True


def _stop(_sig, _frame):
    global running
    running = False


def _checksum(data: bytes) -> int:
    if len(data) & 1:
        data += b"\x00"
    total = 0
    for i in range(0, len(data), 2):
        total += (data[i] << 8) | data[i + 1]
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return (~total) & 0xFFFF


def _build_ip_igmp(src_ip: str, dst_ip: str, igmp_payload: bytes) -> bytes:
    src_b = socket.inet_aton(src_ip)
    dst_b = socket.inet_aton(dst_ip)
    ip_len = 24 + len(igmp_payload)

    ip_zero = struct.pack(
        "!BBHHHBBH4s4s4s",
        0x46,  # IPv4, IHL=6 (24 bytes)
        0xC0,  # TOS CS6 (Internetwork Control)
        ip_len,
        0,     # Identification
        0,     # Flags / Fragment Offset
        1,     # TTL=1
        socket.IPPROTO_IGMP,
        0,     # Checksum placeholder
        src_b,
        dst_b,
        ROUTER_ALERT_OPT,
    )
    ip_cksum = _checksum(ip_zero)
    ip_hdr = struct.pack(
        "!BBHHHBBH4s4s4s",
        0x46,
        0xC0,
        ip_len,
        0,
        0,
        1,
        socket.IPPROTO_IGMP,
        ip_cksum,
        src_b,
        dst_b,
        ROUTER_ALERT_OPT,
    )
    return ip_hdr + igmp_payload


def _build_igmpv3_query(src_ip: str) -> bytes:
    zero_group = socket.inet_aton("0.0.0.0")
    resv_s_qrv = QRV & 0x07  # S=0, QRV=2
    igmp_zero = struct.pack("!BBH4sBBH", 0x11, MAX_RESP_CODE, 0, zero_group, resv_s_qrv, QQIC, 0)
    igmp_cksum = _checksum(igmp_zero)
    igmp_hdr = struct.pack("!BBH4sBBH", 0x11, MAX_RESP_CODE, igmp_cksum, zero_group, resv_s_qrv, QQIC, 0)
    return _build_ip_igmp(src_ip, ALL_HOSTS, igmp_hdr)


def _build_igmpv2_report(src_ip: str, group_ip: str) -> bytes:
    grp_b = socket.inet_aton(group_ip)
    igmp_zero = struct.pack("!BBH4s", 0x16, 0, 0, grp_b)
    igmp_cksum = _checksum(igmp_zero)
    igmp_hdr = struct.pack("!BBH4s", 0x16, 0, igmp_cksum, grp_b)
    return _build_ip_igmp(src_ip, group_ip, igmp_hdr)


def _send_queries(sockets_info) -> None:
    for sock, iface, src_ip, query_pkt, _reports in sockets_info:
        try:
            sock.sendto(query_pkt, (ALL_HOSTS, 0))
        except OSError as exc:
            print(f"igmpv3-querier query error on {iface} ({src_ip}): {exc}", file=sys.stderr, flush=True)


def _send_reports(sockets_info) -> None:
    for sock, iface, src_ip, _query_pkt, reports in sockets_info:
        for group_ip, report_pkt in reports:
            try:
                sock.sendto(report_pkt, (group_ip, 0))
            except OSError as exc:
                print(
                    f"igmpv3-querier report error on {iface} ({src_ip}) for {group_ip}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )


def _sleep_interruptible(seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while running:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.5, remaining))


def main() -> int:
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    sockets_info = []
    for iface, src_ip in INTERFACES:
        sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_RAW)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_HDRINCL, 1)
        sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, iface.encode("ascii") + b"\x00")
        query_pkt = _build_igmpv3_query(src_ip)
        reports = [(grp, _build_igmpv2_report(src_ip, grp)) for grp in REPORT_GROUPS]
        sockets_info.append((sock, iface, src_ip, query_pkt, reports))

    print(
        f"Started igmpv3-querier on {[i for i, _ in INTERFACES]} "
        f"(groups={REPORT_GROUPS}, cycle={int(PERIODIC_WAIT_BEFORE_QUERY + REPORT_AFTER_QUERY_DELAY)}s)",
        file=sys.stderr,
        flush=True,
    )

    try:
        if running:
            _send_reports(sockets_info)
        _sleep_interruptible(1.0)
        if running:
            _send_queries(sockets_info)
        _sleep_interruptible(STARTUP_QUERY_INTERVAL)
        if running:
            _send_queries(sockets_info)
        _sleep_interruptible(REPORT_AFTER_QUERY_DELAY)
        if running:
            _send_reports(sockets_info)

        while running:
            _sleep_interruptible(PERIODIC_WAIT_BEFORE_QUERY)
            if not running:
                break
            _send_queries(sockets_info)
            _sleep_interruptible(REPORT_AFTER_QUERY_DELAY)
            if running:
                _send_reports(sockets_info)
    finally:
        for sock, _iface, _src_ip, _query_pkt, _reports in sockets_info:
            sock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
EOF
