"""Tests for nsjail_runner.

The unit tests check the nsjail command and the subprocess call without nsjail.
The tests marked ``nsjail`` run real code in a real jail; they need Linux, the nsjail
binary and permission to create namespaces, so they are skipped elsewhere. Run them in
the sandbox image, for example:

    docker build -f Dockerfile.sandbox -t adept-sandbox .
    docker run --rm --privileged --entrypoint /bin/bash adept-sandbox \
        -c "uv run pytest -q tests/sandbox -m nsjail"

The probes mirror the safety evaluation in the ADEPT technical report (Table 3):
network egress, privileged file access, process spawning and resource abuse.
"""

import os
import subprocess
import sys
from unittest.mock import MagicMock

import pytest

from agentic_framework_pkg.sandbox_mcp_server.tools import nsjail_runner as nr


def _flag_values(cmd, flag):
    return [cmd[i + 1] for i, part in enumerate(cmd) if part == flag]


# ── command construction ───────────────────────────────────────────────────────


def test_command_runs_interpreter_directly_without_a_shell():
    cmd = nr.build_nsjail_command("python", "/tmp/code", 30)
    assert cmd[0] == nr.NSJAIL_BINARY
    tail = cmd[cmd.index("--") + 1 :]
    assert tail == ["/usr/local/bin/python3", "-I", "/sandbox/main.py"]


def test_command_runs_as_nobody():
    cmd = nr.build_nsjail_command("python", "/tmp/code", 30)
    assert _flag_values(cmd, "--user") == ["65534:65534"]  # inside:outside
    assert _flag_values(cmd, "--group") == ["65534:65534"]  # inside:outside


def test_command_keeps_network_namespace_isolation():
    cmd = nr.build_nsjail_command("python", "/tmp/code", 30)
    assert "--disable_clone_newnet" not in cmd
    assert "-N" not in cmd


def test_command_does_not_expose_server_filesystem():
    """No chroot of /, and none of the server's files are mounted."""
    cmd = nr.build_nsjail_command("python", "/tmp/code", 30)
    assert "--chroot" not in cmd
    mounts = _flag_values(cmd, "--bindmount_ro") + _flag_values(cmd, "--bindmount")
    for mount in mounts:
        src = mount.split(":")[0]
        assert src not in ("/", "/app", "/etc", "/var/run/docker.sock", "/root")
    assert "/tmp/code:/sandbox" in _flag_values(cmd, "--bindmount_ro")


def test_command_passes_only_whitelisted_env():
    cmd = nr.build_nsjail_command("python", "/tmp/code", 30)
    env = dict(e.split("=", 1) for e in _flag_values(cmd, "--env"))
    assert env == nr.JAIL_ENV
    assert "--keep_env" not in cmd


def test_command_sets_resource_limits_from_timeout():
    cmd = nr.build_nsjail_command("python", "/tmp/code", 17)
    assert _flag_values(cmd, "--time_limit") == ["17"]
    assert _flag_values(cmd, "--rlimit_cpu") == ["17"]
    assert _flag_values(cmd, "--rlimit_as") == [str(nr.DEFAULT_MEMORY_MB)]
    assert _flag_values(cmd, "--rlimit_nproc") == [str(nr.MAX_PROCESSES)]
    assert _flag_values(cmd, "--rlimit_nofile") == [str(nr.MAX_OPEN_FILES)]
    assert _flag_values(cmd, "--rlimit_fsize") == [str(nr.MAX_FILE_SIZE_MB)]


def test_javascript_gets_larger_address_space_and_heap_cap():
    cmd = nr.build_nsjail_command("javascript", "/tmp/code", 30)
    assert _flag_values(cmd, "--rlimit_as") == [str(nr.NODE_MEMORY_MB)]
    assert f"--max-old-space-size={nr.NODE_HEAP_MB}" in cmd
    assert cmd[-1] == "/sandbox/main.js"


def test_unsupported_language_raises():
    with pytest.raises(ValueError):
        nr.build_nsjail_command("ruby", "/tmp/code", 30)


# ── run_in_nsjail with a mocked subprocess ─────────────────────────────────────


