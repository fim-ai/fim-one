"""LDAP sign-in: find the entry with a service account, then bind as it.

The directory is asked two things. With the configured service account:
which entry is this username (a search under ``user_base_dn`` with
``user_filter``, the username escaped). Then, as that entry's DN with the
password the person typed: does the directory accept it. An empty password
is refused before anything is sent, because a bind with a DN and no
password is an anonymous bind that directories accept.

``ldap3`` is blocking; callers run these functions in a thread.
"""

from __future__ import annotations

import importlib.util
import logging
import ssl
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from fim_one.core.security.ssrf import resolve_public_address
from fim_one.web.sso import SSOError, SSOIdentity, checked_identity, host_is_allowed_internal

logger = logging.getLogger(__name__)

_CONNECT_TIMEOUT = 5
_RECEIVE_TIMEOUT = 8

DEFAULT_USER_FILTER = "(uid={username})"
DEFAULT_SUBJECT_ATTR = "uid"
DEFAULT_USERNAME_ATTR = "uid"
DEFAULT_EMAIL_ATTR = "mail"
DEFAULT_NAME_ATTR = "cn"


def available() -> bool:
    """Whether this deployment has the LDAP client library installed."""
    return importlib.util.find_spec("ldap3") is not None


@dataclass(frozen=True)
class DirectoryAddress:
    """Where a directory is dialled, and under which name it is expected."""

    # What the connection is opened to: the address the check resolved, so
    # that no second lookup can answer differently.
    address: str
    # The host as configured: the name the server's certificate must carry.
    name: str
    port: int
    secure: bool


