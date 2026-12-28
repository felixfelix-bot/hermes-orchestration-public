# 16-router-mesh

Shares the flat router (`zai-proxy` on `127.0.0.1:9099`) across the **FIPS mesh**
(Phase T), so laptops get model access without local keys.

- **Leader** (node-b): socat exposes the local router on the FIPS address (`:9099`);
  adds a `fips.d` drop-in allowing the port. The leader's own router is untouched.
- **Follower** (laptops): socat maps `127.0.0.1:9099 -> node-b.fips:9099`, so
  `model.base_url = http://127.0.0.1:9099` works unchanged everywhere.

Additive by design — unlike role `50-router-ha`'s shared mode, it never stops the
leader's `zai-proxy.service`.

## Verify
```bash
# follower:
curl -sS http://127.0.0.1:9099/v1/models | head -c 200
```
