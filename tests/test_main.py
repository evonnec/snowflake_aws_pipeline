import io
import json
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from string.templatelib import Template
from types import TracebackType
from typing import Any, Self, Unpack

import boto3
import polars as pl
import pytest
from moto import mock_aws
from snowflake.connector.errors import DatabaseError, ProgrammingError

from snowflake_to_s3 import cli, transfer
from snowflake_to_s3.snowflake_service import SnowflakeCredentials, sql

BUCKET = "test-bucket"
CREDENTIALS: SnowflakeCredentials = {
    "user": "user",
    "password": "password",
    "account": "account",
    "database": "database",
    "schema": "schema",
    "warehouse": "warehouse",
    "role": "role",
}


class FakeSnowflakeService:
    """stands in for SnowflakeService; renders queries through the real sql()"""

    queries: list[str] = []
    # the session_parameters of each connection opened
    sessions: list[dict[str, str | int] | None] = []
    # what the window query returns: the table's columns, then the total
    result = pl.DataFrame(
        {
            "NAME": ["a", "b", "c", None],
            "DOB": [
                datetime(2023, 1, 5),
                datetime(2023, 1, 20),
                datetime(2023, 2, 1),
                None,
            ],
            "AREA_KM2": [1.0, 2.0, 10.0, None],
            "IFF(DOB IS NULL, NULL, SUM(AREA_KM2) OVER (...))": [3.0, 3.0, 10.0, None],
        }
    )

    def __init__(
        self,
        *,
        session_parameters: dict[str, str | int] | None = None,
        **credentials: Unpack[SnowflakeCredentials],
    ) -> None:
        self.sessions.append(session_parameters)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        pass

    def get_df_from_query(self, query: Template) -> pl.DataFrame:
        self.queries.append(sql(query))
        return self.result.clone()


@pytest.fixture
def fake_snowflake(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    FakeSnowflakeService.queries = []
    FakeSnowflakeService.sessions = []
    monkeypatch.setattr(FakeSnowflakeService, "result", FakeSnowflakeService.result)
    monkeypatch.setattr(transfer, "SnowflakeService", FakeSnowflakeService)
    return FakeSnowflakeService.queries


@pytest.fixture
def snowflake_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in CREDENTIALS.items():
        monkeypatch.setenv(f"SNOWFLAKE_{key.upper()}", str(value))
    # password sign-in: a key pair set in the developer's shell would clash
    monkeypatch.delenv("SNOWFLAKE_PRIVATE_KEY_PATH", raising=False)
    monkeypatch.delenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", raising=False)


@pytest.fixture
def s3_bucket(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket=BUCKET)
        yield BUCKET


def test_parser_requires_group_and_sum_columns() -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["--table_name", "LOCATIONS_595"])


def test_parser_requires_table_name() -> None:
    # no default table: a forgotten flag must fail, not export a sample table
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["--group_column", "DOB", "--sum_column", "X"])


def test_parser_accepts_hyphenated_flags() -> None:
    args = cli.build_parser().parse_args(
        [
            "--table-name",
            "ORDERS_100K",
            "--group-column",
            "O_ORDERDATE",
            "--sum-column",
            "O_TOTALPRICE",
            "--bucket-name",
            BUCKET,
        ]
    )
    assert (args.table_name, args.group_column, args.sum_column, args.bucket_name) == (
        "ORDERS_100K",
        "O_ORDERDATE",
        "O_TOTALPRICE",
        BUCKET,
    )


def test_help_text_has_no_embedded_whitespace_runs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["--help"])
    out = capsys.readouterr().out
    assert "similiar" not in out
    assert "numeric (float, integer or similar) column" in " ".join(out.split())


