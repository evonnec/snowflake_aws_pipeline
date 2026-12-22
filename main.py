import argparse
import io
import logging
import os
import time
import uuid
from collections.abc import Sequence
from typing import ReadOnly, TypedDict

import boto3
import polars as pl
import polars.selectors as cs
from botocore.exceptions import BotoCoreError, ClientError

from snowflake_service import (
    MissingCredentialsError,
    SnowflakeCredentials,
    SnowflakeService,
    credentials_from_env,
)

# e.g. 1998-06-24T00:00:00.000
ISO_TIMESTAMP = "%Y-%m-%dT%H:%M:%S%.3f"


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


def transfer_data(
    table_name: str, storage_bucket: str, data: pl.DataFrame
) -> TransferResult:
    """Takes result of transformed source data
    create_file_from_data(transformed_data) and create file
    open session to s3, push file to s3
    return results json

    Args:
        table_name (str): name of source table in SnowFlake db
        storage_bucket (str): name of S3 bucket to write data file to
        data (pl.DataFrame): transformed source data
    """
    # default credential chain: AWS_PROFILE/SSO, IAM role, or AWS_* env vars
    session = boto3.Session()

    s3 = session.resource("s3")

    random_name = uuid.uuid7().hex
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    filename = f"{table_name}_{random_name}_{timestamp}.json"
    body = create_file_from_data(transformed_source_data=data)

    destination = f"s3://{storage_bucket}/{filename}"
    try:
        result = s3.meta.client.put_object(
            Body=body,
            Key=filename,
            Bucket=storage_bucket,
            ContentType="application/json",
        )
    except (BotoCoreError, ClientError) as e:
        raise UploadError(f"upload to {destination} failed: {e}") from e
    # ideally, we'd like to detect what type of file was uploaded, or send
    # that metadata with the bytes datatype that was sent from create_file_from_data function
    # content_type = media_response.headers["Content-Type"]
    # extension = mimetypes.guess_extension(content_type)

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


def create_file_from_data(transformed_source_data: pl.DataFrame) -> bytes:
    """serialize a DataFrame to JSON records (an array of row objects) in memory,
    ready to upload
    returns: bytes
    Args:
        transformed_source_data (pl.DataFrame): DataFrame of output
    """
    # ideally we'd like to parameterize the filetype (e.g. parquet)
    # and serialize accordingly here in this function.
    # dates and timestamps as ISO 8601 strings, in one fixed format rather than
    # a library default: milliseconds, with the offset for zone-aware columns
    iso = transformed_source_data.with_columns(
        cs.datetime(time_zone=None).dt.to_string(ISO_TIMESTAMP),
        cs.datetime(time_zone="*").dt.to_string(ISO_TIMESTAMP + "%:z"),
        cs.date().dt.to_string("%Y-%m-%d"),
    )
    buffer = io.BytesIO()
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
            table_name=args.table_name, data=result, storage_bucket=bucket
        )
    except UploadError as e:
        logging.error("%s", e)
        raise SystemExit(f"error: {e}") from e

    logging.info("PROCESSING COMPLETED")
    return results


if __name__ == "__main__":
    main()
