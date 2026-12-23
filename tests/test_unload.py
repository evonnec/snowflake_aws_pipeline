"""--mode unload (#67): Snowflake writes the Parquet itself with COPY INTO.

fakesnow can't run COPY INTO, so these tests check the statements against a
fake service; test_sql_fakesnow.py runs the query inside them, and
test_smoke.py runs the whole unload against a real stage.
"""

import json
import re
from string.templatelib import Template
from typing import Any, Self

import pytest

from snowflake_to_s3 import cli, transfer
from snowflake_to_s3.snowflake_service import sql

BASE_ARGS = ["--table_name", "T", "--group_column", "DOB", "--sum_column", "X"]
# what COPY INTO ... DETAILED_OUTPUT = TRUE returns: a row per file written
UNLOADED = [
    {
        "FILE_NAME": "year=2023/month=01/data_01b2_0_0_0.snappy.parquet",
        "FILE_SIZE": 1200,
        "ROW_COUNT": 2,
    },
    {
        "FILE_NAME": "year=__HIVE_DEFAULT_PARTITION__/"
        "month=__HIVE_DEFAULT_PARTITION__/data_01b2_0_0_0.snappy.parquet",
        "FILE_SIZE": 900,
        "ROW_COUNT": 1,
    },
]


class UnloadService:
    """stands in for SnowflakeService in unload mode, recording each statement"""

    statements: list[str] = []
    settings: dict[str, Any] = {}
    fail_on: str | None = None

    def __init__(
        self, *, session_parameters: dict[str, str | int] | None = None, **_: Any
    ) -> None:
        UnloadService.statements = []
        UnloadService.settings = {"session_parameters": session_parameters}

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def column_names(self, query: Template) -> list[str]:
        UnloadService.statements.append(sql(query))
        return ["NAME", "DOB", "X", "Order Date"]

    def execute(self, query: Template) -> list[dict[str, object]]:
        statement = sql(query)
        UnloadService.statements.append(statement)
        if self.fail_on and self.fail_on in statement:
            raise RuntimeError("COPY failed")
        return UNLOADED if "PARTITION BY" in statement else [{"ROWS_UNLOADED": 1}]


