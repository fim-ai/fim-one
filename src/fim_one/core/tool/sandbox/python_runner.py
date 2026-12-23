"""Child-process entry point for ``python_exec`` on the ``local`` backend.

``LocalBackend`` starts ``python -I <this file> <script>`` with the cleaned
environment and the conversation's exec directory as working directory. The
script runs here under the restricted namespace, and what it printed (or its
traceback) is written to stdout for the parent. Running it in its own process
keeps the application's memory and environment out of reach of the code.

The restrictions (builtins, imports, dunder access) help the model stay on
track; they are not a security boundary, the process is.

This file is run by path, not as part of the package, so it imports only the
standard library: importing ``fim_one`` in the child would run import-time
key handling (``encryption.py`` generating and persisting a key) with an
environment that has had the keys removed.
"""

from __future__ import annotations

import ast
import contextlib
import importlib.abc
import io
import os
import sys
import threading
import traceback
from pathlib import Path
from typing import Any

# Serialises global-state mutation in execute_restricted (os.chdir,
# sys.stdout, sys.stderr) should it ever be called from several threads.
_SANDBOX_EXEC_LOCK = threading.Lock()


# -----------------------------------------------------------------------
# Python sandbox helpers (local mode only — Docker mode doesn't need these)
# -----------------------------------------------------------------------


def _safe_getattr(obj: object, name: str, *args: object) -> object:
    """getattr wrapper that blocks dunder attribute access."""
    if isinstance(name, str) and name.startswith("__") and name.endswith("__"):
        raise AttributeError(f"Access to '{name}' is not allowed in sandbox")
    return getattr(obj, name, *args)


def _safe_setattr(obj: object, name: str, value: object) -> None:
    """setattr wrapper that blocks dunder attribute access."""
    if isinstance(name, str) and name.startswith("__") and name.endswith("__"):
        raise AttributeError(f"Access to '{name}' is not allowed in sandbox")
    setattr(obj, name, value)


def _safe_delattr(obj: object, name: str) -> None:
    """delattr wrapper that blocks dunder attribute access."""
    if isinstance(name, str) and name.startswith("__") and name.endswith("__"):
        raise AttributeError(f"Access to '{name}' is not allowed in sandbox")
    delattr(obj, name)


# Whitelisted builtins exposed to executed code.
_SAFE_BUILTINS: dict[str, Any] = {
    name: __builtins__[name] if isinstance(__builtins__, dict) else getattr(__builtins__, name)
    for name in (
        "print", "len", "range", "enumerate", "zip", "map", "filter",
        "sorted", "reversed", "list", "dict", "set", "tuple", "frozenset",
        "str", "int", "float", "bool", "complex", "bytes", "bytearray",
        "memoryview", "abs", "round", "min", "max", "sum", "any", "all",
        "isinstance", "issubclass", "type", "hasattr", "getattr", "setattr",
        "delattr", "repr", "format", "iter", "next", "slice",
        "chr", "ord", "hex", "oct", "bin", "pow", "divmod",
        "hash", "id", "callable", "vars", "dir", "help",
        # Needed for common patterns: exceptions, None/True/False, etc.
        "None", "True", "False",
        "Exception", "BaseException", "ValueError", "TypeError",
        "KeyError", "IndexError", "AttributeError", "RuntimeError",
        "StopIteration", "StopAsyncIteration", "ArithmeticError",
        "ZeroDivisionError", "OverflowError", "FloatingPointError",
        "LookupError", "FileNotFoundError", "FileExistsError",
        "PermissionError", "OSError", "IOError", "EOFError",
        "ImportError", "ModuleNotFoundError", "NameError",
        "UnboundLocalError", "NotImplementedError", "RecursionError",
        "UnicodeError", "UnicodeDecodeError", "UnicodeEncodeError",
        # Comprehension / generator support
        "property", "staticmethod", "classmethod", "super",
        "object", "enumerate",
        # String / number helpers the agent uses
        "ascii",
        # Internal helpers required by the interpreter for class/with/etc.
        "__build_class__", "__name__",
    )
    if (isinstance(__builtins__, dict) and name in __builtins__)
    or (not isinstance(__builtins__, dict) and hasattr(__builtins__, name))
}

# Override getattr/setattr/delattr with safe wrappers that block dunder access
# (prevents bypass of AST-level dunder checks via getattr(obj, '__class__') etc.)
_SAFE_BUILTINS["getattr"] = _safe_getattr
_SAFE_BUILTINS["setattr"] = _safe_setattr
_SAFE_BUILTINS["delattr"] = _safe_delattr

# Whitelist of modules allowed to be imported by user code.
_ALLOWED_MODULES: frozenset[str] = frozenset({
    "math", "cmath", "json", "re", "datetime", "time", "collections", "itertools",
    "functools", "string", "textwrap", "decimal", "fractions", "statistics", "random",
    "hashlib", "base64", "urllib.parse", "dataclasses", "enum", "typing", "copy", "operator",
    "pprint", "io", "csv", "struct", "array", "bisect", "heapq", "uuid", "html", "difflib",
    "unicodedata", "numpy", "pandas", "matplotlib", "matplotlib.pyplot", "scipy", "sklearn",
})

_ALLOWED_TOP_MODULES: frozenset[str] = frozenset({m.split(".")[0] for m in _ALLOWED_MODULES})


