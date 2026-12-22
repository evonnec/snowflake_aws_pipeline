# Snowflake to S3 transfer

A command-line pipeline that reads a table from Snowflake, adds a monthly total for one numeric column, and uploads the result to an S3 bucket as JSON or Parquet. It is built for handing a customer's data to an external stakeholder in an aggregated, cleaned form.

## What it does

For a given table, a date column and a numeric column, the pipeline:

1. Reads the whole table from Snowflake into a [polars](https://pola.rs/) DataFrame (through Arrow), in one query that also computes each row's monthly total with a window function (`SUM(<sum column>) OVER (PARTITION BY DATE_TRUNC('MONTH', <date column>))`).
2. Names that total `SUM(<sum column>)` and adds it as the last column. All original columns are kept unaggregated, and rows with no date get no total. Keeping each row's own value next to its month's total is deliberate: from this shape you can derive a totals-only or a one-row-per-month view, but not the other way round.
3. Drops fully blank rows.
4. Serializes the result in memory and uploads it to S3 as `[<prefix>/]<TABLE>_<uuid>_<YYYYmmdd-HHMMSS>.<json|parquet>`, with the timestamp in UTC. JSON is an array of row records, with dates as `YYYY-MM-DD` and timestamps as ISO 8601 (`1998-06-24T00:00:00.000`, plus the offset for zone-aware columns). Parquet keeps the column types.
5. Returns, and logs, a result summary:

```json
{
  "file_name": "ORDERS_100K_0193f3c2…_20230629-150002.json",
  "row_count": 8911,
  "timestamp": "20230629-150002"
}
```

### Example output

[`examples/ORDERS_100K_01a29f0ed9f67149885db18bcbcf32e7_20261222-134120.json`](examples/ORDERS_100K_01a29f0ed9f67149885db18bcbcf32e7_20261222-134120.json) is output from a run with `--table_name ORDERS_100K --group_column O_ORDERDATE --sum_column O_TOTALPRICE` over 8,911 orders from January–August 1998. Each record is one source row carrying its month's total in `SUM(O_TOTALPRICE)`, and dates are ISO 8601. To keep the file short it holds 3 of the records for each month, pretty-printed; the pipeline writes every row, on one line.

It was produced by the current code running against [fakesnow](https://github.com/tekumara/fakesnow) and a mocked S3 bucket, loaded with the rows of a real 2023 upload, and its monthly totals match that upload's.

## Setup

1. Install [uv](https://docs.astral.sh/uv/) (for example `brew install uv`). The project targets Python 3.15, pinned in `.python-version`, and uv downloads it if needed.
2. Run `uv sync` to create `.venv` from the locked dependencies in `uv.lock`, including the dev tools.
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
uv run --env-file .env main.py --table_name ORDERS_100K --group_column O_ORDERDATE --sum_column O_TOTALPRICE
```

| Option | Required | Description |
| --- | --- | --- |
| `--table_name` | yes | Source table, optionally qualified as `database.schema.table` |
| `--group_column` | yes | Date or timestamp column whose month and year define the groups |
| `--sum_column` | yes | Numeric column to total per month |
| `--bucket_name` | no | Destination S3 bucket (default: `AWS_STORAGE_BUCKET_NAME`) |
| `--output_format` | no | `json` (default) or `parquet`. The S3 content type matches |
| `--key_prefix` | no | Folder for the upload in the bucket, such as `exports/orders`. The returned `file_name` includes it |
| `--kms_key_id` | no | Encrypt the upload with this KMS key (SSE-KMS) instead of the bucket default (default: `AWS_KMS_KEY_ID`) |
| `--bucket_owner` | no | 12-digit AWS account ID that must own the bucket, or the upload is refused (default: `AWS_EXPECTED_BUCKET_OWNER`) |

Each option also accepts a hyphenated spelling, such as `--table-name`.

Variables exported in your shell work as well. `--env-file` is just a convenience.

If the upload fails, the run exits with status 1 and an error naming the S3 bucket and key.

### Sample tables

The `PUBLIC` schema used during development has three tables. Their columns and a few example rows are in `sample_schemas.txt`.

| Table | `--group_column` | `--sum_column` |
| --- | --- | --- |
| `LOCATIONS_595` | `DOB` | `AREA_KM2` |
| `ORDERS_100K` | `O_ORDERDATE` | `O_TOTALPRICE` |
| `MOVIE_RATINGS_27M` | `TIMESTAMP` | `RATING` |

## How it works

| File | Role |
| --- | --- |
| `main.py` | CLI (`argparse`), the read-and-aggregate step (`snowflake_df_read_and_filter`), JSON serialization, and the S3 upload (`transfer_data`), which returns the result summary |
| `snowflake_service.py` | Reads credentials from the environment, manages the Snowflake connection, and renders queries safely |
| `tests/` | pytest suite, with a fake Snowflake service and [moto](https://github.com/getmoto/moto) for S3 |

Design choices:

- **Columns are chosen explicitly.** The tables have several numeric and date columns. For example, `ORDERS_100K` has float key columns (`O_ORDERKEY`, `O_CUSTKEY`, `O_SHIPPRIORITY`) and two timestamps (`O_ORDERDATE`, `CREATED_AT`). Summing an order key is meaningless, so the caller names the date and sum columns rather than having the pipeline guess from the schema.
- **Queries are written as t-strings (template strings, added in Python 3.14).** Table and column names can't be bound as SQL parameters, so `snowflake_service.sql()` accepts only values that are plain Snowflake identifiers, and rejects anything else before it reaches the query. That blocks SQL injection through the command-line options.
- **The upload goes from memory.** The DataFrame is serialized to JSON bytes and sent with `put_object`, with no temporary file on disk. Records orientation keeps the output easy to read with `jq` or `json_pp`.
- **Credentials come from the environment,** and the pipeline exits with a clear error naming any missing variables.

## Development

These are the same checks CI runs (`.github/workflows/ci.yml`) on every pull request and push to `main`:

| Stage | Command |
| --- | --- |
| Test | `uv run pytest` |
| Lint | `uv run ruff check .` |
| Type check | `uv run mypy` (strict mode) |
| Format | `uv run ruff format --check .` (drop `--check` to apply) |

The tests need no credentials or network access. Most use a fake Snowflake service and [moto](https://github.com/getmoto/moto) for S3. `tests/test_sql_fakesnow.py` also runs the pipeline's real SQL through [fakesnow](https://github.com/tekumara/fakesnow), which emulates Snowflake on DuckDB. Renovate keeps dependencies and GitHub Actions up to date.

## Limitations and next steps

- **Everything is held in memory.** The full table, the result and the JSON bytes all sit in RAM, which suits tables that fit comfortably in memory, and the original target server had 1 GB. For larger data:
  - **Beyond memory (more than about 1 GB):** read the query's result in batches ordered by month, and write each month to its own Parquet file as soon as it is complete, uploading large files with multipart uploads (#65, #66). The totals already come from the query, so nothing needs the whole table at once.
  - **Terabyte scale:** let Snowflake do the work, with `COPY INTO @stage` to unload the aggregated result straight to S3 as partitioned Parquet, or move the transform to Spark.
- **The `SUM(...)` column is added alongside the original sum column.** Whether stakeholders want the per-row value, the monthly total, or both is still an open question (there's a `TODO` in `main.py`).

## License

GPL-3.0, see `LICENSE`.
