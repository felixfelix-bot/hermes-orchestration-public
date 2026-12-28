# 90-mptcp-client

> **Transitional (2026-12-25).** This per-host SOCKS client remains the
> reference/transitional path for fleet hosts that opt in individually. The
> GL-MT3000 gateway dogfood now runs the generic `tollgate-module-basic-go`
> mechanism (pinned artifact + schema config) via role `91-tollgate-gateway`,
> with `tg-mptcp-server`/OMR-compatible server remaining an external peer
> service. New fleet-network work should extend the generic TollGate dependency
> rather than adding parallel per-host selector/proxy logic here; migrate or
> thin this role after the remaining MT6000/E750 hosts move to the generic bond.

Opportunistic MPTCP bonding client: discovers uplinks, scores them with the
egress-health probes and a small FIPS tie-break, selects a diversity-first set,
and adds source-specific MPTCP endpoints/routes so a local SOCKS listener talks
to the bond server over MPTCP. Disabled by default; self-gating on
`mptcp_client_enabled`.
