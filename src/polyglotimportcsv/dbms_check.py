"""Check that the target DBMS answer before anything is read or written.

No connection URI is parsed by hand here. MongoDB and Neo4j addresses come
from the drivers' own parsing: ``MongoClient(uri, connect=False)`` and
``GraphDatabase.driver(uri, auth=...)`` interpret a URI without connecting,
``pymongo.uri_parser.parse_uri`` performs the SRV lookup the client defers,
and ``neo4j.Address.parse`` applies the Neo4j driver's own defaults. A setting
the driver accepts is therefore never rejected here, and one it rejects never
passes (spec §5.1). PostgreSQL follows libpq's rules for ``host``; Redis and
Cassandra read ``host``/``hosts`` and ``port`` as their importers do.

A DBMS is ready when it accepts our login: after the TCP probe, ``login`` connects
with the import's own connection helpers and runs a trivial statement. A DBMS
whose port accepts connections but whose server does not complete a login is
``starting`` (Docker Desktop's port proxy accepts connections before the container's
server answers); one that rejects the credentials or the database is ``refused``.

Nothing here prints: the runner presents the report.
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlparse

from neo4j import Address, GraphDatabase
from pymongo import MongoClient, uri_parser

from polyglotimportcsv.business_exception import ImportExecutionError

#: A TCP address ``(host, port)`` or the path of a Unix-domain socket. A port
#: may be a service name ("http"): the driver hands it to getaddrinfo as is,
#: and so does the probe.
Endpoint = Union[Tuple[str, Union[int, str]], str]

_ON_WINDOWS = sys.platform == "win32"
#: libpq's compiled-in socket directory is one of these on Linux/macOS builds.
_PG_DEFAULT_SOCKET_DIRS = ("/var/run/postgresql", "/tmp")

UP = "up"
DOWN = "down"
INVALID = "invalid"
STARTING = "starting"  # TCP accepts, the server does not complete a login
REFUSED = "refused"  # credentials or database rejected

#: Seconds each probe waits. On Windows a refused connection to 127.0.0.1
#: takes about 2 s (TCP retries the SYN), which is why probes run in parallel.
PROBE_TIMEOUT = 2.0
#: Seconds each login may take (the drivers' own connect timeouts).
LOGIN_TIMEOUT = 5.0


class InvalidConnectionError(ValueError):
    """The connection setting can never connect: the driver rejects it."""


@dataclass(frozen=True)
class DbmsStatus:
    dbms: str
    endpoints: Tuple[Endpoint, ...]
    state: str  # UP, DOWN, INVALID, STARTING or REFUSED
    error: str = ""  # the driver's message when INVALID, STARTING or REFUSED
    seconds: float = 0.0  # wall time of its TCP probe and login


@dataclass(frozen=True)
class DbmsCheckReport:
    statuses: Tuple[DbmsStatus, ...]
    #: One line per INVALID DBMS, then one per REFUSED: what to fix, and in which file.
    fixes: Tuple[str, ...]
    #: How to start each DOWN DBMS; compose services grouped per file.
    starts: Tuple[str, ...]
    #: One line per STARTING DBMS: wait for it.
    waits: Tuple[str, ...]
    #: True when a start hint is a plain command (net start, systemctl...),
    #: which usually needs an administrator terminal or sudo.
    service_commands: bool

    @property
    def ok(self) -> bool:
        return all(status.state == UP for status in self.statuses)

    @property
    def not_ready(self) -> List[DbmsStatus]:
        return [status for status in self.statuses if status.state != UP]


def endpoints(dbms: str, entry: Dict[str, Any]) -> List[Endpoint]:
    """Addresses the importer of ``dbms`` would connect to, with its defaults."""
    conn = (entry or {}).get("connection") or {}
    if dbms == "postgres":
        return _postgres_endpoints(conn)
    if dbms == "redis":
        return [(conn.get("host", "127.0.0.1"), int(conn.get("port", 6379)))]
    if dbms == "cassandra":
        port = int(conn.get("port", 9042))
        return [(host, port) for host in (conn.get("hosts") or ["127.0.0.1"])]
    if dbms == "mongodb":
        return _mongodb_endpoints(conn.get("uri", "mongodb://127.0.0.1:27017"))
    if dbms == "neo4j":
        return _neo4j_endpoints(
            conn.get("uri", "bolt://127.0.0.1:7687"), conn.get("user"), conn.get("password")
        )
    raise ValueError("unknown DBMS: {0}".format(dbms))


def format_endpoint(endpoint: Endpoint) -> str:
    if isinstance(endpoint, str):
        return endpoint
    host, port = endpoint
    if ":" in host:  # an IPv6 literal
        return "[{0}]:{1}".format(host, port)
    return "{0}:{1}".format(host, port)


def _postgres_endpoints(conn: Dict[str, Any]) -> List[Endpoint]:
    """libpq: comma-separated hosts; '/dir' is a socket directory; '' the default."""
    port = int(conn.get("port", 5432))
    socket_name = ".s.PGSQL.{0}".format(port)
    result: List[Endpoint] = []
    for host in str(conn.get("host", "127.0.0.1")).split(","):
        host = host.strip()
        if not host:
            if _ON_WINDOWS:
                result.append(("localhost", port))
            else:
                result.extend(d + "/" + socket_name for d in _PG_DEFAULT_SOCKET_DIRS)
        elif host.startswith("/"):
            result.append(host.rstrip("/") + "/" + socket_name)
        else:
            result.append((host, port))
    return result


def _resolve_srv(uri: str) -> List[Tuple[str, int]]:
    """The SRV lookup ``MongoClient(connect=False)`` defers, with its tolerance
    for unknown URI options (``warn=True``: a warning, as in the client)."""
    return list(uri_parser.parse_uri(uri, warn=True)["nodelist"])


def _mongodb_endpoints(uri: str) -> List[Endpoint]:
    try:
        # Constructing the client parses and validates the URI; it connects
        # only when used.
        client = MongoClient(uri, connect=False)
    except Exception as exc:  # whatever the driver raises is its rejection
        raise InvalidConnectionError(str(exc)) from exc
    try:
        seeds = list(client.topology_description.server_descriptions())
    finally:
        client.close()
    if uri.startswith("mongodb+srv://"):
        try:
            seeds = _resolve_srv(uri)
        except Exception as exc:
            raise InvalidConnectionError(str(exc)) from exc
    # A Unix socket seed has no port: ("/tmp/mongodb-27017.sock", None).
    return [host if port is None else (host, port) for host, port in seeds]


def _neo4j_endpoints(uri: str, user: Any, password: Any) -> List[Endpoint]:
    try:
        # Construction checks the scheme and the URI without connecting.
        GraphDatabase.driver(uri, auth=(user, password)).close()
    except Exception as exc:
        raise InvalidConnectionError(str(exc)) from exc
    address = Address.parse(urlparse(uri).netloc, default_host="localhost", default_port=7687)
    return [(address.host, _usable_port(address.port))]


def _usable_port(port: Union[int, str]) -> Union[int, str]:
    """The Neo4j driver accepts any port text and fails only when it connects."""
    if isinstance(port, str) and not port.isdigit():
        try:
            socket.getservbyname(port, "tcp")
        except OSError as exc:
            raise InvalidConnectionError(
                "port {0!r} is neither a number nor a known service name".format(port)
            ) from exc
        return port
    number = int(port)
    if not 0 < number < 65536:
        raise InvalidConnectionError("port {0} is outside 1-65535".format(number))
    return number


def probe(endpoint: Endpoint, timeout: float = PROBE_TIMEOUT) -> bool:
    """True when something accepts a connection at ``endpoint``. Never logs in."""
    try:
        if isinstance(endpoint, str):
            if not hasattr(socket, "AF_UNIX"):
                # Python on Windows has no AF_UNIX; the socket file exists
                # while its server runs.
                return os.path.exists(endpoint)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(timeout)
                sock.connect(endpoint)
            return True
        with socket.create_connection(endpoint, timeout=timeout):
            return True
    except (OSError, OverflowError, ValueError):
        # OverflowError/ValueError: a host/port setting with a port outside
        # 0-65535, which the driver could not connect to either.
        return False


def login(dbms: str, entry: Dict[str, Any], timeout: float = LOGIN_TIMEOUT) -> None:
    """Log in to ``dbms`` as the import does, run a trivial statement, close everything.

    Raises whatever the connection helper or the driver raises. The helpers are
    imported here: the Cassandra driver takes a while to load.
    """
    conn = (entry or {}).get("connection") or {}
    if dbms == "postgres":
        from polyglotimportcsv.importers.postgres_importer import _connect

        connection = _connect(conn, timeout=timeout)
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
        finally:
            connection.close()
    elif dbms == "mongodb":
        from polyglotimportcsv.sinks.mongo_sink import _connect as mongo_connect

        mongo_connect(conn, timeout=timeout).close()  # it pings, after authenticating
    elif dbms == "redis":
        from polyglotimportcsv.importers.redis_importer import _default_redis_client

        client = _default_redis_client(conn, timeout=timeout)
        try:
            client.ping()  # authenticates and selects "db" first
        finally:
            client.close()
    elif dbms == "cassandra":
        from polyglotimportcsv.importers.cassandra_importer import _default_cassandra_session

        cluster, _session = _default_cassandra_session(conn)  # its own 5 s connect timeout
        cluster.shutdown()
    elif dbms == "neo4j":
        from polyglotimportcsv.importers.neo4j_importer import _default_neo4j_driver

        driver = _default_neo4j_driver(conn, timeout=timeout)
        try:
            with driver.session(database=conn.get("database") or None) as session:
                session.run("RETURN 1").consume()
        finally:
            driver.close()
    else:
        raise ValueError("unknown DBMS: {0}".format(dbms))


_PG_REFUSED_CODES = ("28P01", "28000", "3D000")
#: psycopg2 gives no SQLSTATE for errors while connecting: libpq's text says it, in
#: the server's language. English and Portuguese (a native install with a Brazilian
#: locale); ASCII fragments only, since accented text may arrive mis-decoded.
_PG_REFUSED_TEXT = (
    "password authentication failed", "pg_hba.conf", "does not exist",
    "senha falhou", " existe",
)


def classify_login_error(dbms: str, exc: BaseException) -> str:
    """REFUSED, STARTING or INVALID for a login that failed after TCP accepted.

    REFUSED: the server rejected the credentials or the database. INVALID: the
    tool's own helper refused the setting before any network exchange (waiting
    would never fix it). Anything else (timeouts, resets, a server still booting)
    is STARTING.
    """
    if isinstance(exc, ImportExecutionError):
        cause = exc.__cause__
        # The Cassandra helper wraps only its driver failing to load and invalid
        # settings; its connection errors arrive unwrapped.
        if cause is None or isinstance(cause, ImportError) or dbms == "cassandra":
            return INVALID
        return classify_login_error(dbms, cause)
    text = str(exc)
    if dbms == "postgres":
        import psycopg2

        if isinstance(exc, psycopg2.Error):
            code = getattr(exc, "pgcode", None)
            if code in _PG_REFUSED_CODES:
                return REFUSED
            if code is None and any(part in text for part in _PG_REFUSED_TEXT):
                return REFUSED
    elif dbms == "mongodb":
        from pymongo.errors import ConfigurationError, OperationFailure

        if isinstance(exc, OperationFailure) and (
                exc.code == 18 or "Authentication failed" in text):
            return REFUSED
        if isinstance(exc, ConfigurationError):
            return INVALID
    elif dbms == "redis":
        from redis.exceptions import (
            AuthenticationError,
            AuthenticationWrongNumberOfArgsError,
            ResponseError,
        )

        if isinstance(exc, (AuthenticationError, AuthenticationWrongNumberOfArgsError)):
            return REFUSED
        if isinstance(exc, ResponseError) and "DB index" in text:
            return REFUSED
    elif dbms == "cassandra":
        errors = getattr(exc, "errors", None)
        if type(exc).__name__ == "NoHostAvailable" and isinstance(errors, dict):
            from cassandra import AuthenticationFailed

            if any(isinstance(e, AuthenticationFailed) for e in errors.values()):
                return REFUSED
    elif dbms == "neo4j":
        from neo4j.exceptions import AuthError, ClientError

        if isinstance(exc, AuthError):
            return REFUSED
        if isinstance(exc, ClientError) and any(
                part in (exc.code or "") for part in ("Security", "DatabaseNotFound")):
            return REFUSED
    return STARTING


def _login_state(dbms: str, entry: Dict[str, Any], login_fn: Callable[..., None],
                 timeout: float) -> Tuple[str, str]:
    try:
        login_fn(dbms, entry, timeout)
    except Exception as exc:
        return classify_login_error(dbms, exc), str(exc) or type(exc).__name__
    return UP, ""


def start_hints(
    down: Sequence[str], dbms_cfg: Dict[str, Any], dbms_config_path: Path
) -> List[str]:
    """How to start each DBMS in ``down``, in order; one docker command per compose file."""
    entries: List[Union[str, Path]] = []
    services: Dict[Path, List[str]] = {}
    for dbms in down:
        start = (dbms_cfg.get(dbms) or {}).get("start")
        if not start:
            entries.append('{0}: start the DBMS service, or declare "start" for it in {1}'.format(
                dbms, dbms_config_path.name))
        elif "command" in start:
            entries.append(start["command"])
        else:
            compose_file = (dbms_config_path.parent / start["compose"]["file"]).resolve()
            if compose_file not in services:
                services[compose_file] = []
                entries.append(compose_file)
            services[compose_file].append(start["compose"]["service"])
    return [
        'docker compose -f "{0}" up -d --wait {1}'.format(entry, " ".join(services[entry]))
        if isinstance(entry, Path) else entry
        for entry in entries
    ]


def check_dbms(
    targets: Sequence[str],
    dbms_cfg: Dict[str, Any],
    dbms_config_path: Path,
    probe_fn: Optional[Callable[[Endpoint], bool]] = None,
    login_fn: Optional[Callable[[str, Dict[str, Any], float], None]] = None,
    login_timeout: float = LOGIN_TIMEOUT,
) -> DbmsCheckReport:
    """Probe every endpoint of ``targets`` in parallel, log in to each DBMS that
    answers (also in parallel), and say what to do next."""
    probe_fn = probe_fn or probe  # looked up per call, so tests can patch probe
    login_fn = login_fn or login  # and login
    start = time.perf_counter()
    resolved: Dict[str, Tuple[Endpoint, ...]] = {}
    errors: Dict[str, str] = {}
    for dbms in targets:
        try:
            resolved[dbms] = tuple(endpoints(dbms, dbms_cfg.get(dbms) or {}))
        except InvalidConnectionError as exc:
            errors[dbms] = str(exc)

    pairs = [(dbms, endpoint) for dbms, found in resolved.items() for endpoint in found]
    with ThreadPoolExecutor(max_workers=max(1, len(pairs))) as pool:
        answers = list(pool.map(lambda pair: probe_fn(pair[1]), pairs))
    answering = [dbms for dbms in resolved
                 if any(answered for (d, _), answered in zip(pairs, answers) if d == dbms)]
    tcp_seconds = time.perf_counter() - start

    logins: Dict[str, Tuple[str, str, float]] = {}
    if answering:
        answers_by_dbms: Dict[str, Tuple[str, str, float]] = {}

        def timed(dbms: str) -> None:
            state, error = _login_state(dbms, dbms_cfg.get(dbms) or {}, login_fn, login_timeout)
            answers_by_dbms[dbms] = (state, error, time.perf_counter() - start)

        # Daemon threads, not a pool: a login that hangs is left to finish on its own
        # and does not keep the process alive at exit.
        threads = [threading.Thread(target=timed, args=(dbms,), name=f"dbms-login-{dbms}",
                                    daemon=True) for dbms in answering]
        for thread in threads:
            thread.start()
        deadline = time.perf_counter() + login_timeout + 2
        for thread in threads:
            thread.join(max(0.0, deadline - time.perf_counter()))
        for dbms in answering:
            if dbms in answers_by_dbms:
                logins[dbms] = answers_by_dbms[dbms]
            else:
                logins[dbms] = (STARTING, "no answer within {0:g} s".format(login_timeout),
                                time.perf_counter() - start)

    statuses = tuple(
        DbmsStatus(dbms, (), INVALID, errors[dbms]) if dbms in errors
        else DbmsStatus(dbms, resolved[dbms], *logins[dbms]) if dbms in logins
        else DbmsStatus(dbms, resolved[dbms], DOWN, seconds=tcp_seconds)
        for dbms in targets
    )
    down = [status.dbms for status in statuses if status.state == DOWN]
    fixes = tuple(
        '{0}: invalid connection ({1}). Fix "connection" for it in {2}'.format(
            status.dbms, status.error, dbms_config_path.name)
        for status in statuses if status.state == INVALID
    ) + tuple(
        '{0}: login refused ({1}). Fix "connection" for it in {2}'.format(
            status.dbms, status.error, dbms_config_path.name)
        for status in statuses if status.state == REFUSED
    )
    waits = tuple(
        "{0}: accepts connections but is not ready yet ({1}). Wait for it to finish "
        "starting, then run again. If it stays like this, check that the port belongs "
        "to {0}.".format(status.dbms, status.error)
        for status in statuses if status.state == STARTING
    )
    service_commands = any(
        "command" in ((dbms_cfg.get(dbms) or {}).get("start") or {}) for dbms in down
    )
    return DbmsCheckReport(
        statuses, fixes, tuple(start_hints(down, dbms_cfg, dbms_config_path)), waits,
        service_commands,
    )


def not_ready_message(report: DbmsCheckReport) -> str:
    names = ", ".join("{0} ({1})".format(s.dbms, s.state) for s in report.not_ready)
    return "DBMS not ready: {0}. Fix or start them as shown above, then run again.".format(names)
