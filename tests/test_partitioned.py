"""--mode partitioned: streaming the table month by month to Parquet parts"""

import io
import json
import os
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from string.templatelib import Template
from typing import Any, Self

import boto3
import polars as pl
import pytest
from boto3.s3.transfer import TransferConfig
from botocore.exceptions import ClientError
from moto import mock_aws
from snowflake.connector.errors import OperationalError

from snowflake_to_s3 import cli, transfer
from snowflake_to_s3.snowflake_service import sql

BUCKET = "test-bucket"
PARQUET = "application/vnd.apache.parquet"


def frame(*rows: tuple[str, int | None, int | None]) -> pl.DataFrame:
    """a batch as read_month_batches yields it: data plus partition keys"""
    names, years, months = zip(*rows, strict=True) if rows else ((), (), ())
    return pl.DataFrame(
        {
            "NAME": list(names),
            transfer._YEAR: list(years),
            transfer._MONTH: list(months),
        },
        schema={"NAME": pl.String, transfer._YEAR: pl.Int64, transfer._MONTH: pl.Int64},
    )


def summary(parts: Iterator[transfer.MonthPart]) -> list[tuple[Any, Any, list[str]]]:
    return [(year, month, rows["NAME"].to_list()) for year, month, rows in parts]


def test_month_parts_regroups_batches_by_month() -> None:
    batches = [
        frame(("a", 2023, 1), ("b", 2023, 1), ("c", 2023, 2)),
        frame(),  # an empty batch is skipped
        frame(("d", 2023, 2), ("e", 2024, 1), ("f", None, None)),
        frame(("g", None, None)),
    ]

    assert summary(transfer.month_parts(batches, 100)) == [
        (2023, 1, ["a", "b"]),
        # a month split across two batches is one part
        (2023, 2, ["c", "d"]),
        (2024, 1, ["e"]),
        # rows with no date come last, as the query orders them
        (None, None, ["f", "g"]),
    ]


def test_month_parts_drops_the_partition_keys() -> None:
    ((_, _, rows),) = transfer.month_parts([frame(("a", 2023, 1))], 100)
    assert rows.columns == ["NAME"]


def test_month_parts_caps_rows_per_part() -> None:
    batches = [
        frame(("a", 2023, 1), ("b", 2023, 1), ("c", 2023, 1)),
        frame(("d", 2023, 1), ("e", 2023, 1), ("f", 2023, 2)),
        frame(("g", 2023, 2), ("h", 2023, 2)),
    ]

    assert summary(transfer.month_parts(batches, rows_per_part=2)) == [
        (2023, 1, ["a", "b"]),
        (2023, 1, ["c", "d"]),
        (2023, 1, ["e"]),
        (2023, 2, ["f", "g"]),
        (2023, 2, ["h"]),
    ]


def test_month_parts_with_an_exact_multiple_makes_no_empty_part() -> None:
    batches = [frame(("a", 2023, 1), ("b", 2023, 1), ("c", 2023, 1), ("d", 2023, 1))]
    assert [len(names) for *_, names in summary(transfer.month_parts(batches, 2))] == [
        2,
        2,
    ]


def test_month_parts_of_nothing() -> None:
    assert list(transfer.month_parts([], 100)) == []
    assert list(transfer.month_parts([frame()], 100)) == []
    assert list(transfer.sized_month_parts([frame()])) == []


def test_sized_month_parts_sets_rows_per_part_from_row_size() -> None:
    # 2 MB of data a row: a 5 MB part holds 2 rows
    blob = "x" * (2 * 1024 * 1024)
    rows = [(blob, 2023, 1)] * 5
    parts = transfer.sized_month_parts([frame(*rows[:3]), frame(*rows[3:])], 5)
    assert [rows.height for *_, rows in parts] == [2, 2, 1]


class FakeService:
    def __init__(self, batches: list[pl.DataFrame]) -> None:
        self.batches = batches
        self.queries: list[str] = []

    def iter_dfs_from_query(self, query: Template) -> Iterator[pl.DataFrame]:
        self.queries.append(sql(query))
        yield from self.batches


