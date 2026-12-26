# Sonos & Spotify Connect Cross-VLAN Setup on OpenWrt (LAN / Guest ↔ IoT)

A complete, reproducible guide to make **Sonos (app discovery + control)** and **Spotify Connect** work reliably across OpenWrt VLANs — including environments with **fixed IGMP-snooping switches** (e.g., easy-managed 2.5G switches without a disable toggle in the Web UI) and **multiple client VLANs**.

Tested on **OpenWrt 25.12** (`mediatek/filogic`, DSA switch, `fw4`/`nftables`, `apk`).

All ready-to-use configs and scripts are located in [`example-config-files/`](example-config-files).

---

## Why Cross-VLAN Sonos + Spotify Connect Usually Breaks

1. **OpenWrt DSA bridge IGMP snooping (`mt7530` & similar):** Enabling `igmp_snooping='1'` on the VLAN bridge can drop IPv4/IPv6 multicast (`224.0.0.251`, `239.255.255.250`, `ff02::fb`) before packets reach VLAN subinterfaces.
2. **`igmpproxy` single-upstream limitation:** `igmpproxy` supports only **one** upstream interface. With two client VLANs (e.g., `LAN` and `GUEST`), switching networks causes `Wrong > 0` drops in `/proc/net/ip_mr_cache`.
3. **SSDP `TTL=1`:** Many clients send SSDP `M-SEARCH` queries (`239.255.255.250:1900`) with `TTL=1`, so routed multicast drops them at the router.
4. **Broadcast-only SSDP fallback on Wi-Fi/switches:** Some APs or switches drop multicast SSDP (`239.255.255.250:1900`) from mobile clients while forwarding limited broadcasts (`255.255.255.255:1900`).
5. **Switches with non-disableable IGMP snooping:** Easy-managed switches (such as some Realtek-based Cudy/2.5G switches) keep IGMP snooping permanently enabled and even snoop link-local **mDNS (`224.0.0.251`)**. Without an active IGMP querier, snooping entries expire after ~260 s and mDNS/SSDP traffic silently stops.
6. **RFC-2236 IGMPv2 Report Suppression:** Under IGMPv2 queries, if one host answers first for a group, other hosts suppress their own report. Snooping switches then drop the suppressed ports from the multicast forwarding table. Using **IGMPv3 General Queries** (RFC 3376) eliminates report suppression because every client replies individually to `224.0.0.22`.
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

## Quick Overview of All Files

| File | Purpose |
|---|---|
| [`example-config-files/etc/smcroute.conf`](example-config-files/etc/smcroute.conf) | Multi-VLAN SSDP (`239.255.255.250`) static multicast routing |
| [`example-config-files/etc/nftables.d/10-sonos-ssdp-ttl.nft`](example-config-files/etc/nftables.d/10-sonos-ssdp-ttl.nft) | Raises SSDP `TTL=1` to `TTL=4` before routing |
| [`example-config-files/etc/config/mdns_repeater`](example-config-files/etc/config/mdns_repeater) | Stateless IPv4 mDNS relay (`224.0.0.251:5353`) |
| [`example-config-files/etc/sysctl.d/99-sonos-igmpv2.conf`](example-config-files/etc/sysctl.d/99-sonos-igmpv2.conf) | Forces IGMPv2 on OpenWrt VLAN interfaces |
| [`example-config-files/usr/local/sbin/igmpv3-querier.py`](example-config-files/usr/local/sbin/igmpv3-querier.py) | RFC-3376 IGMPv3 General Querier + explicit router IGMPv2 reports |
| [`example-config-files/etc/init.d/igmpv3-querier`](example-config-files/etc/init.d/igmpv3-querier) | `procd` service for `igmpv3-querier.py` |
| [`example-config-files/usr/local/sbin/sonos-ssdp-bcast-relay.py`](example-config-files/usr/local/sbin/sonos-ssdp-bcast-relay.py) | Raw-socket fallback relay (`255.255.255.255:1900` → `239.255.255.250:1900`) |
| [`example-config-files/etc/init.d/sonos-ssdp-bcast-relay`](example-config-files/etc/init.d/sonos-ssdp-bcast-relay) | `procd` service for `sonos-ssdp-bcast-relay.py` |
| [`example-config-files/etc/config/firewall.sonos-spotify`](example-config-files/etc/config/firewall.sonos-spotify) | Complete `fw4` UCI rule set for Sonos & Spotify Connect |
| [`example-config-files/etc/sysupgrade.conf.append`](example-config-files/etc/sysupgrade.conf.append) | Paths to preserve across OpenWrt sysupgrades |

