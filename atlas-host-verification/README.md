# atlas-host-verification

Checks that a bare-metal host is ready for Atlas. The defaults match the metal-bom fleet: edit the config block at the top of `verify_metal_host.py` (subnets, IPv6 prefix, host naming, bond settings, kernel, OS) for another fleet. There are two scripts. Each one is a single file that uses only the Python 3 standard library, so you can copy it and run it.

| Script | Runs on | Checks |
|---|---|---|
| `verify_metal_host.py` | the host, as root | 1 public interface, 2 private interface, 3 netplan, 4 RAID 1 storage, 5 kernel, OS and clock, 7 SMT |
| `verify_metal_bmc.py` | a machine that can reach the BMC (VPN) | 6 BIOS attributes, 8 BMC credentials and clock |

The section numbers follow the original checklist. Every check prints `PASS`, `FAIL`, `WARN` or `info`. Both scripts exit with `0` when nothing fails, `1` when at least one check fails, and `2` on a usage error.

## Host

```bash
scp verify_metal_host.py root@<host>:
ssh root@<host> ./verify_metal_host.py
```

1. **Public:** a global IPv4 address on an interface that is up. Shows the link speed (the sum of the members for a bond) and pings the default gateways. Each bond member must link at 25G, and its NIC must run at its full PCIe width and speed (`current_link_width` and `current_link_speed` in sysfs match the `max_*` values). A NIC that trained at x8 in an x16 slot still shows 25G but drops packets under load.
2. **Private:** an interface that is up and holds an address in `10.51.0.0/19`. Shows the address, the MTU and the link speed. Jumbo frames must cross the switch: the script sends a ping of MTU − 28 bytes with DF set to a peer host. The private VLAN has no gateway, so the script picks the peer as follows:
   1. up to 5 IPv4 neighbors from `ip neigh` on the interface
   2. if none of them answers, the IPv6 all-nodes address `ff02::1%<iface>`, which every Linux host on the VLAN answers

   A peer that answers a small ping but not the jumbo ping is a FAIL: the path drops jumbo frames. If no peer answers, the script gives a WARN. Use `--private-peer <ip>` to choose the peer yourself.
3. **Netplan:** `netplan get` follows the metal-bom template, and the live state matches it:
   - `bond0`: 802.3ad, `lacp-rate: fast`, `layer3+4`, MTU 9000, two members
   - the hostname has the form `metal-<region>-<n>`, for example `metal-bom-8`
   - one `/26` IPv4 address, and one IPv6 address in `2401:1360:1:1::/64` that ends in `::<n>` from the hostname
   - DNS `8.8.8.8` and `8.8.4.4`
   - default routes with MTU 1500: IPv4 through the HSRP gateway of the `/26` (`.1`, `.65`, `.129`, `.193`), IPv6 through `2401:1360:1::1` on-link
   - `bond0.2`: VLAN 2, MTU 9000, one address in `10.51.0.0/19`
4. **RAID:** a RAID 1 array that is not degraded, holding a partition (or the whole array) that is larger than 6 TiB, has no file system or signature, and is not mounted. These are the same rules Atlas uses to pick the storage pool device. To create one: `sgdisk --new=4:0:0 --change-name=4:atlas-pool /dev/md0 && partprobe /dev/md0`.
5. **OS:** the running kernel is `7.0.0-48`, and the OS is Ubuntu 26.04.1. The host clock is within 1 s of network time, measured with SNTP against `pool.ntp.org`. The host has a TPM 2.0 (`/sys/class/tpm/tpm0/tpm_version_major` is `2`), which disk encryption uses to unlock at boot. The script reads sysfs because `systemd-creds has-tpm2` fails on a new host until `libtss2` is installed.
7. **SMT:** `smt/control` is `on` and `smt/active` is `1`.

Options: `--private-ip`, `--private-peer IP`, `--iperf-public HOST` and `--iperf-private HOST` (measured throughput, needs `iperf3 -s` on the other end), `--max-host-offset`, `--ntp-server`, `--only`, `--skip`.

Section 3 needs PyYAML, which netplan already installs on Ubuntu.

## BMC

```bash
./verify_metal_bmc.py              # asks for the BMC URL, user and password
./verify_metal_bmc.py --only bios
```

Give the ComputerSystem URL at the prompt, for example `https://<bmc>/redfish/v1/Systems/Self`. A bare address also works: the script then finds the system itself.

6. **BIOS:** reads `Systems/<id>/Bios` and the pending settings in `Bios/SD`. It expects:
   - `Q00301_Operating_Mode = Maximum_Performance`
   - `Q00303_EfficiencyModeEn = Auto`
   - `Q00304_Memory_Speed = Auto`

   A value that is only pending is reported as "needs a reboot". The script also reads `OperatingSpeedMhz` from each module in `Systems/<id>/Memory`: 8 modules must be present, and all must run at 2667 MT/s. The BIOS memory setting alone can differ from the real speed.
8. **BMC:** the Redfish login works, and the account's role is shown (a BIOS change needs Administrator). If the role cannot be read, the script gives a WARN: confirm that the account can open an ADMINISTRATOR session, over Redfish and over IPMI. The BMC clock is within 30 s of network time. The script also shows the BMC NTP setting.

The script logs in only once, because BMCs lock an account after repeated failures. Read the host clock result from `verify_metal_host.py` together with the BMC result: both use the same network time, so together they compare the BMC clock with the host clock.

### Fixing the BIOS settings

```bash
curl -sk -u <user> https://<bmc>/redfish/v1/Systems/Self/Bios/SD -D - -o /dev/null | grep -i etag
curl -sk -u <user> -X PATCH https://<bmc>/redfish/v1/Systems/Self/Bios/SD \
  -H 'Content-Type: application/json' -H 'If-Match: <etag>' \
  -d '{"Attributes":{"Q00301_Operating_Mode":"Maximum_Performance","Q00303_EfficiencyModeEn":"Auto","Q00304_Memory_Speed":"Auto"}}'
```

AMI BMCs can refuse the PATCH without `If-Match` (HTTP 428). After the PATCH, the script reports the values as pending. Reboot the host to apply them.

## Assumptions

- The IPv6 rule takes n from the hostname with `HOSTNAME_RE` (default `metal-([a-z]+)-(\d+)`) and compares the address as text, so `metal-bom-10` must use `::10`. The rule is never skipped: a hostname that does not match fails both the hostname check and the IPv6 check.
- `ethernets` must list only the two bond members. Unused NICs listed there count as a FAIL.
