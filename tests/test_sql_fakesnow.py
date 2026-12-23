"""Runs the pipeline's real SQL through fakesnow, which emulates Snowflake by
translating its SQL to DuckDB. Unlike the FakeSnowflakeService in
test_main.py, this executes the queries, so it catches SQL mistakes such as
the ones fixed in #48.

fakesnow is an emulator: a passing run here is strong evidence, not proof, that
Snowflake behaves the same. test_smoke.py runs the same table against real
Snowflake (#64).
"""

import io
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import boto3
import edge_table
import fakesnow
import polars as pl
import pyarrow as pa
import pytest
import snowflake.connector
from fakesnow.cursor import FakeSnowflakeCursor
from moto import mock_aws

from snowflake_to_s3 import cli, transfer
from snowflake_to_s3.snowflake_service import SnowflakeCredentials, SnowflakeService

CREDENTIALS: SnowflakeCredentials = {
    "user": "user",
    "password": "password",
    "account": "account",
    "database": "DB",
    "schema": "PUBLIC",
    "warehouse": "warehouse",
    "role": "role",
}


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
        for statement in edge_table.create_statements("EDGE"):
            cur.execute(statement)
        conn.close()
        yield


@pytest.mark.usefixtures("snowflake_emulator")
@pytest.mark.parametrize("sum_column", ["AREA_KM2", "area_km2"])
def test_monthly_totals(sum_column: str) -> None:
    df = transfer.snowflake_df_read_and_filter("EDGE", "DOB", sum_column, CREDENTIALS)
    totals = dict(zip(df["NAME"].to_list(), df["SUM(AREA_KM2)"].to_list(), strict=True))

    # source MONTH and YEAR columns survive; the total is the last column
    assert df.columns == ["NAME", "MONTH", "YEAR", "DOB", "AREA_KM2", "SUM(AREA_KM2)"]
    assert totals == edge_table.EXPECTED_TOTALS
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
    assert partitions == edge_table.EXPECTED_PARTITIONS
    streamed = pl.read_parquet(tmp_path / result["folder"] / "**/*.parquet")
    one_file = transfer.snowflake_df_read_and_filter(
        "EDGE", "DOB", "AREA_KM2", CREDENTIALS
    )
    # same rows, columns and totals as one-file mode, blank row dropped
    assert result["row_count"] == one_file.height == 8
    assert streamed.sort("NAME").equals(one_file.sort("NAME"))


@pytest.mark.usefixtures("snowflake_emulator")
def test_decimal_totals_are_exact_json_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in CREDENTIALS.items():
        monkeypatch.setenv(f"SNOWFLAKE_{key.upper()}", str(value))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    cur = snowflake.connector.connect(**CREDENTIALS).cursor()
    # NUMBER(12,2) is Snowflake's usual money type; SUM() of it is NUMBER(38,2)
    cur.execute("CREATE TABLE PRICES (DOB DATE, PRICE NUMBER(12,2))")
    cur.execute(
        "INSERT INTO PRICES VALUES ('2023-01-05', 10.10), ('2023-01-20', 0.20), "
        "('2023-02-01', 1.00)"
    )

    with mock_aws():
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket="test-bucket")
        result = cli.run(
            [
                *("--table_name", "PRICES", "--group_column", "DOB"),
                *("--sum_column", "PRICE", "--bucket_name", "test-bucket"),
            ]
        )
        assert "file_name" in result  # one-file mode
        body = s3.get_object(Bucket="test-bucket", Key=result["file_name"])["Body"]
        text = body.read().decode()

    # numbers with their exact digits, not strings such as "10.30" (#91)
    assert text == (
        '[{"DOB":"2023-01-05","PRICE":10.10,"SUM(PRICE)":10.30},'
        '{"DOB":"2023-01-20","PRICE":0.20,"SUM(PRICE)":10.30},'
        '{"DOB":"2023-02-01","PRICE":1.00,"SUM(PRICE)":1.00}]'
    )