def _safe_import(
    name: str,
    globals: dict[str, Any] | None = None,
    locals: dict[str, Any] | None = None,
    fromlist: tuple[str, ...] = (),
    level: int = 0,
) -> Any:
    """Whitelist-based import function for the sandbox."""
    if level != 0:
        raise ImportError("Relative imports are not allowed in the sandbox")
    top = name.split(".")[0]
    if name not in _ALLOWED_MODULES and top not in _ALLOWED_TOP_MODULES:
        raise ImportError(f"Import of '{name}' is not allowed in the sandbox")
    import builtins
    return builtins.__import__(name, globals, locals, fromlist, level)


def _make_safe_open(exec_dir: Path) -> Any:
    """Create a sandbox-restricted ``open()`` that only allows access within *exec_dir*."""
    def _safe_open(file: str | Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        file_path = (exec_dir / str(file)).resolve()
        if not file_path.is_relative_to(exec_dir.resolve()):
            raise PermissionError(
                f"File access outside sandbox directory is not allowed: {file}"
            )
        return open(file_path, mode, *args, **kwargs)
    return _safe_open


def _validate_python_ast(code: str) -> str | None:
    """Reject code that accesses dunder attributes (e.g. __class__, __bases__).

    Returns an error message if dangerous patterns are found, None if safe.
    """
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError:
        return None  # Let exec() handle syntax errors with proper tracebacks

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr.startswith("__")
            and node.attr.endswith("__")
        ):
            return (
                f"Access to dunder attribute '{node.attr}' is not allowed. "
                "Direct attribute access to double-underscore names is blocked for security."
            )
    return None


# Modules that should never be importable from user code (local mode only).
# Defense-in-depth: even though _safe_import uses a whitelist, the blocklist
# prevents importation if user code somehow bypasses the whitelist check.
_BLOCKED_MODULES: frozenset[str] = frozenset({
    "subprocess",
    "shutil",
    "ctypes",
    "multiprocessing",
    "signal",
    "resource",
    "os",
    "sys",
    "socket",
    "http",
    "urllib",
    "pathlib",
    "importlib",
    "pty",
    "pickle",
    "marshal",
    "code",
    "gc",
    "inspect",
    "threading",
    "asyncio",
    "webbrowser",
    "_thread",
    "select",
    "tempfile",
    "glob",
    "sqlite3",
    "smtplib",
    "ftplib",
    "telnetlib",
})


class _BlockedImportFinder(importlib.abc.MetaPathFinder):
    """A sys.meta_path finder that raises ImportError for blocked modules."""

    def find_module(self, fullname: str, path: Any = None) -> None:
        top_level = fullname.split(".")[0]
        if top_level in _BLOCKED_MODULES:
            raise ImportError(f"Import of '{fullname}' is blocked in the sandbox.")
        return None

    def find_spec(self, fullname: str, path: Any, target: Any = None) -> None:
        top_level = fullname.split(".")[0]
        if top_level in _BLOCKED_MODULES:
            raise ImportError(f"Import of '{fullname}' is blocked in the sandbox.")
        return None


def execute_restricted(code: str, exec_dir: Path) -> str:
    """Run ``code`` in this process with the restricted namespace.

    Called from :func:`main` in a child process, never in the application
    process.
    """
    # Pre-configure matplotlib CJK fonts if available.
    try:
        import matplotlib  # type: ignore[import-not-found]
        matplotlib.rcParams["font.sans-serif"] = [
            "PingFang SC", "STHeiti", "SimHei", "Helvetica",
        ]
        matplotlib.rcParams["axes.unicode_minus"] = False
    except ImportError:
        pass

    exec_dir.mkdir(parents=True, exist_ok=True)

    stdout_capture = io.StringIO()
    stderr_capture = io.StringIO()
    # Build a restricted builtins dict with safe import and sandboxed open
    _sandbox_builtins = {
        **_SAFE_BUILTINS,
        "__import__": _safe_import,
        "open": _make_safe_open(exec_dir),
    }
    namespace: dict[str, Any] = {"__builtins__": _sandbox_builtins}

    # AST validation — block dunder attribute access patterns
    ast_error = _validate_python_ast(code)
    if ast_error is not None:
        return f"[Sandbox] {ast_error}"

    import_blocker = _BlockedImportFinder()
    sys.meta_path.insert(0, import_blocker)

    _saved_modules: dict[str, Any] = {}
    for mod_name in list(sys.modules):
        top = mod_name.split(".")[0]
        if top in _BLOCKED_MODULES:
            _saved_modules[mod_name] = sys.modules.pop(mod_name)

    try:
        with _SANDBOX_EXEC_LOCK:
            old_stdout = sys.stdout
            old_stderr = sys.stderr
            old_cwd = os.getcwd()
            try:
                os.chdir(str(exec_dir))
                sys.stdout = stdout_capture
                sys.stderr = stderr_capture
                exec(code, namespace)
            except Exception:
                return traceback.format_exc()
            finally:
                sys.stdout = old_stdout
                sys.stderr = old_stderr
                os.chdir(old_cwd)
    finally:
        sys.modules.update(_saved_modules)
        with contextlib.suppress(ValueError):
            sys.meta_path.remove(import_blocker)

    output = stdout_capture.getvalue()
    stderr_text = stderr_capture.getvalue()
    if stderr_text:
        output = output + "[stderr]\n" + stderr_text
    return output


def main(argv: list[str]) -> int:
    """Run the script named in ``argv[1]`` and print its output."""
    if len(argv) != 2:
        sys.stderr.write("usage: python -I python_runner.py <script>\n")
        return 2
    script = Path(argv[1])
    code = script.read_text(encoding="utf-8")
    try:
        output = execute_restricted(code, Path.cwd())
    except SystemExit:
        # ``sys.exit()`` / ``raise SystemExit`` in the user's code.
        output = ""
    sys.stdout.write(output)
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
