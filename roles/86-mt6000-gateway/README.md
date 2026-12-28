# 86-mt6000-gateway

> **Transitional (2026-12-25).** The GL-MT3000 Hermes gateway is now dogfooded
> with the generic TollGate owner instead: role `91-tollgate-gateway` installs a
> pinned `tollgate-module-basic-go` artifact and configures `mptcp_bonding` /
> `stealth_mode` through the schema contract, using the separate
> `tg-mptcp-server`/OMR-compatible peer only as an external peer service. This
> MT6000 skeleton remains the reference/transitional path until MT6000/E750 are
> migrated to the same generic dependency; no new fleet configuration should be
> added here.

Preflight-only skeleton for the production MT6000 fleet gateway.

Current behavior: reads OpenWrt release, interfaces, routes, and wireless state;
refuses `mt6000_apply=true` until the OMR image/radio validation is complete.

Secrets (WiFi PSKs and OMR credentials) must be supplied from OpenBao at apply
time; nothing secret belongs in this role.
