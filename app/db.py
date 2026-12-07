"""Database helpers on top of RowStore (sqlite/mysql)."""
from __future__ import annotations

import logging
from typing import Iterable

import pandas as pd

from app.config import Settings
from app.storage import RowStore, create_store

logger = logging.getLogger(__name__)

SYNC_RUN_DDL = """
CREATE TABLE IF NOT EXISTS sync_run (
  id {id_type} PRIMARY KEY {auto_inc},
  dataset {str_type} NOT NULL,
  mode {str_type} NOT NULL,
  start_date {str_type},
  end_date {str_type},
  status {str_type} NOT NULL,
  started_at {str_type} NOT NULL,
  finished_at {str_type},
  fetched_rows {int_type} NOT NULL DEFAULT 0,
  affected_rows {int_type} NOT NULL DEFAULT 0,
  error_message TEXT
)
"""


def _sync_run_ddl(driver: str) -> str:
    if driver == "mysql":
        return SYNC_RUN_DDL.format(
            id_type="BIGINT", auto_inc="AUTO_INCREMENT",
            str_type="VARCHAR(64)", int_type="BIGINT",
        ) + " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
    return SYNC_RUN_DDL.format(
        id_type="INTEGER", auto_inc="",
        str_type="TEXT", int_type="INTEGER",
    )


def get_store(settings: Settings) -> RowStore:
    store = create_store(settings)
    store.execute(_sync_run_ddl(store.driver))
    store.commit()
    return store


def read_trade_dates(store: RowStore, start_date: str, end_date: str) -> list[str]:
    table = '"trade_cal"'
    if store.driver == "mysql":
        table = "`trade_cal`"
    rows = store.query(
        f"SELECT DISTINCT cal_date FROM {table} "
        "WHERE cal_date BETWEEN %s AND %s AND is_open = 1 AND exchange = %s ORDER BY cal_date"
        if store.driver == "mysql"
        else f"SELECT DISTINCT cal_date FROM {table} "
        "WHERE cal_date BETWEEN ? AND ? AND is_open = 1 AND exchange = ? ORDER BY cal_date",
        (start_date, end_date, "SSE"),
    )
    return [str(r[0]) for r in rows]


def read_stock_codes(store: RowStore) -> list[str]:
    table = '"stock_basic"'
    if store.driver == "mysql":
        table = "`stock_basic`"
    rows = store.query(f"SELECT ts_code FROM {table} ORDER BY ts_code")
    return [str(r[0]) for r in rows]


def merge_duplicate_keys(df: pd.DataFrame, unique_columns: Iterable[str]) -> pd.DataFrame:
    """Collapse rows sharing the same unique key into a single merged row.

    Tushare sometimes returns several rows for one primary key where only one
    of them carries real values and the others repeat the key with an empty
    payload (e.g. fina_indicator returns a duplicate row for the same
    ts_code/end_date/ann_date with profit_dedt = NaN). Upserting them in order
    lets the empty row overwrite the good one, silently blanking columns.

    Merge instead: pick the row with the most populated fields as the base and
    fill its gaps from the sibling rows, so the result does not depend on the
    order tushare happened to return rows in. A no-op when no key repeats.
    """
    keys = [col for col in unique_columns if col in df.columns]
    if not keys or not df.duplicated(subset=keys).any():
        return df
    # Collapse each key group column-wise: transform("first") hands every row
    # the group's first non-null value per column, so all rows of a group end up
    # identical and the first one can be kept. The most-populated row is sorted
    # first, which makes that value prefer the fullest sibling. Vectorised on
    # purpose: groupby(...).first() fragments wide tushare frames and is much
    # slower, and groupby(...).ffill() is not equivalent (it cannot fill gaps in
    # the first row of a group).
    ordered = (
        df.assign(_populated=df.notna().sum(axis=1))
        .sort_values("_populated", ascending=False, kind="stable")
        .reset_index(drop=True)
    )
    non_key = [col for col in ordered.columns if col not in keys]
    filled = ordered.groupby(keys, sort=False, dropna=False)[non_key].transform("first")
    merged = (
        pd.concat([ordered[keys], filled], axis=1)
        .drop_duplicates(subset=keys, keep="first")
        .drop(columns="_populated")
    )
    logger.info(
        "merged duplicate primary keys: %s rows -> %s rows (key=%s)",
        len(df),
        len(merged),
        ",".join(keys),
    )
    return merged[list(df.columns)]


def upsert_dataframe(
    store: RowStore,
    table_name: str,
    df: pd.DataFrame,
    unique_columns: Iterable[str],
    batch_size: int,
) -> int:
    """Ensure the table exists (schema inferred from tushare columns) and
    upsert the given DataFrame idempotently. Returns affected row count.

    Duplicate primary keys inside *df* are merged first (see
    merge_duplicate_keys); on conflict the store keeps the existing value when
    the incoming one is NULL, so a partial payload never erases good data.
    """
    if df.empty:
        return 0

    unique_columns = list(unique_columns)
    df = merge_duplicate_keys(df, unique_columns)

    unique_set = set(unique_columns)
    columns = list(df.columns)
    dtypes = {col: str(df[col].dtype) for col in columns}
    store.ensure_table(table_name, columns, unique_columns, dtypes)

    clean_df = df.astype(object).where(pd.notnull(df), None)
    rows: list[list] = []
    for record in clean_df.to_dict(orient="records"):
        cleaned = []
        for col in columns:
            value = record.get(col)
            if col in unique_set and value is None:
                value = ""
            if isinstance(value, pd.Timestamp):
                value = value.strftime("%Y-%m-%d")
            elif value is not None and not isinstance(value, (str, int, float, bool)):
                value = str(value)
            cleaned.append(value)
        rows.append(cleaned)

    return store.upsert(table_name, columns, rows, list(unique_columns), batch_size)