# Sonos & Spotify Connect Cross-VLAN Setup on OpenWrt (LAN / Guest ↔ IoT)

A complete, reproducible guide to make **Sonos (app discovery + control)** and **Spotify Connect** work reliably across OpenWrt VLANs — including environments with **fixed IGMP-snooping switches** (e.g., easy-managed 2.5G switches without a disable toggle in the Web UI) and **multiple client VLANs**.

Tested on **OpenWrt 25.12** (`mediatek/filogic`, DSA switch, `fw4`/`nftables`, `apk`).

---

## Why Cross-VLAN Sonos + Spotify Connect Usually Breaks

Getting both the Sonos app and Spotify Connect working across VLANs requires solving several independent issues at once:

1. **OpenWrt DSA bridge IGMP snooping (`mt7530` & similar):** Enabling `igmp_snooping='1'` on the VLAN bridge can drop IPv4/IPv6 multicast (`224.0.0.251`, `239.255.255.250`, `ff02::fb`) before packets reach VLAN subinterfaces.
2. **`igmpproxy` single-upstream limitation:** `igmpproxy` supports only **one** upstream interface. With two client VLANs (e.g., `LAN` and `GUEST`), switching networks causes `Wrong > 0` drops in `/proc/net/ip_mr_cache`.
3. **SSDP `TTL=1`:** Many clients send SSDP `M-SEARCH` queries (`239.255.255.250:1900`) with `TTL=1`, so routed multicast drops them at the router.
4. **Broadcast-only SSDP fallback on Wi-Fi/switches:** Some APs or switches drop multicast SSDP (`239.255.255.250:1900`) from mobile clients while forwarding limited broadcasts (`255.255.255.255:1900`).
5. **Switches with non-disableable IGMP snooping:** Easy-managed switches (such as some Realtek-based Cudy/2.5G switches) keep IGMP snooping permanently enabled and even snoop link-local **mDNS (`224.0.0.251`)**. Without an active IGMP querier, snooping entries expire after ~260 s and mDNS/SSDP traffic silently stops.
6. **RFC-2236 IGMPv2 Report Suppression:** Under IGMPv2 queries, if one host answers first for a group, other hosts suppress their own report. Snooping switches then drop the suppressed ports from the multicast forwarding table (affecting both the router and clients like Windows PCs). Using **IGMPv3 General Queries** (RFC 3376) eliminates report suppression because every client replies individually to `224.0.0.22`.
7. **`avahi-daemon` reflector cache stalls:** Under OpenWrt 25.12 (`avahi 0.9-rc5`), `avahi-daemon` in reflector mode can stop answering `SRV`/`TXT` lookups after extended uptime while still replying to `PTR`. Using the stateless **`mdns-repeater`** avoids caching issues completely.
8. **Firewall gaps:** `fw4` must explicitly allow mDNS (`udp/5353`, IPv4+IPv6), IGMP (`proto=igmp`), SSDP multicast forwarding, broadcast SSDP input, and Sonos/Spotify unicast return traffic.

---

## Example Topology & Placeholders

Adjust interface names, bridge names, and subnets to match your own OpenWrt configuration:

| Zone | VLAN / Interface | Subnet | Router IP | Purpose |
|---|---|---|---|---|
| `lan` | `br-lan.10` | `192.168.10.0/24` | `192.168.10.1` | Trusted LAN (PCs, phones, servers) |
| `IOT` | `br-lan.15` | `192.168.15.0/24` | `192.168.15.1` | IoT VLAN (Sonos speakers in `192.168.15.64/27`) |
| `GUEST` | `br-lan.20` | `192.168.20.0/24` | `192.168.20.1` | Optional second client VLAN |

