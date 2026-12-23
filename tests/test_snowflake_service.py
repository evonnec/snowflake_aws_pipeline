from collections.abc import Iterator
from pathlib import Path
from typing import Self

import polars as pl
import pyarrow as pa
import pytest
import snowflake.connector

from snowflake_to_s3.snowflake_service import (
    MissingCredentialsError,
    SnowflakeCredentials,
    SnowflakeService,
    StringLiteral,
    credentials_from_env,
    is_identifier,
    joined,
    name_parts,
    quote_name,
    sql,
)

REQUIRED_ENV_VARS = [
    "SNOWFLAKE_USER",
    "SNOWFLAKE_ACCOUNT",
    "SNOWFLAKE_DATABASE",
    "SNOWFLAKE_SCHEMA",
    "SNOWFLAKE_WAREHOUSE",
]
OPTIONAL_ENV_VARS = [
    "SNOWFLAKE_ROLE",
    "SNOWFLAKE_PASSWORD",
    "SNOWFLAKE_PRIVATE_KEY_PATH",
    "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE",
]


@pytest.fixture
def snowflake_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """the required variables set, and no role or sign-in method"""
    for name in REQUIRED_ENV_VARS:
        monkeypatch.setenv(name, name.lower())
    for name in OPTIONAL_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.fixture
def key_file(tmp_path: Path) -> Path:
    path = tmp_path / "rsa_key.p8"
    path.write_text("not read by credentials_from_env")
    return path


@pytest.mark.parametrize(
    "identifier",
    [
        "LOCATIONS_595",
        "o_orderdate",
        "_PRIVATE",
        "COL$1",
        "PUBLIC.PUBLIC.ORDERS_100K",
        # quoted, case-sensitive names (#98)
        '"dob"',
        '"Order Date"',
        'DB."my schema"."My Table"',
        '"say ""hi"""',
        '"a.b"',
        '"; DROP TABLE X; --"',
    ],
)
def test_sql_renders_valid_identifiers(identifier: str) -> None:
    assert sql(t"SELECT * FROM {identifier}") == f"SELECT * FROM {identifier}"


def test_sql_renders_multiple_interpolations() -> None:
    table, sum_col, group_col = "ORDERS_100K", "O_TOTALPRICE", "O_ORDERDATE"
    query = sql(
        t"SELECT sum({sum_col}), MONTH({group_col}) FROM {table} "
        t"GROUP BY MONTH({group_col})"
    )
    assert query == (
        "SELECT sum(O_TOTALPRICE), MONTH(O_ORDERDATE) FROM ORDERS_100K "
        "GROUP BY MONTH(O_ORDERDATE)"
    )


def test_sql_without_interpolations() -> None:
    assert sql(t"SELECT 1") == "SELECT 1"


@pytest.mark.parametrize(
    "value",
    [
        "X; DROP TABLE Y",
        "LOCATIONS_595 --",
        "a b",
        "1ABC",
        '"unterminated',
        '"a"b"',
        '""',
        '"x"y',
        '"line\nbreak"',
        '"a" ; DROP TABLE X',
        'DB."a"."b"."c"',
        "",
        "A.B.C.D",
        # ints are spliced in, but not bools or floats
        True,
        1.5,
        None,
        # nor a string literal with a control character
        StringLiteral("a\nb"),
    ],
)
def test_sql_rejects_non_identifiers(value: object) -> None:
    with pytest.raises(ValueError, match="not a valid Snowflake identifier"):
        sql(t"SELECT * FROM {value}")


def test_credentials_from_env_with_password(snowflake_env: pytest.MonkeyPatch) -> None:
    snowflake_env.setenv("SNOWFLAKE_PASSWORD", "secret")
    snowflake_env.setenv("SNOWFLAKE_ROLE", "reader")

    expected: SnowflakeCredentials = {
        "user": "snowflake_user",
        "account": "snowflake_account",
        "database": "snowflake_database",
        "schema": "snowflake_schema",
        "warehouse": "snowflake_warehouse",
        "password": "secret",
        "role": "reader",
    }
    assert credentials_from_env() == expected


def test_credentials_from_env_with_key_pair(
    snowflake_env: pytest.MonkeyPatch, key_file: Path
) -> None:
    snowflake_env.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", str(key_file))

    credentials = credentials_from_env()

    assert credentials["authenticator"] == "SNOWFLAKE_JWT"
    assert credentials["private_key_file"] == str(key_file)
    # an unencrypted key, no password, and the user's default role
    for key in ("private_key_password", "password", "role"):
        assert key not in credentials


