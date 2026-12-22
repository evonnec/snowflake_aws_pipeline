import argparse
import io
import itertools
import logging
import os
import re
import uuid
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, ReadOnly, TypedDict, final, get_args

import boto3
import polars as pl
import polars.selectors as cs
from boto3.exceptions import S3UploadFailedError
from boto3.s3.transfer import TransferConfig
from botocore.exceptions import BotoCoreError, ClientError

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client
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


# file: read the whole table, upload one file (JSON or Parquet)
# partitioned: stream the table month by month, upload Parquet per month
type Mode = Literal["file", "partitioned"]
MODES: tuple[Mode, ...] = get_args(Mode.__value__)

# partitioned mode: a large month is split into Parquet parts of about this
# much in-memory data, so memory stays bounded. The run's peak is a few times
# this (the part, its Parquet encoding and the next batch); files are smaller,
# being compressed
PART_SIZE_MB = 64
# partitioned mode: MB of result chunks the Snowflake connector may download
# ahead of the upload (its default, 1536, is more than a 1 GB server has)
PREFETCH_MB = 256
# partition folder for rows with no date, the name Hive, Spark, pyarrow and
# polars read back as NULL
NO_DATE_PARTITION = "__HIVE_DEFAULT_PARTITION__"
# boto3 switches to a multipart upload above multipart_threshold; a few
# concurrent 8 MB parts keep the upload's own memory small
TRANSFER_CONFIG = TransferConfig(
    multipart_threshold=8 * 1024 * 1024,
    multipart_chunksize=8 * 1024 * 1024,
    max_concurrency=4,
)
# names for the partition keys while a batch is split; dropped before writing
_YEAR = "__partition_year__"
_MONTH = "__partition_month__"


class UploadError(RuntimeError):
    """the S3 upload failed; the message names the bucket and key"""


@final
class TransferResult(TypedDict):
    file_name: ReadOnly[str]
    row_count: ReadOnly[int]
    timestamp: ReadOnly[str]


@final
class PartitionedTransferResult(TypedDict):
    folder: ReadOnly[str]
    files: ReadOnly[list[str]]
    row_count: ReadOnly[int]
    timestamp: ReadOnly[str]


