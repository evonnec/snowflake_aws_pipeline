"""A small table of edge cases, and the monthly totals the pipeline should give
for it. test_sql_fakesnow.py loads it into fakesnow and test_smoke.py into real
Snowflake, so both check the same expectations.
"""

from typing import Any

COLUMNS = (
    "NAME VARCHAR, MONTH VARCHAR, YEAR NUMBER, DOB TIMESTAMP_NTZ(9), AREA_KM2 FLOAT"
)

# NAME, MONTH, YEAR, DOB, AREA_KM2: a table that broke the old two-query method
ROWS: list[tuple[Any, ...]] = [
    ("jan-a", "x", 1, "2023-01-05 00:00:00", 1.0),
    # not stored in month order, so only ORDER BY groups January together
    ("feb-boundary", "y", 2, "2023-02-01 00:00:00", 10.0),
    ("jan-b", "x", 1, "2023-01-31 23:59:59.999", 2.0),
    ("jan-next-year", "z", 3, "2024-01-15 00:00:00", 100.0),
    ("no-date", "w", 4, None, 5.0),
    ("no-date-2", None, None, None, 7.0),
    ("mar-null-area", "v", 5, "2023-03-03 00:00:00", None),
    ("mar-null-area-2", "v", 6, "2023-03-09 00:00:00", None),
    (None, None, None, None, None),
]

# SUM(AREA_KM2) for each NAME; the fully blank row is dropped
EXPECTED_TOTALS: dict[str, float | None] = {
    # 23:59:59.999 on 31 January is still January
    "jan-a": 3.0,
    "jan-b": 3.0,
    "feb-boundary": 10.0,
    # same month, different year: its own total
    "jan-next-year": 100.0,
    # rows without a date get no total
    "no-date": None,
    "no-date-2": None,
    # a month whose values are all NULL has a NULL total
    "mar-null-area": None,
    "mar-null-area-2": None,
}

# the folders partitioned mode writes for this table
EXPECTED_PARTITIONS = [
    "year=2023/month=01",
    "year=2023/month=02",
    "year=2023/month=03",
    "year=2024/month=01",
    "year=__HIVE_DEFAULT_PARTITION__/month=__HIVE_DEFAULT_PARTITION__",
]


def _literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, str) and value[:2] in ("20", "19") and ":" in value:
        return f"'{value}'::TIMESTAMP_NTZ"
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    return repr(value)


def create_statements(table: str, *, transient: bool = False) -> list[str]:
    """SQL that creates the table and inserts ROWS"""
    kind = "TRANSIENT TABLE" if transient else "TABLE"
    values = ", ".join("(" + ", ".join(_literal(v) for v in row) + ")" for row in ROWS)
    return [
        f"CREATE {kind} {table} ({COLUMNS})",
        f"INSERT INTO {table} VALUES {values}",
    ]
