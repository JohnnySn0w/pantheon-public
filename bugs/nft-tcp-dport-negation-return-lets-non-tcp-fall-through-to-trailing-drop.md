---
symptom: "right after loading a port-scoped nft fence, unrelated non-TCP traffic on the host stops: DNS replies time out, ping fails both ways, a peer's fleet-health reports this host or a neighbour UNREACHABLE, and the fence's catch-all drop counter climbs by hundreds of packets a minute, though nothing is talking to the fenced port."
fix: "scope EVERY rule in the chain with the full match (e.g. `tcp dport 8200`), as t4431_echo_broker does. Never open the chain with a negated early exit like `tcp dport != 8200 return` in front of an unscoped trailing `drop`."
domain: "nftables, nft, firewall, fence, iptables-nft, ufw, tailscale, ICMP, UDP, DNS"
---

# nft: `tcp dport != N return` lets non-TCP packets fall through to a trailing drop (T-6401 C5)

Keywords: nftables, nft, negation, return, early exit, fall through, l4proto, implicit dependency, UDP dropped, ICMP dropped, DNS timeout, fence, catch-all drop

## Symptom
On 2026-11-12 the first apply of the OpenBao :8200 fence (`table inet t6401_openbao`) dropped all
UDP and ICMP on vpshost, on every interface, for about 3 minutes (02:02:55Z to 02:05:50Z). The
`other_iface_drop` counter reached 1118 packets. Recovery's fleet-host-health raised "hvmain UNREACHABLE"
because ICMP echo replies were dropped on vpshost, and one local health probe took 8 seconds because
of a dropped DNS reply. TCP was unaffected, so the vault UI, SSH and the Telegram poller all looked
healthy.

## Cause
A `tcp dport` match carries an implicit `meta l4proto tcp` dependency. For a packet that is not TCP,
the expression `tcp dport != 8200` is FALSE, not true: there is no TCP header to compare. So the
`return` never fires for UDP or ICMP. Those packets carry on down the chain, miss every
interface-scoped rule, and land on the unscoped final rule:

```
chain openbao_in {
    type filter hook input priority filter - 10; policy accept;
    tcp dport != 8200 return                                   # non-TCP: false, no return
    iifname "lo" return
    iifname "tailscale0" ip saddr @allowed ... return
    iifname "tailscale0" counter name "tailnet_reject" reject with tcp reset
    counter name "other_iface_drop" drop                       # every UDP/ICMP packet ends here
}
```

The chain sits at priority `filter - 10`, before ufw and before tailscale's `ts-input`, so nothing
later can accept the packets again.

## Fix
Put the match on every rule. Then a packet that doesn't match anything falls through to the
chain's `policy accept`:

```
iifname "lo" tcp dport 8200 return
iifname "tailscale0" ip saddr @allowed ip daddr <self> tcp dport 8200 return
iifname "tailscale0" tcp dport 8200 counter name "tailnet_reject" reject with tcp reset
tcp dport 8200 counter name "other_iface_drop" drop
```

`/etc/nftables.d/t4431-echo-broker.nft` is the house reference for this shape.

After loading any fence, watch its catch-all counter for 20 to 30 seconds. A drop counter that
moves while the fenced port is idle means the fence is catching traffic it shouldn't.

## Verification
Reproduce it in a throwaway network namespace. This never touches the host ruleset.

```
printf 'table inet repro {\n chain c {\n  type filter hook input priority filter - 10; policy accept;\n  tcp dport != 8200 return\n  counter drop\n }\n}\n' > bad.nft
printf 'table inet repro {\n chain c {\n  type filter hook input priority filter - 10; policy accept;\n  tcp dport 8200 counter drop\n }\n}\n' > good.nft
for v in bad good; do sudo unshare -n sh -c "ip link set lo up; nft -f $v.nft && (ping -c1 -W1 127.0.0.1 >/dev/null && echo $v: icmp PASSES || echo $v: icmp DROPPED)"; done
```

Observed 2026-11-12 (nft 1.0.9 on Ubuntu): `bad: icmp DROPPED`, `good: icmp PASSES`.

Refs: T-6401 (C5 fence), T-6579 (this entry), T-4431 (reference fence shape).