def snowflake_df_read_and_filter(
    table_name: str, group_col: str, sum_col: str, credentials: SnowflakeCredentials
) -> pl.DataFrame:
    """
    function that reads a Snowflake table with group_col,
    sum_col params into a polars DataFrame
    - removes any fully blank rows
    - adds the month's SUM(sum_col) to every row, keeping all source
    columns (sum_col included) unaggregated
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
    # sum_col keeps each row's own value next to the month's total (#51): from
    # this shape a reader can derive a totals-only or a one-row-per-month view,
    # but not the other way round
    rows, columns = df_join.shape
    logging.info("Prepared %d rows and %d columns for upload", rows, columns)
    return df_join


def read_month_batches(
    ss: SnowflakeService, table_name: str, group_col: str, sum_col: str
) -> Iterator[pl.DataFrame]:
    """
    streams the same rows and monthly totals as snowflake_df_read_and_filter,
    ordered by month (rows with no date last), with each row's year and month
    as two extra columns, _YEAR and _MONTH. Fully blank rows are dropped.
    """
    batches = ss.iter_dfs_from_query(
        t"SELECT *, IFF({group_col} IS NULL, NULL, SUM({sum_col}) OVER "
        t"(PARTITION BY DATE_TRUNC('MONTH', {group_col}))), "
        t"YEAR({group_col}), MONTH({group_col}) FROM {table_name} "
        t"ORDER BY YEAR({group_col}) NULLS LAST, MONTH({group_col}) NULLS LAST"
    )
    total_column = f"SUM({sum_col.upper()})"
    for batch in batches:
        total, year, month = batch.columns[-3:]
        yield batch.rename({total: total_column, year: _YEAR, month: _MONTH}).filter(
            ~pl.all_horizontal(pl.all().is_null())
        )


type MonthPart = tuple[int | None, int | None, pl.DataFrame]


def month_parts(
    batches: Iterable[pl.DataFrame], rows_per_part: int
) -> Iterator[MonthPart]:
    """
    regroups batches ordered by month into parts that each hold one month
    (year, month, rows), at most rows_per_part rows each. Only the current
    month's rows are held, so memory is bounded by one batch plus one part.
    The partition key columns are dropped from the rows.
    """
    pending: list[pl.DataFrame] = []
    pending_rows = 0
    current: tuple[int | None, int | None] | None = None

    def flush(limit: int | None = None) -> Iterator[MonthPart]:
        nonlocal pending, pending_rows
        assert current is not None
        # rechunk=False: slices of the pending batches, not a copy of them
        rows = pl.concat(pending, rechunk=False)
        while rows.height and (limit is None or rows.height >= limit):
            size = rows.height if limit is None else limit
            yield (*current, rows.head(size).drop(_YEAR, _MONTH))
            rows = rows.slice(size)
        pending, pending_rows = ([rows], rows.height) if rows.height else ([], 0)

    for batch in batches:
        if not batch.height:
            continue
        for (year, month), rows in batch.partition_by(
            _YEAR, _MONTH, maintain_order=True, as_dict=True
        ).items():
            key = (year, month)
            if key != current:
                if pending:
                    yield from flush()
                current = key
            pending.append(rows)
            pending_rows += rows.height
            if pending_rows >= rows_per_part:
                yield from flush(rows_per_part)
    if pending:
        yield from flush()


def sized_month_parts(
    batches: Iterable[pl.DataFrame], part_size_mb: int = PART_SIZE_MB
) -> Iterator[MonthPart]:
    """
    month_parts, with rows_per_part set from the first batch's average row
    size so that each part holds about part_size_mb of data
    """
    batches = iter(batches)
    first = next((batch for batch in batches if batch.height), None)
    if first is None:
        return
    bytes_per_row = max(1.0, first.estimated_size() / first.height)
    rows_per_part = max(1, int(part_size_mb * 1024 * 1024 / bytes_per_row))
    logging.info("Writing up to %d rows per Parquet part", rows_per_part)
    yield from month_parts(itertools.chain([first], batches), rows_per_part)


def partition_folder(year: int | None, month: int | None) -> str:
    """'year=1998/month=06', or the Hive default partition for no date"""
    if year is None or month is None:
        return f"year={NO_DATE_PARTITION}/month={NO_DATE_PARTITION}"
    return f"year={year:04d}/month={month:02d}"


def upload_parts(
    table_name: str,
    storage_bucket: str,
    parts: Iterable[MonthPart],
    *,
    key_prefix: str = "",
    kms_key_id: str | None = None,
    bucket_owner: str | None = None,
    transfer_config: TransferConfig = TRANSFER_CONFIG,
) -> PartitionedTransferResult:
    """
    uploads each part as it arrives, as Parquet under one folder for the run:
    <prefix><TABLE>_<uuid>_<timestamp>/year=YYYY/month=MM/part-NNNNN.parquet
    Parts over the multipart threshold go up as multipart uploads; a failed
    upload is aborted and raises UploadError. Once every part is uploaded,
    an empty _SUCCESS object marks the folder complete.
    Takes the same encryption and bucket-owner options as transfer_data.
    """
    client: S3Client = boto3.Session().client("s3")
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    folder = (
        f"{normalize_key_prefix(key_prefix)}"
        f"{table_name}_{uuid.uuid7().hex}_{timestamp}/"
    )
    extra_args: dict[str, str] = {"ContentType": CONTENT_TYPES["parquet"]}
    if kms_key_id:
        extra_args |= {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": kms_key_id}
    if bucket_owner:
        extra_args["ExpectedBucketOwner"] = bucket_owner

    def upload(key: str, body: bytes) -> None:
        try:
            client.upload_fileobj(
                io.BytesIO(body),
                storage_bucket,
                key,
                ExtraArgs=extra_args,
                Config=transfer_config,
            )
        except (S3UploadFailedError, BotoCoreError, ClientError) as e:
            raise UploadError(
                f"upload to s3://{storage_bucket}/{key} failed: {e}. Parts "
                f"already uploaded stay in s3://{storage_bucket}/{folder}, "
                "which has no _SUCCESS marker"
            ) from e

    files: list[str] = []
    row_count = 0
    part_numbers: Counter[str] = Counter()
    for year, month, rows in parts:
        partition = partition_folder(year, month)
        key = f"{folder}{partition}/part-{part_numbers[partition]:05d}.parquet"
        part_numbers[partition] += 1
        upload(key, create_file_from_data(rows, "parquet"))
        files.append(key)
        row_count += rows.height
        logging.info('Uploaded "%s" (%d rows)', key, rows.height)
    upload(f"{folder}_SUCCESS", b"")

    results: PartitionedTransferResult = {
        "folder": folder,
        "files": files,
        "row_count": row_count,
        "timestamp": timestamp,
    }
    logging.info(
        'Uploaded %d files with %d rows to "%s"', len(files), row_count, folder
    )
    return results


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
        "--mode",
        choices=MODES,
        default="file",
        help="file: read the whole table and upload one file (default). "
        "partitioned: stream the table month by month and upload Parquet "
        "files partitioned by year and month, for tables larger than memory",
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
        "a few times this; lower it if the run runs out of memory",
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


def main(
    argv: Sequence[str] | None = None,
) -> TransferResult | PartitionedTransferResult:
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
    partitioned = args.mode == "partitioned"
    if partitioned and args.output_format == "json":
        parser.error("--mode partitioned writes Parquet, not JSON")
    if args.part_size_mb is not None and not partitioned:
        parser.error("--part_size_mb needs --mode partitioned")
    if args.part_size_mb is not None and args.part_size_mb < 1:
        parser.error("--part_size_mb must be at least 1")
    try:
        credentials = credentials_from_env()
    except MissingCredentialsError as e:
        parser.error(str(e))

    if partitioned:
        logging.info("STREAMING %s MONTH BY MONTH TO S3", args.table_name)
        try:
            with SnowflakeService(client_memory_limit=PREFETCH_MB, **credentials) as ss:
                batches = read_month_batches(
                    ss, args.table_name, args.group_column, args.sum_column
                )
                partitioned_results = upload_parts(
                    table_name=args.table_name,
                    storage_bucket=bucket,
                    parts=sized_month_parts(batches, args.part_size_mb or PART_SIZE_MB),
                    key_prefix=args.key_prefix,
                    kms_key_id=kms_key_id,
                    bucket_owner=bucket_owner,
                )
        except UploadError as e:
            logging.error("%s", e)
            raise SystemExit(f"error: {e}") from e
        logging.info("PROCESSING COMPLETED")
        return partitioned_results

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
            output_format=args.output_format or "json",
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
