"""dbms_check: addresses from the drivers' own parsing, probes and hints."""

from __future__ import annotations

import socket
import time

import pytest
from neo4j import GraphDatabase
from pymongo import MongoClient
from pymongo.errors import ConfigurationError

from polyglotimportcsv import dbms_check
from polyglotimportcsv.business_exception import ImportExecutionError
from polyglotimportcsv.dbms_check import (
    DOWN,
    INVALID,
    REFUSED,
    STARTING,
    UP,
    InvalidConnectionError,
    check_dbms,
    classify_login_error,
    endpoints,
    format_endpoint,
    login,
    not_ready_message,
    probe,
)


@pytest.fixture(autouse=True)
def _dbms_always_up():
    """Overrides the conftest stub: this module tests the real probe."""
    yield


def _mongo(uri):
    return endpoints("mongodb", {"connection": {"uri": uri, "database": "d"}})


def _neo4j(uri):
    return endpoints("neo4j", {"connection": {"uri": uri, "user": "u", "password": "p"}})


# -- defaults: the same as each importer's ------------------------------------


def test_defaults_match_the_importers():
    assert endpoints("postgres", {"connection": {}}) == [("127.0.0.1", 5432)]
    assert endpoints("redis", {"connection": {}}) == [("127.0.0.1", 6379)]
    assert endpoints("cassandra", {"connection": {"keyspace": "k"}}) == [("127.0.0.1", 9042)]
    assert endpoints("mongodb", {"connection": {}}) == [("127.0.0.1", 27017)]
    assert endpoints("neo4j", {"connection": {}}) == [("127.0.0.1", 7687)]


def test_cassandra_probes_every_host_on_the_shared_port():
    entry = {"connection": {"hosts": ["a", "b"], "port": 9043, "keyspace": "k"}}
    assert endpoints("cassandra", entry) == [("a", 9043), ("b", 9043)]


# -- postgres: libpq's rules for "host" ---------------------------------------


def test_postgres_host_may_list_several_hosts():
    entry = {"connection": {"host": "a, b", "port": 5433}}
    assert endpoints("postgres", entry) == [("a", 5433), ("b", 5433)]


def test_postgres_host_starting_with_a_slash_is_a_socket_directory():
    entry = {"connection": {"host": "/var/run/postgresql"}}
    assert endpoints("postgres", entry) == ["/var/run/postgresql/.s.PGSQL.5432"]


def test_postgres_empty_host_is_libpqs_default(monkeypatch):
    monkeypatch.setattr(dbms_check, "_ON_WINDOWS", True)
    assert endpoints("postgres", {"connection": {"host": ""}}) == [("localhost", 5432)]
    monkeypatch.setattr(dbms_check, "_ON_WINDOWS", False)
    assert endpoints("postgres", {"connection": {"host": ""}}) == [
        "/var/run/postgresql/.s.PGSQL.5432",
        "/tmp/.s.PGSQL.5432",
    ]


# -- consistency with the drivers (spec §5.1, §6.4) ----------------------------

VALID_MONGODB = [
    ("mongodb://127.0.0.1:27017", [("127.0.0.1", 27017)]),
    ("mongodb://u:p@db.example:27018/shop?authSource=admin", [("db.example", 27018)]),
    ("mongodb://a:1,b:2/?replicaSet=rs", [("a", 1), ("b", 2)]),
    ("mongodb://[::1]:27017", [("::1", 27017)]),
    ("mongodb://%2Ftmp%2Fmongodb-27017.sock", ["/tmp/mongodb-27017.sock"]),
    ("mongodb://h/?tls=true&directConnection=true", [("h", 27017)]),
    ("mongodb+srv://cluster0.example.net/shop", [("shard-0.example.net", 27017)]),
]
INVALID_MONGODB = [
    "mongodb://",
    "http://h",
    "mongodb://h:notaport",
    "mongodb://h:99999",
    "mongodb+srv://h:27017/db",
    "mongodb+srv://a,b/db",
]
VALID_NEO4J = [
    ("bolt://127.0.0.1:7687", [("127.0.0.1", 7687)]),
    ("bolt+s://h", [("h", 7687)]),
    ("bolt+ssc://h:7688", [("h", 7688)]),
    ("neo4j://h?policy=eu", [("h", 7687)]),
    ("neo4j+s://h:7690", [("h", 7690)]),
    ("neo4j+ssc://[::1]", [("::1", 7687)]),
    ("bolt://", [("localhost", 7687)]),
    ("bolt://h:0", [("h", 7687)]),  # the driver's Address.parse turns port 0 into the default
    ("bolt://h:http", [("h", "http")]),  # a service name, resolved by getaddrinfo
]
INVALID_NEO4J = ["bolt+routing://h", "http://h", "bolt://u:p@h"]