@pytest.mark.parametrize(
    "command",
    [
        pytest.param([sys.executable, "-m", "snowflake_to_s3"], id="python -m"),
        # the console script installed next to this Python by `uv sync`
        pytest.param(
            [str(Path(sys.executable).with_name("snowflake-to-s3"))], id="script"
        ),
    ],
)
def test_installed_command_runs(command: list[str]) -> None:
    done = subprocess.run(
        [*command, "--help"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
    assert "--table_name" in done.stdout


def test_read_and_filter_adds_monthly_sum(fake_snowflake: list[str]) -> None:
    df = transfer.snowflake_df_read_and_filter(
        "LOCATIONS_595", "DOB", "AREA_KM2", CREDENTIALS
    )

    # one read: rows and monthly totals come from the same query
    assert fake_snowflake == [
        "SELECT *, IFF(DOB IS NULL, NULL, SUM(AREA_KM2) OVER "
        "(PARTITION BY DATE_TRUNC('MONTH', DOB))) FROM LOCATIONS_595"
    ]
    # the total is named SUM(<col>), and the fully blank row is removed
    assert list(df.columns) == ["NAME", "DOB", "AREA_KM2", "SUM(AREA_KM2)"]
    assert df["NAME"].to_list() == ["a", "b", "c"]
    assert df["SUM(AREA_KM2)"].to_list() == [3.0, 3.0, 10.0]
    # each row keeps its own value next to the month's total (#51)
    assert df["AREA_KM2"].to_list() == [1.0, 2.0, 10.0]


def test_read_and_filter_keeps_source_month_and_year_columns(
    monkeypatch: pytest.MonkeyPatch, fake_snowflake: list[str]
) -> None:
    # the old client-side join overwrote, then dropped, MONTH and YEAR columns
    result = pl.DataFrame(
        {
            "MONTH": ["Jan", "Jan"],
            "YEAR": [1999, 1999],
            "DOB": [datetime(2023, 1, 5), datetime(2023, 1, 20)],
            "AREA_KM2": [1.0, 2.0],
            "IFF(...)": [3.0, 3.0],
        }
    )
    monkeypatch.setattr(FakeSnowflakeService, "result", result)

    df = transfer.snowflake_df_read_and_filter(
        "LOCATIONS_595", "DOB", "area_km2", CREDENTIALS
    )

    assert list(df.columns) == ["MONTH", "YEAR", "DOB", "AREA_KM2", "SUM(AREA_KM2)"]
    assert df["MONTH"].to_list() == ["Jan", "Jan"]
    assert df["YEAR"].to_list() == [1999, 1999]


def test_read_and_filter_keeps_rows_without_a_date(
    monkeypatch: pytest.MonkeyPatch, fake_snowflake: list[str]
) -> None:
    # a row with data but no date stays, with no total
    result = pl.DataFrame(
        {
            "NAME": ["a", "b"],
            "DOB": [datetime(2023, 1, 5), None],
            "AREA_KM2": [1.0, 5.0],
            "IFF(...)": [1.0, None],
        }
    )
    monkeypatch.setattr(FakeSnowflakeService, "result", result)

    df = transfer.snowflake_df_read_and_filter(
        "LOCATIONS_595", "DOB", "AREA_KM2", CREDENTIALS
    )

    assert df["NAME"].to_list() == ["a", "b"]
    assert df["SUM(AREA_KM2)"].is_null().to_list() == [False, True]


def test_read_and_filter_keeps_data_out_of_stdout(
    fake_snowflake: list[str],
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")
    transfer.snowflake_df_read_and_filter(
        "LOCATIONS_595", "DOB", "AREA_KM2", CREDENTIALS
    )

    assert capsys.readouterr().out == ""
    # only the shape is logged, never row values
    assert caplog.messages == ["Prepared 3 rows and 4 columns for upload"]


def test_read_and_filter_rejects_sql_injection(fake_snowflake: list[str]) -> None:
    with pytest.raises(ValueError, match="not a valid Snowflake identifier"):
        transfer.snowflake_df_read_and_filter(
            "T; DROP TABLE T", "DOB", "AREA_KM2", CREDENTIALS
        )
    assert fake_snowflake == []


def test_create_file_from_data(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    df = pl.DataFrame({"A": [1, 2], "B": ["x", "y"]})

    contents = transfer.create_file_from_data(df)

    assert json.loads(contents) == [{"A": 1, "B": "x"}, {"A": 2, "B": "y"}]
    # serialized in memory; nothing is left behind on disk
    assert list(tmp_path.iterdir()) == []


def test_create_file_from_data_writes_iso_8601() -> None:
    df = pl.DataFrame(
        {
            "TS": [datetime(1998, 6, 24), datetime(2022, 6, 29, 18, 37, 56, 448123)],
            # Snowflake TIMESTAMP_NTZ(9) arrives at nanosecond precision
            "TS_NS": pl.Series([datetime(1998, 6, 24), None]).cast(pl.Datetime("ns")),
            "TS_TZ": pl.Series(
                [datetime(1998, 6, 24), datetime(2022, 6, 29, 18, 37, 56)]
            ).dt.replace_time_zone("America/New_York"),
            "D": [date(1998, 6, 24), None],
            "X": [1.5, None],
        }
    )

    assert json.loads(transfer.create_file_from_data(df)) == [
        {
            "TS": "1998-06-24T00:00:00.000",
            "TS_NS": "1998-06-24T00:00:00.000",
            "TS_TZ": "1998-06-24T00:00:00.000-04:00",
            "D": "1998-06-24",
            "X": 1.5,
        },
        {
            # millisecond precision, as the epoch-millisecond output had
            "TS": "2022-06-29T18:37:56.448",
            "TS_NS": None,
            "TS_TZ": "2022-06-29T18:37:56.000-04:00",
            "D": None,
            "X": None,
        },
    ]


def test_create_file_from_data_empty_frame() -> None:
    assert json.loads(transfer.create_file_from_data(pl.DataFrame({"A": []}))) == []


def decimals(values: list[str | None], precision: int, scale: int) -> pl.Series:
    return pl.Series(
        [None if v is None else Decimal(v) for v in values],
        dtype=pl.Decimal(precision, scale),
    )


def test_json_writes_decimals_as_exact_numbers() -> None:
    # Snowflake NUMBER(12,2), NUMBER(38,0) and SUM() over NUMBER(38,10)
    df = pl.DataFrame(
        {
            "PRICE": decimals(["10.30", "-0.05", None], 12, 2),
            "QTY": decimals(
                ["7", "-12345678901234567890123456789012345678", "0"], 38, 0
            ),
            'SUM("x")': decimals(["0.0000000001", None, "1"], 38, 10),
        }
    )

    out = transfer.create_file_from_data(df).decode()

    # numbers, not strings, with every digit of the scale kept (#91)
    assert out.startswith('[{"PRICE":10.30,"QTY":7,"SUM(\\"x\\")":0.0000000001},')
    assert '"QTY":-12345678901234567890123456789012345678,' in out
    assert json.loads(out, parse_float=Decimal) == [
        {"PRICE": Decimal("10.30"), "QTY": 7, 'SUM("x")': Decimal("0.0000000001")},
        {
            "PRICE": Decimal("-0.05"),
            "QTY": -12345678901234567890123456789012345678,
            'SUM("x")': None,
        },
        {"PRICE": None, "QTY": 0, 'SUM("x")': Decimal("1.0000000000")},
    ]


def test_json_with_decimals_writes_other_columns_as_before() -> None:
    df = pl.DataFrame(
        {
            "NAME": ['a"b\\c\n', "é ✓ 😀", None],
            "PRICE": decimals(["10.30", None, "0.00"], 12, 2),
            "F": [192354709.30999988, float("nan"), None],
            "TS": [datetime(1998, 6, 24), None, datetime(2022, 6, 29, 18, 37, 56)],
            "D": [date(1998, 6, 24), None, date(2023, 1, 31)],
            "OK": [True, None, False],
            "TAGS": [[1, 2], None, []],
        }
    )

    with_decimals = json.loads(transfer.create_file_from_data(df))
    without = json.loads(transfer.create_file_from_data(df.drop("PRICE")))

    # same keys in the same order, and every other value as write_json gives it
    assert [list(row) for row in with_decimals] == [df.columns] * df.height
    assert [{k: v for k, v in r.items() if k != "PRICE"} for r in with_decimals] == (
        without
    )
    assert transfer.create_file_from_data(df.head(0)) == b"[]"


def test_transfer_data_uploads_json(s3_bucket: str) -> None:
    df = pl.DataFrame({"A": [1, 2, 3]})

    result = transfer.transfer_data("LOCATIONS_595", s3_bucket, df)

    assert result["row_count"] == 3
    assert result["file_name"].startswith("LOCATIONS_595_")
    assert result["file_name"].endswith(".json")
    obj = boto3.client("s3").get_object(Bucket=s3_bucket, Key=result["file_name"])
    assert obj["ContentType"] == "application/json"
    assert json.loads(obj["Body"].read()) == [{"A": 1}, {"A": 2}, {"A": 3}]


def test_transfer_data_uploads_parquet(s3_bucket: str) -> None:
    df = pl.DataFrame(
        {
            "A": [1, 2],
            "TS": [datetime(1998, 6, 24), None],
            "D": [date(1998, 6, 24), None],
        }
    )

    result = transfer.transfer_data("LOCATIONS_595", s3_bucket, df, "parquet")

    assert result["file_name"].endswith(".parquet")
    obj = boto3.client("s3").get_object(Bucket=s3_bucket, Key=result["file_name"])
    assert obj["ContentType"] == "application/vnd.apache.parquet"
    # round-trips with types intact
    assert pl.read_parquet(io.BytesIO(obj["Body"].read())).equals(df)


def test_parser_output_format() -> None:
    base = ["--table_name", "T", "--group_column", "DOB", "--sum_column", "X"]
    # unset here; run() picks json, or parquet in partitioned mode
    assert cli.build_parser().parse_args(base).output_format is None
    args = cli.build_parser().parse_args([*base, "--output-format", "parquet"])
    assert args.output_format == "parquet"
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args([*base, "--output_format", "csv"])


@pytest.fixture
def put_object_params(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """records the parameters of every PutObject call transfer_data makes"""
    calls: list[dict[str, Any]] = []

    class CapturingSession(boto3.Session):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)

            def capture(params: dict[str, Any], **_: Any) -> None:
                calls.append({k: v for k, v in params.items() if k != "Body"})

            self.events.register("provide-client-params.s3.PutObject", capture)

    monkeypatch.setattr(boto3, "Session", CapturingSession)
    return calls


@pytest.mark.parametrize("prefix", ["exports/acme", "exports/acme/", "/exports/acme/"])
def test_transfer_data_writes_under_key_prefix(s3_bucket: str, prefix: str) -> None:
    result = transfer.transfer_data(
        "ORDERS_100K", s3_bucket, pl.DataFrame({"A": [1]}), key_prefix=prefix
    )

    assert result["file_name"].startswith("exports/acme/ORDERS_100K_")
    keys = [
        o["Key"]
        for o in boto3.client("s3").list_objects_v2(Bucket=s3_bucket)["Contents"]
    ]
    assert keys == [result["file_name"]]


def test_transfer_data_encrypts_with_kms_key(s3_bucket: str) -> None:
    key_id = boto3.client("kms").create_key()["KeyMetadata"]["KeyId"]

    result = transfer.transfer_data(
        "T", s3_bucket, pl.DataFrame({"A": [1]}), kms_key_id=key_id
    )

    head = boto3.client("s3").head_object(Bucket=s3_bucket, Key=result["file_name"])
    assert head["ServerSideEncryption"] == "aws:kms"
    assert key_id in head["SSEKMSKeyId"]


def test_transfer_data_sends_only_the_options_given(
    s3_bucket: str, put_object_params: list[dict[str, Any]]
) -> None:
    df = pl.DataFrame({"A": [1]})
    transfer.transfer_data("T", s3_bucket, df)
    transfer.transfer_data("T", s3_bucket, df, bucket_owner="123456789012")

    plain, owned = put_object_params
    # no options: the bucket's defaults apply
    assert "ServerSideEncryption" not in plain
    assert "ExpectedBucketOwner" not in plain
    # moto doesn't enforce ExpectedBucketOwner, so check it is sent
    assert owned["ExpectedBucketOwner"] == "123456789012"


def test_transfer_data_timestamp_is_utc(s3_bucket: str) -> None:
    before = datetime.now(UTC).replace(microsecond=0)
    result = transfer.transfer_data("T", s3_bucket, pl.DataFrame({"A": [1]}))
    after = datetime.now(UTC)

    stamp = datetime.strptime(result["timestamp"], "%Y%m%d-%H%M%S").replace(tzinfo=UTC)
    assert before - timedelta(seconds=1) <= stamp <= after
    assert result["file_name"].endswith(f"_{result['timestamp']}.json")


@pytest.mark.usefixtures("snowflake_env")
def test_main_passes_upload_options(
    monkeypatch: pytest.MonkeyPatch,
    fake_snowflake: list[str],
    s3_bucket: str,
    put_object_params: list[dict[str, Any]],
) -> None:
    monkeypatch.setenv("AWS_EXPECTED_BUCKET_OWNER", "123456789012")
    key_id = boto3.client("kms").create_key()["KeyMetadata"]["KeyId"]
    result = cli.run(
        [
            "--table_name",
            "LOCATIONS_595",
            "--group_column",
            "DOB",
            "--sum_column",
            "AREA_KM2",
            "--bucket_name",
            s3_bucket,
            "--key-prefix",
            "exports",
            "--kms-key-id",
            key_id,
        ]
    )
    assert "file_name" in result  # one-file mode

    assert result["file_name"].startswith("exports/LOCATIONS_595_")
    (params,) = put_object_params
    assert params["SSEKMSKeyId"] == key_id
    assert params["ExpectedBucketOwner"] == "123456789012"


@pytest.mark.usefixtures("snowflake_env")
@pytest.mark.parametrize("owner", ["12345", "not-an-account", "1234567890123"])
def test_main_rejects_invalid_bucket_owner(
    owner: str, fake_snowflake: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        cli.run(
            [
                "--table_name",
                "T",
                "--group_column",
                "DOB",
                "--sum_column",
                "X",
                "--bucket_name",
                BUCKET,
                "--bucket_owner",
                owner,
            ]
        )
    # fails on the owner, before reading from Snowflake
    assert "12-digit AWS account ID" in capsys.readouterr().err
    assert fake_snowflake == []


def test_transfer_data_raises_when_bucket_is_missing(s3_bucket: str) -> None:
    df = pl.DataFrame({"A": [1]})

    with pytest.raises(
        transfer.UploadError, match=r"s3://no-such-bucket/LOCATIONS_595_"
    ):
        transfer.transfer_data("LOCATIONS_595", "no-such-bucket", df)


class FailingS3Client:
    def put_object(self, **kwargs: object) -> dict[str, object]:
        return {"ResponseMetadata": {"HTTPStatusCode": 500}}


class FakeSession:
    def __init__(self, **kwargs: object) -> None:
        pass

    def resource(self, name: str) -> object:
        meta = type("Meta", (), {"client": FailingS3Client()})()
        return type("Resource", (), {"meta": meta})()


def test_transfer_data_raises_on_non_2xx_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(boto3, "Session", FakeSession)

    with pytest.raises(transfer.UploadError, match="HTTP status 500"):
        transfer.transfer_data("LOCATIONS_595", BUCKET, pl.DataFrame({"A": [1]}))


@pytest.mark.usefixtures("snowflake_env")
def test_main_exits_non_zero_when_upload_fails(
    fake_snowflake: list[str], s3_bucket: str
) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.run(
            [
                "--table_name",
                "LOCATIONS_595",
                "--group_column",
                "DOB",
                "--sum_column",
                "AREA_KM2",
                "--bucket_name",
                "no-such-bucket",
            ]
        )
    assert isinstance(exc.value.code, str)
    assert exc.value.code.startswith("error: upload to s3://no-such-bucket/")


@pytest.mark.usefixtures("snowflake_env")
def test_main_end_to_end(fake_snowflake: list[str], s3_bucket: str) -> None:
    result = cli.run(
        [
            "--table_name",
            "LOCATIONS_595",
            "--group_column",
            "DOB",
            "--sum_column",
            "AREA_KM2",
            "--bucket_name",
            s3_bucket,
        ]
    )
    assert "file_name" in result  # one-file mode

    assert result["row_count"] == 3
    keys = [
        o["Key"]
        for o in boto3.client("s3").list_objects_v2(Bucket=s3_bucket)["Contents"]
    ]
    assert keys == [result["file_name"]]


@pytest.mark.usefixtures("snowflake_env")
def test_main_reads_bucket_from_env_when_flag_is_absent(
    monkeypatch: pytest.MonkeyPatch, fake_snowflake: list[str], s3_bucket: str
) -> None:
    # set after import: config is read per run, not frozen at import time
    monkeypatch.setenv("AWS_STORAGE_BUCKET_NAME", s3_bucket)
    result = cli.run(
        [
            "--table_name",
            "LOCATIONS_595",
            "--group_column",
            "DOB",
            "--sum_column",
            "AREA_KM2",
        ]
    )
    assert "file_name" in result  # one-file mode
    objects = boto3.client("s3").list_objects_v2(Bucket=s3_bucket)["Contents"]
    assert [o["Key"] for o in objects] == [result["file_name"]]


def test_main_requires_bucket(
    monkeypatch: pytest.MonkeyPatch, fake_snowflake: list[str]
) -> None:
    monkeypatch.delenv("AWS_STORAGE_BUCKET_NAME", raising=False)
    with pytest.raises(SystemExit):
        cli.run(
            [
                "--table_name",
                "LOCATIONS_595",
                "--group_column",
                "DOB",
                "--sum_column",
                "AREA_KM2",
            ]
        )
    # fails fast, before reading from Snowflake
    assert fake_snowflake == []


def test_main_requires_snowflake_credentials(
    monkeypatch: pytest.MonkeyPatch, fake_snowflake: list[str]
) -> None:
    for key in CREDENTIALS:
        monkeypatch.delenv(f"SNOWFLAKE_{key.upper()}", raising=False)
    with pytest.raises(SystemExit):
        cli.run(
            [
                "--table_name",
                "LOCATIONS_595",
                "--group_column",
                "DOB",
                "--sum_column",
                "AREA_KM2",
                "--bucket_name",
                BUCKET,
            ]
        )
    assert fake_snowflake == []


class MustNotConnect:
    def __init__(self, **_: Any) -> None:
        raise AssertionError("connected to Snowflake")


@pytest.mark.usefixtures("snowflake_env")
@pytest.mark.parametrize(
    "name",
    ["my table", "T; DROP TABLE X", "1ABC", '"unterminated', '"a"b"', "a.b.c.d", ""],
)
@pytest.mark.parametrize("option", ["--table_name", "--group_column", "--sum_column"])
def test_main_rejects_names_before_connecting(
    option: str,
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(transfer, "SnowflakeService", MustNotConnect)
    args = {
        "--table_name": "LOCATIONS_595",
        "--group_column": "DOB",
        "--sum_column": "AREA_KM2",
        "--bucket_name": BUCKET,
    } | {option: name}

    with pytest.raises(SystemExit) as exc:
        cli.run([item for pair in args.items() for item in pair])

    # a usage error, as the README says: status 2 and no connection (#93)
    assert exc.value.code == 2
    assert f"{option}: {name!r} is not a valid Snowflake name" in (
        capsys.readouterr().err
    )


class FailingSnowflakeService(FakeSnowflakeService):
    """raises the connector's own errors, at sign-in or on the query"""

    fail_at = "connect"

    def __init__(self, **credentials: Unpack[SnowflakeCredentials]) -> None:
        if self.fail_at == "connect":
            raise DatabaseError(
                msg="Failed to connect to DB: Incorrect username or password was "
                "specified.",
                errno=250001,
                sqlstate="08001",
            )

    def get_df_from_query(self, query: Template) -> pl.DataFrame:
        raise ProgrammingError(
            msg="SQL compilation error:\nObject 'NO_SUCH' does not exist or not "
            "authorized.",
            errno=2003,
            sqlstate="42S02",
        )


@pytest.mark.usefixtures("snowflake_env")
@pytest.mark.parametrize(
    ("fail_at", "message"),
    [
        ("connect", "error: Snowflake: 250001 (08001): Failed to connect to DB"),
        ("query", "error: Snowflake: 002003 (42S02): SQL compilation error:\nObject"),
    ],
)
def test_main_reports_snowflake_errors_without_a_traceback(
    fail_at: str, message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(FailingSnowflakeService, "fail_at", fail_at)
    monkeypatch.setattr(transfer, "SnowflakeService", FailingSnowflakeService)

    with pytest.raises(SystemExit) as exc:
        cli.run(
            [
                *("--table_name", "NO_SUCH", "--group_column", "DOB"),
                *("--sum_column", "AREA_KM2", "--bucket_name", BUCKET),
            ]
        )

    # SystemExit with a message: printed to stderr, exit status 1
    assert isinstance(exc.value.code, str)
    assert exc.value.code.startswith(message)


@pytest.mark.parametrize("with_decimal", [False, True], ids=["write_json", "exact"])
def test_json_writes_binary_as_hex(with_decimal: bool) -> None:
    # both JSON writers: plain write_json, and the one for decimal columns (#91)
    df = pl.DataFrame({"B": [b"\x00\xff\x10", b"", None]})
    if with_decimal:
        df = df.with_columns(PRICE=decimals(["1.50", None, "0.00"], 12, 2))

    records = json.loads(transfer.create_file_from_data(df))

    # upper-case hex, as Snowflake shows BINARY by default; polars alone
    # can't write binary to JSON at all (#92)
    assert [r["B"] for r in records] == ["00FF10", "", None]


def test_parquet_keeps_binary() -> None:
    df = pl.DataFrame({"B": [b"\x00\xff\x10", None]})

    back = pl.read_parquet(io.BytesIO(transfer.create_file_from_data(df, "parquet")))

    assert back["B"].to_list() == [b"\x00\xff\x10", None]


@pytest.mark.usefixtures("snowflake_env")
def test_command_prints_the_summary_as_one_line_of_json(
    fake_snowflake: list[str], s3_bucket: str, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.main(
        [
            *("--table_name", "LOCATIONS_595", "--group_column", "DOB"),
            *("--sum_column", "AREA_KM2", "--bucket_name", s3_bucket),
        ]
    )

    out = capsys.readouterr().out
    # exactly one JSON document on stdout, for `| jq -r .file_name` (#96)
    assert out.endswith("\n")
    assert out.count("\n") == 1
    summary = json.loads(out)
    assert list(summary) == ["file_name", "row_count", "timestamp"]
    assert summary["row_count"] == 3
    keys = [
        o["Key"]
        for o in boto3.client("s3").list_objects_v2(Bucket=s3_bucket)["Contents"]
    ]
    assert keys == [summary["file_name"]]


def test_session_parameters() -> None:
    assert transfer.session_parameters("DB.PUBLIC.ORDERS", 60) == {
        "QUERY_TAG": "snowflake-to-s3:DB.PUBLIC.ORDERS",
        "STATEMENT_TIMEOUT_IN_SECONDS": 60,
    }
    # 0 leaves Snowflake's own timeout; the tag stays
    assert transfer.session_parameters("T", 0) == {"QUERY_TAG": "snowflake-to-s3:T"}


@pytest.mark.usefixtures("snowflake_env")
@pytest.mark.parametrize(
    ("extra", "timeout"),
    [([], 3600), (["--query_timeout", "60"], 60), (["--query-timeout", "0"], None)],
)
def test_main_sets_the_query_timeout_and_tag(
    extra: list[str], timeout: int | None, fake_snowflake: list[str], s3_bucket: str
) -> None:
    cli.run(
        [
            *("--table_name", "LOCATIONS_595", "--group_column", "DOB"),
            *("--sum_column", "AREA_KM2", "--bucket_name", s3_bucket, *extra),
        ]
    )

    (session,) = FakeSnowflakeService.sessions
    assert session is not None
    assert session["QUERY_TAG"] == "snowflake-to-s3:LOCATIONS_595"
    assert session.get("STATEMENT_TIMEOUT_IN_SECONDS") == timeout


@pytest.mark.usefixtures("snowflake_env")
@pytest.mark.parametrize("timeout", ["-1", "604801", "an hour"])
def test_main_rejects_a_bad_query_timeout(
    timeout: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transfer, "SnowflakeService", MustNotConnect)

    with pytest.raises(SystemExit) as exc:
        cli.run(
            [
                *("--table_name", "T", "--group_column", "DOB", "--sum_column", "X"),
                *("--bucket_name", BUCKET, "--query_timeout", timeout),
            ]
        )

    assert exc.value.code == 2


@pytest.mark.parametrize(
    ("sum_col", "expected"),
    [
        ("AREA_KM2", "SUM(AREA_KM2)"),
        # unquoted names are stored upper case, as before
        ("area_km2", "SUM(AREA_KM2)"),
        # quoted names keep their case (#98)
        ('"Amount"', "SUM(Amount)"),
        ('"say ""hi"""', 'SUM(say "hi")'),
        ('T."order total"', "SUM(order total)"),
    ],
)
def test_total_column_name(sum_col: str, expected: str) -> None:
    assert transfer.total_column_name(sum_col) == expected


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        # unquoted names are kept as typed, so keys don't change
        ("LOCATIONS_595", "LOCATIONS_595"),
        ("db.public.orders", "db.public.orders"),
        ('"Order Lines"', "Order_Lines"),
        ('DB."my schema"."T/1"', "DB.my_schema.T_1"),
        ('"lower_case"', "lower_case"),
    ],
)
def test_key_name(table: str, expected: str) -> None:
    assert transfer.key_name(table) == expected