def test_read_month_batches_orders_by_month_and_names_columns() -> None:
    window = "IFF(DOB IS NULL, NULL, SUM(AREA_KM2) OVER (...))"
    service = FakeService(
        [
            pl.DataFrame(
                {
                    "NAME": ["a", None],
                    "AREA_KM2": [1.0, None],
                    window: [1.0, None],
                    "YEAR(DOB)": [2023, None],
                    "MONTH(DOB)": [1, None],
                }
            )
        ]
    )

    (batch,) = transfer.read_month_batches(service, "T", "DOB", "area_km2")  # type: ignore[arg-type]

    assert service.queries == [
        "SELECT *, IFF(DOB IS NULL, NULL, SUM(area_km2) OVER "
        "(PARTITION BY DATE_TRUNC('MONTH', DOB))), YEAR(DOB), MONTH(DOB) FROM T "
        "ORDER BY YEAR(DOB) NULLS LAST, MONTH(DOB) NULLS LAST"
    ]
    assert batch.columns == [
        "NAME",
        "AREA_KM2",
        "SUM(AREA_KM2)",
        transfer._YEAR,
        transfer._MONTH,
    ]
    # the fully blank row is dropped
    assert batch["NAME"].to_list() == ["a"]


def test_partition_folder() -> None:
    assert transfer.partition_folder(1998, 6) == "year=1998/month=06"
    assert transfer.partition_folder(None, None) == (
        "year=__HIVE_DEFAULT_PARTITION__/month=__HIVE_DEFAULT_PARTITION__"
    )


@pytest.fixture
def s3_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[list[tuple[str, dict[str, Any]]]]:
    """a moto bucket, and the (operation, params) of every S3 call made"""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    calls: list[tuple[str, dict[str, Any]]] = []

    class CapturingSession(boto3.Session):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)

            def capture(params: dict[str, Any], event_name: str, **_: Any) -> None:
                operation = event_name.rsplit(".", 1)[-1]
                calls.append(
                    (operation, {k: v for k, v in params.items() if k != "Body"})
                )

            self.events.register("provide-client-params.s3.*", capture)

    with mock_aws():
        boto3.client("s3").create_bucket(Bucket=BUCKET)
        monkeypatch.setattr(boto3, "Session", CapturingSession)
        yield calls


def parts_of(
    *months: tuple[int | None, int | None, list[str]],
) -> list[transfer.MonthPart]:
    return [(y, m, pl.DataFrame({"NAME": names})) for y, m, names in months]


def download(folder: str, tmp_path: Path) -> Path:
    """copies the run's folder from the moto bucket to tmp_path"""
    s3 = boto3.client("s3")
    for obj in s3.list_objects_v2(Bucket=BUCKET, Prefix=folder)["Contents"]:
        target = tmp_path / obj["Key"]
        target.parent.mkdir(parents=True, exist_ok=True)
        s3.download_file(BUCKET, obj["Key"], str(target))
    return tmp_path / folder


def test_upload_parts_writes_hive_partitions(
    s3_calls: list[tuple[str, dict[str, Any]]], tmp_path: Path
) -> None:
    parts = parts_of(
        (1998, 1, ["a", "b"]),
        (1998, 1, ["c"]),  # a second part of the same month
        (1998, 12, ["d"]),
        (None, None, ["e"]),
    )

    result = transfer.upload_parts("ORDERS_100K", BUCKET, parts, key_prefix="exports/")

    folder = result["folder"]
    assert folder.startswith("exports/ORDERS_100K_")
    assert folder.endswith(f"_{result['timestamp']}/")
    assert result["row_count"] == 5
    assert result["files"] == [
        f"{folder}year=1998/month=01/part-00000.parquet",
        f"{folder}year=1998/month=01/part-00001.parquet",
        f"{folder}year=1998/month=12/part-00000.parquet",
        f"{folder}year=__HIVE_DEFAULT_PARTITION__/month=__HIVE_DEFAULT_PARTITION__/"
        "part-00000.parquet",
    ]
    # the parts, then the _SUCCESS marker
    puts = [params for operation, params in s3_calls if operation == "PutObject"]
    assert [p["Key"] for p in puts] == [*result["files"], f"{folder}_SUCCESS"]
    assert {p["ContentType"] for p in puts} == {PARQUET}

    # readers that understand Hive partitions get the year and month back
    local = download(folder, tmp_path)
    back = pl.read_parquet(local / "**/*.parquet", hive_partitioning=True).sort("NAME")
    assert back.rows() == [
        ("a", 1998, 1),
        ("b", 1998, 1),
        ("c", 1998, 1),
        ("d", 1998, 12),
        ("e", None, None),
    ]


def test_upload_parts_of_an_empty_table(
    s3_calls: list[tuple[str, dict[str, Any]]],
) -> None:
    result = transfer.upload_parts("T", BUCKET, [])

    assert result["files"] == []
    assert result["row_count"] == 0
    assert [p["Key"] for _, p in s3_calls] == [f"{result['folder']}_SUCCESS"]


