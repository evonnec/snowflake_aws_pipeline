"""reads a Snowflake table, adds monthly totals, and uploads it to S3"""

import io
import itertools
import json
import logging
import re
import uuid
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from datetime import UTC, datetime
from string.templatelib import Template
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

from snowflake_to_s3.snowflake_service import (
    PART,
    SnowflakeCredentials,
    SnowflakeService,
    StringLiteral,
    joined,
    name_parts,
    quote_name,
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
# unload: Snowflake writes the Parquet itself, to an external stage (#67)
type Mode = Literal["file", "partitioned", "unload"]
MODES: tuple[Mode, ...] = get_args(Mode.__value__)

# partitioned mode: a large month is split into Parquet parts of about this
# much in-memory data, so memory stays bounded. The run's peak is a few times
# this (the part, its Parquet encoding and the next batch); files are smaller,
# being compressed
PART_SIZE_MB = 64
# partitioned mode: MB of result chunks the Snowflake connector may download
# ahead of the upload (its default, 1536, is more than a 1 GB server has)
PREFETCH_MB = 256
# seconds Snowflake may run the query before cancelling it. Its own default
# is 2 days, with the warehouse running all that time (#97); a SELECT over the
# largest sample table takes minutes. 0 leaves Snowflake's setting alone
QUERY_TIMEOUT = 3600
# the most STATEMENT_TIMEOUT_IN_SECONDS accepts: 7 days
MAX_QUERY_TIMEOUT = 604_800
# unload mode: the largest MAX_FILE_SIZE Snowflake accepts for an S3 stage, 5 GB
MAX_UNLOAD_FILE_MB = 5 * 1024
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


@final
class UnloadResult(TypedDict):
    # the stage, and the run's folder and files in it
    stage: ReadOnly[str]
    folder: ReadOnly[str]
    files: ReadOnly[list[str]]
    row_count: ReadOnly[int]
    timestamp: ReadOnly[str]


def total_column_name(sum_col: str) -> str:
    """
    the monthly total's column: SUM(<column as Snowflake stores it>), so
    SUM(AREA_KM2) for area_km2, and SUM(Amount) for the quoted "Amount"
    """
    return f"SUM({name_parts(sum_col)[-1]})"


def key_name(table_name: str) -> str:
    """
    the table's name in S3 keys. Unquoted parts are kept as typed, so keys
    look as they did before #98; a quoted part loses its quotes, and any
    character outside letters, digits, _ $ - becomes _ ("Order Lines" ->
    Order_Lines)
    """
    parts = [
        re.sub(r"[^A-Za-z0-9_$-]", "_", stored) if raw.startswith('"') else raw
        for raw, stored in zip(
            PART.findall(table_name), name_parts(table_name), strict=True
        )
    ]
    return ".".join(parts)


def session_parameters(table_name: str, query_timeout: int) -> dict[str, str | int]:
    """
    the Snowflake session parameters for a run: a QUERY_TAG that finds its
    queries in Snowflake's query history and cost views, and the statement
    timeout, unless query_timeout is 0
    """
    parameters: dict[str, str | int] = {"QUERY_TAG": f"snowflake-to-s3:{table_name}"}
    if query_timeout:
        parameters["STATEMENT_TIMEOUT_IN_SECONDS"] = query_timeout
    return parameters


def snowflake_df_read_and_filter(
    table_name: str,
    group_col: str,
    sum_col: str,
    credentials: SnowflakeCredentials,
    *,
    query_timeout: int = QUERY_TIMEOUT,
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
    with SnowflakeService(
        session_parameters=session_parameters(table_name, query_timeout),
        **credentials,
    ) as ss:
        df = ss.get_df_from_query(
            t"SELECT *, IFF({group_col} IS NULL, NULL, SUM({sum_col}) OVER "
            t"(PARTITION BY DATE_TRUNC('MONTH', {group_col}))) FROM {table_name}"
        )
    # the window expression is the last column; name it as SUM(<col>) did before
    # (unquoted identifiers are upper case in Snowflake)
    total_column = total_column_name(sum_col)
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
    total_column = total_column_name(sum_col)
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
        f"{key_name(table_name)}_{uuid.uuid7().hex}_{timestamp}/"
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
    try:
        for year, month, rows in parts:
            partition = partition_folder(year, month)
            key = f"{folder}{partition}/part-{part_numbers[partition]:05d}.parquet"
            part_numbers[partition] += 1
            upload(key, create_file_from_data(rows, "parquet"))
            files.append(key)
            row_count += rows.height
            logging.info('Uploaded "%s" (%d rows)', key, rows.height)
    except Exception as e:
        # a read that fails part-way (a dropped connection, say) leaves the
        # parts already uploaded; UploadError already says so itself
        if files and not isinstance(e, UploadError):
            e.add_note(
                f"Parts already uploaded stay in s3://{storage_bucket}/{folder}, "
                "which has no _SUCCESS marker."
            )
        raise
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


def stream_month_partitions(
    table_name: str,
    storage_bucket: str,
    group_col: str,
    sum_col: str,
    credentials: SnowflakeCredentials,
    *,
    part_size_mb: int = PART_SIZE_MB,
    key_prefix: str = "",
    kms_key_id: str | None = None,
    bucket_owner: str | None = None,
    query_timeout: int = QUERY_TIMEOUT,
) -> PartitionedTransferResult:
    """
    partitioned mode: streams the table month by month from Snowflake into
    Parquet parts on S3 (read_month_batches, sized_month_parts, upload_parts),
    with the connector's read-ahead capped at PREFETCH_MB
    """
    with SnowflakeService(
        client_memory_limit=PREFETCH_MB,
        session_parameters=session_parameters(table_name, query_timeout),
        **credentials,
    ) as ss:
        batches = read_month_batches(ss, table_name, group_col, sum_col)
        return upload_parts(
            table_name=table_name,
            storage_bucket=storage_bucket,
            parts=sized_month_parts(batches, part_size_mb),
            key_prefix=key_prefix,
            kms_key_id=kms_key_id,
            bucket_owner=bucket_owner,
        )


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
        f"{key_name(table_name)}_{random_name}_{timestamp}.{output_format}"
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
    logging.info("Results are %s", json.dumps(results))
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
    # a library default: milliseconds, with the offset for zone-aware columns.
    # BINARY as upper-case hex, Snowflake's default BINARY_OUTPUT_FORMAT:
    # polars can't write binary to JSON (#92). VARIANT, OBJECT and ARRAY
    # arrive from the connector as JSON text and stay strings
    iso = transformed_source_data.with_columns(
        cs.datetime(time_zone=None).dt.to_string(ISO_TIMESTAMP),
        cs.datetime(time_zone="*").dt.to_string(ISO_TIMESTAMP + "%:z"),
        cs.date().dt.to_string("%Y-%m-%d"),
        cs.binary().bin.encode("hex").str.to_uppercase(),
    )
    if not any(isinstance(dtype, pl.Decimal) for dtype in iso.schema.values()):
        iso.write_json(buffer)
        return buffer.getvalue()
    return json_records_with_exact_decimals(iso)


# a decimal rendered as text: what cast(pl.String) gives, such as -0.05 or 7
_QUOTED_DECIMAL = r':"(-?[0-9]+(?:\.[0-9]+)?)"$'


def json_records_with_exact_decimals(df: pl.DataFrame) -> bytes:
    """
    the same JSON records as df.write_json(), except that decimal columns
    (Snowflake NUMBER(p,s), and SUM() over them) are JSON numbers with their
    exact digits, such as 10.30, where write_json writes the string "10.30"
    (#91). Each row is built from polars' own row encoder, which writes every
    other value as write_json does, so only the decimals differ
    """
    fields: list[pl.Expr] = []
    for name, dtype in df.schema.items():
        if isinstance(dtype, pl.Decimal):
            # "NAME":"10.30" -> "NAME":10.30; a null stays null
            value = pl.col(name).cast(pl.String)
            field = encode_field(value).str.replace(_QUOTED_DECIMAL, ":${1}")
        else:
            field = encode_field(pl.col(name))
        fields.append(field)
    row = pl.concat_str(pl.lit("{"), pl.concat_str(fields, separator=","), pl.lit("}"))
    rows = df.select(row.str.join(",")).item()
    return f"[{rows}]".encode()


def encode_field(column: pl.Expr) -> pl.Expr:
    """one column of each row as a JSON object member, such as "NAME":1"""
    encoded = pl.struct(column).struct.json_encode()
    return encoded.str.strip_prefix("{").str.strip_suffix("}")


def unload_query(
    table_name: str, group_col: str, sum_col: str, columns: Sequence[str]
) -> Template:
    """
    unload mode's query: the same rows and monthly totals as
    snowflake_df_read_and_filter, with the total named in the query, and
    fully blank rows left out. columns are the table's columns, as
    SnowflakeService.column_names gives them
    """
    total = quote_name(total_column_name(sum_col))
    blank = joined((t"{quote_name(column)} IS NULL" for column in columns), " AND ")
    return (
        t"SELECT *, IFF({group_col} IS NULL, NULL, SUM({sum_col}) OVER "
        t"(PARTITION BY DATE_TRUNC('MONTH', {group_col}))) AS {total} "
        t"FROM {table_name} WHERE NOT ({blank})"
    )


def unload_partition(group_col: str) -> Template:
    """
    the folder unload mode writes a row to, as partitioned mode's
    partition_folder names it: year=1998/month=06, or the Hive default
    partition for no date (Snowflake's own would be _NULL_)
    """
    no_date = StringLiteral(partition_folder(None, None))
    return (
        t"IFF({group_col} IS NULL, {no_date}, "
        t"'year=' || LPAD(YEAR({group_col})::VARCHAR, 4, '0') || "
        t"'/month=' || LPAD(MONTH({group_col})::VARCHAR, 2, '0'))"
    )


def unload_to_stage(
    table_name: str,
    stage: str,
    group_col: str,
    sum_col: str,
    credentials: SnowflakeCredentials,
    *,
    part_size_mb: int | None = None,
    key_prefix: str = "",
    query_timeout: int = QUERY_TIMEOUT,
) -> UnloadResult:
    """
    unload mode: Snowflake computes the monthly totals and writes the rows as
    Parquet straight to an external stage, with COPY INTO, under one folder:
    @<stage>/<prefix><TABLE>_<uuid>_<timestamp>/year=YYYY/month=MM/data_*.parquet
    No rows pass through this process, so the table's size doesn't matter
    here. part_size_mb sets COPY's MAX_FILE_SIZE (Snowflake's default is 16).
    Once the rows are written, a _SUCCESS file marks the folder complete. The
    stage sets the bucket and the encryption.
    """
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    folder = (
        f"{normalize_key_prefix(key_prefix)}"
        f"{key_name(table_name)}_{uuid.uuid7().hex}_{timestamp}/"
    )
    location = f"@{stage}/{folder}"
    file_size = (
        t" MAX_FILE_SIZE = {part_size_mb * 1024 * 1024}" if part_size_mb else t""
    )
    with SnowflakeService(
        session_parameters=session_parameters(table_name, query_timeout),
        **credentials,
    ) as ss:
        # the column names, to leave out fully blank rows; reads no rows
        columns = ss.column_names(t"SELECT * FROM {table_name} LIMIT 0")
        query = unload_query(table_name, group_col, sum_col, columns)
        try:
            # HEADER = TRUE keeps the column names; DETAILED_OUTPUT = TRUE
            # returns a row for each file written
            unloaded = ss.execute(
                t"COPY INTO {StringLiteral(location)} FROM ({query}) "
                t"PARTITION BY ({unload_partition(group_col)}) "
                t"FILE_FORMAT = (TYPE = PARQUET) HEADER = TRUE "
                t"DETAILED_OUTPUT = TRUE{file_size}"
            )
            # COPY writes no file for no rows, so the marker needs one row
            ss.execute(
                t"COPY INTO {StringLiteral(location + '_SUCCESS')} "
                t"FROM (SELECT '') FILE_FORMAT = (TYPE = CSV COMPRESSION = NONE) "
                t"SINGLE = TRUE"
            )
        except Exception as e:
            # a failed COPY can leave the files it has already written
            e.add_note(
                f"Files already unloaded may stay in {location}, which has no "
                "_SUCCESS marker."
            )
            raise

    files: list[str] = []
    row_count = 0
    for row in unloaded:
        name = str(row.get("FILE_NAME") or "")
        if not name:
            continue
        # Snowflake names each file relative to the location
        files.append(name if name.startswith(folder) else f"{folder}{name}")
        row_count += int(str(row.get("ROW_COUNT") or 0))
    results: UnloadResult = {
        "stage": stage,
        "folder": folder,
        "files": files,
        "row_count": row_count,
        "timestamp": timestamp,
    }
    logging.info(
        'Unloaded %d files with %d rows to "%s"', len(files), row_count, location
    )
    return results
