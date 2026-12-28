# Generic operational playbooks

The public project provides a deliberately narrow localhost playbook:

```bash
ansible-playbook -i examples/localhost-demo/inventory.ini \
  playbook-example-localhost.yml --check
```

It validates the shape of an example lane without contacting a provider,
creating credentials, or modifying a fleet node.

## Adaptation pattern

1. Copy the example configuration into a separate **private** deployment
   repository.
2. Replace placeholders via an approved private inventory and secret-delivery
   workflow.
3. Run check mode in a disposable environment before any deployment.
4. Add deployment-specific validation and rollback controls privately.

The production `playbook.yml`, roles, and systemd units in this reference are
source material for review and adaptation; they are not an instruction to apply
the project to an arbitrary host. Do not publish a real inventory, state
snapshot, schedule, or live service identity to make a demonstration work.