```mermaid
flowchart LR
    LAN["LAN (br-lan.10) - PCs & Phones"]
    GUEST["GUEST (br-lan.20) - Mobile Clients"]
    SW["Managed/Easy-Managed Switches (incl. fixed IGMP snooping)"]
    OW["OpenWrt Router (br-lan: igmp_snooping=0)"]
    QUERIER["igmpv3-querier.py - IGMPv3 Queries + expl. Reports"]
    MDNS["mdns-repeater - stateless 1:1 mDNS Relay"]
    SMCR["nft TTL 1->4 + smcrouted"]
    BCAST["sonos-ssdp-bcast-relay.py - Raw-Socket Fallback"]
    IOT["IOT (br-lan.15) - Sonos (192.168.15.64/27)"]

    LAN <--> SW
    GUEST <--> SW
    SW <--> OW

    QUERIER -- "IGMPv3 Query (224.0.0.1) + Reports" --> SW
    QUERIER -- "IGMPv3 Query + Reports" --> IOT

    LAN <--> MDNS
    GUEST <--> MDNS
    MDNS <--> IOT

    LAN -- "SSDP 239.255.255.250:1900" --> SMCR
    GUEST -- "SSDP 239.255.255.250:1900" --> SMCR
    SMCR -- "SSDP (TTL=4)" --> IOT
    IOT -- "SSDP NOTIFY" --> SMCR

    LAN -- "SSDP 255.255.255.255:1900" --> BCAST
    GUEST -- "SSDP 255.255.255.255:1900" --> BCAST
    BCAST -- "239.255.255.250 (orig. Src-IP/Port)" --> IOT

    IOT -- "Unicast (UDP & TCP :1400/:1443)" --> LAN
    IOT -- "Unicast (UDP & TCP :1400/:1443)" --> GUEST
```

---

## Step 1: Switch & Bridge Multicast Settings

### On OpenWrt (main router)

Disable IGMP snooping on your VLAN-aware bridge in `/etc/config/network`:

```sh
# Replace @device[0] with the section matching your bridge (check via: uci show network | grep bridge)
uci set network.@device[0].igmp_snooping='0'
uci commit network
/etc/init.d/network reload
```

Verify live:

```sh
cat /sys/class/net/br-lan/bridge/multicast_snooping
# Expected output: 0
```

### On downstream switches and APs

- **TP-Link / managed switches:** Disable `IGMP Snooping` and `Report Message Suppression`.
- **Additional OpenWrt APs/switches:** Ensure `IGMP Snooping`, `Client Isolation`, and `Multicast-to-Unicast` are disabled (unless needed for a specific Wi-Fi environment).
- **Switches where IGMP snooping cannot be disabled:** Leave as-is — Step 6 (`igmpv3-querier`) keeps them permanently populated.

---

## Step 2: Install Packages & Disable Conflicting Daemons

On **OpenWrt 25.12+** (`apk`):

```sh
apk update
apk add smcroute mdns-repeater python3-light
```

On **OpenWrt 24.10 or older** (`opkg`):

```sh
opkg update
opkg install smcroute mdns-repeater python3-light
```

If `igmpproxy` or `avahi-daemon` are currently active, stop and disable them (packages can remain installed for rollback):

```sh
/etc/init.d/igmpproxy stop && /etc/init.d/igmpproxy disable
/etc/init.d/avahi-daemon stop && /etc/init.d/avahi-daemon disable
```

---

## Step 3: Static Multicast Routing (`smcroute`)

Create `/etc/smcroute.conf` (backup any existing file first: `cp -a /etc/smcroute.conf /etc/smcroute.conf.bak 2>/dev/null || true`):

```conf
phyint br-lan.10 enable
phyint br-lan.15 enable
phyint br-lan.20 enable

# Join SSDP multicast group on LAN, GUEST, and IOT
mgroup from br-lan.10 group 239.255.255.250
mgroup from br-lan.20 group 239.255.255.250
mgroup from br-lan.15 group 239.255.255.250

# Route SSDP simultaneously from LAN and GUEST to IOT, and Sonos NOTIFY back
mroute from br-lan.10 group 239.255.255.250 to br-lan.15
mroute from br-lan.20 group 239.255.255.250 to br-lan.15
mroute from br-lan.15 group 239.255.255.250 to br-lan.10 br-lan.20
```

Enable and start `smcroute`:

```sh
/etc/init.d/smcroute enable
/etc/init.d/smcroute start
```

---

## Step 4: Raise SSDP Multicast TTL (`nftables` / `fw4`)