@pytest.fixture
def snowflake_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("USER", "PASSWORD", "ACCOUNT", "DATABASE", "SCHEMA", "WAREHOUSE"):
        monkeypatch.setenv(f"SNOWFLAKE_{name}", name.lower())
    for name in (
        "SNOWFLAKE_PRIVATE_KEY_PATH",
        "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE",
        "SNOWFLAKE_STAGE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(transfer, "SnowflakeService", UnloadService)
    monkeypatch.setattr(UnloadService, "fail_on", None)
    monkeypatch.setattr(UnloadService, "statements", [])


@pytest.mark.usefixtures("snowflake_env")
def test_main_unload(monkeypatch: pytest.MonkeyPatch) -> None:
    # a bucket in the environment, as a .env may set, is not used
    monkeypatch.setenv("AWS_STORAGE_BUCKET_NAME", "not-used")
    result = cli.run(
        [*BASE_ARGS, "--mode", "unload", "--stage", "DB.PUBLIC.EXPORTS"]
        + ["--key_prefix", "/exports/acme/"]
    )

    assert "stage" in result  # unload mode
    assert result["stage"] == "DB.PUBLIC.EXPORTS"
    assert re.fullmatch(
        rf"exports/acme/T_[0-9a-f]{{32}}_{result['timestamp']}/", result["folder"]
    )
    assert result["files"] == [result["folder"] + row["FILE_NAME"] for row in UNLOADED]
    assert result["row_count"] == 3
    # tagged and bounded, as the other modes are (#97)
    assert UnloadService.settings == {
        "session_parameters": {
            "QUERY_TAG": "snowflake-to-s3:T",
            "STATEMENT_TIMEOUT_IN_SECONDS": transfer.QUERY_TIMEOUT,
        }
    }

    describe, copy, success = UnloadService.statements
    assert describe == "SELECT * FROM T LIMIT 0"
    location = f"'@DB.PUBLIC.EXPORTS/{result['folder']}'"
    assert copy == (
        f"COPY INTO {location} FROM ("
        "SELECT *, IFF(DOB IS NULL, NULL, SUM(X) OVER "
        "(PARTITION BY DATE_TRUNC('MONTH', DOB))) AS \"SUM(X)\" FROM T "
        # fully blank rows are left out, as in the other modes
        'WHERE NOT ("NAME" IS NULL AND "DOB" IS NULL AND "X" IS NULL '
        'AND "Order Date" IS NULL)) '
        "PARTITION BY (IFF(DOB IS NULL, "
        "'year=__HIVE_DEFAULT_PARTITION__/month=__HIVE_DEFAULT_PARTITION__', "
        "'year=' || LPAD(YEAR(DOB)::VARCHAR, 4, '0') || "
        "'/month=' || LPAD(MONTH(DOB)::VARCHAR, 2, '0'))) "
        "FILE_FORMAT = (TYPE = PARQUET) HEADER = TRUE DETAILED_OUTPUT = TRUE"
    )
    # written last, once the rows are
    assert success == (
        f"COPY INTO '@DB.PUBLIC.EXPORTS/{result['folder']}_SUCCESS' "
        "FROM (SELECT '') FILE_FORMAT = (TYPE = CSV COMPRESSION = NONE) "
        "SINGLE = TRUE"
    )


@pytest.mark.usefixtures("snowflake_env")
def test_main_unload_with_quoted_names_and_file_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SNOWFLAKE_STAGE", 'DB.PUBLIC."Export Stage"')
    result = cli.run(
        [
            *("--table_name", '"Order Lines"', "--group_column", '"Order Date"'),
            *("--sum_column", '"Amount"', "--mode", "unload", "--part_size_mb", "256"),
        ]
    )

    assert "stage" in result  # unload mode
    assert result["stage"] == 'DB.PUBLIC."Export Stage"'
    assert result["folder"].startswith("Order_Lines_")
    copy = UnloadService.statements[1]
    assert copy.startswith(
        f"COPY INTO '@DB.PUBLIC.\"Export Stage\"/{result['folder']}' FROM ("
    )
    assert 'SUM("Amount") OVER' in copy
    assert 'AS "SUM(Amount)"' in copy
    assert copy.endswith(f"MAX_FILE_SIZE = {256 * 1024 * 1024}")


@pytest.mark.usefixtures("snowflake_env")
@pytest.mark.parametrize("failing", ["PARTITION BY", "_SUCCESS"])
def test_main_unload_fails_and_names_the_folder(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    monkeypatch.setattr(UnloadService, "fail_on", failing)
    with pytest.raises(RuntimeError, match="COPY failed") as raised:
        cli.run([*BASE_ARGS, "--mode", "unload", "--stage", "EXPORTS"])

    (note,) = raised.value.__notes__
    assert re.fullmatch(
        r"Files already unloaded may stay in @EXPORTS/T_[0-9a-f]{32}_\d{8}-\d{6}/, "
        r"which has no _SUCCESS marker\.",
        note,
    )
    # the failing statement was the last one: no marker after a failed COPY
    assert failing in UnloadService.statements[-1]
    if failing == "PARTITION BY":
        assert not any("_SUCCESS" in s for s in UnloadService.statements)


@pytest.mark.usefixtures("snowflake_env")
def test_command_prints_the_unload_summary_as_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli.main([*BASE_ARGS, "--mode", "unload", "--stage", "EXPORTS"])
    summary = json.loads(capsys.readouterr().out)
    assert list(summary) == ["stage", "folder", "files", "row_count", "timestamp"]
    assert summary["row_count"] == 3


@pytest.mark.usefixtures("snowflake_env")
@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--mode", "unload"], "--mode unload needs --stage or SNOWFLAKE_STAGE"),
        (
            ["--mode", "unload", "--stage", "MY STAGE"],
            "--stage: 'MY STAGE' is not a valid Snowflake name",
        ),
        (["--stage", "EXPORTS"], "--stage needs --mode unload"),
        (
            ["--mode", "unload", "--stage", "EXPORTS", "--bucket_name", "b"],
            "--bucket_name doesn't apply to --mode unload",
        ),
        (
            ["--mode", "unload", "--stage", "EXPORTS", "--kms_key_id", "k"],
            "--kms_key_id doesn't apply to --mode unload",
        ),
        (
            ["--mode", "unload", "--stage", "EXPORTS", "--bucket_owner", "1" * 12],
            "--bucket_owner doesn't apply to --mode unload",
        ),
        (
            ["--mode", "unload", "--stage", "EXPORTS", "--output_format", "json"],
            "--mode unload writes Parquet, not JSON",
        ),
        (
            ["--mode", "unload", "--stage", "EXPORTS", "--part_size_mb", "5121"],
            "--part_size_mb must be at most 5120 in unload mode",
        ),
    ],
)
def test_main_rejects_unclear_unload_options(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    message: str,
) -> None:
    monkeypatch.setenv("AWS_STORAGE_BUCKET_NAME", "bucket")
    with pytest.raises(SystemExit) as raised:
        cli.run([*BASE_ARGS, *extra])
    assert raised.value.code == 2
    assert message in capsys.readouterr().err
    # rejected before anything connects
    assert UnloadService.statements == []
