#!/usr/bin/env python3
"""Verify the BMC of a metal-bom host over Redfish. Run from a machine that can reach the BMC
(the VPN laptop), not from the host. Asks for the BMC URL, user and password (no echo).

    ./verify_metal_bmc.py
    ./verify_metal_bmc.py --only bios

At the prompt, give the ComputerSystem URL, e.g. https://<bmc>/redfish/v1/Systems/Self.
A bare address also works: the script then finds the system in /redfish/v1/Systems.

Sections (numbered like the checklist; the rest are in verify_metal_host.py):
  6 bios  BIOS attributes match the expected values (current, and pending in Bios/SD);
          8 memory modules run at 2667 MT/s
  8 bmc   Redfish login works with the credentials, and the account role is readable and
          Administrator; BMC clock vs network time (SNTP).
          verify_metal_host.py checks the host clock against the same network time, so
          the two results together compare the BMC clock with the host clock.

Exit code: 0 = no FAIL (WARN allowed), 1 = at least one FAIL, 2 = usage error.
Needs only the Python 3 standard library.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import re
import socket
import ssl
import struct
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlsplit

# ---------------------------------------------------------------- expected values
BIOS_EXPECTED = {
    "Q00301_Operating_Mode": "Maximum_Performance",
    "Q00303_EfficiencyModeEn": "Auto",
    "Q00304_Memory_Speed": "Auto",
}
MEMORY_MODULES = 8  # populated DIMMs
MEMORY_SPEED_MTS = 2667  # speed each module must run at (Redfish OperatingSpeedMhz)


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


# ---------------------------------------------------------------- prompts
def prompt_bmc() -> tuple[str, str | None, str, str]:
    """Ask for the BMC URL, user and password on the terminal, even when stdin is a pipe.

    Return (base URL, ComputerSystem path or None, user, password).
    """
    try:  # separate handles: a terminal is not seekable, so text mode "r+" fails
        tty_in, tty_out = open("/dev/tty"), open("/dev/tty", "w")
    except OSError:
        print("The BMC prompts need a terminal.", file=sys.stderr)
        sys.exit(2)

    def ask(label: str) -> str:
        while True:
            tty_out.write(f"{label}: ")
            tty_out.flush()
            line = tty_in.readline()
            if not line:  # EOF (Ctrl-D)
                sys.exit("aborted")
            if answer := line.strip():
                return answer

    with tty_in, tty_out:
        while True:
            # Accept the ComputerSystem URL, or a bare address (https:// is assumed).
            raw = ask("BMC URL (e.g. https://<bmc>/redfish/v1/Systems/Self)")
            parts = urlsplit(raw if "://" in raw else f"https://{raw}")
            path = parts.path.rstrip("/")
            system = re.fullmatch(r"/redfish/v1/Systems/[^/]+", path)
            if parts.scheme in ("http", "https") and parts.netloc and (system or path in ("", "/redfish/v1")):
                url = f"{parts.scheme}://{parts.netloc}"
                break
            tty_out.write(f"  not a BMC or ComputerSystem URL: {raw}\n")
        user = ask("BMC user")
        while not (password := getpass.getpass("BMC password: ")):
            pass
    return url, system.group(0) if system else None, user, password


# ---------------------------------------------------------------- Redfish
class Redfish:
    def __init__(self, url: str, system: str | None, user: str, password: str) -> None:
        self.base = url
        self.given_system = system
        self.user = user
        self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        self.ctx = ssl._create_unverified_context()  # BMCs use self-signed certificates
        self.login_error: str | None = None
        self.system: str | None = None

    def get(self, path: str) -> dict:
        req = urllib.request.Request(self.base + path, headers={"Authorization": self.auth, "Accept": "application/json"})
        with urllib.request.urlopen(req, context=self.ctx, timeout=15) as resp:
            return json.load(resp)

    def login(self) -> str | None:
        """One authenticated read. Return an error, or None. Called once: BMCs lock accounts after failures."""
        if self.system or self.login_error:
            return self.login_error
        try:
            if self.given_system:
                if "ComputerSystem" not in str(self.get(self.given_system).get("@odata.type", "ComputerSystem")):
                    self.login_error = f"{self.given_system} is not a ComputerSystem"
                else:
                    self.system = self.given_system
                return self.login_error
            members = [m["@odata.id"] for m in self.get("/redfish/v1/Systems").get("Members", [])]
            self.system = next((m for m in members if m.rstrip("/").endswith("/Self")), members[0] if members else None)
            if not self.system:
                self.login_error = "/redfish/v1/Systems has no members"
        except urllib.error.HTTPError as e:
            self.login_error = f"HTTP {e.code}" + (" (credentials rejected)" if e.code in (401, 403)
                                                   else " (no such system)" if e.code == 404 else "")
        except (urllib.error.URLError, OSError) as e:
            self.login_error = f"cannot reach {self.base}: {getattr(e, 'reason', e)}"
        return self.login_error

    def role(self) -> str | None:
        """Return the RoleId of the logged-in account, or None if the BMC does not expose it."""
        try:
            for m in self.get("/redfish/v1/AccountService/Accounts").get("Members", []):
                account = self.get(m["@odata.id"])
                if account.get("UserName") == self.user:
                    return account.get("RoleId")
        except (urllib.error.URLError, OSError, ValueError, KeyError):
            pass
        return None


# ---------------------------------------------------------------- 6. bios
def check_bios(r: Report, rf: Redfish) -> None:
    if err := rf.login():
        r.fail(f"Redfish login to {rf.base} failed: {err}")
        return
    try:
        current = rf.get(f"{rf.system}/Bios").get("Attributes", {})
    except (urllib.error.URLError, OSError, ValueError) as e:
        r.fail(f"GET {rf.system}/Bios failed: {e}")
        return
    try:
        pending = rf.get(f"{rf.system}/Bios/SD").get("Attributes", {})
    except (urllib.error.URLError, OSError, ValueError):
        pending = {}
    for key, want in BIOS_EXPECTED.items():
        have, queued = current.get(key), pending.get(key)
        if key not in current:
            r.fail(f"{key}: absent from {rf.system}/Bios (different BIOS firmware?)")
        elif have == want:
            r.ok(f"{key} = {have}")
            if queued is not None and queued != have:
                r.warn(f"{key}: pending change to {queued} in Bios/SD applies at next reboot")
        elif queued == want:
            r.fail(f"{key} = {have}; {want} is pending in Bios/SD and needs a reboot")
        else:
            r.fail(f"{key} = {have}, want {want}")
    check_memory(r, rf)


def check_memory(r: Report, rf: Redfish) -> None:
    """The real memory speed. The BIOS setting alone can differ from what the modules run at."""
    try:
        links = [m["@odata.id"] for m in rf.get(f"{rf.system}/Memory").get("Members", [])]
        modules = [rf.get(link) for link in links]
    except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
        r.fail(f"cannot read {rf.system}/Memory: {e}")
        return
    present = [m for m in modules if (m.get("Status") or {}).get("State") != "Absent" and (m.get("CapacityMiB") or 0) > 0]
    r.check(len(present) == MEMORY_MODULES, f"{len(present)} memory modules present",
            f"{len(present)} memory modules present, want {MEMORY_MODULES}")
    if not present:
        return
    off = [m for m in present if m.get("OperatingSpeedMhz") != MEMORY_SPEED_MTS]
    r.check(not off, f"all modules run at {MEMORY_SPEED_MTS} MT/s",
            f"{len(off)} of {len(present)} modules do not run at {MEMORY_SPEED_MTS} MT/s: "
            + ", ".join(f"{m.get('DeviceLocator') or m.get('Id')}={m.get('OperatingSpeedMhz')}" for m in off))


# ---------------------------------------------------------------- 8. bmc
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


def check_bmc(r: Report, args, rf: Redfish) -> None:
    err = rf.login()
    if not r.check(err is None, f"Redfish login to {rf.base} works as {rf.user} (system {rf.system})",
                   f"Redfish login to {rf.base} as {rf.user} failed: {err}"):
        return
    role = rf.role()
    if role is None:
        r.warn(f"cannot read the role of {rf.user} from AccountService. Confirm that it can open an "
               "ADMINISTRATOR session, over Redfish and over IPMI")
    elif role != "Administrator":
        r.warn(f"{rf.user} has role {role}: changing BIOS settings needs Administrator")
    else:
        r.info(f"{rf.user} has role {role}")

    try:
        managers = [m["@odata.id"] for m in rf.get("/redfish/v1/Managers").get("Members", [])]
        mgr_path = next((m for m in managers if m.rstrip("/").endswith("/Self")), managers[0])
        t0 = time.time()
        mgr = rf.get(mgr_path)
        local_now = (t0 + time.time()) / 2
    except (urllib.error.URLError, OSError, ValueError, IndexError) as e:
        r.fail(f"cannot read the BMC manager: {e}")
        return
    raw = mgr.get("DateTime")
    if not raw:
        r.fail(f"{mgr_path} has no DateTime")
        return
    bmc_time = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if bmc_time.tzinfo is None:  # no offset given: Redfish says DateTimeLocalOffset applies
        bmc_time = datetime.fromisoformat(raw + (mgr.get("DateTimeLocalOffset") or "+00:00"))
    vs_local = bmc_time.timestamp() - local_now
    max_skew = args.max_clock_skew
    try:
        net_offset, delay, server_ip = sntp_offset(args.ntp_server)
    except OSError as e:
        r.fail(f"cannot read network time from {args.ntp_server}: {e}")
        r.check(abs(vs_local) <= max_skew, f"fallback: BMC clock {raw} is {vs_local:+.1f} s from this machine",
                f"fallback: BMC clock {raw} is {vs_local:+.1f} s from this machine, limit ±{max_skew:g} s")
        return
    absolute = vs_local - net_offset
    r.check(abs(absolute) <= max_skew,
            f"BMC clock {raw} is {absolute:+.1f} s from network time ({args.ntp_server} {server_ip})",
            f"BMC clock {raw} is {absolute:+.1f} s from network time ({args.ntp_server} {server_ip}), limit ±{max_skew:g} s")
    r.info(f"for reference: this machine is {-net_offset:+.3f} s from network time (delay {delay * 1000:.0f} ms)")

    try:
        proto = rf.get(mgr["NetworkProtocol"]["@odata.id"]).get("NTP", {})
        servers = [s for s in proto.get("NTPServers") or [] if s]
        (r.info if proto.get("ProtocolEnabled") else r.warn)(
            f"BMC NTP {'enabled' if proto.get('ProtocolEnabled') else 'disabled'}, servers {servers or 'none'}")
    except (urllib.error.URLError, OSError, ValueError, KeyError):
        r.info("BMC NTP settings not readable")


# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--max-clock-skew", type=float, default=30, help="BMC clock limit vs network time, seconds (default 30)")
    ap.add_argument("--ntp-server", default="pool.ntp.org", help="reference for absolute time (default pool.ntp.org)")
    ap.add_argument("--only", choices=["bios", "bmc"], help="run one section")
    args = ap.parse_args()
    chosen = [args.only] if args.only else ["bios", "bmc"]

    r = Report()
    rf = Redfish(*prompt_bmc())
    print(f"{rf.base}{rf.given_system or ''}  {datetime.now(timezone.utc).isoformat(timespec='seconds')}")

    plan = {
        "bios": (6, "BIOS attributes and memory speed (Redfish)", lambda: check_bios(r, rf)),
        "bmc": (8, "BMC credentials and clock (Redfish)", lambda: check_bmc(r, args, rf)),
    }
    for name in ("bios", "bmc"):
        if name in chosen:
            n, title, fn = plan[name]
            r.section(n, title)
            try:
                fn()
            except Exception as e:  # one broken section must not hide the other
                r.fail(f"check crashed: {type(e).__name__}: {e}")

    verdict = r.c("31", "FAILED") if r.fails else r.c("32", "PASSED")
    print(f"\n{verdict}: {r.fails} fail, {r.warns} warn (BMC only)")
    return 1 if r.fails else 0


if __name__ == "__main__":
    sys.exit(main())