def _mongodb_driver_accepts(uri):
    try:
        MongoClient(uri, connect=False).close()
    except Exception:
        return False
    return True


def _neo4j_driver_accepts(uri):
    try:
        GraphDatabase.driver(uri, auth=("u", "p")).close()
    except Exception:
        return False
    return True


@pytest.fixture()
def fake_srv(monkeypatch):
    """No DNS in tests: the SRV record of any +srv URI names one shard."""
    monkeypatch.setattr(dbms_check, "_resolve_srv", lambda uri: [("shard-0.example.net", 27017)])


@pytest.mark.parametrize("uri, expected", VALID_MONGODB)
def test_a_mongodb_uri_the_driver_accepts_is_never_invalid(uri, expected, fake_srv):
    assert _mongodb_driver_accepts(uri)
    assert sorted(_mongo(uri), key=str) == sorted(expected, key=str)


@pytest.mark.parametrize("uri", INVALID_MONGODB)
def test_a_mongodb_uri_the_driver_rejects_is_invalid(uri, fake_srv):
    assert not _mongodb_driver_accepts(uri)
    with pytest.raises(InvalidConnectionError):
        _mongo(uri)


@pytest.mark.parametrize("uri, expected", VALID_NEO4J)
def test_a_neo4j_uri_the_driver_accepts_is_never_invalid(uri, expected):
    assert _neo4j_driver_accepts(uri)
    assert _neo4j(uri) == expected


@pytest.mark.parametrize("uri", INVALID_NEO4J)
def test_a_neo4j_uri_the_driver_rejects_is_invalid(uri):
    assert not _neo4j_driver_accepts(uri)
    with pytest.raises(InvalidConnectionError):
        _neo4j(uri)


@pytest.mark.parametrize("uri", ["bolt://h:notaservice", "neo4j://h:99999"])
def test_a_neo4j_port_no_connection_could_use_is_invalid(uri):
    # The driver accepts these at construction and fails only when it
    # connects; such a port can never work, so no working URI is rejected.
    assert _neo4j_driver_accepts(uri)
    with pytest.raises(InvalidConnectionError):
        _neo4j(uri)


def test_a_srv_uri_that_does_not_resolve_is_invalid(monkeypatch):
    def no_such_name(uri):
        raise ConfigurationError("The DNS query name does not exist: _mongodb._tcp.nowhere.invalid.")

    monkeypatch.setattr(dbms_check, "_resolve_srv", no_such_name)
    with pytest.raises(InvalidConnectionError, match="DNS query name does not exist"):
        _mongo("mongodb+srv://nowhere.invalid/db")


# -- presentation -------------------------------------------------------------


def test_format_endpoint():
    assert format_endpoint(("127.0.0.1", 5432)) == "127.0.0.1:5432"
    assert format_endpoint(("::1", 27017)) == "[::1]:27017"
    assert format_endpoint("/tmp/mongodb-27017.sock") == "/tmp/mongodb-27017.sock"


# -- probe --------------------------------------------------------------------


def test_probe_is_true_for_a_listening_socket():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    try:
        assert probe(server.getsockname(), timeout=1.0) is True
    finally:
        server.close()


