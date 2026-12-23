import os
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from string.templatelib import Interpolation, Template
from types import TracebackType
from typing import Literal, NotRequired, ReadOnly, Self, TypedDict, Unpack

import polars as pl
import snowflake.connector
from snowflake.connector import DictCursor, SnowflakeConnection

# one part of a Snowflake name: unquoted (stored upper case), or double-quoted
# and case-sensitive, with "" for a quote inside it (#98). Inside the quotes
# nothing but "" can end or escape the name, so it is safe to splice into SQL;
# control characters are refused
_PART = r'(?:[A-Za-z_][A-Za-z0-9_$]*|"(?:[^"\x00-\x1f]|"")+")'
PART = re.compile(_PART)
# a name, optionally qualified as database.schema.object
IDENTIFIER = re.compile(rf"{_PART}(?:\.{_PART}){{0,2}}")
CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f]")


class SnowflakeCredentials(TypedDict):
    user: ReadOnly[str]
    account: ReadOnly[str]
    database: ReadOnly[str]
    schema: ReadOnly[str]
    warehouse: ReadOnly[str]
    # optional: without it, the user's default role applies
    role: NotRequired[ReadOnly[str]]
    # exactly one way to sign in: a password, or a key pair
    password: NotRequired[ReadOnly[str]]
    authenticator: NotRequired[ReadOnly[Literal["SNOWFLAKE_JWT"]]]
    private_key_file: NotRequired[ReadOnly[str]]
    private_key_password: NotRequired[ReadOnly[str]]


class MissingCredentialsError(RuntimeError):
    pass


PASSWORD = "SNOWFLAKE_PASSWORD"
PRIVATE_KEY_PATH = "SNOWFLAKE_PRIVATE_KEY_PATH"
PRIVATE_KEY_PASSPHRASE = "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"


def credentials_from_env() -> SnowflakeCredentials:
    """
    reads Snowflake credentials from SNOWFLAKE_* environment variables.
    Sign-in is by key pair (SNOWFLAKE_PRIVATE_KEY_PATH, plus
    SNOWFLAKE_PRIVATE_KEY_PASSPHRASE if the key is encrypted) or by
    SNOWFLAKE_PASSWORD: exactly one of the two. SNOWFLAKE_ROLE is optional.
    An empty variable counts as unset.
    """
    missing: list[str] = []

    def require(name: str) -> str:
        value = os.getenv(name, "")
        if not value:
            missing.append(name)
        return value

    credentials: SnowflakeCredentials = {
        "user": require("SNOWFLAKE_USER"),
        "account": require("SNOWFLAKE_ACCOUNT"),
        "database": require("SNOWFLAKE_DATABASE"),
        "schema": require("SNOWFLAKE_SCHEMA"),
        "warehouse": require("SNOWFLAKE_WAREHOUSE"),
    }
    password = os.getenv(PASSWORD, "")
    key_path = os.getenv(PRIVATE_KEY_PATH, "")
    passphrase = os.getenv(PRIVATE_KEY_PASSPHRASE, "")
    if not password and not key_path:
        missing.append(f"{PRIVATE_KEY_PATH} or {PASSWORD}")
    if missing:
        raise MissingCredentialsError(
            f"missing environment variables: {', '.join(missing)}"
        )
    if password and key_path:
        raise MissingCredentialsError(
            f"set only one of {PRIVATE_KEY_PATH} and {PASSWORD}"
        )
    if passphrase and not key_path:
        raise MissingCredentialsError(
            f"{PRIVATE_KEY_PASSPHRASE} is set but {PRIVATE_KEY_PATH} is not"
        )

    if key_path:
        key_file = Path(key_path).expanduser()
        if not key_file.is_file():
            raise MissingCredentialsError(f"{PRIVATE_KEY_PATH}: no file at {key_file}")
        credentials = {
            **credentials,
            "authenticator": "SNOWFLAKE_JWT",
            "private_key_file": str(key_file),
        }
        if passphrase:
            credentials = {**credentials, "private_key_password": passphrase}
    else:
        credentials = {**credentials, "password": password}
    if role := os.getenv("SNOWFLAKE_ROLE", ""):
        credentials = {**credentials, "role": role}
    return credentials


def is_identifier(value: str) -> bool:
    """
    a Snowflake name, unquoted (ORDERS) or double-quoted ("Order Lines"),
    optionally qualified as database.schema.object
    """
    return IDENTIFIER.fullmatch(value) is not None


