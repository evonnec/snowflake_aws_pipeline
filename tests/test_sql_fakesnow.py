"""Runs the pipeline's real SQL through fakesnow, which emulates Snowflake by
translating its SQL to DuckDB. Unlike the FakeSnowflakeService in
test_main.py, this executes the queries, so it catches SQL mistakes such as
the ones fixed in #48.

fakesnow is an emulator: a passing run here is strong evidence, not proof, that
Snowflake behaves the same. #64 tracks a smoke test against real Snowflake.
"""

import json
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import boto3
import fakesnow
import polars as pl
import pyarrow as pa
import pytest
import snowflake.connector
from fakesnow.cursor import FakeSnowflakeCursor
from moto import mock_aws

from snowflake_to_s3 import cli, transfer
from snowflake_to_s3.snowflake_service import SnowflakeCredentials

CREDENTIALS: SnowflakeCredentials = {
    "user": "user",
    "password": "password",
    "account": "account",
    "database": "DB",
    "schema": "PUBLIC",
    "warehouse": "warehouse",
    "role": "role",
}

# NAME, MONTH, YEAR, DOB, AREA_KM2: a table that broke the old two-query method
ROWS: list[tuple[Any, ...]] = [
    ("jan-a", "x", 1, "2023-01-05 00:00:00", 1.0),
    # not stored in month order, so only ORDER BY groups January together
    ("feb-boundary", "y", 2, "2023-02-01 00:00:00", 10.0),
    ("jan-b", "x", 1, "2023-01-31 23:59:59.999", 2.0),
    ("jan-next-year", "z", 3, "2024-01-15 00:00:00", 100.0),
    ("no-date", "w", 4, None, 5.0),
    ("no-date-2", None, None, None, 7.0),
    ("mar-null-area", "v", 5, "2023-03-03 00:00:00", None),
    ("mar-null-area-2", "v", 6, "2023-03-09 00:00:00", None),
    (None, None, None, None, None),
]


def _literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, str) and value[:2] in ("20", "19") and ":" in value:
        return f"'{value}'::TIMESTAMP_NTZ"
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    return repr(value)


def _fetch_arrow_all(
    self: FakeSnowflakeCursor,
    force_return_table: bool = False,
    force_microsecond_precision: bool | None = None,
) -> pa.Table:
    # fakesnow 0.14 has no fetch_arrow_all; its fetch_pandas_all converts this
    # same Arrow table, so returning it gives polars what pandas would get
    return self._arrow_table


def _fetch_arrow_batches(
    self: FakeSnowflakeCursor, force_microsecond_precision: bool | None = None
) -> Iterator[pa.Table]:
    # fakesnow has no fetch_arrow_batches either: hand out the same table two
    # rows at a time, so months straddle batches as they would in Snowflake
    assert self._arrow_table is not None
    for batch in self._arrow_table.to_batches(max_chunksize=2):
        yield pa.Table.from_batches([batch])


