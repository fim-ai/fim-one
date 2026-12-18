"""Local (subprocess) sandbox backend.

Python code runs in a child process (``python_runner.py``) with a restricted
namespace.  Shell commands run via ``asyncio.create_subprocess_shell``.
JavaScript runs via ``node`` if Node.js is available on PATH.  All three get
the cleaned environment from ``build_safe_env``.

Security model: the application's keys stay in the application process; the
child processes run as the same user with no OS-level isolation.  For proper
isolation use :class:`DockerBackend` instead.
"""

from __future__ import annotations

import asyncio
import logging
import os
import os as _os
import shutil
import signal
import subprocess
import sys
import uuid
from pathlib import Path

from fim_one.core.security.host_access import local_execution_refusal

from . import python_runner
from ._env_utils import build_safe_env
from .protocol import SandboxResult
from .python_runner import _validate_python_ast  # noqa: F401 — re-exported for callers

logger = logging.getLogger(__name__)

# -----------------------------------------------------------------------
# Process-group cleanup helper
# -----------------------------------------------------------------------


def _kill_proc_tree(proc: asyncio.subprocess.Process) -> None:
    """Kill a subprocess and all of its descendants (best-effort).

    On POSIX this requires the subprocess to have been started with
    ``start_new_session=True`` so it leads its own process group.  Windows
    has no process groups in that sense, and ``proc.kill()`` ends only the
    direct child — for ``run_shell`` that is ``cmd.exe``, which leaves the
    actual command running — so the tree is ended with ``taskkill /T``.
    Falls back to ``proc.kill()`` if either fails.
    """
    if sys.platform == "win32":
        try:
            done = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if done.returncode == 0:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


# -----------------------------------------------------------------------
# LocalBackend
# -----------------------------------------------------------------------


