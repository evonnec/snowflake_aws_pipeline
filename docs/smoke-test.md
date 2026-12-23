# Smoke test against real Snowflake and S3

The normal test suite runs offline, against fakes and emulators. `tests/test_smoke.py` runs the pipeline against a real Snowflake account and a real S3 bucket (#64). It is opt-in: `uv run pytest` leaves it out, and the **Smoke** workflow runs it only when started by hand.

## What it checks

Each run creates two transient tables with a unique suffix, `SMOKE_EDGE_<id>` and `SMOKE_BIG_<id>`, and uploads under `smoke/<id>/` in the test bucket:

| Test | Checks |
| --- | --- |
| `test_one_file_mode[json]`, `[parquet]` | The edge-case table from `tests/edge_table.py` (month boundaries, null dates, all-null months, a fully blank row) gives the expected monthly totals, columns, ISO 8601 timestamps, column types and S3 content type |
| `test_partitioned_mode_matches_one_file_mode` | Partitioned mode writes the expected `year=/month=` folders and `_SUCCESS`, with the same rows and totals as one-file mode |
| `test_connector_streams_in_several_batches` | On a generated 1,000,000-row table, the connector hands the result over in more than one batch, with the 256 MB read-ahead cap set |
| `test_unload_mode_matches_one_file_mode` | Optional, with `SMOKE_STAGE` set: unload mode's `COPY INTO` writes the expected `year=/month=` folders and `_SUCCESS` to the stage, with the same rows and totals as one-file mode. Without the stage it is skipped, even in the workflow |
| `test_partitioned_mode_on_a_large_table` | Partitioned mode on that table, with `--part_size_mb 1`: every row arrives, each row carries its month's total, the totals and row counts match Snowflake's own `GROUP BY`, and large months are split into several parts |

Afterwards the tables are dropped and the uploaded objects deleted. The large table is about 75 MB in memory and a few tens of MB as Parquet, so an X-Small warehouse is enough. The run time hasn't been measured yet; the workflow allows 20 minutes.

## Setup

You need to do this once. It takes a Snowflake admin, an AWS admin and a repository admin (possibly the same person).

### 1. Snowflake

Make a key pair as in the README's [Snowflake sign-in](../README.md#snowflake-sign-in) section. Then, as an admin, create a role, a schema for the test tables and a service user (replace `<warehouse>` and `<public key>`):

```sql
CREATE ROLE SMOKE_TEST;
CREATE DATABASE IF NOT EXISTS SMOKE;
CREATE SCHEMA IF NOT EXISTS SMOKE.PIPELINE;
GRANT USAGE ON WAREHOUSE <warehouse> TO ROLE SMOKE_TEST;
GRANT USAGE ON DATABASE SMOKE TO ROLE SMOKE_TEST;
GRANT USAGE, CREATE TABLE ON SCHEMA SMOKE.PIPELINE TO ROLE SMOKE_TEST;

CREATE USER SMOKE_TEST_USER
  TYPE = SERVICE
  DEFAULT_ROLE = SMOKE_TEST
  DEFAULT_WAREHOUSE = <warehouse>
  RSA_PUBLIC_KEY = '<public key, without the BEGIN/END lines>';
GRANT ROLE SMOKE_TEST TO USER SMOKE_TEST_USER;
```

`TYPE = SERVICE` makes a user that signs in with its key only, never a password. The role owns the tables it creates, so it can drop them.

### 2. AWS

1. **A bucket for tests only.** Don't use a real destination. As a backstop for a run that is cancelled before it cleans up, expire `smoke/` after a day:

   ```sh
   aws s3api put-bucket-lifecycle-configuration --bucket <bucket> --lifecycle-configuration \
     '{"Rules":[{"ID":"expire-smoke","Status":"Enabled","Filter":{"Prefix":"smoke/"},"Expiration":{"Days":1},"AbortIncompleteMultipartUpload":{"DaysAfterInitiation":1}}]}'
   ```

2. **GitHub's OIDC provider**, once per AWS account: an IAM identity provider for `https://token.actions.githubusercontent.com` with audience `sts.amazonaws.com` ([GitHub's guide](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws)). The workflow then gets short-lived credentials, and no AWS keys are stored in GitHub.

3. **A role** that only this repository's `smoke` environment can assume. Its trust policy:

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {
         "Effect": "Allow",
         "Principal": {
           "Federated": "arn:aws:iam::<account id>:oidc-provider/token.actions.githubusercontent.com"
         },
         "Action": "sts:AssumeRoleWithWebIdentity",
         "Condition": {
           "StringEquals": {
             "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
             "token.actions.githubusercontent.com:sub": "repo:evonnec/snowflake_aws_pipeline:environment:smoke"
           }
         }
       }
     ]
   }
   ```

   Its permissions, limited to `smoke/` in the test bucket:

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {
         "Effect": "Allow",
         "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject", "s3:AbortMultipartUpload"],
         "Resource": "arn:aws:s3:::<bucket>/smoke/*"
       },
       {
         "Effect": "Allow",
         "Action": "s3:ListBucket",
         "Resource": "arn:aws:s3:::<bucket>",
         "Condition": { "StringLike": { "s3:prefix": "smoke/*" } }
       }
     ]
   }
   ```

   If the bucket encrypts with a KMS key by default, also allow `kms:GenerateDataKey` and `kms:Decrypt` on that key.

### 3. Optional: a stage for unload mode