def name_parts(identifier: str) -> list[str]:
    """
    the parts of a valid identifier as Snowflake stores them: unquoted parts
    upper case, quoted parts as written, without their quotes. For example
    db."My Table" -> ["DB", "My Table"]
    """
    return [
        part[1:-1].replace('""', '"') if part.startswith('"') else part.upper()
        for part in PART.findall(identifier)
    ]


def quote_name(stored: str) -> str:
    """
    a name as Snowflake stores it, double-quoted so that it is used exactly:
    Order Date -> "Order Date", and a quote inside it doubled
    """
    return '"' + stored.replace('"', '""') + '"'


@dataclass(frozen=True)
class StringLiteral:
    """a value for sql() to splice in as a single-quoted SQL string"""

    value: str


def joined(templates: Iterable[Template], separator: str) -> Template:
    """the templates one after another, with separator between them"""
    result = Template()
    for index, template in enumerate(templates):
        result = result + Template(separator) + template if index else template
    return result


def sql(query: Template) -> str:
    """
    renders a t-string query, e.g. t"SELECT * FROM {table_name}"
    identifiers (tables, columns) can't be bound as query parameters, so every
    interpolated value must be a Snowflake identifier, a StringLiteral, an int,
    or another such template -- anything else is rejected rather than spliced
    into the SQL
    """
    parts: list[str] = []
    for item in query:
        match item:
            case str() as literal:
                parts.append(literal)
            case Interpolation(value=str() as value) if is_identifier(value):
                parts.append(value)
            case Interpolation(value=Template() as nested):
                parts.append(sql(nested))
            case Interpolation(value=StringLiteral(value=text)) if (
                not CONTROL_CHARACTERS.search(text)
            ):
                # in a Snowflake string, \ starts an escape and '' is a quote
                escaped = text.replace("\\", "\\\\").replace("'", "''")
                parts.append(f"'{escaped}'")
            case Interpolation(value=int() as number) if not isinstance(number, bool):
                parts.append(str(number))
            case Interpolation(value=value, expression=expression):
                raise ValueError(
                    f"{expression}={value!r} is not a valid Snowflake identifier"
                )
    return "".join(parts)


class SnowflakeService:
    """one Snowflake connection for the lifetime of the context manager"""

    def __init__(
        self,
        *,
        client_memory_limit: int | None = None,
        session_parameters: Mapping[str, str | int] | None = None,
        **credentials: Unpack[SnowflakeCredentials],
    ) -> None:
        """
        client_memory_limit: MB the connector may use to read result chunks
        ahead of the caller (the connector's default is 1536)
        session_parameters: Snowflake session parameters for the connection,
        such as STATEMENT_TIMEOUT_IN_SECONDS and QUERY_TAG
        """
        settings: dict[str, object] = {}
        if client_memory_limit is not None:
            settings["client_memory_limit"] = client_memory_limit
        if session_parameters:
            settings["session_parameters"] = dict(session_parameters)
        self.connection: SnowflakeConnection = snowflake.connector.connect(
            **credentials, **settings
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """closes the Snowflake connection"""
        self.connection.close()

    def get_df_from_query(self, query: Template) -> pl.DataFrame:
        """returns a polars DataFrame from the results of query, via Arrow"""
        with self.connection.cursor() as cur:
            cur.execute(sql(query))
            # force_return_table: an empty result is an empty table, not None
            table = cur.fetch_arrow_all(force_return_table=True)
        return pl.DataFrame(table)

    def iter_dfs_from_query(self, query: Template) -> Iterator[pl.DataFrame]:
        """
        yields the results of query as polars DataFrames, one per Arrow batch
        the connector streams, so the whole result is never in memory at once.
        Use it inside the context manager: the connection must stay open
        while the batches are read
        """
        with self.connection.cursor() as cur:
            cur.execute(sql(query))
            for table in cur.fetch_arrow_batches():
                yield pl.DataFrame(table)

    def column_names(self, query: Template) -> list[str]:
        """
        the names of query's result columns, as Snowflake stores them. For a
        table, query can be SELECT * FROM <table> LIMIT 0, which reads no rows
        """
        with self.connection.cursor() as cur:
            cur.execute(sql(query))
            return [column.name for column in cur.description or []]

    def execute(self, query: Template) -> list[dict[str, object]]:
        """
        runs a statement, such as COPY INTO, and returns its result rows, each
        keyed by column name in upper case
        """
        with self.connection.cursor(DictCursor) as cur:
            cur.execute(sql(query))
            return [
                {str(name).upper(): value for name, value in row.items()}
                for row in cur.fetchall()
            ]