def big_part() -> list[transfer.MonthPart]:
    # random text barely compresses: about 10 MB of Parquet, over the threshold
    return [(2023, 1, pl.DataFrame({"BLOB": [os.urandom(10 * 1024 * 1024).hex()]}))]


SMALL_MULTIPART = TransferConfig(
    multipart_threshold=5 * 1024 * 1024, multipart_chunksize=5 * 1024 * 1024
)


def test_upload_parts_uses_multipart_with_the_upload_options(
    s3_calls: list[tuple[str, dict[str, Any]]],
) -> None:
    kms_key = boto3.client("kms").create_key()["KeyMetadata"]["KeyId"]

    result = transfer.upload_parts(
        "T",
        BUCKET,
        big_part(),
        kms_key_id=kms_key,
        bucket_owner="123456789012",
        transfer_config=SMALL_MULTIPART,
    )

    operations = [operation for operation, _ in s3_calls]
    assert operations.count("UploadPart") >= 2
    assert "CompleteMultipartUpload" in operations
    (create,) = [p for op, p in s3_calls if op == "CreateMultipartUpload"]
    assert create["ContentType"] == PARQUET
    assert create["ServerSideEncryption"] == "aws:kms"
    assert create["SSEKMSKeyId"] == kms_key
    # every call checks the bucket owner, parts and the marker included
    assert all(p.get("ExpectedBucketOwner") == "123456789012" for _, p in s3_calls)
    (key,) = result["files"]
    head = boto3.client("s3").head_object(Bucket=BUCKET, Key=key)
    assert head["ServerSideEncryption"] == "aws:kms"


def test_failed_multipart_upload_is_aborted(
    s3_calls: list[tuple[str, dict[str, Any]]],
) -> None:
    def fail(**_: Any) -> None:
        raise ClientError(
            {"Error": {"Code": "InternalError", "Message": "boom"}}, "UploadPart"
        )

    client = boto3.client("s3")
    original_session = boto3.Session

    class FailingSession(original_session):  # type: ignore[valid-type,misc]
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.events.register("before-call.s3.UploadPart", fail)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(boto3, "Session", FailingSession)
        with pytest.raises(transfer.UploadError, match="no _SUCCESS marker") as excinfo:
            transfer.upload_parts(
                "T", BUCKET, big_part(), transfer_config=SMALL_MULTIPART
            )

    assert "part-00000.parquet failed" in str(excinfo.value)
    assert "AbortMultipartUpload" in [operation for operation, _ in s3_calls]
    assert client.list_multipart_uploads(Bucket=BUCKET).get("Uploads", []) == []
    # nothing was written, so no marker either
    assert client.list_objects_v2(Bucket=BUCKET).get("KeyCount") == 0


BASE_ARGS = ["--table_name", "T", "--group_column", "DOB", "--sum_column", "X"]


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (
            ["--mode", "partitioned", "--output_format", "json"],
            "writes Parquet, not JSON",
        ),
        (["--part_size_mb", "10"], "--part_size_mb needs --mode partitioned or unload"),
        (["--mode", "partitioned", "--part-size-mb", "0"], "must be at least 1"),
    ],
)
def test_main_rejects_unclear_partitioned_options(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    message: str,
) -> None:
    monkeypatch.setenv("AWS_STORAGE_BUCKET_NAME", BUCKET)
    with pytest.raises(SystemExit):
        cli.run([*BASE_ARGS, *extra])
    assert message in capsys.readouterr().err


def test_parser_mode_defaults_to_file() -> None:
    assert cli.build_parser().parse_args(BASE_ARGS).mode == "file"


class StreamingService:
    """stands in for SnowflakeService in partitioned mode, with one batch per row"""

    settings: dict[str, Any] = {}

    def __init__(
        self,
        *,
        client_memory_limit: int | None = None,
        session_parameters: dict[str, str | int] | None = None,
        **_: Any,
    ) -> None:
        StreamingService.settings = {
            "client_memory_limit": client_memory_limit,
            "session_parameters": session_parameters,
        }

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def iter_dfs_from_query(self, query: Template) -> Iterator[pl.DataFrame]:
        sql(query)
        rows = pl.DataFrame(
            {
                "NAME": ["a", "b", "c"],
                "DOB": [datetime(2023, 1, 5), datetime(2023, 1, 9), None],
                "X": [1.0, 2.0, 5.0],
                "W": [3.0, 3.0, None],
                "Y": [2023, 2023, None],
                "M": [1, 1, None],
            }
        )
        for i in range(rows.height):
            yield rows.slice(i, 1)


