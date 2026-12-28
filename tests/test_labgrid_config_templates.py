"""The exporter config must survive labgrid's own Jinja loader.

labgrid does not read its config as plain YAML. `labgrid/remote/config.py` builds
a jinja2 Environment with `line_statement_prefix="#"`, so in every file IT loads
a line beginning with `#` is a STATEMENT. A perfectly ordinary-looking header

    # Managed by Ansible. Stable identities, not enumeration-order ttyUSB names.

made the exporter die on start with

    jinja2.exceptions.TemplateSyntaxError: Encountered unknown tag 'Managed'.

Because the unit is Restart=on-failure it never showed as `failed` — it sat in
`activating (auto-restart)` forever, so `systemctl is-active` alone read as
"starting" rather than "crashing".

Two different renderers are involved, and the distinction is the whole point:

  * `exporter.yaml.j2` is rendered by Ansible, then LOADED BY LABGRID — so the
    rendered file must contain no line-leading `#`.
  * `places.yaml.j2` is rendered by Ansible and read with `yaml.safe_load` by the
    sync helper — plain YAML, where `#` is a legal comment.
"""

from pathlib import Path

import pytest
import yaml

jinja2 = pytest.importorskip("jinja2")

TEMPLATES = Path(__file__).resolve().parents[1] / "roles" / "96-labgrid" / "templates"
REGISTRY = {
    "routers": [
        {"name": "gl-mt3000", "serial": "BG046H5F", "baud": 115200},
        {"name": "comfast", "serial": "BG046H14", "baud": 115200},
    ]
}


def _render(name: str, labgrid_loader: bool) -> str:
    # labgrid_loader=True reproduces labgrid's Environment exactly; False is how
    # Ansible renders a template (no line_statement_prefix).
    kwargs = {"line_statement_prefix": "#"} if labgrid_loader else {}
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEMPLATES)),
        keep_trailing_newline=True,
        **kwargs,
    )
    return env.get_template(name).render(labgrid_registry=REGISTRY)


def test_exporter_template_survives_labgrids_jinja_loader():
    """The bug: a `#` header is a Jinja statement to labgrid, so the config
    never loads. Render it the way labgrid does and require it to parse."""
    rendered = _render("exporter.yaml.j2", labgrid_loader=True)

    offenders = [
        (i, line) for i, line in enumerate(rendered.splitlines(), 1)
        if line.lstrip().startswith("#")
    ]
    assert not offenders, (
        "exporter.yaml must not contain line-leading '#' comments: labgrid "
        f"parses them as Jinja statements. Use {{# ... #}}. Offenders: {offenders}"
    )

    parsed = yaml.safe_load(rendered)
    assert isinstance(parsed, dict)
    assert {"gl-mt3000", "comfast"} <= set(parsed)
    for place, body in parsed.items():
        # Valid YAML is not a valid labgrid export. The exporter constructs a
        # NetworkService from these keys at startup and aborts the whole process
        # if one is missing -- `TypeError: NetworkService.__init__() missing 1
        # required positional argument: 'username'` -- so the failure appears as
        # a crash-looping unit, not as a config error.
        svc = body["NetworkService"]
        for key in ("address", "port", "username"):
            assert key in svc, (
                f"{place}/NetworkService is missing the required key {key!r}; "
                "labgrid refuses to construct the resource without it"
            )

        # A place with no serial port (a VM) must export the address only. An
        # empty `serial` must not emit a RawSerialPort pointing at
        # /dev/serial/by-id/...-if00-port0, which would be a nonexistent device.
        if place == "archy-vm":
            assert "RawSerialPort" not in body, (
                "a serial-less place must not declare a RawSerialPort; "
                f"got {body.get('RawSerialPort')!r}"
            )
            continue

        port = body["RawSerialPort"]["port"]
        assert port.startswith("/dev/serial/by-id/"), (
            f"{place} must identify its serial port by by-id path, never a "
            "ttyUSB index (the indices drift between probes)"
        )
        assert body["RawSerialPort"]["speed"] == 115200


def test_places_template_renders_valid_yaml():
    """places.yaml is consumed with yaml.safe_load, so `#` is fine here — but the
    rendered file must still be valid YAML."""
    parsed = yaml.safe_load(_render("places.yaml.j2", labgrid_loader=False))
    assert parsed is not None
