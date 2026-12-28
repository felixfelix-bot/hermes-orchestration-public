# 87-mptcp-server

Bootstraps the Hetzner Debian 13 ARM64 OMR/MPTCP server.

The OMR installer is intentionally gated by `mptcp_server_install_omr=false`
and requires an explicit pinned URL + SHA256. The role also verifies MPTCP
kernel support. Credentials are not stored here; use OpenBao.
