import asyncio
import json
from pathlib import Path

import pytest

from engine import ssh
from engine.inventory import parse_inventory
from engine.models import Machine
from engine.ssh import command_argv, run_ssh_command

GARBLED = "banner exchange: Connection to UNKNOWN port 65535: invalid format"
UNREACHABLE = "kex_exchange_identification: Connection closed by remote host"


def _write_jump_inventory(tmp_path: Path) -> Path:
    inv = tmp_path / "hosts.json"
    inv.write_text(
        json.dumps(
            {
                "hosts": [
                    {"name": "gateway", "hostname": "10.0.0.1", "user": "jgate", "port": 2222, "aliases": ["sshgate"]},
                    {
                        "name": "inner-vm",
                        "hostname": "10.0.0.20",
                        "user": "svc",
                        "harness": "ssh",
                        "jump": "sshgate",
                        "identity_file": "~/.ssh/id_inner",
                    },
                ]
            }
        )
    )
    return inv


def test_jump_resolves_and_builds_proxy_argv(tmp_path):
    machines = parse_inventory(_write_jump_inventory(tmp_path))
    inner = next(m for m in machines if m.name == "inner-vm")
    assert inner.jump == "sshgate"
    assert inner.jump_via is not None and inner.jump_via.name == "gateway"

    argv = command_argv(inner, "uptime")
    assert argv[0] == "ssh"
    assert argv[argv.index("-J") + 1] == "jgate@10.0.0.1:2222"
    assert "-i" in argv
    assert argv[-2:] == ["svc@10.0.0.20", "uptime"]


def test_local_target_short_circuits_to_shell(tmp_path):
    inv = tmp_path / "hosts.json"
    inv.write_text(json.dumps({"hosts": [{"name": "self", "hostname": "127.0.0.1", "user": "me"}]}))
    machines = parse_inventory(inv)
    argv = command_argv(machines[0], "uptime")
    assert argv[0] != "ssh"
    assert argv[-1] == "uptime"


@pytest.mark.parametrize(
    "error, failures, tries, exit_code",
    [
        (GARBLED, 1, 2, 0),
        (GARBLED, 2, 3, 0),
        (GARBLED, 5, 3, 255),
        (UNREACHABLE, 5, 1, 255),  # only the garbled tunnel is worth another try
    ],
)
def test_a_garbled_tunnel_is_opened_again_at_once(tmp_path, monkeypatch, error, failures, tries, exit_code):
    """A stand-in for ssh that fails the first few times it is started, then answers."""
    opened = tmp_path / "opened"
    script = (
        f"echo x >> {opened}; "
        f"if [ $(wc -l < {opened}) -le {failures} ]; then echo '{error}' >&2; exit 255; fi; echo answer"
    )
    monkeypatch.setattr(ssh, "command_argv", lambda machine, command: ["sh", "-c", script])
    machine = Machine(id="inner-vm", name="inner-vm", hostname="10.0.0.20", user="svc")
    result = asyncio.run(run_ssh_command(machine, "df"))
    assert len(opened.read_text().splitlines()) == tries
    assert result.exit_code == exit_code
    assert result.stdout.strip() == ("" if exit_code else "answer")
    assert (error in result.stderr) == bool(exit_code)