def test_probe_is_false_for_a_closed_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    assert probe(("127.0.0.1", port), timeout=0.5) is False


def test_probe_is_false_for_an_out_of_range_port():
    assert probe(("127.0.0.1", 70000), timeout=0.5) is False


def test_probe_is_false_for_a_missing_unix_socket(tmp_path):
    assert probe(str(tmp_path / "none.sock"), timeout=0.5) is False


# -- check_dbms ---------------------------------------------------------------

ALL = ["postgres", "mongodb", "cassandra", "redis", "neo4j"]


def _no_login(dbms, entry, timeout):
    """Every login succeeds: the check's TCP phase alone decides."""


def _cfg():
    return {
        "version": 1,
        "postgres": {"connection": {"host": "127.0.0.1", "port": 5432},
                     "start": {"command": "net start postgresql-x64-16"}},
        "mongodb": {"connection": {"uri": "mongodb://127.0.0.1:27017", "database": "d"},
                    "start": {"compose": {"file": "../docker-compose.yml", "service": "mongodb"}}},
        "cassandra": {"connection": {"hosts": ["10.0.0.1", "10.0.0.2"], "keyspace": "k"},
                      "start": {"compose": {"file": "../docker-compose.yml", "service": "cassandra"}}},
        "redis": {"connection": {}},
        "neo4j": {"connection": {"uri": "http://h", "user": "u", "password": "p"},
                  "start": {"command": "net start neo4j"}},
    }


def test_check_reports_each_state_and_what_to_do(tmp_path):
    path = tmp_path / "cfg" / "dbms_config.json"
    answering = {("127.0.0.1", 5432), ("10.0.0.2", 9042)}
    report = check_dbms(ALL, _cfg(), path, probe_fn=lambda ep: ep in answering, login_fn=_no_login)

    assert {s.dbms: s.state for s in report.statuses} == {
        "postgres": UP, "mongodb": DOWN, "cassandra": UP, "redis": DOWN, "neo4j": INVALID,
    }
    assert [s.dbms for s in report.statuses] == ALL
    assert not report.ok
    compose = (tmp_path / "docker-compose.yml").resolve()
    assert report.starts == (
        'docker compose -f "{0}" up -d --wait mongodb'.format(compose),
        'redis: start the DBMS service, or declare "start" for it in dbms_config.json',
    )
    assert len(report.fixes) == 1
    assert report.fixes[0].startswith("neo4j: invalid connection (")
    assert report.fixes[0].endswith('Fix "connection" for it in dbms_config.json')
    # The only command-type start (neo4j) belongs to an INVALID DBMS, not a DOWN one.
    assert report.service_commands is False


def test_compose_services_of_one_file_share_one_command(tmp_path):
    path = tmp_path / "cfg" / "dbms_config.json"
    report = check_dbms(["postgres", "mongodb", "cassandra"], _cfg(), path, probe_fn=lambda ep: False, login_fn=_no_login)
    compose = (tmp_path / "docker-compose.yml").resolve()
    assert report.starts == (
        "net start postgresql-x64-16",
        'docker compose -f "{0}" up -d --wait mongodb cassandra'.format(compose),
    )
    assert report.service_commands is True


def test_hints_name_the_dbms_config_actually_used(tmp_path):
    path = tmp_path / "dbms_config_windows.json"
    report = check_dbms(["redis", "neo4j"], _cfg(), path, probe_fn=lambda ep: False, login_fn=_no_login)
    assert report.starts[0].endswith("in dbms_config_windows.json")
    assert report.fixes[0].endswith("in dbms_config_windows.json")


def test_all_up_is_ok_and_has_nothing_to_say(tmp_path):
    report = check_dbms(["postgres", "redis"], _cfg(), tmp_path / "d.json", probe_fn=lambda ep: True, login_fn=_no_login)
    assert report.ok
    assert report.not_ready == []
    assert report.starts == () and report.fixes == ()