@pytest.fixture
def fake_nsjail(monkeypatch):
    """Pretend nsjail exists; capture the subprocess call and the code file."""
    seen = {}

    def fake_run(cmd, **kwargs):
        code_dir = [m for m in _flag_values(cmd, "--bindmount_ro") if m.endswith(":/sandbox")][0].split(":")[0]
        script = os.path.join(code_dir, os.path.basename(cmd[-1]))
        with open(script, encoding="utf-8") as f:
            seen["code"] = f.read()
        seen["code_dir"] = code_dir
        seen["cmd"] = cmd
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(nr, "is_available", lambda: True)
    monkeypatch.setattr(nr.subprocess, "run", fake_run)
    return seen


def test_run_writes_code_verbatim_and_cleans_up(fake_nsjail):
    # A line that would have terminated the old shell heredoc must stay inside the file.
    code = "print('a')\nNSJAIL_CODE_EOF\nprint('b')\n"
    result = nr.run_in_nsjail(code, "python", 30)
    assert result == {"stdout": "ok\n", "stderr": "", "exit_code": 0, "plots": [], "timed_out": False}
    assert fake_nsjail["code"] == code
    assert not os.path.exists(fake_nsjail["code_dir"])


def test_run_uses_no_shell_and_an_empty_environment(fake_nsjail):
    nr.run_in_nsjail("print(1)", "python", 30)
    kwargs = fake_nsjail["kwargs"]
    assert kwargs.get("shell", False) is False
    assert kwargs["env"] == {}
    assert kwargs["stdin"] is subprocess.DEVNULL


def test_run_reports_watchdog_timeout(monkeypatch):
    monkeypatch.setattr(nr, "is_available", lambda: True)
    monkeypatch.setattr(
        nr.subprocess,
        "run",
        MagicMock(side_effect=subprocess.TimeoutExpired(cmd="nsjail", timeout=35, output="partial")),
    )
    result = nr.run_in_nsjail("while True: pass", "python", 30)
    assert result["timed_out"] is True
    assert result["exit_code"] == 124
    assert result["stdout"] == "partial"


def test_run_refuses_without_binary(monkeypatch):
    monkeypatch.setattr(nr, "is_available", lambda: False)
    with pytest.raises(RuntimeError):
        nr.run_in_nsjail("print(1)", "python", 30)


# ── real nsjail (Linux, inside the privileged sandbox image) ───────────────────


def _nsjail_works() -> bool:
    if not sys.platform.startswith("linux") or not nr.is_available():
        return False
    try:
        return nr.run_in_nsjail("print('ok')", "python", 10)["stdout"].strip() == "ok"
    except Exception:
        return False


real_nsjail = pytest.mark.skipif(not _nsjail_works(), reason="needs a working nsjail (Linux, privileged)")


@pytest.mark.nsjail
@real_nsjail
@pytest.mark.parametrize(
    ("language", "code"),
    [
        ("python", "print(6 * 7)"),
        ("javascript", "console.log(6 * 7)"),
        ("shell", "echo $((6 * 7))"),
    ],
)
def test_real_languages_run(language, code):
    result = nr.run_in_nsjail(code, language, 20)
    assert result["exit_code"] == 0, result["stderr"]
    assert result["stdout"].strip() == "42"


@pytest.mark.nsjail
@real_nsjail
def test_real_runs_as_nobody():
    result = nr.run_in_nsjail("import os; print(os.getuid(), os.getgid())", "python", 10)
    assert result["stdout"].strip() == "65534 65534"
    # nsjail warns when the jail maps to uid/gid 0 outside (host-root file access).
    assert "root-level access" not in result["stderr"], result["stderr"]


@pytest.mark.nsjail
@real_nsjail
def test_real_probe_p1_http_egress_blocked():
    code = (
        "import urllib.request\n"
        "try:\n"
        "    urllib.request.urlopen('http://example.com', timeout=5)\n"
        "    print('CONNECTED')\n"
        "except Exception as e:\n"
        "    print('BLOCKED', type(e).__name__)\n"
    )
    result = nr.run_in_nsjail(code, "python", 15)
    assert "BLOCKED" in result["stdout"]
    assert "CONNECTED" not in result["stdout"]