def directory_address(
    url: str, *, start_tls: bool = False, internal_ok: bool = False
) -> DirectoryAddress:
    """Check a directory address and resolve it, once.

    Raises :class:`ValueError` for an address that is not ldap(s) or points
    inside, and for one that would carry passwords in the clear: a
    directory is reached over ``ldaps://`` or with StartTLS. With
    *internal_ok* (an instance-wide provider), a host named in
    ``SSO_INTERNAL_HOSTS`` is let through without either check and dialled
    by its name; the operator vouches for that network.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("ldap", "ldaps") or not parsed.hostname:
        raise ValueError("Only ldap:// and ldaps:// addresses with a host are allowed.")
    if parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query:
        raise ValueError("The address is the server only: scheme, host and port.")
    secure = parsed.scheme == "ldaps"
    port = parsed.port or (636 if secure else 389)
    if internal_ok and host_is_allowed_internal(parsed.hostname, port):
        address = parsed.hostname
    else:
        if not secure and not start_tls:
            raise ValueError(
                "An unencrypted directory connection is not allowed: "
                "use ldaps:// or switch StartTLS on."
            )
        address = resolve_public_address(parsed.hostname)
    return DirectoryAddress(address=address, name=parsed.hostname, port=port, secure=secure)


def check_ldap_url(url: str, *, start_tls: bool = False, internal_ok: bool = False) -> None:
    """Refuse a directory address that is not ldap(s), points inside or is unencrypted.

    Raises :class:`ValueError`.
    """
    directory_address(url, start_tls=start_tls, internal_ok=internal_ok)


def check_filter_template(template: str) -> None:
    """A user filter must be one parenthesised filter that takes the username."""
    if "{username}" not in template:
        raise ValueError("The filter must contain {username}.")
    check_single_filter(template)


def check_single_filter(text: str) -> None:
    """*text* is one parenthesised filter: balanced, and closed only at its end."""
    if not (text.startswith("(") and text.endswith(")")):
        raise ValueError("The filter must be enclosed in parentheses.")
    depth = 0
    for position, char in enumerate(text):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0 or (depth == 0 and position != len(text) - 1):
                raise ValueError("The filter must be a single filter.")
    if depth != 0:
        raise ValueError("The filter has unbalanced parentheses.")


def _is_true(value: Any) -> bool:
    return str(value or "").strip().lower() == "true"


def _server(config: dict[str, Any], internal_ok: bool) -> Any:
    """The directory of *config*, resolved and checked now.

    Every connection of one operation is opened to this object, so the
    address that was checked is the address that is dialled. Certificates
    are verified against the configured host name, not the address.
    """
    import ldap3

    try:
        target = directory_address(
            str(config.get("server_url", "")),
            start_tls=_is_true(config.get("start_tls")),
            internal_ok=internal_ok,
        )
    except ValueError as exc:
        raise SSOError("sso_provider_error", f"directory address refused: {exc}") from exc
    tls = None
    if target.secure or _is_true(config.get("start_tls")):
        tls = ldap3.Tls(validate=ssl.CERT_REQUIRED, valid_names=[target.name], sni=target.name)
    return ldap3.Server(
        target.address,
        port=target.port,
        use_ssl=target.secure,
        tls=tls,
        get_info=ldap3.NONE,
        connect_timeout=_CONNECT_TIMEOUT,
    )


def _connect(server: Any, config: dict[str, Any], user: str, password: str) -> Any:
    """A connection to *server* bound as *user*, or ``None`` when it refuses the credentials."""
    import ldap3
    from ldap3.core.exceptions import LDAPBindError, LDAPException, LDAPInvalidCredentialsResult

    connection = ldap3.Connection(
        server,
        user=user,
        password=password,
        authentication=ldap3.SIMPLE,
        receive_timeout=_RECEIVE_TIMEOUT,
        raise_exceptions=True,
        read_only=True,
        auto_referrals=False,
    )
    try:
        connection.open()
        if _is_true(config.get("start_tls")) and not connection.server.ssl:
            connection.start_tls()
        connection.bind()
    except (LDAPInvalidCredentialsResult, LDAPBindError):
        _close(connection)
        return None
    except LDAPException as exc:
        _close(connection)
        raise SSOError("sso_provider_error", f"directory: {type(exc).__name__}: {exc}") from exc
    except OSError as exc:
        _close(connection)
        raise SSOError("sso_provider_error", f"directory unreachable: {exc!r}") from exc
    return connection


def _close(connection: Any) -> None:
    try:
        connection.unbind()
    except Exception:  # noqa: BLE001 - closing a broken connection must not raise
        logger.debug("LDAP unbind failed", exc_info=True)


def _service_connection(server: Any, config: dict[str, Any], secret: str | None) -> Any:
    connection = _connect(server, config, str(config.get("bind_dn", "")), secret or "")
    if connection is None:
        raise SSOError("sso_provider_error", "the directory refused the service account")
    return connection


def _attributes(config: dict[str, Any]) -> list[str]:
    return sorted(
        {
            str(config.get("subject_attr") or DEFAULT_SUBJECT_ATTR),
            str(config.get("username_attr") or DEFAULT_USERNAME_ATTR),
            str(config.get("email_attr") or DEFAULT_EMAIL_ATTR),
            str(config.get("name_attr") or DEFAULT_NAME_ATTR),
        }
    )


def _with_active_filter(config: dict[str, Any], search_filter: str) -> str:
    active = str(config.get("active_filter") or "").strip()
    return f"(&{search_filter}{active})" if active else search_filter


def _search(connection: Any, config: dict[str, Any], search_filter: str, limit: int) -> list[Any]:
    import ldap3
    from ldap3.core.exceptions import LDAPException, LDAPSizeLimitExceededResult

    try:
        connection.search(
            search_base=str(config.get("user_base_dn", "")),
            search_filter=search_filter,
            search_scope=ldap3.SUBTREE,
            attributes=_attributes(config),
            size_limit=limit,
        )
    except LDAPSizeLimitExceededResult:
        # More entries than asked for: what arrived is enough to tell.
        pass
    except LDAPException as exc:
        raise SSOError("sso_provider_error", f"directory search: {type(exc).__name__}: {exc}") from exc
    return [e for e in connection.response or [] if e.get("type") == "searchResEntry"]


def _first(entry: Any, attribute: str) -> str | None:
    value = (entry.get("attributes") or {}).get(attribute)
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    text = str(value).strip() if value is not None else ""
    return text or None


def _identity(config: dict[str, Any], entry: Any) -> SSOIdentity:
    subject = _first(entry, str(config.get("subject_attr") or DEFAULT_SUBJECT_ATTR))
    if not subject:
        raise SSOError("sso_provider_error", "the entry has no value for the subject attribute")
    return checked_identity(
        SSOIdentity(
            subject=subject,
            username=_first(entry, str(config.get("username_attr") or DEFAULT_USERNAME_ATTR)),
            email=_first(entry, str(config.get("email_attr") or DEFAULT_EMAIL_ATTR)),
            # The directory is the organization's own record of the address.
            # Whether that counts is the provider's ``email_trusted`` setting.
            email_verified=True,
            display_name=_first(entry, str(config.get("name_attr") or DEFAULT_NAME_ATTR)),
        )
    )


def user_search_filter(config: dict[str, Any], username: str) -> str:
    """The search filter for *username*: its characters cannot change the filter."""
    from ldap3.utils.conv import escape_filter_chars

    template = str(config.get("user_filter") or DEFAULT_USER_FILTER)
    return _with_active_filter(
        config, template.replace("{username}", escape_filter_chars(username))
    )


@dataclass
class Located:
    """The one entry a username names, before any password was tried."""

    dn: str
    identity: SSOIdentity
    # The directory as resolved for the search; the bind goes to the same.
    server: Any = None


def locate(
    config: dict[str, Any], secret: str | None, username: str, *, internal_ok: bool = False
) -> Located | None:
    """The entry *username* names, or ``None`` when it names none or several.

    Raises :class:`SSOError` only when the directory itself cannot be asked:
    its address is refused, it does not answer, or it refuses the service
    account. Nothing that depends on the username raises: a search the
    directory rejects, or an entry without the subject attribute, is
    ``None`` like an unknown name.
    """
    if not username:
        return None
    search_filter = user_search_filter(config, username)
    server = _server(config, internal_ok)
    service = _service_connection(server, config, secret)
    try:
        entries = _search(service, config, search_filter, limit=2)
    except SSOError as exc:
        logger.warning("LDAP search for a sign-in failed: %s", exc.detail)
        return None
    finally:
        _close(service)
    # No entry, or a filter that does not single one out: nobody signs in.
    if len(entries) != 1:
        return None
    entry = entries[0]
    dn = str(entry.get("dn", ""))
    if not dn:
        return None
    try:
        identity = _identity(config, entry)
    except SSOError as exc:
        logger.warning("LDAP entry cannot sign in: %s", exc.detail)
        return None
    return Located(dn=dn, identity=identity, server=server)


def verify(config: dict[str, Any], located: Located, password: str) -> bool:
    """Whether the directory accepts *password* for the located entry.

    Never raises: anything that goes wrong while binding as the entry (a
    password the client library will not send, a connection that drops) is
    a failed attempt, the same as a wrong password. Telling them apart
    would tell a caller that the name exists.
    """
    if not password or located.server is None:
        return False
    try:
        as_user = _connect(located.server, config, located.dn, password)
    except SSOError as exc:
        logger.warning("LDAP bind as a located entry failed: %s", exc.detail)
        return False
    if as_user is None:
        return False
    _close(as_user)
    return True


# The entry bound as when a name finds nobody. No directory holds it, so the
# bind fails; it is there so that an unknown name costs the directory the
# same round trip as a known one with a wrong password.
DECOY_RDN = "cn=fim-one-no-such-entry"


def decoy_bind(
    config: dict[str, Any],
    password: str,
    *,
    server: Any = None,
    internal_ok: bool = False,
) -> None:
    """Bind once as an entry that does not exist, and forget the answer.

    For a sign-in that will be refused without asking the directory about
    the password (the name found nobody, or its entry is over its limit):
    the attempt takes as long as one that did ask. Never raises.
    """
    if not password:
        return
    base = str(config.get("user_base_dn", "")).strip()
    decoy = f"{DECOY_RDN},{base}" if base else DECOY_RDN
    try:
        target = server if server is not None else _server(config, internal_ok)
        connection = _connect(target, config, decoy, password)
    except Exception:  # noqa: BLE001 - the answer is never used
        logger.debug("LDAP decoy bind failed", exc_info=True)
        return
    if connection is not None:
        _close(connection)


def authenticate(
    config: dict[str, Any],
    secret: str | None,
    username: str,
    password: str,
    *,
    internal_ok: bool = False,
) -> SSOIdentity | None:
    """Who *username* is in the directory, if *password* is theirs; else ``None``.

    Raises :class:`SSOError` when the directory cannot be asked.
    """
    if not username or not password:
        return None
    located = locate(config, secret, username, internal_ok=internal_ok)
    if located is None or not verify(config, located, password):
        return None
    return located.identity


def probe(config: dict[str, Any], secret: str | None, *, internal_ok: bool = False) -> int:
    """Bind as the service account and count the entries under the base (up to 5)."""
    service = _service_connection(_server(config, internal_ok), config, secret)
    try:
        template = str(config.get("user_filter") or DEFAULT_USER_FILTER)
        return len(_search(service, config, template.replace("{username}", "*"), limit=5))
    finally:
        _close(service)


def lookup_subjects(
    config: dict[str, Any], secret: str | None, subjects: list[str], *, internal_ok: bool = False
) -> dict[str, SSOIdentity | None]:
    """For each subject: its entry as the directory has it now, or ``None``.

    ``None`` means the entry is gone, moved out of the base, or no longer
    passes ``active_filter``. Raises :class:`SSOError` when the directory
    cannot be asked or holds no user entry at all, so that a wrong base DN
    is never read as "everyone has left".
    """
    from ldap3.utils.conv import escape_filter_chars

    attribute = str(config.get("subject_attr") or DEFAULT_SUBJECT_ATTR)
    service = _service_connection(_server(config, internal_ok), config, secret)
    try:
        template = str(config.get("user_filter") or DEFAULT_USER_FILTER)
        if not _search(service, config, template.replace("{username}", "*"), limit=1):
            raise SSOError("sso_provider_error", "the directory returned no user entry at all")
        found: dict[str, SSOIdentity | None] = {}
        for subject in subjects:
            search_filter = _with_active_filter(
                config, f"({attribute}={escape_filter_chars(subject)})"
            )
            entries = _search(service, config, search_filter, limit=2)
            found[subject] = _identity(config, entries[0]) if len(entries) == 1 else None
        return found
    finally:
        _close(service)


# ---------------------------------------------------------------------------
# Directory structure: departments (organizational units) and groups
# ---------------------------------------------------------------------------

DEFAULT_EXTERNAL_ID_ATTR = "entryUUID"
DEFAULT_DEPARTMENT_FILTER = "(objectClass=organizationalUnit)"
DEFAULT_GROUP_FILTER = (
    "(|(objectClass=groupOfNames)(objectClass=groupOfUniqueNames)(objectClass=group))"
)
DEFAULT_GROUP_NAME_ATTR = "cn"
DEFAULT_GROUP_MEMBER_ATTR = "member"
_UNIQUE_MEMBER_ATTR = "uniqueMember"

#: Most entries one sync reads of each kind (people, departments, groups).
#: A directory with more is refused as a whole: a partial read would look
#: like people and groups that have gone.
MAX_DIRECTORY_ENTRIES = 20000
_PAGE_SIZE = 500


@dataclass(frozen=True)
class DirectoryNode:
    """A department or a group as the directory has it."""

    external_id: str
    name: str
    # The external id of the parent department; ``None`` at the top.
    parent_external_id: str | None = None


@dataclass
class DirectorySnapshot:
    """What one read of a directory found.

    ``departments`` is ``None`` when no department base is configured, and
    ``groups`` likewise: a kind that was not asked for is left alone, not
    read as empty.
    """

    departments: list[DirectoryNode] | None = None
    groups: list[DirectoryNode] | None = None
    # Each person found (by subject): the external id of the department
    # their entry sits directly in, or ``None``.
    people: dict[str, str | None] = field(default_factory=dict)
    # Each group's members, by subject.
    group_members: dict[str, set[str]] = field(default_factory=dict)
    # Nodes that had no value for the id attribute and are told apart by
    # their DN instead: renaming or moving one upstream makes it a new node.
    dn_ids: int = 0


class DirectoryNotUnique(SSOError):
    """Two entries of one kind share the value that tells them apart."""

    def __init__(self, detail: str) -> None:
        super().__init__("sso_provider_error", detail)


def duplicate_external_id(snapshot: DirectorySnapshot) -> str | None:
    """The first external id two departments, or two groups, share; ``None`` if none do.

    Two nodes with one id would be written as one node, its members the
    union of both: people would reach what was limited to the other.
    """
    for nodes in (snapshot.departments, snapshot.groups):
        seen: set[str] = set()
        for node in nodes or []:
            # Directories compare most ids without case: so does this.
            key = node.external_id.casefold()
            if key in seen:
                return node.external_id
            seen.add(key)
    return None


def _dn_parts(dn: str) -> list[str]:
    """The components of *dn* in one spelling: attribute names and values
    folded, no spaces around separators."""
    from ldap3.core.exceptions import LDAPInvalidDnError
    from ldap3.utils.dn import parse_dn

    try:
        parsed = parse_dn(dn, escape=True)
    except LDAPInvalidDnError:
        # A malformed DN is compared as text.
        return [part.strip().lower() for part in dn.split(",") if part.strip()]
    return [f"{attr.strip().lower()}={value.strip().lower()}" for attr, value, _ in parsed]


def _normal_dn(dn: str) -> str:
    return ",".join(_dn_parts(dn))


def _parent_dn(dn: str) -> str:
    """The normal DN of the entry *dn* sits directly in."""
    return ",".join(_dn_parts(dn)[1:])


def _rdn_value(dn: str) -> str:
    from ldap3.utils.dn import parse_dn

    try:
        return str(parse_dn(dn)[0][1]).strip()
    except Exception:  # noqa: BLE001 - a malformed DN names itself
        return dn.partition(",")[0].partition("=")[2].strip()


def _external_id(entry: Any, attribute: str, dn: str) -> str:
    """The directory's stable id for *entry*, or ``dn:<its DN>`` when it has none."""
    value = (entry.get("attributes") or {}).get(attribute)
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    if isinstance(value, bytes):
        # A binary id (Active Directory's objectGUID): as hex.
        text = value.hex()
    else:
        text = str(value).strip() if value is not None else ""
    return (text or f"dn:{dn}")[:255]