def test_an_invalid_connection_is_never_probed(tmp_path):
    seen = []
    report = check_dbms(["neo4j"], _cfg(), tmp_path / "d.json",
                        probe_fn=lambda ep: seen.append(ep) or True, login_fn=_no_login)
    assert seen == []
    assert report.statuses[0].state == INVALID
    assert report.statuses[0].endpoints == ()
    assert not report.ok


def test_probes_run_in_parallel(tmp_path):
    def slow(endpoint):
        time.sleep(0.5)
        return True

    start = time.monotonic()
    # postgres 1 + cassandra 2 + redis 1 = four endpoints of 0.5 s each
    check_dbms(["postgres", "cassandra", "redis"], _cfg(), tmp_path / "d.json", probe_fn=slow, login_fn=_no_login)
    assert time.monotonic() - start < 1.5


def test_not_ready_message_lists_each_dbms_and_state(tmp_path):
    report = check_dbms(ALL, _cfg(), tmp_path / "d.json", probe_fn=lambda ep: False, login_fn=_no_login)
    message = not_ready_message(report)
    assert message.startswith("DBMS not ready: postgres (down), mongodb (down), cassandra (down),")
    assert "neo4j (invalid)" in message


# --- login phase (project 6) ---


def test_a_dbms_that_answers_tcp_and_accepts_the_login_is_up(tmp_path):
    seen = []
    report = check_dbms(["postgres", "redis"], _cfg(), tmp_path / "d.json",
                        probe_fn=lambda ep: True,
                        login_fn=lambda d, e, t: seen.append((d, e, t)))
    assert report.ok and [s.state for s in report.statuses] == [UP, UP]
    assert sorted(d for d, _, _ in seen) == ["postgres", "redis"]
    assert all(t == dbms_check.LOGIN_TIMEOUT for _, _, t in seen)
    assert dict((d, e) for d, e, _ in seen)["postgres"] == _cfg()["postgres"]


def _wrapped(message, cause):
    try:
        raise ImportExecutionError(message) from cause
    except ImportExecutionError as exc:
        return exc


def _login_errors():
    import psycopg2
    from cassandra import AuthenticationFailed
    from neo4j.exceptions import AuthError, Neo4jError, ServiceUnavailable
    from pymongo.errors import OperationFailure, ServerSelectionTimeoutError
    from redis.exceptions import AuthenticationError, BusyLoadingError
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import ResponseError
    import os
    os.environ["CASS_DRIVER_NO_EXTENSIONS"] = "1"
    from cassandra.cluster import NoHostAvailable

    return [
        ("postgres", psycopg2.OperationalError(
            'connection to server failed: FATAL:  password authentication failed for user "postgres"'),
         REFUSED),
        ("postgres", psycopg2.OperationalError('FATAL:  database "x" does not exist'), REFUSED),
        ("postgres", psycopg2.OperationalError("FATAL:  the database system is starting up"), STARTING),
        ("postgres", psycopg2.OperationalError("server closed the connection unexpectedly"), STARTING),
        ("mongodb", _wrapped("MongoDB connection failed: auth",
                             OperationFailure("Authentication failed.", code=18)), REFUSED),
        ("mongodb", _wrapped("MongoDB connection failed: timeout",
                             ServerSelectionTimeoutError("timed out")), STARTING),
        ("redis", AuthenticationError("invalid password"), REFUSED),
        ("redis", ResponseError("DB index is out of range"), REFUSED),
        ("redis", RedisConnectionError("reset"), STARTING),
        ("redis", BusyLoadingError("loading"), STARTING),
        ("cassandra", NoHostAvailable("x", {"127.0.0.1:9042": AuthenticationFailed("bad")}), REFUSED),
        ("cassandra", NoHostAvailable("x", {"127.0.0.1:9042": OSError("reset")}), STARTING),
        ("neo4j", AuthError("The client is unauthorized"), REFUSED),
        ("neo4j", Neo4jError._hydrate_neo4j(code="Neo.ClientError.Database.DatabaseNotFound",
                                             message="Database does not exist"), REFUSED),
        ("neo4j", ServiceUnavailable("x"), STARTING),
        ("cassandra", ImportExecutionError("Cassandra connection.request_timeout must be ..."), INVALID),
        ("cassandra", _wrapped("Cassandra driver could not be loaded", ImportError("no")), INVALID),
    ]