def test_main_partitioned(
    monkeypatch: pytest.MonkeyPatch,
    s3_calls: list[tuple[str, dict[str, Any]]],
    tmp_path: Path,
) -> None:
    for name in ("USER", "PASSWORD", "ACCOUNT", "DATABASE", "SCHEMA", "WAREHOUSE"):
        monkeypatch.setenv(f"SNOWFLAKE_{name}", name.lower())
    for name in ("SNOWFLAKE_PRIVATE_KEY_PATH", "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(transfer, "SnowflakeService", StreamingService)

    result = cli.run(
        [
            *BASE_ARGS,
            "--bucket_name",
            BUCKET,
            "--mode",
            "partitioned",
            "--part_size_mb",
            "1",
        ]
    )

    assert "folder" in result
    # the connector's read-ahead is capped for a small server
    assert StreamingService.settings == {
        "client_memory_limit": transfer.PREFETCH_MB,
        # partitioned mode is tagged and bounded too (#97)
        "session_parameters": {
            "QUERY_TAG": "snowflake-to-s3:T",
            "STATEMENT_TIMEOUT_IN_SECONDS": transfer.QUERY_TIMEOUT,
        },
    }
    assert result["row_count"] == 3
    assert [key.removeprefix(result["folder"]) for key in result["files"]] == [
        # January's two rows arrive in two batches and make one part
        "year=2023/month=01/part-00000.parquet",
        "year=__HIVE_DEFAULT_PARTITION__/month=__HIVE_DEFAULT_PARTITION__/"
        "part-00000.parquet",
    ]
    body = boto3.client("s3").get_object(Bucket=BUCKET, Key=result["files"][0])["Body"]
    part = pl.read_parquet(io.BytesIO(body.read()))
    assert part.columns == ["NAME", "DOB", "X", "SUM(X)"]
    assert part.rows() == [
        ("a", datetime(2023, 1, 5), 1.0, 3.0),
        ("b", datetime(2023, 1, 9), 2.0, 3.0),
    ]


class InterruptedStreamingService(StreamingService):
    """streams one batch, then loses the connection"""

    def iter_dfs_from_query(self, query: Template) -> Iterator[pl.DataFrame]:
        batches = super().iter_dfs_from_query(query)
        yield next(batches)
        raise OperationalError(msg="Connection reset by peer", errno=254003)


def test_main_partitioned_read_fails_part_way(
    monkeypatch: pytest.MonkeyPatch, s3_calls: list[tuple[str, dict[str, Any]]]
) -> None:
    for name in ("USER", "PASSWORD", "ACCOUNT", "DATABASE", "SCHEMA", "WAREHOUSE"):
        monkeypatch.setenv(f"SNOWFLAKE_{name}", name.lower())
    for name in ("SNOWFLAKE_PRIVATE_KEY_PATH", "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(transfer, "SnowflakeService", InterruptedStreamingService)
    # one row per part, so the first batch is uploaded before the error
    monkeypatch.setattr(
        transfer,
        "sized_month_parts",
        lambda batches, _: transfer.month_parts(batches, 1),
    )

    with pytest.raises(SystemExit) as exc:
        cli.run([*BASE_ARGS, "--bucket_name", BUCKET, "--mode", "partitioned"])

    assert isinstance(exc.value.code, str)
    assert exc.value.code.startswith(
        "error: Snowflake: 254003: Connection reset by peer Parts already "
        f"uploaded stay in s3://{BUCKET}/T_"
    )
    assert exc.value.code.endswith("/, which has no _SUCCESS marker.")
    keys = [
        obj["Key"]
        for obj in boto3.client("s3").list_objects_v2(Bucket=BUCKET)["Contents"]
    ]
    assert len(keys) == 1
    assert keys[0].endswith("/year=2023/month=01/part-00000.parquet")


def test_command_prints_the_partitioned_summary_as_json(
    monkeypatch: pytest.MonkeyPatch,
    s3_calls: list[tuple[str, dict[str, Any]]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name in ("USER", "PASSWORD", "ACCOUNT", "DATABASE", "SCHEMA", "WAREHOUSE"):
        monkeypatch.setenv(f"SNOWFLAKE_{name}", name.lower())
    for name in ("SNOWFLAKE_PRIVATE_KEY_PATH", "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(transfer, "SnowflakeService", StreamingService)

    cli.main([*BASE_ARGS, "--bucket_name", BUCKET, "--mode", "partitioned"])

    out = capsys.readouterr().out
    assert out.count("\n") == 1
    summary = json.loads(out)
    assert list(summary) == ["folder", "files", "row_count", "timestamp"]
    assert summary["row_count"] == 3
    assert all(key.startswith(summary["folder"]) for key in summary["files"])