---

## Step 1: Switch & Bridge Multicast Settings

Disable IGMP snooping on your VLAN-aware OpenWrt bridge (`/etc/config/network`):

```sh
# Replace @device[0] with your bridge section (check via: uci show network | grep bridge)
uci set network.@device[0].igmp_snooping='0'
uci commit network
/etc/init.d/network reload
cat /sys/class/net/br-lan/bridge/multicast_snooping  # expected: 0
```

Downstream devices:
- **TP-Link / managed switches:** Disable `IGMP Snooping` and `Report Message Suppression`.
- **Additional OpenWrt APs/switches:** Ensure `IGMP Snooping`, `Client Isolation`, and `Multicast-to-Unicast` (`multicast_to_unicast`) are disabled, and verify no second mDNS reflector or IGMP querier is running on downstream APs.
- **Disable OpenWrt Wi-Fi `multicast_to_unicast` (OpenWrt 25.12 defaults to `1` on wireless bridge ports):**
  ```sh
  grep -H . /sys/class/net/*/brport/multicast_to_unicast
  cp -a /etc/config/wireless /etc/config/wireless.bak-mcast
  # Set on each wifi-iface (adapt range to your number of SSIDs/radios):
  for i in 0 1 2 3 4 5; do uci set wireless.wifinet$i.multicast_to_unicast='0'; done
  uci commit wireless
  # Apply live without disconnecting Wi-Fi clients:
  for p in /sys/class/net/phy*-ap*/brport/multicast_to_unicast; do echo 0 > "$p"; done
  ```
- **Switches with fixed IGMP snooping (no toggle):** Leave as-is — Step 6 (`igmpv3-querier`) keeps them permanently populated.

---

## Step 2: Install Packages & Disable Conflicting Daemons

```sh
# OpenWrt 25.12+ (apk)
apk update && apk add smcroute mdns-repeater python3-light

# OpenWrt 24.10 or older (opkg)
# opkg update && opkg install smcroute mdns-repeater python3-light

# Disable conflicting daemons if installed
/etc/init.d/igmpproxy stop && /etc/init.d/igmpproxy disable
/etc/init.d/avahi-daemon stop && /etc/init.d/avahi-daemon disable
```

---

## Step 3: Static Multicast Routing (`smcroute`)

Config: [`example-config-files/etc/smcroute.conf`](example-config-files/etc/smcroute.conf)

Joins `239.255.255.250` on `br-lan.10`, `br-lan.15`, and `br-lan.20`, and statically routes SSDP simultaneously from both `LAN` and `GUEST` to `IOT` (and Sonos `NOTIFY` back to both client VLANs) without `igmpproxy`'s single-upstream conflict.

```sh
# Copy to /etc/smcroute.conf (adjust interface names), then:
/etc/init.d/smcroute enable
/etc/init.d/smcroute start
```

---

## Step 4: Raise SSDP Multicast TTL (`nftables` / `fw4`)

Config: [`example-config-files/etc/nftables.d/10-sonos-ssdp-ttl.nft`](example-config-files/etc/nftables.d/10-sonos-ssdp-ttl.nft)

Rewrites `ip ttl 1` to `ip ttl set 4` for `239.255.255.250:1900` in `mangle_prerouting` so `smcroute` can route SSDP `M-SEARCH` queries across VLANs.

Copy to `/etc/nftables.d/10-sonos-ssdp-ttl.nft` and validate with `fw4 check` (applied in Step 8).

---

## Step 5: Stateless mDNS Relay (`mdns-repeater`)