def test_login_failures_are_classified():
    for dbms, exc, expected in _login_errors():
        assert classify_login_error(dbms, exc) == expected, (dbms, repr(exc))


def test_check_reports_refused_and_starting_with_their_hints(tmp_path):
    from redis.exceptions import AuthenticationError

    def login_fn(dbms, entry, timeout):
        if dbms == "redis":
            raise AuthenticationError("invalid password")
        if dbms == "cassandra":
            raise OSError("connection reset")

    path = tmp_path / "dbms_config.json"
    report = check_dbms(["postgres", "cassandra", "redis"], _cfg(), path,
                        probe_fn=lambda ep: True, login_fn=login_fn)
    assert {s.dbms: s.state for s in report.statuses} == {
        "postgres": UP, "cassandra": STARTING, "redis": REFUSED}
    assert report.fixes == (
        'redis: login refused (invalid password). Fix "connection" for it in dbms_config.json',)
    assert len(report.waits) == 1
    assert report.waits[0].startswith("cassandra: accepts connections but is not ready yet (")
    assert report.waits[0].endswith("check that the port belongs to cassandra.")
    assert report.starts == () and not report.ok
    assert "cassandra (starting)" in not_ready_message(report)
    assert "redis (refused)" in not_ready_message(report)


def test_a_login_that_is_invalid_is_listed_with_the_invalid_fixes_first(tmp_path):
    from redis.exceptions import AuthenticationError

    def login_fn(dbms, entry, timeout):
        if dbms == "redis":
            raise AuthenticationError("invalid password")
        if dbms == "cassandra":
            raise ImportExecutionError("Cassandra connection.request_timeout must be positive")

    report = check_dbms(["redis", "cassandra", "neo4j"], _cfg(), tmp_path / "d.json",
                        probe_fn=lambda ep: True, login_fn=login_fn)
    assert [f.split(":")[0] for f in report.fixes] == ["cassandra", "neo4j", "redis"]
    assert report.fixes[0].startswith("cassandra: invalid connection (Cassandra connection")


def test_login_is_not_tried_on_a_dbms_that_is_down(tmp_path):
    seen = []
    report = check_dbms(["postgres", "redis"], _cfg(), tmp_path / "d.json",
                        probe_fn=lambda ep: ep[1] == 5432,
                        login_fn=lambda d, e, t: seen.append(d))
    assert seen == ["postgres"]
    assert {s.dbms: s.state for s in report.statuses} == {"postgres": UP, "redis": DOWN}


def test_a_login_that_hangs_counts_as_starting_within_the_timeout(tmp_path):
    def hang(dbms, entry, timeout):
        time.sleep(3)

    start = time.perf_counter()
    report = check_dbms(["redis"], _cfg(), tmp_path / "d.json", probe_fn=lambda ep: True,
                        login_fn=hang, login_timeout=0.2)
    assert time.perf_counter() - start < 2.9
    assert report.statuses[0].state == STARTING
    assert "no answer within 0.2 s" in report.statuses[0].error


def test_a_hung_login_leaves_only_daemon_threads(tmp_path):
    """A login that never answers must not keep the process alive at exit."""
    import threading

    release = threading.Event()

    def hang(dbms, entry, timeout):
        release.wait(30)

    try:
        start = time.perf_counter()
        report = check_dbms(["redis"], _cfg(), tmp_path / "d.json", probe_fn=lambda ep: True,
                            login_fn=hang, login_timeout=0.2)
        assert time.perf_counter() - start < 3
        assert report.statuses[0].state == STARTING
        hung = [t for t in threading.enumerate() if t.is_alive() and t.name.startswith("dbms-login-")]
        assert [t.name for t in hung] == ["dbms-login-redis"]
        assert all(t.daemon for t in hung)
    finally:
        release.set()