class LocalBackend:
    """Sandbox backend that runs code locally without OS-level isolation.

    Python:     in-process ``exec()`` with restricted builtins + import blocklist
    JavaScript: spawns ``node -e <code>`` (requires Node.js on PATH)
    Shell:      spawns ``asyncio.create_subprocess_shell``
    """

    def __init__(self) -> None:
        logger.warning(
            "python_exec is using the LOCAL sandbox backend — no OS-level isolation. "
            "Use CODE_EXEC_BACKEND=docker in production multi-user deployments."
        )

    async def run_code(
        self,
        code: str,
        *,
        language: str,
        exec_dir: Path,
        timeout: int,
        memory: str | None = None,
        cpu: float | None = None,
    ) -> SandboxResult:
        # Off the event loop: it may ask a network endpoint what it is.
        refusal = await asyncio.to_thread(local_execution_refusal)
        if refusal is not None:
            return SandboxResult(stdout="", stderr="", exit_code=-1, error=refusal)
        if language == "python":
            return await self._run_python(code, exec_dir=exec_dir, timeout=timeout)
        elif language == "javascript":
            return await self._run_node(code, exec_dir=exec_dir, timeout=timeout)
        else:
            return SandboxResult(
                stdout="",
                stderr="",
                exit_code=-1,
                error=f"Unsupported language '{language}' in local backend.",
            )

    async def run_shell(
        self,
        command: str,
        *,
        sandbox_dir: Path,
        timeout: int,
        memory: str | None = None,
        cpu: float | None = None,
    ) -> SandboxResult:
        # Not a word list: with the Docker socket in reach, no command is
        # started at all (core/security/host_access.py).
        # Off the event loop: it may ask a network endpoint what it is.
        refusal = await asyncio.to_thread(local_execution_refusal)
        if refusal is not None:
            return SandboxResult(stdout="", stderr="", exit_code=-1, error=refusal)
        sandbox_dir.mkdir(parents=True, exist_ok=True)
        logger.debug("local run_shell: sandbox_dir=%s timeout=%ds", sandbox_dir, timeout)

        # Build a restricted env (local mode only — docker has its own isolation)
        env = build_safe_env(str(sandbox_dir))

        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(sandbox_dir),
                env=env,
                start_new_session=True,
            )
            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    proc.communicate(), timeout=timeout
                )
            except TimeoutError:
                _kill_proc_tree(proc)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except TimeoutError:
                    pass
                return SandboxResult(
                    stdout="",
                    stderr="",
                    exit_code=124,
                    timed_out=True,
                )
        except OSError as exc:
            return SandboxResult(
                stdout="", stderr="", exit_code=-1, error=str(exc)
            )

        return SandboxResult(
            stdout=stdout_bytes.decode("utf-8", errors="replace"),
            stderr=stderr_bytes.decode("utf-8", errors="replace"),
            exit_code=proc.returncode or 0,
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _run_python(
        self, code: str, *, exec_dir: Path, timeout: int
    ) -> SandboxResult:
        """Run Python code in a child process with the restricted namespace.

        The child gets the same cleaned environment as shell and Node
        commands. The restrictions below (builtins, imports, dunder access)
        help the model stay on track but are not a boundary; running the code
        in a separate process keeps the application's own memory and
        environment (its keys and database URL) out of reach even when they
        are bypassed. The application marks itself non-dumpable at startup
        (``harden_process``), so the child cannot read them from ``/proc``.
        """
        logger.debug("local run_python: exec_dir=%s timeout=%ds pid=%d", exec_dir, timeout, _os.getpid())
        exec_dir.mkdir(parents=True, exist_ok=True)
        script = exec_dir / f"script_{uuid.uuid4().hex[:8]}.py"
        script.write_text(code, encoding="utf-8")

        try:
            proc = await asyncio.create_subprocess_exec(
                # -I: no PYTHON* variables, no user site, nothing from the
                # working directory on sys.path. The runner is a plain file
                # with stdlib imports only: importing fim_one here would run
                # its import-time key handling with the cleaned environment.
                sys.executable, "-I", python_runner.__file__, str(script),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(exec_dir),
                env=build_safe_env(str(exec_dir)),
                start_new_session=True,
            )
            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    proc.communicate(), timeout=timeout
                )
            except TimeoutError:
                _kill_proc_tree(proc)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except TimeoutError:
                    pass
                return SandboxResult(
                    stdout="", stderr="", exit_code=124, timed_out=True
                )
        except OSError as exc:
            return SandboxResult(stdout="", stderr="", exit_code=-1, error=str(exc))

        # The runner prints either the captured output or a traceback
        # (stderr is mixed into stdout for legacy compat; exit_code derived).
        output = stdout_bytes.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            # The runner itself failed (killed, out of memory, crashed).
            err = stderr_bytes.decode("utf-8", errors="replace")
            return SandboxResult(
                stdout=output, stderr=err, exit_code=proc.returncode or 1
            )
        exit_code = 0 if not output.startswith("Traceback") else 1
        result = SandboxResult(stdout=output, stderr="", exit_code=exit_code)
        result.script_path = script
        return result

    async def _run_node(
        self, code: str, *, exec_dir: Path, timeout: int
    ) -> SandboxResult:
        """Run JavaScript code via ``node <script_file>``."""
        logger.debug("local run_node: exec_dir=%s timeout=%ds", exec_dir, timeout)
        exec_dir.mkdir(parents=True, exist_ok=True)
        script = exec_dir / f"script_{uuid.uuid4().hex[:8]}.js"
        script.write_text(code, encoding="utf-8")

        try:
            # Found with the application's PATH, started with the cleaned one.
            node = shutil.which("node")
            if node is None:
                raise FileNotFoundError("node")
            proc = await asyncio.create_subprocess_exec(
                node, str(script),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(exec_dir),
                # The same cleaned environment the shell gets: the
                # application's own holds its keys and its database URL.
                env=build_safe_env(str(exec_dir)),
                start_new_session=True,
            )
            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    proc.communicate(), timeout=timeout
                )
            except TimeoutError:
                _kill_proc_tree(proc)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except TimeoutError:
                    pass
                return SandboxResult(
                    stdout="", stderr="", exit_code=124, timed_out=True
                )
        except FileNotFoundError:
            return SandboxResult(
                stdout="",
                stderr="",
                exit_code=-1,
                error=(
                    "Node.js is not installed or not on PATH. "
                    "To run JavaScript, set CODE_EXEC_BACKEND=docker."
                ),
            )

        result = SandboxResult(
            stdout=stdout_bytes.decode("utf-8", errors="replace"),
            stderr=stderr_bytes.decode("utf-8", errors="replace"),
            exit_code=proc.returncode or 0,
        )
        result.script_path = script
        return result