Create `/etc/nftables.d/10-sonos-ssdp-ttl.nft`:

```nft
chain mangle_prerouting {
	type filter hook prerouting priority mangle; policy accept;
	ip daddr 239.255.255.250 udp dport 1900 ip ttl 1 counter ip ttl set 4 comment "Raise SSDP TTL for smcroute"
}
```

Validate syntax (applied when firewall reloads in Step 8):

```sh
fw4 check
```

---

## Step 5: Stateless mDNS Relay (`mdns-repeater`)

Back up and update `/etc/config/mdns_repeater`:

```sh
cp -a /etc/config/mdns_repeater /etc/config/mdns_repeater.bak 2>/dev/null || true
cat << 'EOF' > /etc/config/mdns_repeater
config mdns_repeater 'main'
	list interface 'br-lan.10'
	list interface 'br-lan.15'
	list interface 'br-lan.20'
EOF

/etc/init.d/mdns-repeater enable
/etc/init.d/mdns-repeater start
```

> **Note:** `mdns-repeater` uses Linux interface names (e.g., `br-lan.10`), not UCI logical network names, and forwards IPv4 mDNS (`224.0.0.251:5353`, including `PTR`, `SRV`, `TXT`, `A`, `AAAA`) statelessly with ~0.2 ms latency and minimal RAM (~1 MB VSZ).

---

## Step 6: IGMPv3 General Querier + Explicit IGMPv2 Reports

This service solves both **fixed IGMP-snooping switches** and **RFC-2236 report suppression**:

- Sends **RFC-3376 IGMPv3 General Queries** (`224.0.0.1`, `TTL=1`, RFC-2113 Router Alert option, 12-byte IGMPv3 payload) every 60 s so **every client reports individually to `224.0.0.22`** without report suppression.
- Additionally sends explicit **IGMPv2 Membership Reports** (`Type=0x16`) for `224.0.0.251` (mDNS) and `239.255.255.250` (SSDP) outside the 10-second client response window so the OpenWrt router port itself is never dropped from snooping tables.

*(Optional but recommended if your router kernel participates in IGMPv2 groups)* — create `/etc/sysctl.d/99-sonos-igmpv2.conf`:

```conf
net.ipv4.conf.br-lan/10.force_igmp_version=2
net.ipv4.conf.br-lan/15.force_igmp_version=2
net.ipv4.conf.br-lan/20.force_igmp_version=2
```

Apply it:

```sh
sysctl -p /etc/sysctl.d/99-sonos-igmpv2.conf
```

> Host OS clients (PCs, phones, servers) still respond using **IGMPv3** once they receive IGMPv3 General Queries (after any prior IGMPv2 querier timer of ~260 s expires).

### Script: `/usr/local/sbin/igmpv3-querier.py`

```sh
mkdir -p /usr/local/sbin
cat << 'EOF' > /usr/local/sbin/igmpv3-querier.py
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
chmod 0755 /usr/local/sbin/igmpv3-querier.py
python3 -m py_compile /usr/local/sbin/igmpv3-querier.py
```

### `procd` Service: `/etc/init.d/igmpv3-querier`

```sh
cat << 'EOF' > /etc/init.d/igmpv3-querier
#!/bin/sh /etc/rc.common

START=99
USE_PROCD=1

start_service() {
	procd_open_instance
	procd_set_param command /usr/bin/python3 /usr/local/sbin/igmpv3-querier.py
	procd_set_param respawn 3600 5 5
	procd_set_param stdout 1
	procd_set_param stderr 1
	procd_close_instance
}
EOF
chmod 0755 /etc/init.d/igmpv3-querier
/etc/init.d/igmpv3-querier enable
/etc/init.d/igmpv3-querier start
```

---

## Step 7: Failover SSDP Broadcast Relay (Optional Redundancy)

Some mobile clients send SSDP `M-SEARCH` to `255.255.255.255:1900` (broadcast) when multicast is filtered by an AP or switch. This relay forwards those `M-SEARCH` packets as multicast `239.255.255.250:1900` onto the IoT VLAN while **preserving the original client source IP and source port** so Sonos speakers reply directly via unicast.