Config: [`example-config-files/etc/config/mdns_repeater`](example-config-files/etc/config/mdns_repeater)

Forwards IPv4 mDNS (`224.0.0.251:5353`, including `PTR`, `SRV`, `TXT`, `A`, `AAAA`) 1:1 between `br-lan.10`, `br-lan.15`, and `br-lan.20` with ~0.2 ms latency and no cache (~1 MB VSZ). Uses Linux interface names (not UCI logical names).

```sh
# Copy to /etc/config/mdns_repeater (adjust interface names), then:
/etc/init.d/mdns-repeater enable
/etc/init.d/mdns-repeater start
```

---

## Step 6: IGMPv3 General Querier + Explicit IGMPv2 Reports

- Script: [`example-config-files/usr/local/sbin/igmpv3-querier.py`](example-config-files/usr/local/sbin/igmpv3-querier.py)
- Service: [`example-config-files/etc/init.d/igmpv3-querier`](example-config-files/etc/init.d/igmpv3-querier)
- Optional sysctl: [`example-config-files/etc/sysctl.d/99-sonos-igmpv2.conf`](example-config-files/etc/sysctl.d/99-sonos-igmpv2.conf)

**What it does:**
- Sends **RFC-3376 IGMPv3 General Queries** (`224.0.0.1`, `TTL=1`, RFC-2113 Router Alert option, 12-byte IGMPv3 payload) every 60 s on all three VLANs. Because IGMPv3 has **no report suppression**, every client refreshes its own memberships individually via `224.0.0.22`.
- Sends explicit **IGMPv2 Membership Reports** (`Type=0x16`) from the router for `224.0.0.251` and `239.255.255.250` at startup and 12 s after each query (outside the 10 s client response window) so the router port itself never ages out on snooping switches.
- Adjust `INTERFACES` inside `igmpv3-querier.py` to match your VLAN interfaces and router IPs.

```sh
chmod 0755 /usr/local/sbin/igmpv3-querier.py /etc/init.d/igmpv3-querier
python3 -m py_compile /usr/local/sbin/igmpv3-querier.py
sysctl -p /etc/sysctl.d/99-sonos-igmpv2.conf  # optional
/etc/init.d/igmpv3-querier enable
/etc/init.d/igmpv3-querier start
```

> Clients that previously received IGMPv2 queries may wait up to **260 s** (RFC 3376 *Older Version Querier Present* timer) before switching back to IGMPv3.

---

## Step 7: Failover SSDP Broadcast Relay (Optional Redundancy)

- Script: [`example-config-files/usr/local/sbin/sonos-ssdp-bcast-relay.py`](example-config-files/usr/local/sbin/sonos-ssdp-bcast-relay.py)
- Service: [`example-config-files/etc/init.d/sonos-ssdp-bcast-relay`](example-config-files/etc/init.d/sonos-ssdp-bcast-relay)

**What it does:** Listens for SSDP `M-SEARCH` broadcasts (`255.255.255.255:1900`) on client VLANs and relays them via raw IPv4/UDP socket (`IP_HDRINCL`, valid RFC-768 checksum, `TTL=4`) to `239.255.255.250:1900` on the IoT VLAN while **preserving the original client source IP and port**. Sonos speakers reply directly via unicast even if Wi-Fi/switches filter multicast. Adjust `OUT_IFACE` and `LISTEN_SPECS` to match your setup.

```sh
chmod 0755 /usr/local/sbin/sonos-ssdp-bcast-relay.py /etc/init.d/sonos-ssdp-bcast-relay
python3 -m py_compile /usr/local/sbin/sonos-ssdp-bcast-relay.py
/etc/init.d/sonos-ssdp-bcast-relay enable
/etc/init.d/sonos-ssdp-bcast-relay start
```

---

## Step 8: OpenWrt `fw4` Firewall Rules

Full UCI snippet: [`example-config-files/etc/config/firewall.sonos-spotify`](example-config-files/etc/config/firewall.sonos-spotify)

Summary of required rule groups (adapt zone names and the Sonos CIDR `192.168.15.64/27`):