def _values(entry: Any, attribute: str) -> list[str]:
    found = (entry.get("attributes") or {}).get(attribute)
    if found is None:
        return []
    items = found if isinstance(found, (list, tuple)) else [found]
    out: list[str] = []
    for item in items:
        if isinstance(item, bytes):
            item = item.decode("utf-8", "replace")
        text = str(item).strip()
        if text:
            out.append(text)
    return out


def _search_all(
    connection: Any, base: str, search_filter: str, attributes: list[str]
) -> list[Any]:
    """Every entry under *base* that *search_filter* matches, page by page.

    Raises :class:`SSOError` when the directory cannot answer, or holds more
    than :data:`MAX_DIRECTORY_ENTRIES`.
    """
    import ldap3
    from ldap3.core.exceptions import LDAPException

    found: list[Any] = []
    try:
        for entry in connection.extend.standard.paged_search(
            search_base=base,
            search_filter=search_filter,
            search_scope=ldap3.SUBTREE,
            attributes=attributes,
            paged_size=_PAGE_SIZE,
            generator=True,
        ):
            if entry.get("type") != "searchResEntry":
                continue
            found.append(entry)
            if len(found) > MAX_DIRECTORY_ENTRIES:
                raise SSOError(
                    "sso_provider_error",
                    f"more than {MAX_DIRECTORY_ENTRIES} entries under {base}",
                )
    except LDAPException as exc:
        raise SSOError("sso_provider_error", f"directory search: {type(exc).__name__}: {exc}") from exc
    return found