`test_unload_mode_matches_one_file_mode` needs an external stage whose URL is `s3://<bucket>/smoke/`, so that its files land under the run's folder and are deleted with it. Snowflake writes to the bucket itself, through a second IAM role. This follows Snowflake's [storage integration guide](https://docs.snowflake.com/en/user-guide/data-load-s3-config-storage-integration):

1. In AWS, create a role for Snowflake, `snowflake-smoke-unload`, with this permissions policy. Give it any trust policy for now; step 3 replaces it.

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {
         "Effect": "Allow",
         "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
         "Resource": "arn:aws:s3:::<bucket>/smoke/*"
       },
       {
         "Effect": "Allow",
         "Action": "s3:ListBucket",
         "Resource": "arn:aws:s3:::<bucket>",
         "Condition": { "StringLike": { "s3:prefix": "smoke/*" } }
       }
     ]
   }
   ```

2. In Snowflake, as an admin:

   ```sql
   CREATE STORAGE INTEGRATION SMOKE_UNLOAD
     TYPE = EXTERNAL_STAGE
     STORAGE_PROVIDER = 'S3'
     ENABLED = TRUE
     STORAGE_AWS_ROLE_ARN = 'arn:aws:iam::<account id>:role/snowflake-smoke-unload'
     STORAGE_ALLOWED_LOCATIONS = ('s3://<bucket>/smoke/');
   CREATE STAGE SMOKE.PIPELINE.UNLOAD
     URL = 's3://<bucket>/smoke/'
     STORAGE_INTEGRATION = SMOKE_UNLOAD;
   GRANT USAGE ON STAGE SMOKE.PIPELINE.UNLOAD TO ROLE SMOKE_TEST;
   DESC INTEGRATION SMOKE_UNLOAD;
   ```

3. In AWS, set the role's trust policy from `DESC INTEGRATION`'s `STORAGE_AWS_IAM_USER_ARN` and `STORAGE_AWS_EXTERNAL_ID`:

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {
         "Effect": "Allow",
         "Principal": { "AWS": "<STORAGE_AWS_IAM_USER_ARN>" },
         "Action": "sts:AssumeRole",
         "Condition": { "StringEquals": { "sts:ExternalId": "<STORAGE_AWS_EXTERNAL_ID>" } }
       }
     ]
   }
   ```

   If the bucket encrypts with a KMS key by default, also allow this role `kms:GenerateDataKey` and `kms:Decrypt` on that key.

4. Add the secret `SMOKE_STAGE` = `SMOKE.PIPELINE.UNLOAD` in the next step.

### 4. GitHub

Create an environment named `smoke`. Under **Settings › Environments › smoke › Deployment branches and tags**, limit it to `main`. Optionally add yourself as a required reviewer, so that each run waits for your approval.

```sh
gh api -X PUT repos/evonnec/snowflake_aws_pipeline/environments/smoke
```

Then add these to the environment. They are secrets, not variables, even the ones that aren't sensitive. The repository is public, so anyone can read its workflow logs, and GitHub masks secret values in them.

| Name | Kind | Value |
| --- | --- | --- |
| `SNOWFLAKE_ACCOUNT` | secret | Account identifier, such as `myorg-myaccount` |
| `SNOWFLAKE_USER` | secret | `SMOKE_TEST_USER` |
| `SNOWFLAKE_ROLE` | secret | `SMOKE_TEST` (optional; the user's default role otherwise) |
| `SNOWFLAKE_WAREHOUSE` | secret | The warehouse granted above |
| `SNOWFLAKE_DATABASE` | secret | `SMOKE` |
| `SNOWFLAKE_SCHEMA` | secret | `PIPELINE` |
| `SNOWFLAKE_PRIVATE_KEY` | secret | The whole private key file, BEGIN/END lines included |
| `SNOWFLAKE_PRIVATE_KEY_PASSPHRASE` | secret | The key's passphrase, if it is encrypted |
| `SMOKE_BUCKET` | secret | The test bucket's name |
| `SMOKE_STAGE` | secret | Optional: the stage from section 3, `SMOKE.PIPELINE.UNLOAD` |
| `AWS_ROLE_ARN` | secret | The role's ARN |
| `AWS_REGION` | variable | The bucket's region, such as `us-east-1` |

For example:

```sh
gh secret set SNOWFLAKE_PRIVATE_KEY --env smoke < ~/.snowflake/rsa_key.p8
gh secret set SNOWFLAKE_USER --env smoke --body SMOKE_TEST_USER
gh variable set AWS_REGION --env smoke --body us-east-1
```

## Running it

From GitHub, use **Actions › Smoke › Run workflow**, or:

```sh
gh workflow run smoke.yml && gh run watch
```

The workflow's first step, **Check the settings**, checks the environment before anything else runs. If a setting is missing, or the private key or role ARN is malformed, it stops and names the problem, in the run's annotations and summary, with a link to this guide. It names settings only and never prints their values. The tests themselves also run with `SMOKE_REQUIRED=1`, so a setting that is missing there fails the run instead of skipping the tests.

From your machine, put the same `SNOWFLAKE_*` values in `.env` (with `SNOWFLAKE_PRIVATE_KEY_PATH` pointing at the key file), set `SMOKE_BUCKET` (and `SMOKE_STAGE`, if you made one), and make AWS credentials available as for a normal run. Then:

```sh
uv run --env-file .env pytest -m smoke -v
```

Without the settings, the smoke tests are skipped, with the reason.

## If a run is interrupted

A run that is cancelled can leave behind:
- **Tables.** Drop leftover `SMOKE_EDGE_<id>` and `SMOKE_BIG_<id>` tables in the schema by hand. They are transient, so they have no Fail-safe storage cost.
- **Objects.** Anything left under `smoke/` expires with the lifecycle rule above.
