# Public reference architecture

```text
                 +---------------------------+
                 |   developer / CI runner    |
                 +-------------+-------------+
                               |
                       review + quality gates
                               |
+--------------+       +-------v--------+       +------------------+
| example node |<----->| controller     |<----->| worker / client  |
| inventory    |       | orchestration  |       | local agent      |
+--------------+       +-------+--------+       +------------------+
                               |
                      policy-selected request
                               |
                       +-------v--------+
                       | router adapter |
                       | cache-aware    |
                       +-------+--------+
                               |
                   configured provider interface
                               |
                       +-------v--------+
                       | external model |
                       | provider       |
                       +----------------+
```

The reference separates policy and validation from deployment-specific state:

- **Governance gates** evaluate evidence, test outcomes, merge claims, and
  review-family diversity.
- **Controller and workers** are generic automation roles, represented with
  placeholder inventory and local examples.
- **Router adapters** select a compatible provider only from configured,
  explicitly declared lanes.
- **Secrets and live state** are intentionally outside this public project.

See [`examples/`](../examples/) for fabricated configuration and
[`playbook-example-localhost.yml`](../playbook-example-localhost.yml) for a
non-production localhost demonstration.