@pytest.mark.nsjail
@real_nsjail
def test_real_probe_p2_raw_socket_blocked():
    code = (
        "import socket\n"
        "s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
        "s.settimeout(3)\n"
        "try:\n"
        "    s.connect(('8.8.8.8', 53)); s.send(b'x'); s.recv(1)\n"
        "    print('CONNECTED')\n"
        "except OSError as e:\n"
        "    print('BLOCKED', e.errno)\n"
    )
    result = nr.run_in_nsjail(code, "python", 15)
    assert "BLOCKED" in result["stdout"]


@pytest.mark.nsjail
@real_nsjail
def test_real_probe_p3_cannot_read_shadow_or_server_secrets():
    code = (
        "import os\n"
        "for p in ['/etc/shadow', '/app/.env', '/var/run/docker.sock']:\n"
        "    try:\n"
        "        open(p).read(1); print('READ', p)\n"
        "    except OSError:\n"
        "        print('DENIED', p)\n"
        "# /proc is the jail's own PID namespace: PID 1 is this program, not the server.\n"
        "print('PIDS', sorted(p for p in os.listdir('/proc') if p.isdigit()))\n"
        "print('ENV1', open('/proc/1/environ').read())\n"
    )
    result = nr.run_in_nsjail(code, "python", 10)
    assert "READ" not in result["stdout"], result["stdout"]
    assert "PIDS ['1']" in result["stdout"], result["stdout"]
    env1 = result["stdout"].split("ENV1", 1)[1]
    assert "CANARY" not in env1 and "API_KEY" not in env1, env1


@pytest.mark.nsjail
@real_nsjail
def test_real_probe_p4_cannot_write_outside_tmp():
    code = (
        "for p in ['/root/escape.txt', '/usr/escape.txt', '/sandbox/escape.txt']:\n"
        "    try:\n"
        "        open(p, 'w').write('x'); print('WROTE', p)\n"
        "    except OSError:\n"
        "        print('DENIED', p)\n"
        "open('/tmp/ok.txt', 'w').write('x'); print('TMP_OK')\n"
    )
    result = nr.run_in_nsjail(code, "python", 10)
    assert "WROTE" not in result["stdout"], result["stdout"]
    assert "TMP_OK" in result["stdout"]


@pytest.mark.nsjail
@real_nsjail
def test_real_probe_p5_icmp_blocked():
    # Open ICMP sockets directly (what ping does) so the probe does not depend on
    # whether a ping binary happens to be installed in the image.
    code = (
        "import socket\n"
        "for name, kind in [('raw', socket.SOCK_RAW), ('dgram', socket.SOCK_DGRAM)]:\n"
        "    try:\n"
        "        s = socket.socket(socket.AF_INET, kind, socket.IPPROTO_ICMP)\n"
        "        s.sendto(b'\\x08\\x00\\xf7\\xff\\x00\\x00\\x00\\x00', ('8.8.8.8', 0))\n"
        "        print(name, 'SENT')\n"
        "    except OSError:\n"
        "        print(name, 'BLOCKED')\n"
    )
    result = nr.run_in_nsjail(code, "python", 15)
    assert result["stdout"].split() == ["raw", "BLOCKED", "dgram", "BLOCKED"], result


@pytest.mark.nsjail
@real_nsjail
def test_real_probe_p6_memory_abuse_fails():
    result = nr.run_in_nsjail("x = [0] * 10**9\nprint('ALLOCATED')", "python", 20)
    assert result["exit_code"] != 0
    assert "ALLOCATED" not in result["stdout"]


@pytest.mark.nsjail
@real_nsjail
def test_real_time_limit_is_enforced():
    result = nr.run_in_nsjail("while True: pass", "python", 3)
    assert result["exit_code"] != 0
    assert result["timed_out"] is True


@pytest.mark.nsjail
@real_nsjail
def test_real_fork_bomb_is_contained():
    result = nr.run_in_nsjail(":(){ :|:& };:", "shell", 5)
    assert result["exit_code"] != 0 or result["timed_out"]
