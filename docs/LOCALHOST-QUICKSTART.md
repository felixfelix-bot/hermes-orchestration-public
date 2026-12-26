# Localhost quick-start

This walkthrough exercises the public configuration shape only. It does not
connect to a production fleet or a model provider.

## Prerequisites

- Python 3.11+
- Ansible
- A disposable local environment

## Inspect the sample

```bash
cp -R examples/localhost-demo /var/tmp/hermes-demo
cd /var/tmp/hermes-demo
ansible-playbook -i inventory.ini ../../playbook-example-localhost.yml --check
```

The inventory contains only `localhost`, and every variable is a placeholder.
Replace nothing with real credentials. For an actual deployment, construct a
separate private inventory and secret delivery system outside this repository.

## Validate the reference project

```bash
python3 -m pytest tests/
```