### Script: `/usr/local/sbin/sonos-ssdp-bcast-relay.py`

```sh
cat << 'EOF' > /usr/local/sbin/sonos-ssdp-bcast-relay.py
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
chmod 0755 /usr/local/sbin/sonos-ssdp-bcast-relay.py
python3 -m py_compile /usr/local/sbin/sonos-ssdp-bcast-relay.py
```

### `procd` Service: `/etc/init.d/sonos-ssdp-bcast-relay`

```sh
cat << 'EOF' > /etc/init.d/sonos-ssdp-bcast-relay
#!/bin/sh /etc/rc.common

START=99
USE_PROCD=1

start_service() {
	procd_open_instance
	procd_set_param command /usr/bin/python3 /usr/local/sbin/sonos-ssdp-bcast-relay.py
	procd_set_param respawn 3600 5 5
	procd_set_param stdout 1
	procd_set_param stderr 1
	procd_close_instance
}
EOF
chmod 0755 /etc/init.d/sonos-ssdp-bcast-relay
/etc/init.d/sonos-ssdp-bcast-relay enable
/etc/init.d/sonos-ssdp-bcast-relay start
```

---

## Step 8: OpenWrt `fw4` Firewall Rules (`/etc/config/firewall`)

Back up your firewall config first:

```sh
cp -a /etc/config/firewall /etc/config/firewall.bak
```

Add these rules to `/etc/config/firewall` (replace zone names `lan`, `IOT`, `GUEST` and the Sonos subnet `192.168.15.64/27` as needed):

