# Snowflake to S3 transfer

A command-line tool, `snowflake-to-s3`, that reads a table from Snowflake, adds a monthly total for one numeric column, and uploads the result to an S3 bucket as JSON or Parquet. Tables larger than memory can be streamed month by month into partitioned Parquet instead. It is built for handing a customer's data to an external stakeholder in an aggregated, cleaned form.

## What it does

For a given table, a date column and a numeric column, the pipeline:

1. Reads the whole table from Snowflake into a [polars](https://pola.rs/) DataFrame (through Arrow), in one query that also computes each row's monthly total with a window function (`SUM(<sum column>) OVER (PARTITION BY DATE_TRUNC('MONTH', <date column>))`).
2. Names that total `SUM(<sum column>)`, with the column's name as Snowflake stores it (`SUM(O_TOTALPRICE)` for `o_totalprice`, `SUM(Amount)` for `"Amount"`), and adds it as the last column. All original columns are kept unaggregated, and rows with no date get no total. Keeping each row's own value next to its month's total is deliberate: from this shape you can derive a totals-only or a one-row-per-month view, but not the other way round.
3. Drops fully blank rows.
4. Serializes the result in memory and uploads it to S3 as `[<prefix>/]<TABLE>_<uuid>_<YYYYmmdd-HHMMSS>.<json|parquet>`, with the timestamp in UTC. `<TABLE>` is the table name as given, except that a quoted part loses its quotes and has any character other than letters, digits, `_`, `$` and `-` replaced with `_`: `"Order Lines"` becomes `Order_Lines`. JSON is an array of row records, with dates as `YYYY-MM-DD` and timestamps as ISO 8601 (`1998-06-24T00:00:00.000`, plus the offset for zone-aware columns). Numeric columns are JSON numbers. Snowflake `NUMBER(p,s)` columns, and totals over them, keep their exact digits, such as `10.30`; to keep them exact when reading, use a decimal-aware parser, such as Python's `json.loads(text, parse_float=Decimal)`. `BINARY` columns are upper-case hex strings, as Snowflake shows them (`00FF10`). `VARIANT`, `OBJECT` and `ARRAY` columns are strings holding the JSON text Snowflake returns; parse them to get the nested values. Parquet keeps the column types.
5. Prints a result summary on stdout as one line of JSON, shown pretty-printed here. The logs go to stderr. `cli.run()` returns the same summary to Python callers (see [From Python](#from-python)):

```json
{
  "file_name": "ORDERS_100K_0193f3c2…_20230629-150002.json",
  "row_count": 8911,
  "timestamp": "20230629-150002"
}
```

### Tables larger than memory: `--mode partitioned`

The steps above hold the whole table, the result and the serialized file in memory at once. With `--mode partitioned` the pipeline streams instead:

1. The same query, ordered by month (rows with no date last), with each row's `YEAR()` and `MONTH()` of the date column. The connector hands the result over in Arrow batches, and is allowed to read at most 256 MB ahead (its default is 1.5 GB).
2. Batches are regrouped into one month at a time. A month with more than `--part_size_mb` of data (64 MB by default, measured in memory) is split into several parts.
3. Each part is uploaded as soon as it is complete, with boto3's managed transfer: parts over 8 MB go up as multipart uploads, and a failed multipart upload is aborted.

The files land in one folder per run, in the Hive layout that Spark, Athena, DuckDB, pyarrow and polars read as `year` and `month` columns:

```text
[<prefix>/]<TABLE>_<uuid>_<YYYYmmdd-HHMMSS>/
  year=1998/month=01/part-00000.parquet
  year=1998/month=02/part-00000.parquet
  year=1998/month=02/part-00001.parquet      a month split in two
  year=__HIVE_DEFAULT_PARTITION__/month=__HIVE_DEFAULT_PARTITION__/part-00000.parquet   rows with no date
  _SUCCESS                                   written last, once every part is uploaded
```

Each row has the same columns and monthly total as in one-file mode, and the partition key columns are not stored inside the files. For example, to read a run back with polars: `pl.read_parquet("s3://bucket/<folder>/**/*.parquet", hive_partitioning=True)`. Readers that ignore case, such as Spark by default, will see a clash if the table already has `YEAR` or `MONTH` columns. polars keeps both.

The result summary lists every file (pretty-printed here; the command prints one line):

```json
{
  "folder": "ORDERS_100K_0193f3c2…_20261222-150002/",
  "files": ["ORDERS_100K_0193f3c2…_20261222-150002/year=1998/month=01/part-00000.parquet", "…"],
  "row_count": 8911,
  "timestamp": "20261222-150002"
}
```

Peak memory footprint was measured on a generated table shaped like `ORDERS_100K` (9 columns, about 110 bytes a row in memory). Uploads were thrown away rather than sent, and polars was limited to 2 threads as on a small server (`POLARS_MAX_THREADS=2`):

| Table | One file, Parquet | One file, JSON | `--mode partitioned` |
| --- | --- | --- | --- |
| 5 million rows over 84 months | 960 MB | 1.7 GB | 173 MB |
| 5 million rows over 2 months (10 parts) | 970 MB | 2.2 GB | 373 MB |
| 27 million rows over 84 months | | | 327 MB |

These numbers leave out the connector's read-ahead, which is capped at 256 MB in this mode. With more threads polars keeps more memory (565 MB for the 2-month table with 8). Partitioned memory grows with the size of a part, not of the table: lower `--part_size_mb` if a run still runs out of memory.

### Very large tables: `--mode unload`

Partitioned mode still sends every row through the machine that runs it. With `--mode unload --stage <stage>`, no rows leave Snowflake: one `COPY INTO` statement computes the same monthly totals and writes the rows as Parquet straight to an S3 bucket, through an external stage. Use it for tables too large to move through one machine in reasonable time.

The run writes the same Hive layout as partitioned mode, with Snowflake's file names, under one folder in the stage:

```text
@<stage>/[<prefix>/]<TABLE>_<uuid>_<YYYYmmdd-HHMMSS>/
  year=1998/month=01/data_<query id>_0_0_0.snappy.parquet
  year=1998/month=02/data_<query id>_0_1_0.snappy.parquet
  year=__HIVE_DEFAULT_PARTITION__/month=__HIVE_DEFAULT_PARTITION__/data_…   rows with no date
  _SUCCESS                                   written last, once every file is
```

The summary names the stage, and lists each file Snowflake reports, relative to the stage's URL:

```json
{
  "stage": "EXPORTS.PUBLIC.ACME",
  "folder": "ORDERS_100K_0193f3c2…_20261222-150002/",
  "files": ["ORDERS_100K_0193f3c2…_20261222-150002/year=1998/month=01/data_01b2…_0_0_0.snappy.parquet", "…"],
  "row_count": 8911,
  "timestamp": "20261222-150002"
}
```

**Setup, once, by a Snowflake and an AWS admin.** Follow Snowflake's guide, [Configuring a Snowflake storage integration to access Amazon S3](https://docs.snowflake.com/en/user-guide/data-load-s3-config-storage-integration). In short: an IAM role that Snowflake assumes, with `s3:PutObject` and `s3:ListBucket` on the destination; a storage integration for that role; an external stage on it; and `USAGE` on the stage for the pipeline's role:

```sql
CREATE STAGE EXPORTS.PUBLIC.ACME
  URL = 's3://acme-exports/orders/'
  STORAGE_INTEGRATION = ACME_EXPORTS;
GRANT USAGE ON STAGE EXPORTS.PUBLIC.ACME TO ROLE PIPELINE;
```

Set `--stage`, or `SNOWFLAKE_STAGE`, to the stage's name. The stage decides the bucket and the encryption (to use a KMS key, set `ENCRYPTION = (TYPE = 'AWS_SSE_KMS' KMS_KEY_ID = '…')` on the stage), so `--bucket_name`, `--kms_key_id` and `--bucket_owner` are refused in this mode, and no AWS credentials are needed where the command runs. `--key_prefix` is a folder inside the stage.

Differences from partitioned mode:

- `--part_size_mb` sets Snowflake's `MAX_FILE_SIZE`, the files' target size after compression (16 MB by default, at most 5120). Snowflake treats it as a target, not a cap.
- Snowflake's Parquet types: fixed-point numbers are `DECIMAL`, `TIMESTAMP_NTZ` is stored to the millisecond, and `VARIANT` columns are JSON strings. Snowflake can't unload `TIMESTAMP_LTZ`, `ARRAY`, `OBJECT` or `MAP` columns to Parquet; unload from a view that casts them.
- The order of rows inside the files isn't defined.
- A failed run can leave files in its folder, which then has no `_SUCCESS` marker; the error names the folder.
- The whole unload is one statement, so `--query_timeout` (1 hour by default) bounds it. Raise it for a very large table.

### Example output

[`examples/ORDERS_100K_01a29f0ed9f67149885db18bcbcf32e7_20261222-134120.json`](examples/ORDERS_100K_01a29f0ed9f67149885db18bcbcf32e7_20261222-134120.json) is output from a run with `--table_name ORDERS_100K --group_column O_ORDERDATE --sum_column O_TOTALPRICE` over 8,911 orders from January–August 1998. Each record is one source row carrying its month's total in `SUM(O_TOTALPRICE)`, and dates are ISO 8601. To keep the file short it holds 3 of the records for each month, pretty-printed; the pipeline writes every row, on one line.

It was produced by the current code running against [fakesnow](https://github.com/tekumara/fakesnow) and a mocked S3 bucket, loaded with the rows of a real 2023 upload, and its monthly totals match that upload's.

## Setup

1. Install [uv](https://docs.astral.sh/uv/) (for example `brew install uv`). The project targets Python 3.15, pinned in `.python-version`, and uv downloads it if needed.
2. Run `uv sync` to create `.venv` from the locked dependencies in `uv.lock`, including the dev tools. It also installs this project in editable mode, which puts the `snowflake-to-s3` command in `.venv`.
3. Copy `.env.example` to `.env` and fill in the Snowflake (`SNOWFLAKE_*`) values and the bucket. `.env` is gitignored, so it never gets committed. `SNOWFLAKE_ROLE` is optional; without it the user's default role applies.
4. Make AWS credentials available the usual way. boto3's [default credential chain](https://boto3.amazonaws.com/v1/documentation/api/latest/guide/credentials.html) is used, so an `AWS_PROFILE` (including SSO), an IAM role on the machine, or `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` all work. Prefer a profile or role over long-lived keys.

### Snowflake sign-in

Set exactly one of these in `.env`:

- **Key pair (recommended).** Snowflake is phasing out password-only sign-in, and a key pair is the usual choice for a service user. Set `SNOWFLAKE_PRIVATE_KEY_PATH` to the private key file, and `SNOWFLAKE_PRIVATE_KEY_PASSPHRASE` if the key is encrypted. To make a key and register it ([Snowflake's guide](https://docs.snowflake.com/en/user-guide/key-pair-auth)):

  ```sh
  openssl genrsa 2048 | openssl pkcs8 -topk8 -v2 aes256 -inform PEM -out ~/.snowflake/rsa_key.p8
  openssl rsa -in ~/.snowflake/rsa_key.p8 -pubout -out ~/.snowflake/rsa_key.pub
  chmod 600 ~/.snowflake/rsa_key.p8
  ```

  Then, as a user that can alter the Snowflake user, run `ALTER USER <user> SET RSA_PUBLIC_KEY='<the key, without the BEGIN/END lines>';`. Keep the private key outside the repository. A wrong passphrase shows up as "Authentication failed. Unspecified".
- **Password.** `SNOWFLAKE_PASSWORD`, for an account that still allows it.

The run stops before connecting if neither or both are set, or if the key file doesn't exist.

No credentials live in the code. The Snowflake user needs read access to the source table, and the AWS identity needs `s3:PutObject` on the destination bucket (plus `kms:GenerateDataKey` on the key, if you set one).

## Usage

```sh
uv run --env-file .env snowflake-to-s3 --table_name ORDERS_100K --group_column O_ORDERDATE --sum_column O_TOTALPRICE
```

`python -m snowflake_to_s3` runs the same command.

The run's summary is the only thing on stdout, as one line of JSON, so a script can pick out the upload. The logs go to stderr:

```sh
key=$(uv run --env-file .env snowflake-to-s3 --table_name ORDERS_100K --group_column O_ORDERDATE --sum_column O_TOTALPRICE | jq -r .file_name)
```

To run it outside this checkout, install it as a uv tool, which puts `snowflake-to-s3` on your `PATH`:

```sh
uv tool install .                                          # from the checkout
uv tool install dist/snowflake_to_s3-0.1-py3-none-any.whl  # or from a wheel made by `uv build`
```

Such an install resolves the dependencies afresh rather than from `uv.lock`. The installed command reads the same environment variables. To load `.env` into your shell first: `set -a; . ./.env; set +a`.

| Option | Required | Description |
| --- | --- | --- |
| `--table_name` | yes | Source table, optionally qualified as `database.schema.table` |
| `--group_column` | yes | Date or timestamp column whose month and year define the groups |
| `--sum_column` | yes | Numeric column to total per month |
| `--bucket_name` | no | Destination S3 bucket (default: `AWS_STORAGE_BUCKET_NAME`). Not in unload mode, where the stage sets it |
| `--output_format` | no | `json` (default) or `parquet`. The S3 content type matches |
| `--mode` | no | `file` (default) uploads one file. `partitioned` streams the table into Parquet partitioned by year and month, for tables larger than memory. `unload` has Snowflake write the same layout to an external stage itself (see above) |
| `--stage` | unload mode | The external stage to unload to, optionally qualified as `database.schema.stage` (default: `SNOWFLAKE_STAGE`) |
| `--part_size_mb` | no | Partitioned mode: split a month into Parquet files of about this many MB of in-memory data (default: 64). Unload mode: Snowflake's `MAX_FILE_SIZE` in MB (default: 16, at most 5120) |
| `--key_prefix` | no | Folder for the upload in the bucket, such as `exports/orders`. The summary's `file_name` (or `folder`) includes it |
| `--kms_key_id` | no | Encrypt the upload with this KMS key (SSE-KMS) instead of the bucket default (default: `AWS_KMS_KEY_ID`) |
| `--bucket_owner` | no | 12-digit AWS account ID that must own the bucket, or the upload is refused (default: `AWS_EXPECTED_BUCKET_OWNER`) |
| `--query_timeout` | no | Seconds Snowflake may spend on the query before cancelling it (default: 3600, at most 604800). `0` leaves the user's or account's own limit, which is 2 days unless changed. A warehouse's own lower limit still applies |

Each option also accepts a hyphenated spelling, such as `--table-name`.

Variables exported in your shell work as well. `--env-file` is just a convenience.

A successful run exits with status 0. A missing or invalid option or environment variable exits with status 2 before anything connects. That includes table and column names, which must be Snowflake identifiers: either unquoted, with letters, digits, `_` and `$`, not starting with a digit, or double-quoted, with a `"` inside written as `""`. A table may be qualified as `database.schema.table`. As in Snowflake, an unquoted name is not case-sensitive, and a quoted one is, so `"Amount"` and `AMOUNT` are different columns. Put quoted names in single quotes for the shell:

```sh
snowflake-to-s3 --table_name 'SALES.PUBLIC."Order Lines"' \
  --group_column '"Order Date"' --sum_column '"Amount"'
```

A Snowflake error, such as a failed sign-in, a missing table or column, a missing permission or a query that ran past `--query_timeout`, exits with status 1 and `error: Snowflake: ` followed by Snowflake's own message. If the upload fails, the run exits with status 1 and an error naming the S3 bucket and key. In partitioned mode, parts uploaded before either kind of failure stay in the run's folder, which has no `_SUCCESS` marker, and the error names the folder.

### Sample tables

The `PUBLIC` schema used during development has three tables. Their columns and a few example rows are in `sample_schemas.txt`.

| Table | `--group_column` | `--sum_column` |
| --- | --- | --- |
| `LOCATIONS_595` | `DOB` | `AREA_KM2` |
| `ORDERS_100K` | `O_ORDERDATE` | `O_TOTALPRICE` |
| `MOVIE_RATINGS_27M` | `TIMESTAMP` | `RATING` |

### From Python

The package can also be called from Python, in the same environment. `run()` takes the command's arguments, reads the same environment variables, and returns the result summary as a dict:

```python
from snowflake_to_s3.cli import run

args = "--table_name ORDERS_100K --group_column O_ORDERDATE --sum_column O_TOTALPRICE"
summary = run(args.split())
print(summary["row_count"])
```

A bad option raises `SystemExit`, as on the command line. The steps themselves, such as `snowflake_df_read_and_filter` and `transfer_data`, are in `snowflake_to_s3.transfer` (see below).

## How it works

The code is one package, `src/snowflake_to_s3/`, in the standard src layout and built with `uv_build` (`pyproject.toml`):

| File | Role |
| --- | --- |
| `src/snowflake_to_s3/cli.py` | The `snowflake-to-s3` command: parses and checks the options (`argparse`), then runs one of the three modes. `main()` is the command's entry point; `run()` does the work and returns the summary |
| `src/snowflake_to_s3/__main__.py` | Makes `python -m snowflake_to_s3` run the command |
| `src/snowflake_to_s3/transfer.py` | The read-and-aggregate step (`snowflake_df_read_and_filter`), serialization, and the S3 upload (`transfer_data`), which returns the result summary. Partitioned mode streams through `read_month_batches`, `sized_month_parts` and `upload_parts`, wired together by `stream_month_partitions`. Unload mode builds one `COPY INTO` in `unload_to_stage` |
| `src/snowflake_to_s3/snowflake_service.py` | Reads credentials from the environment, manages the Snowflake connection, renders queries safely, and reads results whole or in batches |
| `tests/` | pytest suite, importing the installed package, with a fake Snowflake service and [moto](https://github.com/getmoto/moto) for S3 |

Design choices:

- **Columns are chosen explicitly.** The tables have several numeric and date columns. For example, `ORDERS_100K` has float key columns (`O_ORDERKEY`, `O_CUSTKEY`, `O_SHIPPRIORITY`) and two timestamps (`O_ORDERDATE`, `CREATED_AT`). Summing an order key is meaningless, so the caller names the date and sum columns rather than having the pipeline guess from the schema.
- **Queries are written as t-strings (template strings, added in Python 3.14).** Table and column names can't be bound as SQL parameters, so `snowflake_to_s3.snowflake_service.sql()` accepts only values that are Snowflake identifiers, unquoted or double-quoted with any `"` inside doubled, and rejects anything else before it reaches the query. A quoted name can't end early or hold a control character, so it stays one name. That blocks SQL injection through the command-line options.
- **The upload goes from memory.** The DataFrame is serialized to JSON or Parquet bytes and sent with `put_object`, with no temporary file on disk. Records orientation keeps JSON output easy to read with `jq` or `json_pp`. Partitioned mode does the same one part at a time.
- **Credentials come from the environment,** and the pipeline exits with a clear error naming any missing variables.
- **Queries are bounded and tagged.** Snowflake's default statement timeout is 2 days, with the warehouse running all that time, so the session sets `STATEMENT_TIMEOUT_IN_SECONDS` from `--query_timeout`. It also sets `QUERY_TAG` to `snowflake-to-s3:<table>`, so the pipeline's queries can be found in Snowflake's query history and cost views, for example with `WHERE query_tag LIKE 'snowflake-to-s3:%'` on `ACCOUNT_USAGE.QUERY_HISTORY`.

## Development

These are the same checks CI runs (`.github/workflows/ci.yml`) on every pull request and push to `main`:

| Stage | Command |
| --- | --- |
| Test | `uv run pytest` |
| Lint | `uv run ruff check .` |
| Type check | `uv run mypy` (strict mode) |
| Format | `uv run ruff format --check .` (drop `--check` to apply) |
| Build | `uv build` (sdist and wheel in `dist/`). CI then installs the wheel into a clean environment with the locked versions and runs `snowflake-to-s3 --help` and `python -m snowflake_to_s3 --help` |

The tests need no credentials or network access. Most use a fake Snowflake service and [moto](https://github.com/getmoto/moto) for S3. `tests/test_sql_fakesnow.py` also runs the pipeline's real SQL through [fakesnow](https://github.com/tekumara/fakesnow), which emulates Snowflake on DuckDB, in both modes. `tests/test_partitioned.py` covers the streaming mode, including multipart uploads and their abort. Renovate keeps dependencies and GitHub Actions up to date.

A separate, opt-in smoke test runs the pipeline against a real Snowflake account and S3 bucket: `uv run pytest -m smoke` locally, or the **Smoke** workflow, started by hand. [`docs/smoke-test.md`](docs/smoke-test.md) describes what it checks and the one-time setup (a Snowflake service user, an AWS role assumed through GitHub's OIDC provider, and the `smoke` environment's secrets).

## Limitations and next steps

- **One-file mode holds everything in memory.** The full table, the result and the serialized bytes all sit in RAM, which suits tables that fit comfortably in memory. Use `--mode partitioned` for larger ones, which writes Parquet only.
- **Unload mode has not run against real Snowflake.** fakesnow can't run `COPY INTO`, so the tests run its query and partition expression through fakesnow, and check the statement itself against a fake service. The smoke test runs a real unload once a stage is set up (#64).
- **Partitioned mode has not run against real Snowflake.** It was tested against fakesnow, which has no batch API (the tests split its result into small batches), so the connector's own batching and the 256 MB read-ahead cap haven't been checked against a real account. The smoke test checks both once an account is set up (#64).

## License

GPL-3.0, see `LICENSE`.
