import argparse
import io
import logging
import os
import re
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, ReadOnly, TypedDict, get_args

import boto3
import polars as pl
import polars.selectors as cs
from botocore.exceptions import BotoCoreError, ClientError

if TYPE_CHECKING:
    from mypy_boto3_s3.type_defs import PutObjectRequestTypeDef

from snowflake_service import (
    MissingCredentialsError,
    SnowflakeCredentials,
    SnowflakeService,
    credentials_from_env,
)

# e.g. 1998-06-24T00:00:00.000
ISO_TIMESTAMP = "%Y-%m-%dT%H:%M:%S%.3f"

type OutputFormat = Literal["json", "parquet"]
OUTPUT_FORMATS: tuple[OutputFormat, ...] = get_args(OutputFormat.__value__)
# file extension and S3 content type for each format
CONTENT_TYPES: dict[OutputFormat, str] = {
    "json": "application/json",
    "parquet": "application/vnd.apache.parquet",
}


class UploadError(RuntimeError):
    """the S3 upload failed; the message names the bucket and key"""


class TransferResult(TypedDict):
    file_name: ReadOnly[str]
    row_count: ReadOnly[int]
    timestamp: ReadOnly[str]


def snowflake_df_read_and_filter(
    table_name: str, group_col: str, sum_col: str, credentials: SnowflakeCredentials
) -> pl.DataFrame:
    """
    function that reads a Snowflake table with group_col,
    sum_col params into a polars DataFrame
    - removes any fully blank rows
    - write data to be consumed at a monthly level of aggregation,
    i.e. send an aggregated dataset using the existing columns.
    For all non-numeric columns, leave unaggregated.
    For numeric columns, use SUM aggregation.
    """

    # one query: every row plus its month's total, computed by Snowflake, so
    # rows and totals come from the same snapshot and the same month boundaries.
    # Rows with no date get no total.
    with SnowflakeService(**credentials) as ss:
        df = ss.get_df_from_query(
            t"SELECT *, IFF({group_col} IS NULL, NULL, SUM({sum_col}) OVER "
            t"(PARTITION BY DATE_TRUNC('MONTH', {group_col}))) FROM {table_name}"
        )
    # the window expression is the last column; name it as SUM(<col>) did before
    # (unquoted identifiers are upper case in Snowflake)
    total_column = f"SUM({sum_col.upper()})"
    df_join = df.rename({df.columns[-1]: total_column}).filter(
        ~pl.all_horizontal(pl.all().is_null())
    )
    # df_join = df_join.drop(sum_col, axis=1)
    ### TODO: unclear on whether to drop `sum_col` -- check
    rows, columns = df_join.shape
    logging.info("Prepared %d rows and %d columns for upload", rows, columns)
    return df_join


# a 12-digit AWS account ID
ACCOUNT_ID = re.compile(r"\d{12}")


def normalize_key_prefix(prefix: str) -> str:
    """'exports/acme' and '/exports/acme/' both become 'exports/acme/'"""
    prefix = prefix.strip("/")
    return f"{prefix}/" if prefix else ""