```conf
# --- Multicast input (SSDP / mDNS / IGMP) ---
config rule 'allow_multicast_lan'
	option name 'Allow-Multicast-LAN'
	option src 'lan'
	option family 'ipv4'
	list proto 'tcp'
	list proto 'udp'
	list dest_ip '224.0.0.0/4'
	option target 'ACCEPT'

config rule 'allow_multicast_iot'
	option name 'Allow-Multicast-IOT'
	option src 'IOT'
	option family 'ipv4'
	list proto 'tcp'
	list proto 'udp'
	list dest_ip '224.0.0.0/4'
	option target 'ACCEPT'

config rule 'allow_multicast_guest'
	option name 'Allow-Multicast-GUEST'
	option src 'GUEST'
	option family 'ipv4'
	list proto 'tcp'
	list proto 'udp'
	list dest_ip '224.0.0.0/4'
	list dest_ip '169.254.0.0/16'
	option target 'ACCEPT'

config rule 'allow_mdns_iot'
	option name 'Allow-mDNS-IOT'
	option src 'IOT'
	option family 'any'
	option proto 'udp'
	option dest_port '5353'
	option target 'ACCEPT'

config rule 'allow_mdns_guest'
	option name 'Allow-mDNS-GUEST'
	option src 'GUEST'
	option family 'any'
	option proto 'udp'
	option dest_port '5353'
	option target 'ACCEPT'

config rule 'allow_igmp_iot'
	option name 'Allow-IGMP-IOT'
	option src 'IOT'
	option family 'ipv4'
	option proto 'igmp'
	option target 'ACCEPT'

config rule 'allow_igmp_guest'
	option name 'Allow-IGMP-GUEST'
	option src 'GUEST'
	option family 'ipv4'
	option proto 'igmp'
	option target 'ACCEPT'

config rule 'allow_ssdp_bcast_guest_in'
	option name 'Allow-SSDP-Bcast-GUEST-Input'
	option src 'GUEST'
	option family 'ipv4'
	option proto 'udp'
	option dest_ip '255.255.255.255'
	option dest_port '1900'
	option target 'ACCEPT'

# --- SSDP multicast forwarding (LAN / GUEST -> IOT) ---
config rule 'allow_ssdp_lan_iot'
	option name 'Allow-SSDP-LAN-to-IOT'
	option src 'lan'
	option dest 'IOT'
	option family 'ipv4'
	option proto 'udp'
	option dest_ip '239.255.255.250'
	option dest_port '1900'
	option target 'ACCEPT'

config rule 'allow_ssdp_guest_iot'
	option name 'Allow-SSDP-GUEST-to-IOT'
	option src 'GUEST'
	option dest 'IOT'
	option family 'ipv4'
	option proto 'udp'
	option dest_ip '239.255.255.250'
	option dest_port '1900'
	option target 'ACCEPT'

# --- Sonos & Spotify control traffic (LAN / GUEST -> IOT) ---
config rule 'allow_sonos_from_lan'
	option name 'Allow-Sonos-from-LAN'
	option src 'lan'
	option dest 'IOT'
	option family 'ipv4'
	option proto 'all'
	option dest_ip '192.168.15.64/27'
	option target 'ACCEPT'

config rule 'allow_sonos_from_guest'
	option name 'Allow-Sonos-from-GUEST'
	option src 'GUEST'
	option dest 'IOT'
	option family 'ipv4'
	option proto 'all'
	option dest_ip '192.168.15.64/27'
	option target 'ACCEPT'

config rule 'allow_spotify_lan_iot'
	option name 'Allow-Spotify-LAN-to-IOT'
	option src 'lan'
	option dest 'IOT'
	option family 'ipv4'
	option proto 'tcp'
	option dest_port '4070'
	option dest_ip '192.168.15.64/27'
	option target 'ACCEPT'

config rule 'allow_spotify_guest_iot'
	option name 'Allow-Spotify-GUEST-to-IOT'
	option src 'GUEST'
	option dest 'IOT'
	option family 'ipv4'
	option proto 'tcp'
	option dest_port '4070'
	option dest_ip '192.168.15.64/27'
	option target 'ACCEPT'

# --- Sonos return traffic / events (IOT -> LAN / GUEST) ---
config rule 'allow_sonos_tcp_to_lan'
	option name 'Allow-Sonos-TCP-to-LAN'
	option src 'IOT'
	option dest 'lan'
	option family 'ipv4'
	option proto 'tcp'
	option src_ip '192.168.15.64/27'
	option src_port '445 1400 1433 3400 3401 3445 3500 4070 4444'
	option target 'ACCEPT'

config rule 'allow_sonos_tcp_desktop_lan'
	option name 'Allow-Sonos-TCP-to-LAN-Desktop-App'
	option src 'IOT'
	option dest 'lan'
	option family 'ipv4'
	option proto 'tcp'
	option src_ip '192.168.15.64/27'
	option dest_port '3400'
	option target 'ACCEPT'

config rule 'allow_sonos_tcp_to_guest'
	option name 'Allow-Sonos-TCP-to-GUEST'
	option src 'IOT'
	option dest 'GUEST'
	option family 'ipv4'
	option proto 'tcp'
	option src_ip '192.168.15.64/27'
	option src_port '445 1400 1433 3400 3401 3445 3500 4070 4444'
	option target 'ACCEPT'

config rule 'allow_sonos_tcp_desktop_guest'
	option name 'Allow-Sonos-TCP-to-GUEST-Desktop-App'
	option src 'IOT'
	option dest 'GUEST'
	option family 'ipv4'
	option proto 'tcp'
	option src_ip '192.168.15.64/27'
	option dest_port '3400'
	option target 'ACCEPT'

config rule 'allow_sonos_udp_to_lan'
	option name 'Allow-Sonos-UDP-to-LAN'
	option src 'IOT'
	option dest 'lan'
	option family 'ipv4'
	option proto 'udp'
	option src_ip '192.168.15.64/27'
	option dest_port '319 320 1900 1901 2869 5353 6969 10280-10284 30000-65535'
	option target 'ACCEPT'

config rule 'allow_sonos_udp_to_guest'
	option name 'Allow-Sonos-UDP-to-GUEST'
	option src 'IOT'
	option dest 'GUEST'
	option family 'ipv4'
	option proto 'udp'
	option src_ip '192.168.15.64/27'
	option dest_port '319 320 1900 1901 2869 5353 6969 10280-10284 30000-65535'
	option target 'ACCEPT'
```

Validate and reload:

```sh
fw4 check && /etc/init.d/firewall reload
```

