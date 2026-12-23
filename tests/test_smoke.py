"""Runs the pipeline against real Snowflake and S3 (#64).

Opt-in: these tests carry the smoke marker, which the normal run deselects.
Run them with `pytest -m smoke` and the settings in docs/smoke-test.md. Without
those settings they skip, or fail when SMOKE_REQUIRED is set, as it is in the
Smoke workflow, so a misconfigured run can't pass.

A run creates two transient tables with a unique suffix in SNOWFLAKE_SCHEMA,
uploads under smoke/<run id>/ in SMOKE_BUCKET, and removes both afterwards.
With SMOKE_STAGE, a stage on s3://<SMOKE_BUCKET>/smoke/, it also checks
unload mode, which writes under the same folder.
"""

import io
import json
import os
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

import boto3
import edge_table
import polars as pl
import pytest

from snowflake_to_s3 import cli, transfer
from snowflake_to_s3.snowflake_service import (
    MissingCredentialsError,
    SnowflakeCredentials,
    SnowflakeService,
    credentials_from_env,
)

if TYPE_CHECKING:
    from mypy_boto3_s3.type_defs import ObjectIdentifierTypeDef

pytestmark = pytest.mark.smoke

# the random tail of a UUIDv7, so parallel runs don't share tables or keys
RUN_ID = uuid.uuid7().hex[-12:].upper()

# enough rows that the connector returns several result chunks, and that each
# month (about 21,600 rows, 1.6 MB in memory) is split by --part_size_mb 1
BIG_ROWS = 1_000_000
BIG_TABLE = """
CREATE TRANSIENT TABLE {table} AS
SELECT
    SEQ8() AS ID,
    DATEADD('minute', 2 * SEQ8(), '2015-01-01'::TIMESTAMP_NTZ) AS CREATED_AT,
    UNIFORM(1, 1000, RANDOM(42))::FLOAT AS AMOUNT,
    RANDSTR(40, RANDOM(7)) AS PADDING
FROM TABLE(GENERATOR(ROWCOUNT => {rows}))
"""


def unavailable(reason: str) -> NoReturn:
    if os.getenv("SMOKE_REQUIRED"):
        pytest.fail(f"smoke test settings: {reason}")
    pytest.skip(reason)


@pytest.fixture(scope="module")
def credentials() -> SnowflakeCredentials:
    try:
        return credentials_from_env()
    except MissingCredentialsError as e:
        unavailable(str(e))


@pytest.fixture(scope="module")
def bucket() -> str:
    # its own variable rather than AWS_STORAGE_BUCKET_NAME, so a .env that
    # names a real destination isn't written to by a test
    name = os.getenv("SMOKE_BUCKET")
    if not name:
        unavailable("SMOKE_BUCKET is not set")
    return name


@pytest.fixture(scope="module")
def prefix(bucket: str) -> Iterator[str]:
    """the run's folder in the bucket; emptied afterwards"""
    run_prefix = f"smoke/{RUN_ID}/"
    yield run_prefix
    s3 = boto3.client("s3")
    pages = s3.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=run_prefix
    )
    for page in pages:
        keys: list[ObjectIdentifierTypeDef] = [
            {"Key": item["Key"]} for item in page.get("Contents", [])
        ]
        if keys:
            s3.delete_objects(Bucket=bucket, Delete={"Objects": keys})


@pytest.fixture(scope="module")
def tables(credentials: SnowflakeCredentials) -> Iterator[dict[str, str]]:
    """the edge-case table and a generated large one; dropped afterwards"""
    names = {"edge": f"SMOKE_EDGE_{RUN_ID}", "big": f"SMOKE_BIG_{RUN_ID}"}
    with SnowflakeService(**credentials) as ss, ss.connection.cursor() as cur:
        try:
            for statement in edge_table.create_statements(
                names["edge"], transient=True
            ):
                cur.execute(statement)
            cur.execute(BIG_TABLE.format(table=names["big"], rows=BIG_ROWS))
            yield names
        finally:
            for name in names.values():
                cur.execute(f"DROP TABLE IF EXISTS {name}")


