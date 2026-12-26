#!/usr/bin/env python3
"""
Relays SSDP M-SEARCH broadcasts (255.255.255.255:1900) from client VLANs as
multicast (239.255.255.250:1900) onto the IoT VLAN, preserving the original
client source IP and source port so Sonos replies directly via unicast.
"""
import select
import signal
import socket
import struct
import sys

SO_BINDTODEVICE = getattr(socket, "SO_BINDTODEVICE", 25)
SSDP_MCAST = "239.255.255.250"
SSDP_PORT = 1900

# Adapt to your Linux interface names and subnets:
OUT_IFACE = "br-lan.15"
LISTEN_SPECS = [
    ("br-lan.10", "192.168.10.0", 24),
    ("br-lan.20", "192.168.20.0", 24),
]

running = True


def _stop(_sig, _frame):
    global running
    running = False


def _ip_to_int(ip_str: str) -> int:
    return struct.unpack("!I", socket.inet_aton(ip_str))[0]


def _in_subnet(ip_str: str, net_int: int, mask_int: int) -> bool:
    try:
        return (_ip_to_int(ip_str) & mask_int) == net_int
    except OSError:
        return False


def _checksum(data: bytes) -> int:
    if len(data) & 1:
        data += b"\x00"
    total = 0
    for i in range(0, len(data), 2):
        total += (data[i] << 8) | data[i + 1]
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return (~total) & 0xFFFF


def _build_udp_ipv4_packet(src_ip: str, src_port: int, dst_ip: str, dst_port: int, payload: bytes) -> bytes:
    src_b = socket.inet_aton(src_ip)
    dst_b = socket.inet_aton(dst_ip)
    udp_len = 8 + len(payload)
    ip_len = 20 + udp_len

    udp_hdr_zero = struct.pack("!HHHH", src_port, dst_port, udp_len, 0)
    pseudo = struct.pack("!4s4sBBH", src_b, dst_b, 0, socket.IPPROTO_UDP, udp_len)
    udp_cksum = _checksum(pseudo + udp_hdr_zero + payload)
    if udp_cksum == 0:
        udp_cksum = 0xFFFF
    udp_hdr = struct.pack("!HHHH", src_port, dst_port, udp_len, udp_cksum)

    ip_hdr_zero = struct.pack("!BBHHHBBH4s4s", 0x45, 0, ip_len, 0, 0, 4, socket.IPPROTO_UDP, 0, src_b, dst_b)
    ip_cksum = _checksum(ip_hdr_zero)
    ip_hdr = struct.pack("!BBHHHBBH4s4s", 0x45, 0, ip_len, 0, 0, 4, socket.IPPROTO_UDP, ip_cksum, src_b, dst_b)
    return ip_hdr + udp_hdr + payload


def main() -> int:
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    rx_map = {}
    for iface, net_str, prefix in LISTEN_SPECS:
        mask_int = (0xFFFFFFFF << (32 - prefix)) & 0xFFFFFFFF
        net_int = _ip_to_int(net_str) & mask_int
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, iface.encode("ascii") + b"\x00")
        sock.bind(("255.255.255.255", SSDP_PORT))
        sock.setblocking(False)
        rx_map[sock] = (iface, net_int, mask_int)

    raw_sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_RAW)
    raw_sock.setsockopt(socket.IPPROTO_IP, socket.IP_HDRINCL, 1)
    raw_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    raw_sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, OUT_IFACE.encode("ascii") + b"\x00")

    print(
        f"Started sonos-ssdp-bcast-relay: {[i for i, _, _ in LISTEN_SPECS]} -> {OUT_IFACE} ({SSDP_MCAST}:{SSDP_PORT})",
        file=sys.stderr,
        flush=True,
    )

    sockets = list(rx_map.keys())
    try:
        while running:
            readable, _, _ = select.select(sockets, [], [], 1.0)
            for sock in readable:
                iface, net_int, mask_int = rx_map[sock]
                try:
                    data, addr = sock.recvfrom(2048)
                except OSError:
                    continue
                src_ip, src_port = addr[0], addr[1]
                if not data.startswith(b"M-SEARCH ") or len(data) > 1400:
                    continue
                if not _in_subnet(src_ip, net_int, mask_int):
                    continue
                pkt = _build_udp_ipv4_packet(src_ip, src_port, SSDP_MCAST, SSDP_PORT, data)
                try:
                    raw_sock.sendto(pkt, (SSDP_MCAST, 0))
                except OSError as exc:
                    print(f"Send error for {src_ip}:{src_port} ({iface}): {exc}", file=sys.stderr, flush=True)
    finally:
        for sock in sockets:
            sock.close()
        raw_sock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
EOF