| Direction | Protocol / Ports | Destination / Source | Purpose |
|---|---|---|---|
| `lan`/`IOT`/`GUEST` → Router | TCP/UDP `224.0.0.0/4` (`+ 169.254.0.0/16` for `GUEST`) | Multicast input | Allow multicast packets into router |
| `IOT`/`GUEST` → Router | UDP `5353` (`family=any`) | mDNS (IPv4 + IPv6) | Allow mDNS traffic to `mdns-repeater` |
| `IOT`/`GUEST` → Router | `igmp` (IPv4) | IGMP | Allow IGMP membership reports |
| `GUEST` → Router | UDP `255.255.255.255:1900` | Broadcast SSDP | Input for `sonos-ssdp-bcast-relay` |
| `lan`/`GUEST` → `IOT` | UDP `239.255.255.250:1900` | SSDP multicast | Forward SSDP discovery to Sonos |
| `lan`/`GUEST` → `IOT` | `all` + TCP `4070` | `192.168.15.64/27` | Sonos & Spotify Connect control |
| `IOT` → `lan`/`GUEST` | TCP src `445,1400,1433,3400,3401,3445,3500,4070,4444` + dst `3400` | `src 192.168.15.64/27` | Sonos events & Desktop app |
| `IOT` → `lan`/`GUEST` | UDP dst `319-320,1900-1901,2869,5353,6969,10280-10284,30000-65535` | `src 192.168.15.64/27` | Sonos SSDP/UPnP/callbacks |

Back up `/etc/config/firewall`, append the rules from `firewall.sonos-spotify`, then validate and reload:

```sh
cp -a /etc/config/firewall /etc/config/firewall.bak
fw4 check && /etc/init.d/firewall reload
```

---

## Step 9: Persist Across OpenWrt Sysupgrades

Paths list: [`example-config-files/etc/sysupgrade.conf.append`](example-config-files/etc/sysupgrade.conf.append)

`/etc/config/*` (`mdns_repeater`, `firewall`, `network`) is preserved automatically. Append the custom files from `sysupgrade.conf.append` to `/etc/sysupgrade.conf` so both `sysupgrade` and `sysupgrade -b -` backups include them.

---

## Step 10: Verification & Troubleshooting

```sh
# 1. All four services running
ps w | grep -E "mdns-repeater|smcrouted|igmpv3-querier|sonos-ssdp-bcast-relay" | grep -v grep

# 2. Multicast routing table (Wrong column should be 0)
cat /proc/net/ip_mr_cache

# 3. Verify IGMPv3 queries & individual client reports (use -p: no promiscuous mode)
tcpdump -p -l -nn -vv -i br-lan.10 "igmp"

# 4. Direct check of a Sonos Spotify Connect coordinator
curl -s "http://192.168.15.80:1400/spotifyzc?action=getInfo"
# Expected: "status": 101, "statusString": "OK", "spotifyError": 0
```

**Windows / Spotify Desktop checklist (if a single PC still fails):**

```powershell
Test-NetConnection 192.168.15.80 -Port 1400
Get-NetConnectionProfile
Get-NetFirewallApplicationFilter -Program "*Spotify*" | Get-NetFirewallRule | Format-Table DisplayName, Enabled, Action, Direction, Profile
```

- Active LAN adapter profile should be **`Private`** (not `Public`).
- Disable unused **virtual TAP / VPN adapters** — an active secondary TAP adapter can break Spotify Desktop's local mDNS discovery binding.
- **Spotify Web (`open.spotify.com`)** uses cloud discovery only (no mDNS): verify under *spotify.com/account → Apps* that **Sonos** is linked to the same Spotify account.
- **LuCI warning *"There are legacy iptables rules present on the system"*:** If using `mwan3`, this comes from `mwan3`'s `*mangle` chains via `iptables-nft` and is expected/required.
- **Rollback from `mdns-repeater` to `avahi-daemon`:**
  ```sh
  /etc/init.d/mdns-repeater stop && /etc/init.d/mdns-repeater disable
  /etc/init.d/avahi-daemon enable && /etc/init.d/avahi-daemon start
  ```
