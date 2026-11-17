"""Reading an MCP server list into server configurations to create.

Three shapes are read, alone or as a list of them:

- the MCP registry's ``server.json`` (``name``, ``remotes``, ``packages``),
  bare or wrapped as ``{"server": {...}}``;
- a registry listing, ``{"servers": [<server.json or wrapped>, ...]}``;
- the ``{"mcpServers": {"<name>": {...}}}`` file desktop MCP clients use
  (``command`` / ``args`` / ``env``, or ``url`` / ``type`` / ``headers``).

Nothing is fetched: the document is what the user pasted or uploaded. A
registry entry with a remote is imported as that remote (SSE or Streamable
HTTP); one with only packages becomes a stdio command (``npx`` for npm,
``uvx`` for PyPI), which only a system administrator may create. Secret
header and environment values in a registry entry are never filled in: the
name is kept with an empty value so that it is declared, and the user
supplies it as a credential. Values written into an ``mcpServers`` file are
the user's own and are kept (stored encrypted, like any server's).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

__all__ = ["MAX_SERVERS", "ImportedServer", "Skipped", "parse_document"]

MAX_SERVERS = 50
_TEMPLATE = re.compile(r"\{[^}]*\}")


@dataclass
class ImportedServer:
    name: str
    transport: str
    description: str | None = None
    url: str | None = None
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    # Header or variable names a user must fill in before the server works.
    needs: list[str] = field(default_factory=list)


@dataclass
class Skipped:
    name: str
    reason: str


def _text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:limit] or None


def _http_transport(kind: Any, url: str) -> str | None:
    kind = str(kind or "").strip().lower().replace("_", "-")
    if kind in ("sse",):
        return "sse"
    if kind in ("streamable-http", "http", "streamablehttp"):
        return "streamable_http"
    if kind:
        return None
    return "sse" if url.rstrip("/").endswith("/sse") else "streamable_http"


def _declared(items: Any) -> tuple[dict[str, str], list[str]]:
    """Name → value of registry header / variable descriptors, and the names to fill in."""
    values: dict[str, str] = {}
    needs: list[str] = []
    if not isinstance(items, list):
        return values, needs
    for item in items:
        if not isinstance(item, dict):
            continue
        name = _text(item.get("name"), 200)
        if not name:
            continue
        value = item.get("value")
        if isinstance(value, str) and value and not item.get("isSecret") and not _TEMPLATE.search(value):
            values[name] = value[:2000]
        else:
            values[name] = ""
            if item.get("isRequired") or item.get("isSecret"):
                needs.append(name)
    return values, needs


def _from_registry(entry: dict[str, Any]) -> ImportedServer | Skipped:
    name = _text(entry.get("title"), 200) or _text(entry.get("name"), 200) or "MCP server"
    description = _text(entry.get("description"), 1000)
    remotes = entry.get("remotes")
    for remote in remotes if isinstance(remotes, list) else []:
        if not isinstance(remote, dict):
            continue
        url = _text(remote.get("url"), 500)
        if not url:
            continue
        transport = _http_transport(remote.get("type") or remote.get("transport_type"), url)
        if transport is None:
            continue
        if _TEMPLATE.search(url):
            return Skipped(name, "url_template")
        headers, needs = _declared(remote.get("headers"))
        return ImportedServer(
            name=name,
            description=description,
            transport=transport,
            url=url,
            headers={k: v for k, v in headers.items()},
            needs=needs,
        )
    packages = entry.get("packages")
    for package in packages if isinstance(packages, list) else []:
        if not isinstance(package, dict):
            continue
        kind = str(package.get("registryType") or package.get("registry_name") or "").lower()
        identifier = _text(package.get("identifier") or package.get("name"), 300)
        version = _text(package.get("version"), 100)
        transport = package.get("transport")
        transport_type = transport.get("type") if isinstance(transport, dict) else "stdio"
        if not identifier or (transport_type or "stdio") != "stdio":
            continue
        if kind == "npm":
            command, args = "npx", ["-y", f"{identifier}@{version}" if version else identifier]
        elif kind == "pypi":
            command, args = "uvx", [f"{identifier}=={version}" if version else identifier]
        else:
            continue
        for argument in package.get("packageArguments") or []:
            if isinstance(argument, dict) and isinstance(argument.get("value"), str):
                value = argument["value"]
                if not _TEMPLATE.search(value) and not argument.get("isSecret"):
                    args.append(value[:500])
        env, needs = _declared(package.get("environmentVariables"))
        return ImportedServer(
            name=name,
            description=description,
            transport="stdio",
            command=command,
            args=args,
            env=env,
            needs=needs,
        )
    return Skipped(name, "no_supported_transport")


def _from_client_file(name: str, cfg: Any) -> ImportedServer | Skipped:
    name = name.strip()[:200] or "MCP server"
    if not isinstance(cfg, dict):
        return Skipped(name, "not_an_object")
    url = _text(cfg.get("url") or cfg.get("serverUrl"), 500)
    if url:
        transport = _http_transport(cfg.get("type") or cfg.get("transport"), url)
        if transport is None:
            return Skipped(name, "no_supported_transport")
        headers = cfg.get("headers")
        return ImportedServer(
            name=name,
            description=_text(cfg.get("description"), 1000),
            transport=transport,
            url=url,
            headers={
                str(k)[:200]: str(v)[:2000]
                for k, v in (headers.items() if isinstance(headers, dict) else [])
            },
        )
    command = _text(cfg.get("command"), 500)
    if not command:
        return Skipped(name, "no_supported_transport")
    args = cfg.get("args")
    env = cfg.get("env")
    return ImportedServer(
        name=name,
        description=_text(cfg.get("description"), 1000),
        transport="stdio",
        command=command,
        args=[str(a)[:500] for a in args] if isinstance(args, list) else [],
        env={
            str(k)[:200]: str(v)[:2000] for k, v in (env.items() if isinstance(env, dict) else [])
        },
    )


def _entries(document: Any) -> list[ImportedServer | Skipped]:
    found: list[ImportedServer | Skipped] = []
    if isinstance(document, list):
        for item in document:
            found.extend(_entries(item))
        return found
    if not isinstance(document, dict):
        return [Skipped("", "not_an_object")]
    if isinstance(document.get("mcpServers"), dict):
        for name, cfg in document["mcpServers"].items():
            found.append(_from_client_file(str(name), cfg))
        return found
    if isinstance(document.get("servers"), list):
        return _entries(document["servers"])
    if isinstance(document.get("server"), dict):
        return [_from_registry(document["server"])]
    if "remotes" in document or "packages" in document:
        return [_from_registry(document)]
    return [Skipped(_text(document.get("name"), 200) or "", "unrecognized")]


def parse_document(document: Any) -> tuple[list[ImportedServer], list[Skipped]]:
    """The servers *document* describes, and what was left out and why.

    Raises :class:`ValueError` when it describes more than :data:`MAX_SERVERS`.
    """
    entries = _entries(document)
    if len(entries) > MAX_SERVERS:
        raise ValueError(f"at most {MAX_SERVERS} servers can be imported at once")
    servers = [e for e in entries if isinstance(e, ImportedServer)]
    skipped = [e for e in entries if isinstance(e, Skipped)]
    return servers, skipped