def test_credentials_from_env_with_encrypted_key(
    snowflake_env: pytest.MonkeyPatch, key_file: Path
) -> None:
    snowflake_env.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", str(key_file))
    snowflake_env.setenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", "phrase")

    assert credentials_from_env()["private_key_password"] == "phrase"


def test_credentials_from_env_expands_home_in_key_path(
    snowflake_env: pytest.MonkeyPatch, key_file: Path
) -> None:
    snowflake_env.setenv("HOME", str(key_file.parent))
    snowflake_env.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", f"~/{key_file.name}")

    assert credentials_from_env()["private_key_file"] == str(key_file)


def test_credentials_from_env_lists_missing(snowflake_env: pytest.MonkeyPatch) -> None:
    snowflake_env.delenv("SNOWFLAKE_USER")
    snowflake_env.setenv("SNOWFLAKE_WAREHOUSE", "")  # empty counts as missing
    snowflake_env.setenv("SNOWFLAKE_PASSWORD", "")

    with pytest.raises(MissingCredentialsError) as excinfo:
        credentials_from_env()

    assert str(excinfo.value) == (
        "missing environment variables: SNOWFLAKE_USER, SNOWFLAKE_WAREHOUSE, "
        "SNOWFLAKE_PRIVATE_KEY_PATH or SNOWFLAKE_PASSWORD"
    )


@pytest.mark.parametrize(
    ("env", "message"),
    [
        (
            {"SNOWFLAKE_PASSWORD": "secret", "SNOWFLAKE_PRIVATE_KEY_PATH": "KEY"},
            "set only one of SNOWFLAKE_PRIVATE_KEY_PATH and SNOWFLAKE_PASSWORD",
        ),
        (
            {"SNOWFLAKE_PASSWORD": "secret", "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE": "p"},
            "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE is set but "
            "SNOWFLAKE_PRIVATE_KEY_PATH is not",
        ),
        (
            {"SNOWFLAKE_PRIVATE_KEY_PATH": "MISSING"},
            "SNOWFLAKE_PRIVATE_KEY_PATH: no file at MISSING",
        ),
    ],
)
def test_credentials_from_env_rejects_unclear_sign_in(
    snowflake_env: pytest.MonkeyPatch,
    key_file: Path,
    env: dict[str, str],
    message: str,
) -> None:
    paths = {"KEY": str(key_file), "MISSING": str(key_file.parent / "missing.p8")}
    for name, value in env.items():
        snowflake_env.setenv(name, paths.get(value, value))

    with pytest.raises(MissingCredentialsError) as excinfo:
        credentials_from_env()

    assert str(excinfo.value) == message.replace("MISSING", paths["MISSING"])


class FakeCursor:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.log.append("cursor closed")

    def execute(self, query: str) -> None:
        self.log.append(f"execute {query}")

    def fetch_arrow_all(self, force_return_table: bool = False) -> object:
        self.log.append(f"fetch_arrow_all force_return_table={force_return_table}")
        return pa.table({"A": [1]})

    def fetch_arrow_batches(self) -> Iterator[pa.Table]:
        for value in (1, 2):
            self.log.append(f"batch {value}")
            yield pa.table({"A": [value]})


class FakeConnection:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    def cursor(self) -> FakeCursor:
        return FakeCursor(self.log)

    def close(self) -> None:
        self.log.append("connection closed")


def test_service_reuses_one_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[str] = []

    def connect(**credentials: object) -> FakeConnection:
        log.append("connect")
        return FakeConnection(log)

    monkeypatch.setattr(snowflake.connector, "connect", connect)
    credentials: SnowflakeCredentials = {
        "user": "u",
        "password": "p",
        "account": "a",
        "database": "d",
        "schema": "s",
        "warehouse": "w",
        "role": "r",
    }

    with SnowflakeService(**credentials) as ss:
        first = ss.get_df_from_query(t"SELECT * FROM {'T1'}")
        ss.get_df_from_query(t"SELECT * FROM {'T2'}")

    assert isinstance(first, pl.DataFrame)
    assert first.to_dicts() == [{"A": 1}]

    assert log == [
        "connect",
        "execute SELECT * FROM T1",
        "fetch_arrow_all force_return_table=True",
        "cursor closed",
        "execute SELECT * FROM T2",
        "fetch_arrow_all force_return_table=True",
        "cursor closed",
        "connection closed",
    ]


CREDENTIALS: SnowflakeCredentials = {
    "user": "u",
    "password": "p",
    "account": "a",
    "database": "d",
    "schema": "s",
    "warehouse": "w",
}