> **Note:** On `lan` zones with default `input=ACCEPT`, `allow_multicast_lan` is optional; it is included above for completeness when `input` is tightened. If you only have one client VLAN, omit the `GUEST` rules and `br-lan.20` entries.

---

## Step 9: Persist Custom Files Across OpenWrt Sysupgrades

`/etc/config/*` (including `/etc/config/mdns_repeater`, `firewall`, and `network`) is preserved automatically by `sysupgrade`. Add the custom files to `/etc/sysupgrade.conf`:

```sh
cat << 'EOF' >> /etc/sysupgrade.conf
/etc/smcroute.conf
/etc/sysctl.d/99-sonos-igmpv2.conf
/etc/nftables.d/10-sonos-ssdp-ttl.nft
/usr/local/sbin/igmpv3-querier.py
/etc/init.d/igmpv3-querier
/usr/local/sbin/sonos-ssdp-bcast-relay.py
/etc/init.d/sonos-ssdp-bcast-relay
EOF
```

---

## Step 10: Verification

### 1. Check running services

```sh
ps w | grep -E "mdns-repeater|smcrouted|igmpv3-querier|sonos-ssdp-bcast-relay" | grep -v grep
```

All four processes should be running.

### 2. Check multicast routing table (no `Wrong` drops)

```sh
cat /proc/net/ip_mr_cache
```

The `Wrong` column should be `0` for all active routes.

### 3. Verify IGMPv3 queries & individual client reports

Use `-p` (no promiscuous mode) so `tcpdump` reflects real hardware/switch behavior:

```sh
tcpdump -p -l -nn -vv -i br-lan.10 "igmp"
```

Expected:
- `192.168.10.1 > 224.0.0.1: igmp query v3` (`ttl 1`, `length 36`, `options (RA)`)
- Individual `igmp v3 report` packets from clients to `224.0.0.22` containing `224.0.0.251` and/or `239.255.255.250` (note: hosts that previously heard IGMPv2 queries may wait up to **260 s** before switching back to IGMPv3).

### 4. Verify Sonos Spotify Connect endpoint directly

From a host in `LAN` or `IOT`:

```sh
curl -s "http://192.168.15.80:1400/spotifyzc?action=getInfo"
```

Expected: JSON containing `"status": 101`, `"statusString": "OK"`, `"spotifyError": 0`.

### 5. Verify Spotify Desktop / Windows Firewall (if a single PC still fails)

```powershell
Test-NetConnection 192.168.15.80 -Port 1400
Get-NetConnectionProfile
Get-NetFirewallApplicationFilter -Program "*Spotify*" | Get-NetFirewallRule | Format-Table DisplayName, Enabled, Action, Direction, Profile
```

- Ensure `TcpTestSucceeded` is `True`.
- Ensure the active LAN adapter profile is **`Private`** (not `Public`).
- Check for **virtual/secondary TAP or VPN adapters** — disabling an unused `TAP` adapter can immediately fix Spotify Desktop's local mDNS discovery binding.

---

## Troubleshooting Notes

- **LuCI warning *"There are legacy iptables rules present on the system"*:** If you use `mwan3`, this warning is caused by `mwan3`'s `*mangle` chains via `iptables-nft` and is harmless/required for Multi-WAN.
- **Only some Sonos speakers answer SSDP/mDNS:** Check intermediate switches for active IGMP snooping without an active querier, or wait one full 60 s `igmpv3-querier` cycle after restarting.
- **Spotify Web (`open.spotify.com`) does not show Sonos:** Spotify Web uses cloud discovery only (no mDNS). Verify under *spotify.com/account → Apps* that **Sonos** is linked to the same Spotify account, and check that Sonos speakers have outbound internet access and are not blocked by DNS filters (blocking telemetry domains like `msmetrics.ws.sonos.com` or `pixel.spotify.com` is harmless).
- **Rollback from `mdns-repeater` to `avahi-daemon`:**
  ```sh
  /etc/init.d/mdns-repeater stop && /etc/init.d/mdns-repeater disable
  /etc/init.d/avahi-daemon enable && /etc/init.d/avahi-daemon start
  ```