@pytest.fixture
def snowflake_emulator(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    if not hasattr(FakeSnowflakeCursor, "fetch_arrow_all"):
        monkeypatch.setattr(
            FakeSnowflakeCursor, "fetch_arrow_all", _fetch_arrow_all, raising=False
        )
    if not hasattr(FakeSnowflakeCursor, "fetch_arrow_batches"):
        monkeypatch.setattr(
            FakeSnowflakeCursor,
            "fetch_arrow_batches",
            _fetch_arrow_batches,
            raising=False,
        )
    with fakesnow.patch():
        conn = snowflake.connector.connect(**CREDENTIALS)
        cur = conn.cursor()
        cur.execute(
            "CREATE TABLE EDGE (NAME VARCHAR, MONTH VARCHAR, YEAR NUMBER, "
            "DOB TIMESTAMP_NTZ(9), AREA_KM2 FLOAT)"
        )
        values = ", ".join(
            "(" + ", ".join(_literal(v) for v in row) + ")" for row in ROWS
        )
        cur.execute(f"INSERT INTO EDGE VALUES {values}")
        conn.close()
        yield


@pytest.mark.usefixtures("snowflake_emulator")
@pytest.mark.parametrize("sum_column", ["AREA_KM2", "area_km2"])
def test_monthly_totals(sum_column: str) -> None:
    df = transfer.snowflake_df_read_and_filter("EDGE", "DOB", sum_column, CREDENTIALS)
    totals = dict(zip(df["NAME"].to_list(), df["SUM(AREA_KM2)"].to_list(), strict=True))

    # source MONTH and YEAR columns survive; the total is the last column
    assert df.columns == ["NAME", "MONTH", "YEAR", "DOB", "AREA_KM2", "SUM(AREA_KM2)"]
    assert totals == {
        # 23:59:59.999 on 31 January is still January
        "jan-a": 3.0,
        "jan-b": 3.0,
        "feb-boundary": 10.0,
        # same month, different year: its own total
        "jan-next-year": 100.0,
        # rows without a date get no total
        "no-date": None,
        "no-date-2": None,
        # a month whose values are all NULL has a NULL total
        "mar-null-area": None,
        "mar-null-area-2": None,
    }
    # the fully blank row is dropped
    assert None not in totals


@pytest.mark.usefixtures("snowflake_emulator")
def test_main_end_to_end_through_emulator(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in CREDENTIALS.items():
        monkeypatch.setenv(f"SNOWFLAKE_{key.upper()}", str(value))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

    with mock_aws():
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket="test-bucket")
        result = cli.run(
            [
                "--table_name",
                "DB.PUBLIC.EDGE",
                "--group_column",
                "DOB",
                "--sum_column",
                "AREA_KM2",
                "--bucket_name",
                "test-bucket",
            ]
        )
        assert "file_name" in result  # one-file mode
        body = s3.get_object(Bucket="test-bucket", Key=result["file_name"])["Body"]
        records = json.loads(body.read())

    assert result["row_count"] == 8
    first = records[0]
    assert first["NAME"] == "jan-a"
    assert first["DOB"] == "2023-01-05T00:00:00.000"
    assert first["SUM(AREA_KM2)"] == 3.0
    # sanity: the ISO string parses back to the stored value
    assert datetime.fromisoformat(first["DOB"]) == datetime(2023, 1, 5)


@pytest.mark.usefixtures("snowflake_emulator")
def test_partitioned_mode_matches_one_file_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for key, value in CREDENTIALS.items():
        monkeypatch.setenv(f"SNOWFLAKE_{key.upper()}", str(value))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    args = ["--table_name", "EDGE", "--group_column", "DOB", "--sum_column", "AREA_KM2"]

    with mock_aws():
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket="test-bucket")
        result = cli.run(
            [*args, "--bucket_name", "test-bucket", "--mode", "partitioned"]
        )
        assert "folder" in result
        for key in result["files"]:
            target = tmp_path / key
            target.parent.mkdir(parents=True)
            s3.download_file("test-bucket", key, str(target))

    partitions = sorted(
        str(Path(key).parent.relative_to(result["folder"])) for key in result["files"]
    )
    assert partitions == [
        "year=2023/month=01",
        "year=2023/month=02",
        "year=2023/month=03",
        "year=2024/month=01",
        "year=__HIVE_DEFAULT_PARTITION__/month=__HIVE_DEFAULT_PARTITION__",
    ]
    streamed = pl.read_parquet(tmp_path / result["folder"] / "**/*.parquet")
    one_file = transfer.snowflake_df_read_and_filter(
        "EDGE", "DOB", "AREA_KM2", CREDENTIALS
    )
    # same rows, columns and totals as one-file mode, blank row dropped
    assert result["row_count"] == one_file.height == 8
    assert streamed.sort("NAME").equals(one_file.sort("NAME"))