def test_each_status_carries_its_seconds(tmp_path):
    def slow(dbms, entry, timeout):
        time.sleep(0.05)

    report = check_dbms(["postgres", "redis"], _cfg(), tmp_path / "d.json",
                        probe_fn=lambda ep: True, login_fn=slow)
    assert all(s.seconds >= 0.05 for s in report.statuses)


def test_logins_run_in_parallel(tmp_path):
    def slow(dbms, entry, timeout):
        time.sleep(0.5)

    start = time.monotonic()
    check_dbms(["postgres", "redis", "neo4j"], {**_cfg(), "neo4j": {"connection": {}}},
               tmp_path / "d.json", probe_fn=lambda ep: True, login_fn=slow)
    assert time.monotonic() - start < 1.3


class _Recorder:
    def __init__(self):
        self.kwargs = {}
        self.closed = False
        self.ran = []

    def close(self):
        self.closed = True


def test_login_passes_the_timeout_to_the_helpers(monkeypatch):
    from polyglotimportcsv.importers import neo4j_importer, postgres_importer, redis_importer
    from polyglotimportcsv.sinks import mongo_sink

    seen = {}

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql):
            seen.setdefault("sql", []).append(sql)

    class _PgConn(_Recorder):
        def cursor(self):
            return _Cursor()

    def pg(conn, timeout=None):
        seen["postgres"] = timeout
        return _PgConn()

    class _Redis(_Recorder):
        def ping(self):
            seen.setdefault("ping", 0)

    def rd(conn, timeout=None):
        seen["redis"] = timeout
        return _Redis()

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def run(self, q):
            seen["cypher"] = q
            return self

        def consume(self):
            pass

    class _Driver(_Recorder):
        def session(self, database=None):
            seen["database"] = database
            return _Session()

    def nj(conn, timeout=None):
        seen["neo4j"] = timeout
        return _Driver()

    class _Client:
        def __init__(self, uri, **kwargs):
            seen["mongo"] = kwargs
            self.admin = self

        def command(self, name):
            pass

        def close(self):
            seen["mongo_closed"] = True

    monkeypatch.setattr(postgres_importer, "_connect", pg)
    monkeypatch.setattr(redis_importer, "_default_redis_client", rd)
    monkeypatch.setattr(neo4j_importer, "_default_neo4j_driver", nj)
    monkeypatch.setattr(mongo_sink, "MongoClient", _Client)
    for dbms in ("postgres", "redis", "neo4j", "mongodb"):
        login(dbms, {"connection": {"database": "db1"}}, timeout=3)
    assert seen["postgres"] == seen["redis"] == seen["neo4j"] == 3
    assert seen["sql"] == ["SELECT 1"] and seen["cypher"] == "RETURN 1"
    assert seen["database"] == "db1"
    assert seen["mongo"]["serverSelectionTimeoutMS"] == 3000
    assert seen["mongo"]["connectTimeoutMS"] == 3000
    assert seen["mongo_closed"]


def test_the_helpers_turn_the_timeout_into_driver_settings(monkeypatch):
    from polyglotimportcsv.importers import neo4j_importer, postgres_importer, redis_importer

    seen = {}
    monkeypatch.setattr(postgres_importer.psycopg2, "connect",
                        lambda **kw: seen.setdefault("pg", kw))
    monkeypatch.setattr(redis_importer.redis, "Redis", lambda **kw: seen.setdefault("redis", kw))

    class _Driver:
        def verify_connectivity(self):
            pass

    monkeypatch.setattr(neo4j_importer.GraphDatabase, "driver",
                        lambda uri, **kw: seen.setdefault("neo4j", kw) and _Driver())
    postgres_importer._connect({}, timeout=0.5)
    redis_importer._default_redis_client({}, timeout=3)
    neo4j_importer._default_neo4j_driver({}, timeout=3)
    assert seen["pg"]["connect_timeout"] == 2
    assert seen["redis"]["socket_connect_timeout"] == seen["redis"]["socket_timeout"] == 3
    assert seen["neo4j"]["connection_timeout"] == 3
    seen.clear()
    postgres_importer._connect({})
    redis_importer._default_redis_client({})
    neo4j_importer._default_neo4j_driver({})
    assert "connect_timeout" not in seen["pg"]
    assert "socket_timeout" not in seen["redis"]
    assert "connection_timeout" not in seen["neo4j"]


