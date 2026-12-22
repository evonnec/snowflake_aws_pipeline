import os
import re
from string.templatelib import Interpolation, Template
from types import TracebackType
from typing import ReadOnly, Self, TypedDict, Unpack

import pandas as pd
import snowflake.connector
from snowflake.connector import SnowflakeConnection

# unquoted Snowflake identifier, optionally qualified as database.schema.object
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*(\.[A-Za-z_][A-Za-z0-9_$]*){0,2}")


class SnowflakeCredentials(TypedDict):
    user: ReadOnly[str]
    password: ReadOnly[str]
    account: ReadOnly[str]
    database: ReadOnly[str]
    schema: ReadOnly[str]
    warehouse: ReadOnly[str]
    role: ReadOnly[str]


class MissingCredentialsError(RuntimeError):
    pass


def credentials_from_env() -> SnowflakeCredentials:
    """reads Snowflake credentials from SNOWFLAKE_* environment variables"""
    missing: list[str] = []

    def require(name: str) -> str:
        value = os.getenv(name, "")
        if not value:
            missing.append(name)
        return value

    credentials: SnowflakeCredentials = {
        "user": require("SNOWFLAKE_USER"),
        "password": require("SNOWFLAKE_PASSWORD"),
        "account": require("SNOWFLAKE_ACCOUNT"),
        "database": require("SNOWFLAKE_DATABASE"),
        "schema": require("SNOWFLAKE_SCHEMA"),
        "warehouse": require("SNOWFLAKE_WAREHOUSE"),
        "role": require("SNOWFLAKE_ROLE"),
    }
    if missing:
        raise MissingCredentialsError(
            f"missing environment variables: {', '.join(missing)}"
        )
    return credentials


def sql(query: Template) -> str:
    """
    renders a t-string query, e.g. t"SELECT * FROM {table_name}"
    identifiers (tables, columns) can't be bound as query parameters, so every
    interpolated value must be a plain Snowflake identifier -- anything else
    is rejected rather than spliced into the SQL
    """
    parts: list[str] = []
    for item in query:
        match item:
            case str() as literal:
                parts.append(literal)
            case Interpolation(value=str() as value) if IDENTIFIER.fullmatch(value):
                parts.append(value)
            case Interpolation(value=value, expression=expression):
                raise ValueError(
                    f"{expression}={value!r} is not a valid Snowflake identifier"
                )
    return "".join(parts)


class SnowflakeService:
    """one Snowflake connection for the lifetime of the context manager"""

    def __init__(self, **credentials: Unpack[SnowflakeCredentials]) -> None:
        self.connection: SnowflakeConnection = snowflake.connector.connect(
            **credentials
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

    def get_df_from_query(self, query: Template) -> pd.DataFrame:
        """returns pandas dataframe from results of query"""
        with self.connection.cursor() as cur:
            cur.execute(sql(query))
            return cur.fetch_pandas_all()