def download(bucket: str, keys: list[str], to: Path) -> None:
    s3 = boto3.client("s3")

    def fetch(key: str) -> None:
        target = to / key
        target.parent.mkdir(parents=True, exist_ok=True)
        s3.download_file(bucket, key, str(target))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(fetch, keys))


def edge_args(table: str, bucket: str, prefix: str) -> list[str]:
    return [
        *("--table_name", table, "--group_column", "DOB"),
        *("--sum_column", "AREA_KM2", "--bucket_name", bucket, "--key_prefix", prefix),
    ]


@pytest.mark.parametrize("output_format", ["json", "parquet"])
def test_one_file_mode(
    output_format: transfer.OutputFormat,
    tables: dict[str, str],
    bucket: str,
    prefix: str,
) -> None:
    result = cli.run(
        [*edge_args(tables["edge"], bucket, prefix), "--output_format", output_format]
    )

    assert "file_name" in result  # one-file mode
    assert result["file_name"].startswith(prefix)
    assert result["row_count"] == len(edge_table.EXPECTED_TOTALS)
    s3 = boto3.client("s3")
    obj = s3.get_object(Bucket=bucket, Key=result["file_name"])
    assert obj["ContentType"] == transfer.CONTENT_TYPES[output_format]
    body = obj["Body"].read()
    if output_format == "json":
        records = json.loads(body)
        columns = list(records[0])
        totals = {r["NAME"]: r["SUM(AREA_KM2)"] for r in records}
        by_name = {r["NAME"]: r for r in records}
        # Snowflake's TIMESTAMP_NTZ(9) comes out as ISO 8601, to the millisecond
        assert by_name["jan-b"]["DOB"] == "2023-01-31T23:59:59.999"
        assert by_name["no-date"]["DOB"] is None
    else:
        df = pl.read_parquet(io.BytesIO(body))
        columns = df.columns
        totals = dict(zip(df["NAME"], df["SUM(AREA_KM2)"], strict=True))
        assert isinstance(df.schema["DOB"], pl.Datetime)
        assert df.schema["AREA_KM2"] == pl.Float64
    assert columns == ["NAME", "MONTH", "YEAR", "DOB", "AREA_KM2", "SUM(AREA_KM2)"]
    assert totals == edge_table.EXPECTED_TOTALS


def test_partitioned_mode_matches_one_file_mode(
    tables: dict[str, str],
    bucket: str,
    prefix: str,
    credentials: SnowflakeCredentials,
    tmp_path: Path,
) -> None:
    result = cli.run(
        [*edge_args(tables["edge"], bucket, prefix), "--mode", "partitioned"]
    )

    assert "folder" in result  # partitioned mode
    download(bucket, result["files"], tmp_path)
    partitions = sorted(
        str(Path(key).parent.relative_to(result["folder"])) for key in result["files"]
    )
    assert partitions == edge_table.EXPECTED_PARTITIONS
    # written last, once every part is up
    boto3.client("s3").head_object(Bucket=bucket, Key=f"{result['folder']}_SUCCESS")
    streamed = pl.read_parquet(tmp_path / result["folder"] / "**/*.parquet")
    one_file = transfer.snowflake_df_read_and_filter(
        tables["edge"], "DOB", "AREA_KM2", credentials
    )
    assert result["row_count"] == one_file.height
    assert streamed.sort("NAME").equals(one_file.sort("NAME"))


@pytest.fixture(scope="module")
def stage() -> str:
    """
    an external stage whose URL is s3://<SMOKE_BUCKET>/smoke/, so that unload
    mode's files land under the run's prefix. Optional: without it, the
    unload test is skipped even when SMOKE_REQUIRED is set
    """
    name = os.getenv("SMOKE_STAGE")
    if not name:
        pytest.skip("SMOKE_STAGE is not set; see docs/smoke-test.md")
    return name


