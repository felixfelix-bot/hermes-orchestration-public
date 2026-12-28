"""Exercise the real pinned sync tool against an isolated loopback coordinator.

No fleet connection, services, hardware or existing coordinator state is touched.
"""
import json
import os
from pathlib import Path
import socket
import subprocess
import time

import jinja2
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / 'roles/96-labgrid'
VENV = Path(os.environ.get('LABGRID_TEST_VENV', str(Path.home() / '.hermes/hermes-agent/venv')))


def test_real_sync_second_run_no_changes_and_persistence(tmp_path):
    if not (VENV / 'bin/labgrid-coordinator').exists():
        pytest.skip('requires labgrid 26.0.1 test venv (LABGRID_TEST_VENV)')
    assert (ROLE / 'files/labgrid-sync-places').exists()
    registry = json.loads((ROOT / 'state/fleet/labgrid-places.json').read_text())
    expected_places = {r['name'] for r in registry['routers']}
    desired = tmp_path / 'desired.yaml'
    desired.write_text(jinja2.Template((ROLE / 'templates/places.yaml.j2').read_text()).render(labgrid_registry=registry))
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    endpoint = f'127.0.0.1:{port}'
    with (tmp_path / 'coordinator.log').open('w') as log:
        proc = subprocess.Popen([str(VENV / 'bin/labgrid-coordinator'), '-l', endpoint], cwd=tmp_path, stdout=log, stderr=log)
        try:
            for _ in range(100):
                assert proc.poll() is None, (tmp_path / 'coordinator.log').read_text()
                try:
                    with socket.create_connection(('127.0.0.1', port), timeout=.1):
                        break
                except OSError:
                    time.sleep(.05)
            else:
                pytest.fail('sandbox coordinator did not start')
            command = [str(VENV / 'bin/python'), str(ROLE / 'files/labgrid-sync-places'), '-x', endpoint]
            first = subprocess.run(command + ['sync', str(desired)], capture_output=True, text=True, timeout=20, check=True)
            for name in expected_places:
                assert f'Adding place {name}' in first.stdout, first.stdout
            second = subprocess.run(command + ['sync', str(desired)], capture_output=True, text=True, timeout=20, check=True)
            assert second.stdout == '', second.stdout  # same predicate Ansible uses
            dumped = subprocess.run(command + ['dump'], capture_output=True, text=True, timeout=20, check=True)
            assert yaml.safe_load(dumped.stdout) == yaml.safe_load(desired.read_text())
            # Installed coordinator persists on a 15-second poll, not per RPC.
            for _ in range(400):
                state = tmp_path / 'places.yaml'
                if state.exists() and set(yaml.safe_load(state.read_text())) == expected_places:
                    break
                time.sleep(.05)
            else:
                pytest.fail('coordinator did not persist places in working directory')
        finally:
            proc.terminate()
            proc.wait(timeout=10)