@pytest.mark.usefixtures("snowflake_emulator")
@pytest.mark.parametrize(
    ("table", "column", "expected"),
    [
        ("NO_SUCH_TABLE", "DOB", "NO_SUCH_TABLE"),
        ("EDGE", "NO_SUCH_COLUMN", "NO_SUCH_COLUMN"),
    ],
)
@pytest.mark.parametrize("mode", ["file", "partitioned"])
def test_snowflake_errors_end_in_one_line(
    table: str,
    column: str,
    expected: str,
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    for key, value in CREDENTIALS.items():
        monkeypatch.setenv(f"SNOWFLAKE_{key.upper()}", str(value))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

    with pytest.raises(SystemExit) as exc:
        cli.run(
            [
                *("--table_name", table, "--group_column", column),
                *("--sum_column", "AREA_KM2", "--bucket_name", "test-bucket"),
                *("--mode", mode),
            ]
        )

    # the connector's own error, named, as exit status 1 (#93)
    assert isinstance(exc.value.code, str)
    assert exc.value.code.startswith("error: Snowflake: ")
    assert expected in exc.value.code
    assert caplog.records[-1].levelname == "ERROR"


@pytest.mark.usefixtures("snowflake_emulator")
@pytest.mark.parametrize("output_format", ["json", "parquet"])
def test_binary_and_semi_structured_columns(
    output_format: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in CREDENTIALS.items():
        monkeypatch.setenv(f"SNOWFLAKE_{key.upper()}", str(value))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    cur = snowflake.connector.connect(**CREDENTIALS).cursor()
    cur.execute("CREATE TABLE BLOBS (DOB DATE, X FLOAT, B BINARY, V VARIANT)")
    cur.execute(
        "INSERT INTO BLOBS SELECT '2023-01-05', 1.5, TO_BINARY('00FF10', 'HEX'), "
        "PARSE_JSON('{\"a\": [1, 2.5, null]}')"
    )
    cur.execute("INSERT INTO BLOBS SELECT '2023-01-20', 2.0, NULL, NULL")

    with mock_aws():
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket="test-bucket")
        result = cli.run(
            [
                *("--table_name", "BLOBS", "--group_column", "DOB"),
                *("--sum_column", "X", "--bucket_name", "test-bucket"),
                *("--output_format", output_format),
            ]
        )
        assert "file_name" in result  # one-file mode
        body = s3.get_object(Bucket="test-bucket", Key=result["file_name"])["Body"]
        data = body.read()

    if output_format == "json":
        records = json.loads(data)
        # BINARY as hex (#92); VARIANT as the JSON text the connector returns
        assert [r["B"] for r in records] == ["00FF10", None]
        assert json.loads(records[0]["V"]) == {"a": [1, 2.5, None]}
        assert records[1]["V"] is None
    else:
        df = pl.read_parquet(io.BytesIO(data))
        assert df["B"].to_list() == [b"\x00\xff\x10", None]
        assert json.loads(df["V"][0]) == {"a": [1, 2.5, None]}
    assert result["row_count"] == 2


# runs the command in a fresh Python, with fakesnow and moto set up first, so
# stdout and stderr are the real streams rather than pytest's capture
COMMAND_IN_EMULATOR = """
import sys
import boto3
import fakesnow
import snowflake.connector
from fakesnow.cursor import FakeSnowflakeCursor
from moto import mock_aws

import edge_table
from snowflake_to_s3 import cli

FakeSnowflakeCursor.fetch_arrow_all = (
    lambda self, force_return_table=False, force_microsecond_precision=None:
    self._arrow_table
)
with fakesnow.patch(), mock_aws():
    boto3.client("s3").create_bucket(Bucket="test-bucket")
    cur = snowflake.connector.connect(
        user="u", password="p", account="a", database="DB", schema="PUBLIC",
        warehouse="w",
    ).cursor()
    for statement in edge_table.create_statements("EDGE"):
        cur.execute(statement)
    cli.main(sys.argv[1:])
"""


def test_command_writes_the_summary_to_stdout_and_logs_to_stderr() -> None:
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).parent),
        "SNOWFLAKE_USER": "u",
        "SNOWFLAKE_PASSWORD": "p",
        "SNOWFLAKE_ACCOUNT": "a",
        "SNOWFLAKE_DATABASE": "DB",
        "SNOWFLAKE_SCHEMA": "PUBLIC",
        "SNOWFLAKE_WAREHOUSE": "w",
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": "us-east-1",
    }
    for name in ("SNOWFLAKE_PRIVATE_KEY_PATH", "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"):
        env.pop(name, None)

    done = subprocess.run(
        [sys.executable, "-c", COMMAND_IN_EMULATOR]
        + ["--table_name", "EDGE", "--group_column", "DOB"]
        + ["--sum_column", "AREA_KM2", "--bucket_name", "test-bucket"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=120,
    )

    assert done.returncode == 0, done.stderr
    # stdout: the summary and nothing else (#96)
    assert done.stdout.count("\n") == 1
    summary = json.loads(done.stdout)
    assert summary["row_count"] == len(edge_table.EXPECTED_TOTALS)
    assert summary["file_name"].startswith("EDGE_")
    # stderr: the logs
    assert "PROCESSING COMPLETED" in done.stderr
    assert summary["file_name"] in done.stderr


@pytest.mark.usefixtures("snowflake_emulator")
@pytest.mark.parametrize("mode", ["file", "partitioned"])
def test_quoted_names(
    mode: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for key, value in CREDENTIALS.items():
        monkeypatch.setenv(f"SNOWFLAKE_{key.upper()}", str(value))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    cur = snowflake.connector.connect(**CREDENTIALS).cursor()
    # case-sensitive names, as tools that load into Snowflake often create;
    # "Amount" and AMOUNT are different columns
    cur.execute(
        'CREATE TABLE "Order Lines" ("order date" DATE, "Amount" FLOAT, AMOUNT FLOAT)'
    )
    cur.execute(
        """INSERT INTO "Order Lines" VALUES ('2023-01-05', 1.5, 100.0), """
        """('2023-01-20', 2.0, 200.0), ('2023-02-01', 4.0, 400.0)"""
    )

    with mock_aws():
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket="test-bucket")
        result = cli.run(
            [
                *("--table_name", 'DB.PUBLIC."Order Lines"'),
                *("--group_column", '"order date"', "--sum_column", '"Amount"'),
                *("--bucket_name", "test-bucket", "--mode", mode),
            ]
        )
        keys = [o["Key"] for o in s3.list_objects_v2(Bucket="test-bucket")["Contents"]]
        for key in keys:
            if key.endswith((".json", ".parquet")):
                target = tmp_path / key
                target.parent.mkdir(parents=True, exist_ok=True)
                s3.download_file("test-bucket", key, str(target))

    # S3 keys use the name without quotes or spaces
    assert all(key.startswith("DB.PUBLIC.Order_Lines_") for key in keys)
    if mode == "file":
        assert "file_name" in result
        df = pl.read_json(tmp_path / result["file_name"])
    else:
        assert "folder" in result
        df = pl.read_parquet(tmp_path / result["folder"] / "**/*.parquet")
    # the total is over "Amount", not AMOUNT, and named after it (#98)
    assert df.columns == ["order date", "Amount", "AMOUNT", "SUM(Amount)"]
    assert df.sort("Amount")["SUM(Amount)"].to_list() == [3.5, 3.5, 4.0]


def unloaded_rows(table: str, group_col: str, sum_col: str) -> pl.DataFrame:
    """
    the rows unload mode's COPY INTO would write, each with its partition
    folder in __partition__: fakesnow can't run COPY INTO itself (#67)
    """
    with SnowflakeService(**CREDENTIALS) as ss:
        columns = ss.column_names(t"SELECT * FROM {table} LIMIT 0")
        query = transfer.unload_query(table, group_col, sum_col, columns)
        partition = transfer.unload_partition(group_col)
        return ss.get_df_from_query(
            t'SELECT *, {partition} AS "__partition__" FROM ({query})'
        )


@pytest.mark.usefixtures("snowflake_emulator")
def test_unload_query_matches_one_file_mode() -> None:
    unloaded = unloaded_rows("EDGE", "DOB", "AREA_KM2")
    one_file = transfer.snowflake_df_read_and_filter(
        "EDGE", "DOB", "AREA_KM2", CREDENTIALS
    )

    # the same rows and totals, with the fully blank row left out
    assert unloaded.drop("__partition__").sort("NAME").equals(one_file.sort("NAME"))
    # in the folders partitioned mode writes
    assert sorted(set(unloaded["__partition__"])) == edge_table.EXPECTED_PARTITIONS


@pytest.mark.usefixtures("snowflake_emulator")
def test_unload_query_with_quoted_names() -> None:
    cur = snowflake.connector.connect(**CREDENTIALS).cursor()
    cur.execute(
        'CREATE TABLE "Order Lines" ("order date" DATE, "Amount" FLOAT, AMOUNT FLOAT)'
    )
    cur.execute(
        """INSERT INTO "Order Lines" VALUES ('2023-01-05', 1.5, 100.0), """
        """('2023-01-20', 2.0, 200.0), ('2023-12-01', 4.0, 400.0), """
        """(NULL, 8.0, NULL), (NULL, NULL, NULL)"""
    )

    unloaded = unloaded_rows('"Order Lines"', '"order date"', '"Amount"').sort("Amount")

    assert unloaded.columns == [
        *("order date", "Amount", "AMOUNT", "SUM(Amount)", "__partition__")
    ]
    # the blank row is left out; the row with only an amount is kept
    assert unloaded["SUM(Amount)"].to_list() == [3.5, 3.5, 4.0, None]
    assert unloaded["__partition__"].to_list() == [
        "year=2023/month=01",
        "year=2023/month=01",
        "year=2023/month=12",
        "year=__HIVE_DEFAULT_PARTITION__/month=__HIVE_DEFAULT_PARTITION__",
    ]


@pytest.mark.usefixtures("snowflake_emulator")
def test_service_execute_returns_rows_by_upper_case_name() -> None:
    with SnowflakeService(**CREDENTIALS) as ss:
        rows = ss.execute(t"SELECT 1 AS \"rows_unloaded\", 'a' AS FILE_NAME")
    assert rows == [{"ROWS_UNLOADED": 1, "FILE_NAME": "a"}]