def transfer_data(
    table_name: str,
    storage_bucket: str,
    data: pl.DataFrame,
    output_format: OutputFormat = "json",
    *,
    key_prefix: str = "",
    kms_key_id: str | None = None,
    bucket_owner: str | None = None,
) -> TransferResult:
    """Takes result of transformed source data
    create_file_from_data(transformed_data) and create file
    open session to s3, push file to s3
    return results json

    Args:
        table_name (str): name of source table in SnowFlake db
        storage_bucket (str): name of S3 bucket to write data file to
        data (pl.DataFrame): transformed source data
        output_format: "json" (records) or "parquet"
        key_prefix: folder for the object, e.g. "exports/acme/"
        kms_key_id: encrypt with SSE-KMS using this key; otherwise the bucket's
            default encryption applies (at least SSE-S3, which S3 always uses)
        bucket_owner: AWS account ID the bucket must belong to; S3 rejects the
            upload if it doesn't
    """
    # default credential chain: AWS_PROFILE/SSO, IAM role, or AWS_* env vars
    session = boto3.Session()

    s3 = session.resource("s3")

    random_name = uuid.uuid7().hex
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    filename = (
        f"{normalize_key_prefix(key_prefix)}"
        f"{table_name}_{random_name}_{timestamp}.{output_format}"
    )
    body = create_file_from_data(data, output_format)

    request: PutObjectRequestTypeDef = {
        "Body": body,
        "Key": filename,
        "Bucket": storage_bucket,
        "ContentType": CONTENT_TYPES[output_format],
    }
    if kms_key_id:
        request["ServerSideEncryption"] = "aws:kms"
        request["SSEKMSKeyId"] = kms_key_id
    if bucket_owner:
        request["ExpectedBucketOwner"] = bucket_owner

    destination = f"s3://{storage_bucket}/{filename}"
    try:
        result = s3.meta.client.put_object(**request)
    except (BotoCoreError, ClientError) as e:
        raise UploadError(f"upload to {destination} failed: {e}") from e

    status = result.get("ResponseMetadata", {}).get("HTTPStatusCode")
    if status is None or not 200 <= status < 300:
        raise UploadError(f"upload to {destination} failed: HTTP status {status}")
    logging.info('File "%s" is transferred', filename)

    row_count = data.height
    results: TransferResult = {
        "file_name": filename,
        "row_count": row_count,
        "timestamp": timestamp,
    }
    logging.info('Results are "%s"', results)
    return results


def create_file_from_data(
    transformed_source_data: pl.DataFrame, output_format: OutputFormat = "json"
) -> bytes:
    """serialize a DataFrame in memory, ready to upload: JSON records (an array of
    row objects) or Parquet
    returns: bytes
    Args:
        transformed_source_data (pl.DataFrame): DataFrame of output
        output_format: "json" or "parquet"
    """
    buffer = io.BytesIO()
    if output_format == "parquet":
        # Parquet keeps column types, so dates and timestamps stay typed
        transformed_source_data.write_parquet(buffer)
        return buffer.getvalue()
    # dates and timestamps as ISO 8601 strings, in one fixed format rather than
    # a library default: milliseconds, with the offset for zone-aware columns
    iso = transformed_source_data.with_columns(
        cs.datetime(time_zone=None).dt.to_string(ISO_TIMESTAMP),
        cs.datetime(time_zone="*").dt.to_string(ISO_TIMESTAMP + "%:z"),
        cs.date().dt.to_string("%Y-%m-%d"),
    )
    iso.write_json(buffer)
    return buffer.getvalue()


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
        "--output_format",
        "--output-format",
        choices=OUTPUT_FORMATS,
        default="json",
        help="file format to upload (default: json)",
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


def main(argv: Sequence[str] | None = None) -> TransferResult:
    logging.basicConfig(level=logging.INFO)
    parser = build_parser()
    args = parser.parse_args(argv)
    bucket = args.bucket_name or os.getenv("AWS_STORAGE_BUCKET_NAME")
    if not bucket:
        parser.error("--bucket_name or AWS_STORAGE_BUCKET_NAME is required")
    kms_key_id = args.kms_key_id or os.getenv("AWS_KMS_KEY_ID") or None
    bucket_owner = args.bucket_owner or os.getenv("AWS_EXPECTED_BUCKET_OWNER") or None
    if bucket_owner and not ACCOUNT_ID.fullmatch(bucket_owner):
        parser.error(
            f"bucket owner must be a 12-digit AWS account ID: {bucket_owner!r}"
        )
    try:
        credentials = credentials_from_env()
    except MissingCredentialsError as e:
        parser.error(str(e))

    logging.info("READING %s SQL TABLE INTO A DATAFRAME", args.table_name)
    result = snowflake_df_read_and_filter(
        table_name=args.table_name,
        group_col=args.group_column,
        sum_col=args.sum_column,
        credentials=credentials,
    )

    logging.info("TRANSFERRING DATAFRAME FROM %s TO S3", args.table_name)
    try:
        results = transfer_data(
            table_name=args.table_name,
            data=result,
            storage_bucket=bucket,
            output_format=args.output_format,
            key_prefix=args.key_prefix,
            kms_key_id=kms_key_id,
            bucket_owner=bucket_owner,
        )
    except UploadError as e:
        logging.error("%s", e)
        raise SystemExit(f"error: {e}") from e

    logging.info("PROCESSING COMPLETED")
    return results


if __name__ == "__main__":
    main()
