#!/usr/bin/env python3
"""Verify a metal-bom bare-metal host (no BMC). Run on the host as root.

    ssh root@<host> ./verify_metal_host.py

Sections (numbered like the checklist; 6 and 8 are in verify_metal_bmc.py):
  1 public   public interface with a public address, link speed; each bond member links at
             25G and its NIC runs at full PCIe width and speed
  2 private  private interface with an address in 10.51.0.0/19, link speed, jumbo frames
             reach a peer host (ping of MTU size with DF set)
  3 netplan  netplan config and live state follow the metal-bom rules; hostname is
             metal-<region>-<n> and the IPv6 address is <prefix>::n
  4 raid     a free, unformatted partition (or array) on RAID 1, larger than 6 TiB
  5 os       running kernel 7.0.0-48, Ubuntu 26.04.1, host clock vs network time (SNTP), TPM 2.0
  7 smt      SMT is enabled

Exit code: 0 = no FAIL (WARN allowed), 1 = at least one FAIL, 2 = usage error.
Needs only the Python 3 standard library, plus PyYAML for section 3 (netplan depends on it).
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import socket
import stat
import struct
import subprocess
import sys
import time
from datetime import datetime, timezone
from glob import glob
from pathlib import Path

# ---------------------------------------------------------------- config
# Defaults match the metal-bom fleet. Edit this block for another fleet.
KERNEL_RE = re.compile(r"^7\.0\.0-48(-|$)")  # 7.0.0-48-generic
OS_ID, OS_VERSION_ID, OS_POINT_RELEASE = "ubuntu", "26.04", "26.04.1"

MIN_FREE_BYTES = 6 * 2**40  # "more than 6 TiB"

# Netplan rules
HOSTNAME_RE = re.compile(r"metal-([a-z]+)-(\d+)")  # metal-<region>-<n>; host n gets IPv6 <prefix>::n
BOND = "bond0"
BOND_MEMBERS = 2
BOND_PARAMS = {"mode": "802.3ad", "lacp-rate": "fast", "transmit-hash-policy": "layer3+4"}
JUMBO_MTU = 9000
BOND_MEMBER_SPEED_MBPS = 25000  # each bond member must link at 25G
DEFAULT_ROUTE_MTU = 1500
NAMESERVERS = ["8.8.8.8", "8.8.4.4"]
PUBLIC_V4_PREFIXLEN = 26  # gateway = HSRP address = first host of the /26 (.1 .65 .129 .193)
PUBLIC_V6_NET = ipaddress.ip_network("2401:1360:1:1::/64")  # host N -> <prefix>::N
PUBLIC_V6_GW = ipaddress.ip_address("2401:1360:1::1")  # on-link
PRIVATE_VLAN = "bond0.2"
PRIVATE_VLAN_ID = 2
PRIVATE_NET = ipaddress.ip_network("10.51.0.0/19")

SECTIONS = ["public", "private", "netplan", "raid", "os", "smt"]


# ---------------------------------------------------------------- reporting
class Report:
    def __init__(self) -> None:
        self.fails = 0
        self.warns = 0
        color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
        self.c = (lambda code, s: f"\033[{code}m{s}\033[0m") if color else (lambda code, s: s)

    def section(self, n: int, title: str) -> None:
        print(f"\n{self.c('1', f'[{n}] {title}')}")

    def ok(self, msg: str) -> None:
        print(f"  {self.c('32', 'PASS')}  {msg}")

    def fail(self, msg: str) -> None:
        self.fails += 1
        print(f"  {self.c('31', 'FAIL')}  {msg}")

    def warn(self, msg: str) -> None:
        self.warns += 1
        print(f"  {self.c('33', 'WARN')}  {msg}")

    def info(self, msg: str) -> None:
        print(f"  {self.c('2', 'info')}  {msg}")

    def check(self, cond: object, good: str, bad: str | None = None) -> bool:
        """Print PASS with `good` or FAIL with `bad`. An empty `good` makes a silent guard."""
        if not cond:
            self.fail(bad or good)
        elif good:
            self.ok(good)
        return bool(cond)


def run(cmd: list[str], timeout: float = 30) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", f"{cmd[0]}: not installed")
    except OSError as e:  # e.g. PermissionError when not root
        return subprocess.CompletedProcess(cmd, 126, "", f"{cmd[0]}: {e}")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"{cmd[0]}: timed out after {timeout}s")


def read(path: str | Path, default: str = "") -> str:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return default


def ip_json(*args: str) -> list[dict]:
    p = run(["ip", "-j", *args])
    return json.loads(p.stdout or "[]") if p.returncode == 0 else []


# ---------------------------------------------------------------- link speed
def fmt_speed(mbps: int) -> str:
    return f"{mbps / 1000:g} Gb/s" if mbps >= 1000 else f"{mbps} Mb/s"


def link_speed(iface: str) -> str:
    """Negotiated speed. Bonds report the sum of active members. VLANs use their lower device."""
    base = Path("/sys/class/net") / iface
    try:
        mbps = int(read(base / "speed", "-1"))
    except ValueError:
        mbps = -1
    members = read(base / "bonding/slaves").split()
    if members:
        parts = [f"{m} {link_speed(m)}" for m in members]
        total = fmt_speed(mbps) if mbps > 0 else "unknown"
        return f"{total} total ({', '.join(parts)})"
    if mbps > 0:
        return fmt_speed(mbps)
    lowers = [p.name[len("lower_"):] for p in base.glob("lower_*")] if base.exists() else []
    if lowers:
        return f"{link_speed(lowers[0])} (via {lowers[0]})"
    return "unknown (driver does not report speed)"


def iperf(server: str, bind: str, report: Report) -> None:
    """Measure real throughput to an iperf3 server, both directions."""
    for label, extra in (("TX", []), ("RX", ["-R"])):
        p = run(["iperf3", "-c", server, "-B", bind, "-t", "5", "-P", "4", "-J", *extra], timeout=30)
        try:
            bps = json.loads(p.stdout)["end"]["sum_received"]["bits_per_second"]
            report.info(f"iperf3 {label} {bind} -> {server}: {bps / 1e9:.2f} Gb/s (4 streams, 5 s)")
        except (ValueError, KeyError):
            report.warn(f"iperf3 {label} to {server} failed: {(p.stderr or p.stdout).strip()[:200]}")


def ping(target: str, iface: str | None = None, count: int = 3, size: int | None = None) -> bool:
    cmd = ["ping", "-n", "-q", "-c", str(count), "-W", "1"]
    if iface:
        cmd += ["-I", iface]
    if size:
        cmd += ["-M", "do", "-s", str(size)]
    return run([*cmd, target]).returncode == 0


def ping_responders(target: str, iface: str, size: int | None = None, count: int = 2) -> set[str]:
    """Return the addresses that answer. Works for multicast targets, which many hosts answer."""
    cmd = ["ping", "-n", "-c", str(count), "-W", "1", "-I", iface]
    if size:
        cmd += ["-M", "do", "-s", str(size)]
    out = run([*cmd, target], timeout=count + 5).stdout
    return {m.split("%")[0] for m in re.findall(r"bytes from ([0-9a-fA-F:.%\w-]+?):? icmp", out)}


def jumbo_check(r: Report, iface: str, mtu: int, peer: str | None) -> None:
    """Prove that full-MTU frames cross the switch, with DF set so nothing fragments."""
    v4_size, v6_size = mtu - 28, mtu - 48  # IPv4 + ICMP headers, IPv6 + ICMPv6 headers
    if peer:
        peers = [peer]
    else:
        neigh = ip_json("-4", "neigh", "show", "dev", iface)
        peers = [n["dst"] for n in neigh if set(n.get("state") or []) & {"REACHABLE", "STALE", "DELAY", "PROBE"}][:5]
    silent = []
    for p in peers:
        if ping_responders(p, iface, v4_size):
            r.ok(f"{mtu}-byte frames with DF reach {p} over {iface}")
            return
        if ping_responders(p, iface, count=1):
            r.fail(f"{p} answers a small ping but not a {mtu}-byte ping with DF: the path drops jumbo frames")
            return
        silent.append(p)
    # No IPv4 peer answered: every Linux host on the VLAN answers the IPv6 all-nodes address.
    own = {a["local"] for link in ip_json("-6", "addr", "show", "dev", iface) for a in link.get("addr_info", [])}
    group = f"ff02::1%{iface}"
    jumbo = ping_responders(group, iface, v6_size) - own
    if jumbo:
        r.ok(f"{mtu}-byte frames with DF reach {len(jumbo)} host(s) on {iface} (e.g. {sorted(jumbo)[0]})")
        return
    small = ping_responders(group, iface) - own
    if small:
        r.fail(f"{len(small)} host(s) on {iface} answer a small ping but not a {mtu}-byte ping with DF: "
               "the path drops jumbo frames")
    else:
        tried = f"{', '.join(silent)} and " if silent else ""
        r.warn(f"no peer on {iface} answered ({tried}{group}), so jumbo frames are not verified. "
               "Pass --private-peer <ip of another host>")


def global_addrs(links: list[dict]) -> list[tuple[str, ipaddress.IPv4Interface | ipaddress.IPv6Interface]]:
    out = []
    for link in links:
        for a in link.get("addr_info", []):
            if a.get("scope") == "global" and a.get("family") in ("inet", "inet6"):
                out.append((link["ifname"], ipaddress.ip_interface(f"{a['local']}/{a['prefixlen']}")))
    return out


def default_gw(family: str) -> str | None:
    routes = ip_json(family, "route", "show", "default")
    return routes[0].get("gateway") if routes else None


# ---------------------------------------------------------------- 1. public
def check_public(r: Report, args) -> None:
    pub = [(i, a) for i, a in global_addrs(ip_json("addr", "show")) if a.ip.is_global]
    v4 = [(i, a) for i, a in pub if a.version == 4]
    if not r.check(bool(v4), "", "no interface holds a public IPv4 address"):
        return
    for iface in dict.fromkeys(i for i, _ in pub):
        addrs = ", ".join(str(a) for i, a in pub if i == iface)
        state = read(f"/sys/class/net/{iface}/operstate", "?")
        r.check(state == "up", f"{iface} [{state}] public: {addrs}", f"{iface} is {state}, public: {addrs}")
        r.info(f"{iface} link speed: {link_speed(iface)}")
    if not any(a.version == 6 for _, a in pub):
        r.warn("no public IPv6 address")
    for fam, flag in (("-4", "IPv4"), ("-6", "IPv6")):
        gw = default_gw(fam)
        if gw and ping(gw, count=2):
            r.ok(f"{flag} default gateway {gw} answers ping")
        else:
            r.warn(f"{flag} default gateway {gw or '(none)'} does not answer ping")
    if args.iperf_public:
        iperf(args.iperf_public, str(v4[0][1].ip), r)


def pcie_gts(value: str) -> float:
    """Parse a PCIe link speed such as "16.0 GT/s PCIe". Return 0 when unknown."""
    m = re.match(r"\s*([\d.]+)", value)
    return float(m.group(1)) if m else 0.0


def check_bond_members(r: Report, root: Path = Path("/sys")) -> None:
    """Each bond member links at the expected speed, and its NIC uses its full PCIe link.

    A NIC in a slot that trained at fewer lanes still shows a normal port speed but drops
    packets under load, so the port speed alone does not catch it.
    """
    net = root / "class/net"
    members = read(net / BOND / "bonding/slaves").split()
    if not r.check(bool(members), "", f"{BOND} has no members, so link speed and PCIe are not checked"):
        return
    for nic in members:
        try:
            mbps = int(read(net / nic / "speed", "-1"))
        except ValueError:
            mbps = -1
        shown = fmt_speed(mbps) if mbps > 0 else "unknown"
        r.check(mbps == BOND_MEMBER_SPEED_MBPS, f"{nic} links at {shown}",
                f"{nic} links at {shown}, want {fmt_speed(BOND_MEMBER_SPEED_MBPS)}")
        dev = net / nic / "device"
        link = {k: read(dev / k) for k in ("current_link_width", "max_link_width", "current_link_speed", "max_link_speed")}
        if not all(link.values()) or not link["current_link_width"].isdigit() or not link["max_link_width"].isdigit():
            r.warn(f"{nic}: PCIe link width or speed not readable in {dev}")
            continue
        cur_w, max_w = int(link["current_link_width"]), int(link["max_link_width"])
        cur_s, max_s = (link[k].removesuffix(" PCIe") for k in ("current_link_speed", "max_link_speed"))
        r.check(cur_w >= max_w and pcie_gts(cur_s) >= pcie_gts(max_s),
                f"{nic} PCIe x{cur_w} at {cur_s} (the NIC supports x{max_w} at {max_s})",
                f"{nic} PCIe link is degraded: x{cur_w} at {cur_s}, the NIC supports x{max_w} at {max_s}. "
                "Reseat the card or move it to a full-width slot")


# ---------------------------------------------------------------- 2. private
def check_private(r: Report, args) -> None:
    cands = [(i, a) for i, a in global_addrs(ip_json("addr", "show"))
             if a.version == 4 and a.ip.is_private and not re.match(r"(lo|wg|docker|virbr|br-|veth)", i)]
    if args.private_ip:
        cands = [(i, a) for i, a in cands if str(a.ip) == args.private_ip]
    else:
        cands.sort(key=lambda c: c[1].ip not in PRIVATE_NET)  # prefer 10.51.0.0/19
    if not r.check(bool(cands), "", f"no interface holds a private IPv4 address{' ' + args.private_ip if args.private_ip else ''}"):
        return
    iface, addr = cands[0]
    state = read(f"/sys/class/net/{iface}/operstate", "?")
    mtu = read(f"/sys/class/net/{iface}/mtu", "?")
    r.check(state == "up", f"{iface} [{state}] private: {addr}, MTU {mtu}", f"{iface} is {state}")
    r.info(f"{iface} link speed: {link_speed(iface)}")
    if mtu.isdigit() and int(mtu) > 1500:
        jumbo_check(r, iface, int(mtu), args.private_peer)
    else:
        r.warn(f"{iface} MTU is {mtu}, not jumbo, so jumbo frames are not checked")

    if args.iperf_private:
        iperf(args.iperf_private, str(addr.ip), r)


# ---------------------------------------------------------------- 3. netplan
def is_default(route: dict) -> bool:
    return str(route.get("to")) in ("default", "0.0.0.0/0", "::/0")


def validate_netplan(cfg: dict, hostname: str) -> list[tuple[bool | None, str]]:
    """Return (passed, message) for each netplan rule. Pure, so it can be tested offline."""
    res: list[tuple[bool | None, str]] = []

    def chk(cond, msg):
        res.append((bool(cond), msg))
        return bool(cond)

    net = (cfg or {}).get("network") or {}
    chk(net.get("version") == 2, "version: 2")
    eths = net.get("ethernets") or {}
    bonds = net.get("bonds") or {}
    bond = bonds.get(BOND)
    if not isinstance(bond, dict):
        chk(False, f"bond {BOND} exists")
        return res
    chk(set(bonds) == {BOND}, f"{BOND} is the only bond (found {sorted(bonds)})")

    members = bond.get("interfaces") or []
    chk(len(members) == BOND_MEMBERS, f"{BOND} has {BOND_MEMBERS} members (found {members})")
    for m in members:
        chk(m in eths and not eths[m], f"member {m} is declared in ethernets with empty config ({{}})")
    extra = sorted(set(eths) - set(members))
    chk(not extra, f"ethernets lists only bond members (extra: {extra})" if extra else "ethernets lists only bond members")

    chk(bond.get("mtu") == JUMBO_MTU, f"{BOND} mtu {JUMBO_MTU} (found {bond.get('mtu')})")
    params = bond.get("parameters") or {}
    for k, v in BOND_PARAMS.items():
        chk(str(params.get(k)) == v, f"{BOND} {k}: {v} (found {params.get(k)})")
    for k in ("dhcp4", "dhcp6"):
        chk(not bond.get(k), f"{BOND} {k} off")
    chk("gateway4" not in bond and "gateway6" not in bond, f"{BOND} uses routes, not deprecated gateway4/gateway6")

    addrs = [ipaddress.ip_interface(str(a)) for a in bond.get("addresses") or []]
    v4 = [a for a in addrs if a.version == 4]
    v6 = [a for a in addrs if a.version == 6]
    v4_gw = None
    if chk(len(v4) == 1, f"{BOND} has exactly one IPv4 address (found {[str(a) for a in v4]})"):
        a = v4[0]
        chk(a.ip.is_global, f"{a} is public")
        chk(a.network.prefixlen == PUBLIC_V4_PREFIXLEN, f"{a} uses /{PUBLIC_V4_PREFIXLEN}")
        v4_gw = a.network.network_address + 1  # HSRP gateway of the /26
    m = HOSTNAME_RE.fullmatch(hostname)
    chk(m, f"hostname {hostname!r} has the form metal-<region>-<n>" if m
        else f"hostname {hostname!r} is not of the form metal-<region>-<n>")
    if chk(len(v6) == 1, f"{BOND} has exactly one IPv6 address (found {[str(a) for a in v6]})"):
        a = v6[0]
        chk(a.ip in PUBLIC_V6_NET and a.network.prefixlen == 64, f"{a} is in {PUBLIC_V6_NET}")
        if m:
            want = f"{PUBLIC_V6_NET.network_address.compressed}{m.group(2)}"
            ok = a.ip.compressed == want
            chk(ok, f"{a.ip} matches hostname {hostname}" if ok
                else f"{a.ip} does not match hostname {hostname}: want {want}")
        else:  # never skip: without n from the hostname the address cannot be confirmed
            chk(False, f"{a.ip} cannot be matched to hostname {hostname!r}: it is not metal-<region>-<n>")

    ns = bond.get("nameservers") or {}
    chk([str(x) for x in ns.get("addresses") or []] == NAMESERVERS, f"nameservers {NAMESERVERS} (found {ns.get('addresses')})")
    chk(not ns.get("search"), f"nameserver search list empty (found {ns.get('search')})")

    defaults = [rt for rt in bond.get("routes") or [] if is_default(rt)]
    d4 = [rt for rt in defaults if ipaddress.ip_address(str(rt.get("via"))).version == 4]
    d6 = [rt for rt in defaults if ipaddress.ip_address(str(rt.get("via"))).version == 6]
    if chk(len(d4) == 1, f"one IPv4 default route (found {len(d4)})") and v4_gw:
        chk(str(d4[0].get("via")) == str(v4_gw), f"IPv4 default via {v4_gw}, the HSRP gateway of the /26 (found {d4[0].get('via')})")
        chk(d4[0].get("mtu") == DEFAULT_ROUTE_MTU, f"IPv4 default route mtu {DEFAULT_ROUTE_MTU} (found {d4[0].get('mtu')})")
    if chk(len(d6) == 1, f"one IPv6 default route (found {len(d6)})"):
        chk(ipaddress.ip_address(str(d6[0].get("via"))) == PUBLIC_V6_GW, f"IPv6 default via {PUBLIC_V6_GW} (found {d6[0].get('via')})")
        chk(d6[0].get("on-link") is True, "IPv6 default route on-link: true")
        chk(d6[0].get("mtu") == DEFAULT_ROUTE_MTU, f"IPv6 default route mtu {DEFAULT_ROUTE_MTU} (found {d6[0].get('mtu')})")

    vlan = (net.get("vlans") or {}).get(PRIVATE_VLAN)
    if chk(isinstance(vlan, dict), f"vlan {PRIVATE_VLAN} exists") and isinstance(vlan, dict):
        chk(vlan.get("id") == PRIVATE_VLAN_ID, f"{PRIVATE_VLAN} id {PRIVATE_VLAN_ID} (found {vlan.get('id')})")
        chk(vlan.get("link") == BOND, f"{PRIVATE_VLAN} link {BOND} (found {vlan.get('link')})")
        chk(vlan.get("mtu") == JUMBO_MTU, f"{PRIVATE_VLAN} mtu {JUMBO_MTU} (found {vlan.get('mtu')})")
        va = [ipaddress.ip_interface(str(a)) for a in vlan.get("addresses") or []]
        chk(len(va) == 1 and va[0].ip in PRIVATE_NET and va[0].network.prefixlen == PRIVATE_NET.prefixlen,
            f"{PRIVATE_VLAN} has one address in {PRIVATE_NET} (found {[str(a) for a in va]})")
        chk(not vlan.get("routes") and not vlan.get("gateway4"), f"{PRIVATE_VLAN} has no routes")
        chk(not vlan.get("dhcp4") and not vlan.get("dhcp6"), f"{PRIVATE_VLAN} dhcp off")
    return res


def check_netplan(r: Report, args) -> None:
    try:
        import yaml
    except ImportError:
        r.fail("python3-yaml is missing (apt install python3-yaml)")
        return
    files = sorted(glob("/etc/netplan/*.yaml"))
    r.info(f"files: {', '.join(files) or '(none)'}")
    for f in files:
        mode = stat.S_IMODE(os.stat(f).st_mode)
        if mode & 0o077:
            r.warn(f"{f} mode {mode:o}: other users can read it (netplan wants 600)")
    p = run(["netplan", "get", "all"])
    if not r.check(p.returncode == 0, "", f"netplan get failed: {p.stderr.strip()}"):
        return
    cfg = yaml.safe_load(p.stdout) or {}
    hostname = socket.gethostname()
    for passed, msg in validate_netplan(cfg, hostname):
        (r.info if passed is None else r.ok if passed else r.fail)(msg)

    # The live state must match the file. This catches a config that was edited but never applied.
    bond_state = read(f"/proc/net/bonding/{BOND}")
    if r.check(bool(bond_state), f"live: /proc/net/bonding/{BOND} present", f"live: {BOND} does not exist"):
        policy = re.search(r"Transmit Hash Policy: (\S+)", bond_state)
        r.check("Transmit Hash Policy: layer3+4" in bond_state, "live: hash policy layer3+4",
                f"live: hash policy is {policy.group(1) if policy else '?'}")
        r.check("IEEE 802.3ad" in bond_state, "live: mode 802.3ad", "live: mode is not 802.3ad")
        r.check("LACP rate: fast" in bond_state, "live: LACP rate fast", "live: LACP rate is not fast")
        slaves = re.findall(r"Slave Interface: (\S+)\nMII Status: (\S+)", bond_state)
        r.check(len(slaves) == BOND_MEMBERS and all(s == "up" for _, s in slaves),
                f"live: members {', '.join(f'{n}={s}' for n, s in slaves)}",
                f"live: members {slaves or 'none'}, want {BOND_MEMBERS} up")
        ports = re.search(r"Active Aggregator Info:.*?Number of ports: (\d+)", bond_state, re.S)
        r.check(ports and int(ports.group(1)) == BOND_MEMBERS,
                f"live: LACP aggregator has {BOND_MEMBERS} ports (switch side agrees)",
                f"live: LACP aggregator has {ports.group(1) if ports else '?'} ports, want {BOND_MEMBERS}")
    for iface in (BOND, PRIVATE_VLAN):
        mtu = read(f"/sys/class/net/{iface}/mtu", "?")
        r.check(mtu == str(JUMBO_MTU), f"live: {iface} mtu {mtu}", f"live: {iface} mtu {mtu}, want {JUMBO_MTU}")
    net = cfg.get("network") or {}
    live = {str(a) for i, a in global_addrs(ip_json("addr", "show"))}
    for iface, conf in [(BOND, (net.get("bonds") or {}).get(BOND)), (PRIVATE_VLAN, (net.get("vlans") or {}).get(PRIVATE_VLAN))]:
        for a in (conf or {}).get("addresses") or []:
            a = str(ipaddress.ip_interface(str(a)))
            r.check(a in live, f"live: {a} is configured", f"live: {a} is in netplan but not on the host")
    for fam in ("-4", "-6"):
        for rt in ip_json(fam, "route", "show", "default"):
            mtu = next((m.get("mtu") for m in rt.get("metrics", []) if "mtu" in m), None)
            r.check(mtu == DEFAULT_ROUTE_MTU, f"live: default via {rt.get('gateway')} mtu {mtu}",
                    f"live: default via {rt.get('gateway')} has mtu {mtu}, want {DEFAULT_ROUTE_MTU}")


# ---------------------------------------------------------------- 4. raid
def busy_reason(dev: dict) -> str:
    """Same rules as Atlas host inspection (host_inspection.py _busy_reason)."""
    mounts = [m for m in (dev.get("mountpoints") or [dev.get("mountpoint")]) if m]
    checks = (
        (dev.get("children"), "has partitions or holders"),
        (dev.get("pttype") and dev.get("type") != "part", "has a partition table"),
        (dev.get("fstype"), f"has a file system or signature ({dev.get('fstype')})"),
        (mounts, f"is in use ({', '.join(mounts)})"),
        (dev.get("ro") in (True, "1"), "is read-only"),
        (dev.get("rm") in (True, "1"), "is removable"),
    )
    return ", ".join(msg for bad, msg in checks if bad)


def raid1_candidates(blockdevices: list[dict]) -> dict[str, list[dict]]:
    """Map each RAID 1 array path to the array itself (if childless) and the partitions on it."""
    arrays: dict[str, dict] = {}
    stack = list(blockdevices)
    while stack:
        d = stack.pop()
        if d.get("type") == "raid1":
            arrays[d["path"]] = d  # an array appears once per member disk; dedupe by path
        stack.extend(d.get("children") or [])
    out = {}
    for path, arr in arrays.items():
        found, todo = [arr], list(arr.get("children") or [])
        while todo:
            d = todo.pop()
            if d.get("type") == "part":
                found.append(d)
            todo.extend(d.get("children") or [])
        out[path] = found
    return out


def check_raid(r: Report, args) -> None:
    p = run(["lsblk", "-J", "-b", "-o", "NAME,PATH,TYPE,SIZE,FSTYPE,PTTYPE,MOUNTPOINTS,RO,RM"])
    if not r.check(p.returncode == 0, "", f"lsblk failed: {p.stderr.strip()}"):
        return
    arrays = raid1_candidates(json.loads(p.stdout)["blockdevices"])
    if not r.check(bool(arrays), "", "no RAID 1 array found"):
        return
    best = None
    for path, devs in sorted(arrays.items()):
        md = Path("/sys/block") / Path(path).name / "md"
        degraded = read(md / "degraded", "?")
        sync = read(md / "sync_action", "?")
        disks = read(md / "raid_disks", "?")
        r.check(degraded == "0", f"{path}: raid1, {disks} disks, not degraded, sync_action={sync}",
                f"{path}: raid1 is degraded ({degraded} missing of {disks})")
        if sync not in ("idle", "?"):
            r.warn(f"{path}: {sync} in progress")
        for d in devs:
            reason = busy_reason(d)
            if not reason and os.geteuid() == 0:
                # Atlas install-metal-storage.sh runs this check before zpool create.
                b = run(["blkid", "--probe", "--output", "value", "--match-tag", "TYPE", "--match-tag", "PTTYPE", d["path"]])
                if b.stdout.strip():
                    reason = f"blkid finds a signature ({b.stdout.strip()})"
            size = int(d.get("size") or 0)
            label = f"{d['path']} {size / 2**40:.2f} TiB"
            if reason:
                r.info(f"{label}: busy, {reason}")
            elif size <= MIN_FREE_BYTES:
                r.info(f"{label}: free, but not more than 6 TiB")
            else:
                r.info(f"{label}: free and unformatted")
                best = best or label
    r.check(best is not None, f"free RAID 1 device larger than 6 TiB: {best}",
            "no free, unformatted RAID 1 partition larger than 6 TiB "
            "(create one: sgdisk --new=4:0:0 --change-name=4:atlas-pool /dev/md0 && partprobe /dev/md0)")


# ---------------------------------------------------------------- 5. os and host clock
def check_os(r: Report, args) -> None:
    rel = os.uname().release
    r.check(bool(KERNEL_RE.match(rel)), f"running kernel {rel}", f"running kernel {rel}, want 7.0.0-48")
    default = os.path.basename(os.path.realpath("/boot/vmlinuz")) if os.path.exists("/boot/vmlinuz") else ""
    if default and not KERNEL_RE.match(default.removeprefix("vmlinuz-")):
        r.warn(f"/boot/vmlinuz points to {default}: the next boot may run a different kernel")
    osr = dict(re.findall(r'^(\w+)="?([^"\n]*)"?$', read("/etc/os-release"), re.M))
    pretty = osr.get("PRETTY_NAME", "?")
    point = re.search(rf"\b{re.escape(OS_POINT_RELEASE)}\b", f"{osr.get('VERSION', '')} {pretty}")
    r.check(osr.get("ID") == OS_ID and osr.get("VERSION_ID") == OS_VERSION_ID and point,
            f"OS {pretty}", f"OS {pretty}, want Ubuntu {OS_POINT_RELEASE}")
    check_host_clock(r, args)
    check_tpm(r)


NTP_EPOCH_OFFSET = 2208988800  # seconds from 1900-01-01 (NTP epoch) to 1970-01-01


def sntp_offset(server: str, tries: int = 4, timeout: float = 2.0) -> tuple[float, float, str]:
    """Query an NTP server (RFC 4330 SNTP). Return (network time - host clock, round-trip delay, server IP).

    Tries each address the name resolves to (a pool returns several) until one answers.
    Keeps the sample with the smallest delay, which has the smallest error (at most delay / 2).
    """

    def ntp_time(b: bytes) -> float:
        sec, frac = struct.unpack("!II", b)
        return sec - NTP_EPOCH_OFFSET + frac / 2**32

    tried = []
    for family, _, _, _, sockaddr in socket.getaddrinfo(server, 123, type=socket.SOCK_DGRAM):
        tried.append(str(sockaddr[0]))
        best: tuple[float, float] | None = None
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as sock:
                sock.settimeout(timeout)
                for _ in range(tries):
                    t1 = time.time()
                    transmit = struct.pack("!II", int(t1) + NTP_EPOCH_OFFSET, int((t1 % 1) * 2**32))
                    sock.sendto(b"\x23" + bytes(39) + transmit, sockaddr)  # LI 0, version 4, mode 3 (client)
                    try:
                        data, _ = sock.recvfrom(512)
                    except socket.timeout:
                        continue
                    t4 = time.time()
                    # Accept only a server reply (mode 4) that echoes our timestamp, is synchronized
                    # (LI != 3) and is not a kiss-of-death (stratum 0).
                    if len(data) < 48 or data[24:32] != transmit or data[0] & 7 != 4 or data[0] >> 6 == 3 or data[1] == 0:
                        continue
                    t2, t3 = ntp_time(data[32:40]), ntp_time(data[40:48])
                    offset, delay = ((t2 - t1) + (t3 - t4)) / 2, (t4 - t1) - (t3 - t2)
                    if best is None or delay < best[1]:
                        best = (offset, delay)
        except OSError:  # e.g. no IPv6 route to this address
            continue
        if best is not None:
            return best[0], best[1], tried[-1]
    raise OSError(f"no valid reply from {server} ({', '.join(tried)}), {tries} tries each")


def check_tpm(r: Report, root: Path = Path("/sys")) -> None:
    """Disk encryption unlocks with the TPM at boot. Read sysfs: `systemd-creds has-tpm2` fails on a
    new host until libtss2 is installed, and Atlas installs that later."""
    major = read(root / "class/tpm/tpm0/tpm_version_major")
    r.check(major == "2", "TPM 2.0 present (tpm0)",
            f"no TPM 2.0: tpm0 is {'version ' + major if major else 'absent'}. Disk encryption needs it to unlock at boot")


def check_host_clock(r: Report, args) -> None:
    """Host clock vs absolute network time. Part of section 5, not a BMC check."""
    try:
        net_offset, delay, server_ip = sntp_offset(args.ntp_server)
        r.check(abs(net_offset) <= args.max_host_offset,
                f"host clock is {-net_offset:+.3f} s from network time ({args.ntp_server} {server_ip}, delay {delay * 1000:.0f} ms)",
                f"host clock is {-net_offset:+.3f} s from network time ({args.ntp_server} {server_ip}), "
                f"limit ±{args.max_host_offset:g} s")
    except OSError as e:
        r.fail(f"cannot read network time from {args.ntp_server}: {e}")
    if run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"]).stdout.strip() != "yes":
        r.warn("the host clock is not NTP-synchronized (timedatectl), so it can drift")


# ---------------------------------------------------------------- 7. smt
def check_smt(r: Report, args) -> None:
    control = read("/sys/devices/system/cpu/smt/control", "?")
    active = read("/sys/devices/system/cpu/smt/active", "?")
    siblings = read("/sys/devices/system/cpu/cpu0/topology/thread_siblings_list", "?")
    threads = len(re.split(r"[,-]", siblings)) if siblings != "?" else 0
    r.check(control == "on" and active == "1",
            f"SMT on (control={control}, active={active}), {os.cpu_count()} logical CPUs, cpu0 siblings {siblings}",
            f"SMT not active (control={control}, active={active}, cpu0 siblings {siblings})"
            + (", kernel cmdline has nosmt" if "nosmt" in read("/proc/cmdline") else ""))
    if control == "on" and threads < 2:
        r.warn("cpu0 has no sibling thread")


# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--private-ip", help="pick the private interface by this address")
    ap.add_argument("--private-peer", metavar="IP", help="another host to send jumbo pings to (default: found automatically)")
    ap.add_argument("--iperf-public", metavar="HOST", help="measure throughput to this iperf3 server over the public address")
    ap.add_argument("--iperf-private", metavar="HOST", help="measure throughput to this iperf3 server over the private address")
    ap.add_argument("--max-host-offset", type=float, default=1.0, help="host clock limit vs network time, seconds (default 1)")
    ap.add_argument("--ntp-server", default="pool.ntp.org", help="reference for absolute time (default pool.ntp.org)")
    ap.add_argument("--only", help=f"comma list from: {','.join(SECTIONS)}")
    ap.add_argument("--skip", help="comma list of sections to skip")
    args = ap.parse_args()

    chosen = [s.strip() for s in args.only.split(",")] if args.only else list(SECTIONS)
    chosen = [s for s in chosen if s not in (args.skip or "").split(",")]
    if bad := [s for s in chosen if s not in SECTIONS]:
        ap.error(f"unknown section(s): {', '.join(bad)}")

    r = Report()
    print(f"{socket.gethostname()}  {datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    if os.geteuid() != 0:
        r.warn("not root: netplan and blkid checks need root")

    plan = {
        "public": (1, "Public interface and bond members", lambda: (check_public(r, args), check_bond_members(r))),
        "private": (2, "Private interface", lambda: check_private(r, args)),
        "netplan": (3, "Netplan (metal-bom rules)", lambda: check_netplan(r, args)),
        "raid": (4, "Free RAID 1 storage > 6 TiB", lambda: check_raid(r, args)),
        "os": (5, "Kernel, OS, host clock and TPM", lambda: check_os(r, args)),
        "smt": (7, "SMT", lambda: check_smt(r, args)),
    }
    for name in SECTIONS:
        if name in chosen:
            n, title, fn = plan[name]
            r.section(n, title)
            try:
                fn()
            except Exception as e:  # one broken section must not hide the others
                r.fail(f"check crashed: {type(e).__name__}: {e}")

    verdict = r.c("31", "FAILED") if r.fails else r.c("32", "PASSED")
    print(f"\n{verdict}: {r.fails} fail, {r.warns} warn (host only; BMC sections 6 and 8 are in verify_metal_bmc.py)")
    return 1 if r.fails else 0


if __name__ == "__main__":
    sys.exit(main())
