#!/usr/bin/env bash
# Look for a router on the private VLAN. Read-only: it only reads state and sends pings/ARP probes.
# Run as root on the host:   bash find-private-gw.sh [iface] 2>&1 | tee gw-probe.txt
IF=${1:-bond0.2}
VMAC='00:00:0c:07:ac|00:00:0c:9f:f|00:00:5e:00:01|00:00:5e:00:02'   # HSRPv1 | HSRPv2 | VRRP v4 | VRRP v6
have() { command -v "$1" >/dev/null 2>&1; }
hdr() { printf '\n=== %s\n' "$*"; }

hdr "host"; hostname; uname -r
ip link show "$IF" >/dev/null 2>&1 || { echo "no interface $IF"; exit 1; }

hdr "1. config: addresses and routes on $IF"
ip -br addr show dev "$IF"
ip -4 route show dev "$IF"; ip -6 route show dev "$IF"
echo "-- route to an address outside the subnet (via $IF = a gateway is configured):"
ip -4 route get 192.0.2.1

hdr "2. IPv6 routers (router advertisements, all-routers group)"
echo "-- routes learned from RAs:"; ip -6 route show dev "$IF" proto ra
echo "-- ping ff02::2 (all-routers; routers answer, plain hosts do not):"
OWN=$(ip -6 -br addr show dev "$IF" | grep -oE 'fe80::[0-9a-f:]+' | head -1)
ping -6 -n -c3 -W1 "ff02::2%$IF" 2>&1 | grep -E 'bytes from|packets' |
  sed "s|from ${OWN:-none}%|from ${OWN:-none} (THIS HOST, it forwards for the mesh)%|"
echo "-- neighbors flagged as router:"; ip -6 neigh show dev "$IF" | grep -i router || echo "(none)"
if have rdisc6; then echo "-- rdisc6:"; timeout 5 rdisc6 -1 "$IF" 2>&1 | head -30
else echo "-- rdisc6 not installed (apt install ndisc6) - skipped"; fi

hdr "3. IPv4 probes of likely gateway addresses"
# Candidates from the interface subnet: the first 3 and .254, and the last 4 hosts (with .1 of the last /24).
ip2int() { local IFS=.; read -r a b c d <<<"$1"; echo $(( (a << 24) | (b << 16) | (c << 8) | d )); }
int2ip() { echo "$(( $1 >> 24 & 255 )).$(( $1 >> 16 & 255 )).$(( $1 >> 8 & 255 )).$(( $1 & 255 ))"; }
CIDR=$(ip -4 -o addr show dev "$IF" | awk '{print $4; exit}')
[ -n "$CIDR" ] || { echo "no IPv4 address on $IF"; exit 1; }
LEN=${CIDR#*/}; MASK=$(( (0xFFFFFFFF << (32 - LEN)) & 0xFFFFFFFF ))
NET=$(( $(ip2int "${CIDR%/*}") & MASK )); BC=$(( NET | (~MASK & 0xFFFFFFFF) ))
CANDS=$(for n in $((NET + 1)) $((NET + 2)) $((NET + 3)) $((NET + 254)) $((BC - 254)) $((BC - 3)) $((BC - 2)) $((BC - 1)); do
  [ "$n" -gt "$NET" ] && [ "$n" -lt "$BC" ] && int2ip "$n"; done | awk '!seen[$0]++')
echo "subnet $CIDR"
for ip in $CANDS; do
  p=$(ping -n -c1 -W1 -I "$IF" "$ip" >/dev/null 2>&1 && echo ping-ok || echo no-ping)
  a=""; have arping && a=$(arping -c1 -w1 -I "$IF" "$ip" >/dev/null 2>&1 && echo arp-ok || echo no-arp)
  printf '%-14s %-8s %s\n' "$ip" "$p" "$a"
done
echo "-- ping 224.0.0.2 (IPv4 all-routers):"
ping -n -c2 -W1 -I "$IF" 224.0.0.2 2>&1 | grep -E 'bytes from|packets'

hdr "4. neighbor table on $IF"
ip -4 neigh show dev "$IF" | grep -v FAILED | awk '{print $3}' | sort | uniq -c | sort -rn | head -5 | sed 's/^/MAC count: /'
echo "-- entries with a virtual router MAC (HSRP/VRRP):"
ip neigh show dev "$IF" | grep -iE "$VMAC" || echo "(none)"
echo "-- entries with a Cisco MAC prefix (00:00:0c):"
ip neigh show dev "$IF" | grep -i '00:00:0c' || echo "(none)"
echo "-- all IPv4 neighbors ($(ip -4 neigh show dev "$IF" | grep -vc FAILED)), first 25:"
ip -4 neigh show dev "$IF" | grep -v FAILED | head -25

hdr "5. LLDP (the switch on each physical port)"
if have lldpctl; then lldpctl 2>&1 | grep -E 'Interface|SysName|MgmtIP|PortID|PortDescr|VLAN' | head -40
else networkctl lldp 2>&1 | head -20 || echo "no LLDP data (networkctl or lldpd)"; fi

hdr "6. public gateway MACs, for comparison"
ip -4 neigh show dev bond0 | grep -iE "$VMAC" || echo "(none cached)"