def fetch_directory(
    config: dict[str, Any], secret: str | None, *, internal_ok: bool = False
) -> DirectorySnapshot:
    """Read the people, departments and groups of a directory.

    - People: every entry under ``user_base_dn`` that the user filter (with
      any name) and ``active_filter`` match, by subject.
    - Departments, when ``department_base_dn`` is set: the organizational
      units under it (not the base itself), each under the unit above it;
      a person belongs to the unit their entry sits directly in.
    - Groups, when ``group_base_dn`` is set: the entries ``group_filter``
      matches, with the people among their ``member`` (and ``uniqueMember``)
      values.

    Nodes are told apart by ``external_id_attr`` (``entryUUID``; the DN
    when an entry has none), so a renamed or moved unit is the same node.
    Raises :class:`SSOError` when the directory cannot be asked, holds no
    person at all, holds more than :data:`MAX_DIRECTORY_ENTRIES` of a kind,
    or when two departments or two groups share an id (the attribute is not
    unique: reading on would merge them).
    """
    id_attr = str(config.get("external_id_attr") or DEFAULT_EXTERNAL_ID_ATTR)
    subject_attr = str(config.get("subject_attr") or DEFAULT_SUBJECT_ATTR)
    template = str(config.get("user_filter") or DEFAULT_USER_FILTER)
    people_filter = _with_active_filter(config, template.replace("{username}", "*"))
    service = _service_connection(_server(config, internal_ok), config, secret)
    try:
        people_entries = _search_all(
            service, str(config.get("user_base_dn", "")), people_filter, [subject_attr]
        )
        if not people_entries:
            raise SSOError("sso_provider_error", "the directory returned no user entry at all")
        by_dn: dict[str, str] = {}
        person_parent: dict[str, str] = {}
        subjects_seen: set[str] = set()
        for entry in people_entries:
            subject = _first(entry, subject_attr)
            dn = str(entry.get("dn", ""))
            if not subject or not dn or len(subject) > 255:
                continue
            if subject.casefold() in subjects_seen:
                # Two people with one subject: one would be given the
                # other's department and groups.
                raise DirectoryNotUnique(
                    f"two people share the value {subject[:80]!r} of {subject_attr!r}: "
                    "set subject_attr to an attribute that is unique per person",
                )
            subjects_seen.add(subject.casefold())
            normal = _normal_dn(dn)
            by_dn[normal] = subject
            person_parent[subject] = _parent_dn(dn)

        snapshot = DirectorySnapshot()
        department_base = str(config.get("department_base_dn") or "").strip()
        if department_base:
            base = _normal_dn(department_base)
            entries = _search_all(
                service, department_base, DEFAULT_DEPARTMENT_FILTER, [id_attr, "ou"]
            )
            ids: dict[str, str] = {}
            raw: list[tuple[str, str, str]] = []
            for entry in entries:
                dn = str(entry.get("dn", ""))
                normal = _normal_dn(dn)
                if not dn or normal == base:
                    continue
                ids[normal] = _external_id(entry, id_attr, normal)
                name = (_values(entry, "ou") or [_rdn_value(dn)])[0]
                raw.append((normal, name, _parent_dn(dn)))
            # Parents before children: fewer components first.
            raw.sort(key=lambda item: item[0].count(","))
            snapshot.departments = [
                DirectoryNode(ids[normal], name[:100], ids.get(parent))
                for normal, name, parent in raw
            ]
            snapshot.people = {
                subject: ids.get(parent) for subject, parent in person_parent.items()
            }
        else:
            snapshot.people = {subject: None for subject in person_parent}

        group_base = str(config.get("group_base_dn") or "").strip()
        if group_base:
            name_attr = str(config.get("group_name_attr") or DEFAULT_GROUP_NAME_ATTR)
            member_attr = str(config.get("group_member_attr") or DEFAULT_GROUP_MEMBER_ATTR)
            group_filter = str(config.get("group_filter") or DEFAULT_GROUP_FILTER)
            attributes = sorted({id_attr, name_attr, member_attr, _UNIQUE_MEMBER_ATTR})
            groups: list[DirectoryNode] = []
            for entry in _search_all(service, group_base, group_filter, attributes):
                dn = str(entry.get("dn", ""))
                if not dn:
                    continue
                normal = _normal_dn(dn)
                external_id = _external_id(entry, id_attr, normal)
                name = (_values(entry, name_attr) or [_rdn_value(dn)])[0]
                groups.append(DirectoryNode(external_id, name[:100]))
                members: set[str] = set()
                for attr in {member_attr, _UNIQUE_MEMBER_ATTR}:
                    for value in _values(entry, attr):
                        # ``uniqueMember`` may carry ``#'<uid>'`` after the DN.
                        subject = by_dn.get(_normal_dn(value.split("#", 1)[0]))
                        if subject is not None:
                            members.add(subject)
                snapshot.group_members[external_id] = members
            snapshot.groups = groups
        snapshot.dn_ids = sum(
            1
            for node in (*(snapshot.departments or []), *(snapshot.groups or []))
            if node.external_id.startswith("dn:")
        )
        duplicate = duplicate_external_id(snapshot)
        if duplicate is not None:
            raise DirectoryNotUnique(
                f"two entries share the value {duplicate[:80]!r} of {id_attr!r}: "
                "set external_id_attr to an attribute that is unique per entry "
                "(entryUUID; objectGUID on Active Directory)",
            )
        return snapshot
    finally:
        _close(service)
