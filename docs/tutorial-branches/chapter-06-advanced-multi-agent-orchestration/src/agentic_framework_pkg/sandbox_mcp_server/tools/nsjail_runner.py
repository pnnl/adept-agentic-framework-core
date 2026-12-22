"""Run untrusted code inside an nsjail jail.

nsjail (https://github.com/google/nsjail) is installed in the sandbox MCP server image
(see Dockerfile.sandbox). When ``SANDBOX_BACKEND=nsjail``, ``execute_code`` uses this
module to run each snippet as a separate, short-lived process with:

* a fresh, empty network namespace, so there is no network access;
* a minimal filesystem: only system directories (``/usr``, ``/lib``, ...) are bind-mounted
  read-only, the code is mounted read-only at ``/sandbox``, and ``/tmp`` is a small private
  tmpfs. The server's own files (``/app``, ``.env``, the Docker socket) are not visible;
* an unprivileged user (uid/gid 65534, "nobody") both inside the jail and on the host;
* resource limits on wall-clock time, CPU time, memory, processes, open files and file size;
* an empty environment apart from a few safe variables, so no API keys leak in.

The server container must be allowed to create Linux namespaces (``privileged: true`` in
docker-compose, or ``securityContext.privileged`` in Kubernetes).

The jail exposes the interpreters from the server image only: Python with the standard
library, Node.js and ``/bin/sh``. Code that needs extra packages, plot capture or a custom
image runs through the llm-sandbox Docker backend instead (see ``code_execution_tool``).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from typing import Any, Dict, List

from ...logger_config import get_logger

logger = get_logger(__name__)

NSJAIL_BINARY = os.getenv("NSJAIL_BINARY_PATH", "/usr/local/bin/nsjail")

# Interpreter command and script file name for each supported language.
INTERPRETERS: Dict[str, Dict[str, Any]] = {
    "python": {"argv": ["/usr/local/bin/python3", "-I"], "filename": "main.py"},
    "javascript": {"argv": ["/usr/bin/node"], "filename": "main.js"},
    "shell": {"argv": ["/bin/sh"], "filename": "main.sh"},
}

# System paths bind-mounted read-only into the jail (skipped if missing on the host).
READONLY_SYSTEM_MOUNTS: List[str] = ["/usr", "/lib", "/lib64", "/bin", "/etc/ssl", "/etc/alternatives"]

# Device nodes the interpreters expect.
DEVICE_MOUNTS: List[str] = ["/dev/null", "/dev/zero", "/dev/urandom", "/dev/random"]

# Resource limits. Memory is an address-space limit in MB; Node.js reserves a lot of
# virtual memory up front, so it gets a larger address space plus a V8 heap cap.
DEFAULT_MEMORY_MB = int(os.getenv("NSJAIL_MEMORY_MB", "512"))
NODE_MEMORY_MB = int(os.getenv("NSJAIL_NODE_MEMORY_MB", "4096"))
NODE_HEAP_MB = int(os.getenv("NSJAIL_NODE_HEAP_MB", "256"))
MAX_PROCESSES = 32
MAX_OPEN_FILES = 64
MAX_FILE_SIZE_MB = 16
TMPFS_SIZE_BYTES = 64 * 1024 * 1024

# Environment visible inside the jail. Nothing else from the server is passed through.
JAIL_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": "/tmp",
    "LANG": "C.UTF-8",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1",
}

# Seconds of grace on top of nsjail's own time limit before we kill nsjail itself.
_WATCHDOG_GRACE_SECONDS = 5


def is_available() -> bool:
    """Return True if the nsjail binary exists and is executable."""
    return os.path.isfile(NSJAIL_BINARY) and os.access(NSJAIL_BINARY, os.X_OK)


def supports_language(language: str) -> bool:
    return language.lower() in INTERPRETERS


def build_nsjail_command(language: str, code_dir: str, time_limit: int) -> List[str]:
    """Build the nsjail argv that runs ``<code_dir>/<filename>`` for ``language``.

    The command is executed directly (no shell), so the code itself is never
    interpreted by a shell outside the jail.
    """
    lang = language.lower()
    if lang not in INTERPRETERS:
        raise ValueError(f"Unsupported language for nsjail: {language!r}")
    spec = INTERPRETERS[lang]

    memory_mb = NODE_MEMORY_MB if lang == "javascript" else DEFAULT_MEMORY_MB

    cmd: List[str] = [
        NSJAIL_BINARY,
        "--mode", "o",  # run once, then exit
        "--quiet",  # only log warnings and errors from nsjail itself
        "--hostname", "sandbox",
        "--cwd", "/tmp",
        # Run as "nobody" inside the jail.
        # inside:outside. Without the outside half nsjail maps the jail to the caller's
        # uid (root in the server container), giving host-root file access.
        "--user", "65534:65534",
        "--group", "65534:65534",
        # Limits. nsjail starts a new network namespace by default (we never pass
        # --disable_clone_newnet), so the jail has no network interfaces besides a
        # downed loopback.
        "--time_limit", str(time_limit),
        "--rlimit_cpu", str(time_limit),
        "--rlimit_as", str(memory_mb),
        "--rlimit_nproc", str(MAX_PROCESSES),
        "--rlimit_nofile", str(MAX_OPEN_FILES),
        "--rlimit_fsize", str(MAX_FILE_SIZE_MB),
        # Filesystem: without --chroot, nsjail starts from an empty tmpfs root, so the
        # jail sees only what is mounted below. /tmp is a small private tmpfs.
        "--mount", f"none:/tmp:tmpfs:size={TMPFS_SIZE_BYTES}",
    ]

    for path in READONLY_SYSTEM_MOUNTS:
        if os.path.exists(path):
            cmd += ["--bindmount_ro", path]
    for dev in DEVICE_MOUNTS:
        if os.path.exists(dev):
            cmd += ["--bindmount", dev]
    cmd += ["--bindmount_ro", f"{code_dir}:/sandbox"]

    for key, value in JAIL_ENV.items():
        cmd += ["--env", f"{key}={value}"]

    argv = list(spec["argv"])
    if lang == "javascript":
        argv.append(f"--max-old-space-size={NODE_HEAP_MB}")
    cmd += ["--", *argv, f"/sandbox/{spec['filename']}"]
    return cmd


def run_in_nsjail(code: str, language: str, exec_timeout: int = 30) -> Dict[str, Any]:
    """Run ``code`` in a fresh nsjail jail and return stdout, stderr and exit code.

    Returns a dict with keys ``stdout``, ``stderr``, ``exit_code`` and ``plots``
    (always empty; plot capture needs the Docker backend). ``timed_out`` is True
    when the time limit was hit.
    """
    lang = language.lower()
    if lang not in INTERPRETERS:
        raise ValueError(f"Unsupported language for nsjail: {language!r}")
    if not is_available():
        raise RuntimeError(f"nsjail binary not found or not executable at {NSJAIL_BINARY}")

    code_dir = tempfile.mkdtemp(prefix="nsjail-code-")
    try:
        os.chmod(code_dir, 0o755)
        script_path = os.path.join(code_dir, INTERPRETERS[lang]["filename"])
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(code)
        os.chmod(script_path, 0o644)

        cmd = build_nsjail_command(lang, code_dir, exec_timeout)
        logger.info(f"Executing {lang} code in nsjail (timeout {exec_timeout}s).")
        logger.debug(f"nsjail command: {cmd}")

        start = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=exec_timeout + _WATCHDOG_GRACE_SECONDS,
                env={},
            )
        except subprocess.TimeoutExpired as e:
            logger.warning(f"nsjail watchdog fired after {exec_timeout + _WATCHDOG_GRACE_SECONDS}s.")
            stdout = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            return {
                "stdout": stdout,
                "stderr": f"Code execution timed out after {exec_timeout} seconds.",
                "exit_code": 124,
                "plots": [],
                "timed_out": True,
            }
        elapsed = time.monotonic() - start

        # nsjail kills the child with SIGKILL when --time_limit is reached.
        timed_out = proc.returncode != 0 and elapsed >= exec_timeout
        stderr = proc.stderr
        if timed_out:
            stderr = (stderr + "\n" if stderr else "") + f"Code execution timed out after {exec_timeout} seconds."
        logger.info(f"nsjail execution finished. Exit code: {proc.returncode} ({elapsed:.2f}s)")
        return {
            "stdout": proc.stdout,
            "stderr": stderr,
            "exit_code": proc.returncode,
            "plots": [],
            "timed_out": timed_out,
        }
    finally:
        shutil.rmtree(code_dir, ignore_errors=True)