def test_unload_mode_matches_one_file_mode(
    tables: dict[str, str],
    bucket: str,
    prefix: str,
    stage: str,
    credentials: SnowflakeCredentials,
    tmp_path: Path,
) -> None:
    # the stage's URL is s3://<bucket>/smoke/, so its folder <run id>/ is the
    # run's prefix in the bucket, and is emptied with it
    stage_root = "smoke/"
    result = cli.run(
        [
            *("--table_name", tables["edge"], "--group_column", "DOB"),
            *("--sum_column", "AREA_KM2", "--mode", "unload", "--stage", stage),
            *("--key_prefix", prefix.removeprefix(stage_root)),
        ]
    )

    assert "stage" in result  # unload mode
    keys = [stage_root + name for name in result["files"]]
    download(bucket, keys, tmp_path)
    folder = stage_root + result["folder"]
    partitions = sorted({str(Path(key).parent.relative_to(folder)) for key in keys})
    assert partitions == edge_table.EXPECTED_PARTITIONS
    # written last, once the rows are
    boto3.client("s3").head_object(Bucket=bucket, Key=f"{folder}_SUCCESS")
    unloaded = pl.read_parquet(tmp_path / folder / "**/*.parquet")
    one_file = transfer.snowflake_df_read_and_filter(
        tables["edge"], "DOB", "AREA_KM2", credentials
    )
    assert result["row_count"] == one_file.height == unloaded.height
    # HEADER = TRUE keeps the names; Snowflake picks its own Parquet types
    assert unloaded.columns == one_file.columns
    totals = dict(zip(unloaded["NAME"], unloaded["SUM(AREA_KM2)"], strict=True))
    assert totals == edge_table.EXPECTED_TOTALS


def test_connector_streams_in_several_batches(
    tables: dict[str, str], credentials: SnowflakeCredentials
) -> None:
    big = tables["big"]
    with SnowflakeService(
        client_memory_limit=transfer.PREFETCH_MB, **credentials
    ) as ss:
        heights = [
            batch.height for batch in ss.iter_dfs_from_query(t"SELECT * FROM {big}")
        ]

    assert sum(heights) == BIG_ROWS
    # fakesnow can't show this: the real connector splits a large result
    assert len(heights) > 1


def test_partitioned_mode_on_a_large_table(
    tables: dict[str, str],
    bucket: str,
    prefix: str,
    credentials: SnowflakeCredentials,
    tmp_path: Path,
) -> None:
    big = tables["big"]
    result = cli.run(
        [
            *("--table_name", big, "--group_column", "CREATED_AT"),
            *("--sum_column", "AMOUNT", "--bucket_name", bucket),
            *("--key_prefix", prefix, "--mode", "partitioned", "--part_size_mb", "1"),
        ]
    )

    assert "folder" in result  # partitioned mode
    assert result["row_count"] == BIG_ROWS
    download(bucket, result["files"], tmp_path)
    streamed = pl.read_parquet(
        tmp_path / result["folder"] / "**/*.parquet", hive_partitioning=True
    )
    actual = (
        streamed.group_by("year", "month")
        .agg(
            rows=pl.len(),
            amount=pl.col("AMOUNT").sum(),
            lowest_total=pl.col("SUM(AMOUNT)").min(),
            highest_total=pl.col("SUM(AMOUNT)").max(),
        )
        .sort("year", "month")
    )
    # every row of a month carries that month's total
    assert actual["lowest_total"].equals(actual["highest_total"])
    assert actual["lowest_total"].equals(actual["amount"], check_names=False)

    # and the totals match Snowflake's own GROUP BY
    with SnowflakeService(**credentials) as ss:
        grouped = ss.get_df_from_query(
            t"SELECT YEAR(CREATED_AT), MONTH(CREATED_AT), COUNT(*), SUM(AMOUNT) "
            t"FROM {big} GROUP BY 1, 2 ORDER BY 1, 2"
        )
    expected = grouped.rename(
        dict(zip(grouped.columns, ["year", "month", "rows", "amount"], strict=True))
    )
    assert actual.select(
        pl.col("year", "month", "rows").cast(pl.Int64), "amount"
    ).equals(
        expected.select(
            pl.col("year", "month", "rows").cast(pl.Int64),
            pl.col("amount").cast(pl.Float64),
        )
    )

    # a month over 1 MB is split into several parts
    folders = [str(Path(key).parent) for key in result["files"]]
    assert max(folders.count(folder) for folder in folders) > 1
