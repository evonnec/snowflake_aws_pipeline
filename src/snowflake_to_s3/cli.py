"""command line: parse and check the options, then run the transfer"""

import argparse
import json
import logging
import os
import re
from collections.abc import Sequence
from typing import NoReturn

import snowflake.connector.errors

from snowflake_to_s3.snowflake_service import (
    MissingCredentialsError,
    credentials_from_env,
    is_identifier,
)
from snowflake_to_s3.transfer import (
    MAX_QUERY_TIMEOUT,
    MAX_UNLOAD_FILE_MB,
    MODES,
    OUTPUT_FORMATS,
    PART_SIZE_MB,
    QUERY_TIMEOUT,
    PartitionedTransferResult,
    TransferResult,
    UnloadResult,
    UploadError,
    snowflake_df_read_and_filter,
    stream_month_partitions,
    transfer_data,
    unload_to_stage,
)

# a 12-digit AWS account ID
ACCOUNT_ID = re.compile(r"\d{12}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Pull client data from Snowflake, transform output, push to S3"
    )
    parser.add_argument(
        "--table_name",
        "--table-name",
        help="Snowflake table to export, optionally qualified as database.schema.table",
        required=True,
    )
    parser.add_argument(
        "--bucket_name",
        "--bucket-name",
        help="destination S3 bucket (default: $AWS_STORAGE_BUCKET_NAME)",
        required=False,
    )
    parser.add_argument(
        "--key_prefix",
        "--key-prefix",
        default="",
        help="folder in the bucket to upload to, e.g. exports/acme/ (default: root)",
    )
    parser.add_argument(
        "--kms_key_id",
        "--kms-key-id",
        help="encrypt the upload with SSE-KMS using this key ID or ARN "
        "(default: $AWS_KMS_KEY_ID, else the bucket's default encryption)",
    )
    parser.add_argument(
        "--bucket_owner",
        "--bucket-owner",
        help="12-digit AWS account ID that must own the bucket "
        "(default: $AWS_EXPECTED_BUCKET_OWNER)",
    )
    parser.add_argument(
        "--mode",
        choices=MODES,
        default="file",
        help="file: read the whole table and upload one file (default). "
        "partitioned: stream the table month by month and upload Parquet "
        "files partitioned by year and month, for tables larger than memory. "
        "unload: have Snowflake write the same Parquet layout to an external "
        "stage (--stage) with COPY INTO, for very large tables",
    )
    parser.add_argument(
        "--stage",
        help="unload mode: the external stage to unload to, optionally "
        "qualified as database.schema.stage (default: $SNOWFLAKE_STAGE). The "
        "stage sets the bucket and the encryption",
    )
    parser.add_argument(
        "--output_format",
        "--output-format",
        choices=OUTPUT_FORMATS,
        help="file format to upload (default: json; partitioned mode is "
        "always parquet)",
    )
    parser.add_argument(
        "--part_size_mb",
        "--part-size-mb",
        type=int,
        help="partitioned mode: split a month into Parquet files of about this "
        f"many MB of data in memory (default: {PART_SIZE_MB}). Peak memory is "
        "a few times this; lower it if the run runs out of memory. unload "
        "mode: the files' target size in MB, Snowflake's MAX_FILE_SIZE "
        f"(default: 16, at most {MAX_UNLOAD_FILE_MB})",
    )
    parser.add_argument(
        "--query_timeout",
        "--query-timeout",
        type=int,
        default=QUERY_TIMEOUT,
        help="seconds Snowflake may spend on the query before cancelling it "
        f"(default: {QUERY_TIMEOUT}, at most {MAX_QUERY_TIMEOUT}). 0 leaves "
        "the user's or account's own limit, which is 2 days unless changed",
    )
    parser.add_argument(
        "--group_column",
        "--group-column",
        help="date or timestamp column whose month and year define the groups",
        required=True,
    )
    parser.add_argument(
        "--sum_column",
        "--sum-column",
        help="numeric (float, integer or similar) column to total per month "
        "of --group_column",
        required=True,
    )
    return parser


