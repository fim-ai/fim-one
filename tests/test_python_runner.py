"""``python_exec`` on the ``local`` backend runs outside the application process.

The restricted namespace can be bypassed (GHSA-8fc7-58fm-rg55). A bypass
must not reach the application's memory or environment, so the code runs in
a child process with the cleaned environment.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from fim_one.core.tool.sandbox.local_backend import LocalBackend

# A bypass of the restricted namespace: dunder members reached through
# ``vars`` and descriptor ``__get__`` (no ``ast.Attribute`` on a dunder), up
# to ``os`` via ``os._wrap_close.__init__.__globals__``. It prints the pid and
# the environment the code runs with.
_BYPASS = """
def get(owner, name, obj):
    d = vars(owner)[name]
    return vars(type(d))['__get__'](d, obj)
subs = vars(type)['__subclasses__'](object)
wc = [c for c in subs if get(type, '__name__', c) == '_wrap_close'][0]
init = vars(wc)['__init__']
g = get(type(init), '__globals__', init)
print('PID', g['getpid']())
print('ENV', dict(g['environ']))
"""


@pytest.fixture()
def backend() -> LocalBackend:
    return LocalBackend()


class TestPythonRunsInChildProcess:
    async def test_bypass_cannot_read_application_secrets(
        self, backend: LocalBackend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("JWT_SECRET_KEY", "parent-jwt-secret-123")
        monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", "parent-cred-key-456")
        monkeypatch.setenv("DATABASE_URL", "postgresql://u:parent-db-pass@h/db")

        result = await backend.run_code(
            _BYPASS, language="python", exec_dir=tmp_path, timeout=30
        )

        out = result.stdout + result.stderr
        # The bypass did run: it printed the child's environment.
        assert "ENV {" in out, out
        assert "parent-jwt-secret-123" not in out
        assert "parent-cred-key-456" not in out
        assert "parent-db-pass" not in out

    async def test_code_runs_in_another_process(
        self, backend: LocalBackend, tmp_path: Path
    ) -> None:
        result = await backend.run_code(
            _BYPASS, language="python", exec_dir=tmp_path, timeout=30
        )
        pid_lines = [ln for ln in result.stdout.splitlines() if ln.startswith("PID ")]
        assert pid_lines, result.stdout
        assert int(pid_lines[0].split()[1]) != os.getpid()

    async def test_output_traceback_and_files_unchanged(
        self, backend: LocalBackend, tmp_path: Path
    ) -> None:
        ok = await backend.run_code(
            "open('out.txt', 'w').write('hi')\nprint(1 + 1)",
            language="python", exec_dir=tmp_path, timeout=30,
        )
        assert ok.exit_code == 0
        assert ok.stdout.strip() == "2"
        assert (tmp_path / "out.txt").read_text() == "hi"

        bad = await backend.run_code(
            "raise ValueError('boom')", language="python", exec_dir=tmp_path, timeout=30
        )
        assert bad.exit_code == 1
        assert bad.stdout.startswith("Traceback")
        assert "ValueError: boom" in bad.stdout

    async def test_restrictions_still_apply_in_the_child(
        self, backend: LocalBackend, tmp_path: Path
    ) -> None:
        result = await backend.run_code(
            "import subprocess", language="python", exec_dir=tmp_path, timeout=30
        )
        assert result.exit_code == 1
        assert "subprocess" in result.stdout

    async def test_timeout_kills_the_child(
        self, backend: LocalBackend, tmp_path: Path
    ) -> None:
        result = await backend.run_code(
            "while True:\n    pass", language="python", exec_dir=tmp_path, timeout=2
        )
        assert result.timed_out
