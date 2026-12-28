"""Offline contracts; never connect to the fleet coordinator."""
import json
from pathlib import Path
import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / 'roles/96-labgrid'


def test_role_exists_and_single_port_authority():
    assert ROLE.exists(), 'labgrid role not implemented'
    defaults = yaml.safe_load((ROLE / 'defaults/main.yml').read_text())
    assert defaults['labgrid_coordinator_port'] == 20408
    for p in ROLE.rglob('*'):
        if p.is_file() and p.name != 'main.yml':
            assert '20408' not in p.read_text()
    assert yaml.safe_load((ROOT / 'playbook-labgrid.yml').read_text())[0]['hosts'] == 'node-f'


def test_registry_and_export_config():
    path = ROOT / 'state/fleet/labgrid-places.json'
    assert path.exists(), 'registry not implemented'
    registry = json.loads(path.read_text())
    assert registry['coordinator'] == 'node-f.fips'
    assert {'BG046H5F', 'BG046H14'} <= {p['serial'] for p in registry['routers']}
    rendered = jinja2.Template((ROLE / 'templates/exporter.yaml.j2').read_text()).render(labgrid_registry=registry)
    config = yaml.safe_load(rendered)
    for r in registry['routers']:
        assert r['exporter'] == 'node-f' and r['hostname'] == 'node-f.fips'
        if not r['serial']:
            # A serial-less participant (the x86_64 VM) exports an address only.
            assert 'RawSerialPort' not in config[r['name']]
            continue
        resource = config[r['name']]['RawSerialPort']
        assert resource['port'].startswith('/dev/serial/by-id/')
        assert r['serial'] in resource['port']
        assert 'ttyUSB' not in resource['port']


def test_service_firewall_and_convergence_contracts():
    assert (ROLE / 'tasks/main.yml').exists(), 'tasks not implemented'
    tasks = (ROLE / 'tasks/main.yml').read_text()
    assert 'ser2net' in tasks and 'package_facts' in tasks
    assert 'labgrid-sync-places' in tasks
    assert 'changed_when: labgrid_sync.stdout | trim | length > 0' in tasks
    assert 'enabled: true' in tasks and 'flush_handlers' in tasks
    assert '/etc/fips/fips.d/labgrid.nft' in tasks
    for name in ['coordinator', 'exporter']:
        text = (ROLE / f'templates/labgrid-{name}.service.j2').read_text()
        assert 'Restart=on-failure' in text
        assert 'StartLimitBurst=5' in text and 'StartLimitIntervalSec=120' in text
        assert 'WorkingDirectory={{ labgrid_state_dir }}' in text
    coordinator = (ROLE / 'templates/labgrid-coordinator.service.j2').read_text()
    assert '-l {{ labgrid_coordinator_host }}:{{ labgrid_coordinator_port }}' in coordinator
    exporter = (ROLE / 'templates/labgrid-exporter.service.j2').read_text()
    assert '-n node-f --hostname node-f.fips' in exporter
    firewall = (ROLE / 'templates/labgrid.nft.j2').read_text()
    assert 'tcp dport {{ labgrid_coordinator_port }} accept' in firewall
    handlers = yaml.safe_load((ROLE / 'handlers/main.yml').read_text())
    assert any(h.get('ansible.builtin.systemd', {}).get('name') == 'fips-firewall' for h in handlers)
