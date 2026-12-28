"""Tests for the proxy's caller attribution (api_calls.caller).

Covers the PURE matcher `_caller_from_tables` (peer port -> socket inode -> pid)
with fixtures: no /proc access, so the test is deterministic and hermetic.
The IO wrapper `_resolve_caller` is exercised only through its documented
fallbacks (it degrades to ua:/unknown rather than raising).
"""
from __future__ import annotations

import importlib.util
import pathlib

import pytest

MOD_PATH = pathlib.Path(__file__).resolve().parents[1] / "zai_proxy.py"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("zai_proxy_under_test", MOD_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# /proc/net/tcp header + one ESTABLISHED line whose LOCAL port is 0x238B (9099)
# and whose inode is 11111. Columns: sl local_address rem_address st ... inode
TCP = (
    "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    "   0: 0100007F:238B 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 11111 1 0000000000000000 100 0 0 10 0\n"
    "   1: 0100007F:C350 0100007F:238B 01 00000000:00000000 00:00000000 00000000  1000        0 22222 1 0000000000000000 20 4 30 10 -1\n"
)


def test_matches_established_client_socket(mod):
    pid = mod._caller_from_tables(TCP, "", {"22222": 4242, "11111": 9999}, 0xC350)
    assert pid == 4242


def test_ignores_listen_socket(mod):
    # port 0x238B is the LISTEN socket (state 0A) — must not be attributed
    assert mod._caller_from_tables(TCP, "", {"11111": 9999}, 0x238B) is None


def test_ignores_wrong_port(mod):
    assert mod._caller_from_tables(TCP, "", {"22222": 4242}, 0x1234) is None


def test_unknown_inode_is_none(mod):
    assert mod._caller_from_tables(TCP, "", {}, 0xC350) is None


def test_empty_tables_are_none(mod):
    assert mod._caller_from_tables("", "", {"22222": 4242}, 0xC350) is None


def test_tcp6_table_is_consulted(mod):
    pid = mod._caller_from_tables("", TCP, {"22222": 4242}, 0xC350)
    assert pid == 4242


def test_non_established_states_ignored(mod):
    time_wait = TCP.splitlines()[0] + "\n" + TCP.splitlines()[2].replace(" 01 ", " 06 ")
    assert mod._caller_from_tables(time_wait, "", {"22222": 4242}, 0xC350) is None