def run(
    argv: Sequence[str] | None = None,
) -> TransferResult | PartitionedTransferResult | UnloadResult:
    """runs one export and returns its summary; main() is the command's entry"""
    logging.basicConfig(level=logging.INFO)
    parser = build_parser()
    args = parser.parse_args(argv)
    # before anything connects: a name that isn't a valid identifier would
    # only be rejected once the query is built (#93)
    for option, name in (
        ("--table_name", args.table_name),
        ("--group_column", args.group_column),
        ("--sum_column", args.sum_column),
    ):
        if not is_identifier(name):
            parser.error(
                f"{option}: {name!r} is not a valid Snowflake name: letters, "
                "digits, _ and $, not starting with a digit, or double-quoted "
                "as in '\"Order Date\"'; a table may be qualified as "
                "database.schema.table"
            )
    partitioned = args.mode == "partitioned"
    unload = args.mode == "unload"
    bucket = ""
    kms_key_id = bucket_owner = None
    stage = args.stage or os.getenv("SNOWFLAKE_STAGE") or ""
    if unload:
        # the stage decides where the files go and how they are encrypted
        if not stage:
            parser.error("--mode unload needs --stage or SNOWFLAKE_STAGE")
        if not is_identifier(stage):
            parser.error(f"--stage: {stage!r} is not a valid Snowflake name")
        for option, value in (
            ("--bucket_name", args.bucket_name),
            ("--kms_key_id", args.kms_key_id),
            ("--bucket_owner", args.bucket_owner),
        ):
            if value:
                parser.error(
                    f"{option} doesn't apply to --mode unload: the stage sets "
                    "the bucket and its encryption"
                )
    else:
        if args.stage:
            parser.error("--stage needs --mode unload")
        bucket = args.bucket_name or os.getenv("AWS_STORAGE_BUCKET_NAME") or ""
        if not bucket:
            parser.error("--bucket_name or AWS_STORAGE_BUCKET_NAME is required")
        kms_key_id = args.kms_key_id or os.getenv("AWS_KMS_KEY_ID") or None
        bucket_owner = (
            args.bucket_owner or os.getenv("AWS_EXPECTED_BUCKET_OWNER") or None
        )
        if bucket_owner and not ACCOUNT_ID.fullmatch(bucket_owner):
            parser.error(
                f"bucket owner must be a 12-digit AWS account ID: {bucket_owner!r}"
            )
    if (partitioned or unload) and args.output_format == "json":
        parser.error(f"--mode {args.mode} writes Parquet, not JSON")
    if args.part_size_mb is not None and not (partitioned or unload):
        parser.error("--part_size_mb needs --mode partitioned or unload")
    if args.part_size_mb is not None and args.part_size_mb < 1:
        parser.error("--part_size_mb must be at least 1")
    if unload and (args.part_size_mb or 0) > MAX_UNLOAD_FILE_MB:
        parser.error(
            f"--part_size_mb must be at most {MAX_UNLOAD_FILE_MB} in unload mode"
        )
    if not 0 <= args.query_timeout <= MAX_QUERY_TIMEOUT:
        parser.error(
            f"--query_timeout must be between 0 and {MAX_QUERY_TIMEOUT} seconds"
        )
    try:
        credentials = credentials_from_env()
    except MissingCredentialsError as e:
        parser.error(str(e))

    try:
        if unload:
            logging.info("UNLOADING %s TO STAGE %s", args.table_name, stage)
            unload_results = unload_to_stage(
                table_name=args.table_name,
                stage=stage,
                group_col=args.group_column,
                sum_col=args.sum_column,
                credentials=credentials,
                part_size_mb=args.part_size_mb,
                key_prefix=args.key_prefix,
                query_timeout=args.query_timeout,
            )
            logging.info("PROCESSING COMPLETED")
            return unload_results

        if partitioned:
            logging.info("STREAMING %s MONTH BY MONTH TO S3", args.table_name)
            partitioned_results = stream_month_partitions(
                table_name=args.table_name,
                storage_bucket=bucket,
                group_col=args.group_column,
                sum_col=args.sum_column,
                credentials=credentials,
                part_size_mb=args.part_size_mb or PART_SIZE_MB,
                query_timeout=args.query_timeout,
                key_prefix=args.key_prefix,
                kms_key_id=kms_key_id,
                bucket_owner=bucket_owner,
            )
            logging.info("PROCESSING COMPLETED")
            return partitioned_results

        logging.info("READING %s SQL TABLE INTO A DATAFRAME", args.table_name)
        result = snowflake_df_read_and_filter(
            table_name=args.table_name,
            group_col=args.group_column,
            sum_col=args.sum_column,
            credentials=credentials,
            query_timeout=args.query_timeout,
        )

        logging.info("TRANSFERRING DATAFRAME FROM %s TO S3", args.table_name)
        results = transfer_data(
            table_name=args.table_name,
            data=result,
            storage_bucket=bucket,
            output_format=args.output_format or "json",
            key_prefix=args.key_prefix,
            kms_key_id=kms_key_id,
            bucket_owner=bucket_owner,
        )
    except UploadError as e:
        fail(str(e), e)
    except snowflake.connector.errors.Error as e:
        # sign-in, network, a missing table or column, permissions: the
        # connector's message names the problem, so no traceback (#93)
        fail(" ".join(["Snowflake:", str(e), *getattr(e, "__notes__", [])]), e)

    logging.info("PROCESSING COMPLETED")
    return results


def fail(message: str, cause: BaseException) -> NoReturn:
    """logs message and exits with status 1, printing it as error: <message>"""
    logging.error("%s", message)
    raise SystemExit(f"error: {message}") from cause


def main(argv: Sequence[str] | None = None) -> None:
    """
    the snowflake-to-s3 command: runs one export and prints its summary as one
    line of JSON on stdout, for scripts (`snowflake-to-s3 ... | jq -r
    .file_name`); the logs go to stderr (#96). Returns None, because the
    console script passes the return value to sys.exit, which would print it
    and exit 1
    """
    summary = run(argv)
    print(json.dumps(summary), flush=True)