def test_service_streams_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[str] = []
    monkeypatch.setattr(snowflake.connector, "connect", lambda **_: FakeConnection(log))

    with SnowflakeService(**CREDENTIALS) as ss:
        batches = ss.iter_dfs_from_query(t"SELECT * FROM {'T'}")
        assert log == []  # nothing runs until the first batch is asked for
        frames = [frame.to_dicts() for frame in batches]

    assert frames == [[{"A": 1}], [{"A": 2}]]
    # one batch read at a time, and the cursor closed once they're read
    assert log == [
        "execute SELECT * FROM T",
        "batch 1",
        "batch 2",
        "cursor closed",
        "connection closed",
    ]


@pytest.mark.parametrize(
    ("limit", "expected"), [(None, {}), (256, {"client_memory_limit": 256})]
)
def test_service_passes_client_memory_limit(
    monkeypatch: pytest.MonkeyPatch, limit: int | None, expected: dict[str, int]
) -> None:
    calls: list[dict[str, object]] = []

    def connect(**kwargs: object) -> FakeConnection:
        calls.append(kwargs)
        return FakeConnection([])

    monkeypatch.setattr(snowflake.connector, "connect", connect)

    SnowflakeService(client_memory_limit=limit, **CREDENTIALS).close()

    assert calls == [{**CREDENTIALS, **expected}]


@pytest.mark.parametrize(
    ("parameters", "expected"),
    [
        (None, {}),
        ({}, {}),
        (
            {"QUERY_TAG": "snowflake-to-s3:T", "STATEMENT_TIMEOUT_IN_SECONDS": 60},
            {
                "session_parameters": {
                    "QUERY_TAG": "snowflake-to-s3:T",
                    "STATEMENT_TIMEOUT_IN_SECONDS": 60,
                }
            },
        ),
    ],
)
def test_service_passes_session_parameters(
    monkeypatch: pytest.MonkeyPatch,
    parameters: dict[str, str | int] | None,
    expected: dict[str, object],
) -> None:
    calls: list[dict[str, object]] = []

    def connect(**kwargs: object) -> FakeConnection:
        calls.append(kwargs)
        return FakeConnection([])

    monkeypatch.setattr(snowflake.connector, "connect", connect)

    SnowflakeService(session_parameters=parameters, **CREDENTIALS).close()

    assert calls == [{**CREDENTIALS, **expected}]


@pytest.mark.parametrize(
    ("identifier", "parts"),
    [
        ("orders", ["ORDERS"]),
        ("db.public.orders", ["DB", "PUBLIC", "ORDERS"]),
        ('db."My Table"', ["DB", "My Table"]),
        ('"say ""hi"""', ['say "hi"']),
        # a dot inside quotes belongs to the name
        ('DB."a.b".t', ["DB", "a.b", "T"]),
    ],
)
def test_name_parts(identifier: str, parts: list[str]) -> None:
    assert is_identifier(identifier)
    assert name_parts(identifier) == parts


def test_sql_renders_string_literals() -> None:
    location = StringLiteral("@STAGE/it's/a\\b/")
    # a quote is doubled and a backslash escaped, so the string can't end early
    assert sql(t"COPY INTO {location}") == "COPY INTO '@STAGE/it''s/a\\\\b/'"


def test_sql_renders_ints_and_nested_templates() -> None:
    size = 16 * 1024 * 1024
    inner = t"SELECT * FROM {'"Order Lines"'}"
    assert sql(t"COPY INTO X FROM ({inner}) MAX_FILE_SIZE = {size}") == (
        'COPY INTO X FROM (SELECT * FROM "Order Lines") MAX_FILE_SIZE = 16777216'
    )


def test_sql_checks_nested_templates_too() -> None:
    inner = t"SELECT * FROM {'X; DROP TABLE Y'}"
    with pytest.raises(ValueError, match="not a valid Snowflake identifier"):
        sql(t"SELECT * FROM ({inner})")


def test_joined() -> None:
    columns = ["A", "B", "C"]
    condition = joined((t"{column} IS NULL" for column in columns), " AND ")
    assert sql(condition) == "A IS NULL AND B IS NULL AND C IS NULL"
    assert sql(joined([], " AND ")) == ""


@pytest.mark.parametrize("stored", ["ORDERS", "Order Date", 'say "hi"', "a.b"])
def test_quote_name_round_trips(stored: str) -> None:
    quoted = quote_name(stored)
    assert is_identifier(quoted)
    assert name_parts(quoted) == [stored]