def test_login_closes_the_connection_even_when_the_statement_fails(monkeypatch):
    from polyglotimportcsv.importers import postgres_importer

    class _Boom:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql):
            raise RuntimeError("statement failed")

    conn = _Recorder()
    conn.cursor = lambda: _Boom()
    monkeypatch.setattr(postgres_importer, "_connect", lambda c, timeout=None: conn)
    with pytest.raises(RuntimeError, match="statement failed"):
        login("postgres", {"connection": {}}, timeout=1)
    assert conn.closed


def test_the_helpers_close_what_they_opened_when_the_connection_fails(monkeypatch):
    """A check that runs often must not leave drivers (and their threads) behind."""
    import os

    from polyglotimportcsv.importers import cassandra_importer, neo4j_importer
    from polyglotimportcsv.sinks import mongo_sink

    closed = []

    class _Driver:
        def verify_connectivity(self):
            raise OSError("refused")

        def close(self):
            closed.append("neo4j")

    monkeypatch.setattr(neo4j_importer.GraphDatabase, "driver", lambda uri, **kw: _Driver())
    with pytest.raises(OSError):
        neo4j_importer._default_neo4j_driver({})

    class _Client:
        def __init__(self, uri, **kw):
            self.admin = self

        def command(self, name):
            raise OSError("refused")

        def close(self):
            closed.append("mongodb")

    monkeypatch.setattr(mongo_sink, "MongoClient", _Client)
    with pytest.raises(ImportExecutionError):
        mongo_sink._connect({})

    os.environ["CASS_DRIVER_NO_EXTENSIONS"] = "1"
    import cassandra.cluster

    class _Cluster:
        def __init__(self, *a, **kw):
            pass

        def connect(self):
            raise OSError("refused")

        def shutdown(self):
            closed.append("cassandra")

    monkeypatch.setattr(cassandra.cluster, "Cluster", _Cluster)
    with pytest.raises(OSError):
        cassandra_importer._default_cassandra_session({})
    assert closed == ["neo4j", "mongodb", "cassandra"]


@pytest.mark.parametrize("message, expected", [
    ('FATAL:  autenticação do tipo senha falhou para o usuário "postgres"', REFUSED),
    ('FATAL:  banco de dados "pic_no_such_db" não existe', REFUSED),
    ('FATAL:  role "ninguem" não existe', REFUSED),
    ('FATAL:  nenhuma entrada no pg_hba.conf para máquina "10.0.0.1"', REFUSED),
    ("FATAL:  o sistema de banco de dados está iniciando", STARTING),
])
def test_postgres_refusals_in_portuguese_are_refused(message, expected):
    """A native PostgreSQL installed with a Brazilian locale answers in Portuguese."""
    import psycopg2

    assert classify_login_error("postgres", psycopg2.OperationalError(message)) == expected


def test_a_cassandra_driver_that_fails_to_load_for_any_reason_is_invalid():
    """The Cassandra helper wraps only its own load and setting errors (never a network
    one: connect errors reach the check unwrapped), and waiting never fixes those."""
    from cassandra import DependencyException

    exc = _wrapped("Cassandra driver could not be loaded: no event loop",
                   DependencyException("Unable to load a default connection class"))
    assert classify_login_error("cassandra", exc) == INVALID
