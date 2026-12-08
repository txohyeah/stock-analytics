#!/usr/bin/env python3
"""Publish a consumer-specific SQLite projection from local read-only sources."""

import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from datetime import date

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.runtime_paths import ROOT, board_db_path, data_path, stock_db_path  # noqa: E402
MAX_BYTES = 200_000_000
PAGE_SIZE = 4096
MARKET = "ts_code trade_date close pe pe_ttm pb ps_ttm dv_ratio total_mv circ_mv turnover_rate volume_ratio"
INCOME = "ts_code end_date ann_date f_ann_date report_type n_income_attr_p basic_eps total_revenue revenue"
CODES = "ts_code IN (SELECT code FROM requested_codes)"
CALENDAR = ("cal_date is_open", "1", "cal_date")
PERIODS = "end_date IN ('20241231','20251231','20260331','20260630')"

# Each entry gives the table, allowed columns, row predicate and index columns.
SPECS = {
    "site": {
        "daily_basic": (MARKET, CODES, "ts_code trade_date"),
        "income": (INCOME, f"{CODES} AND report_type='1' AND {PERIODS}", "ts_code end_date"),
        "fina_indicator": ("ts_code end_date roe", f"{CODES} AND {PERIODS}", "ts_code end_date"),
        "cashflow": ("ts_code end_date report_type n_cashflow_act",
                     f"{CODES} AND report_type='1' AND {PERIODS}", "ts_code end_date"),
    },
    "valuation": {
        "daily_basic": (f"{MARKET} total_share", f"{CODES} OR trade_date=(SELECT MAX(trade_date) FROM src.daily_basic)",
                        "ts_code trade_date"),
        "income": (INCOME, f"{CODES} AND report_type='1'", "ts_code end_date"),
        "fina_indicator": ("ts_code end_date roe", CODES, "ts_code end_date"),
        "cashflow": ("ts_code end_date report_type n_cashflow_act",
                     f"{CODES} AND report_type='1'", "ts_code end_date"),
        "stock_basic": ("ts_code name industry", CODES, "ts_code"),
    },
    "lhb": {
        "trade_cal": CALENDAR,
        "stock_basic": ("ts_code name industry", "1", "ts_code"),
        "stock_company": ("ts_code main_business",
                          "ts_code IN (SELECT DISTINCT ts_code FROM src.top_list)", "ts_code"),
        "top_list": ("trade_date ts_code name close pct_change turnover_rate amount l_sell l_buy "
                     "l_amount net_amount net_rate amount_rate float_values reason", "1", "trade_date ts_code"),
        "top_inst": ("trade_date ts_code exalter buy buy_rate sell sell_rate net_buy side reason",
                     "1", "trade_date ts_code"),
    },
    "strength": {
        "board_strength": ("date name value zt_count rank scope", "1", "date"),
        "mainline_state": ("date board role signal_kind trig_date trig_value days_in_role active_peak status updated_at",
                           "1", "date board role"),
    },
    "macro": {
        "macro_calendar": ("date time event value fore_value pre_value value_num fore_num pre_num surprise unit",
                           "1", "date"),
        "sf_month": ("month inc_month stk_endval", "1", "month"),
        "cn_m": ("month m1_yoy m2_yoy", "1", "month"),
        "cn_cpi": ("month nt_yoy", "1", "month"),
        "cn_ppi": ("month ppi_yoy ppi_mp_yoy ppi_cg_yoy", "1", "month"),
        "cn_gdp": ("quarter gdp_yoy", "1", "quarter"),
        "cn_pmi": ("month pmi010000 pmi010400 pmi010500 pmi010600 pmi010700 pmi010800 "
                   "pmi011400 pmi020100 pmi020200 pmi030000", "1", "month"),
        "cn_trade_summary": ("month export_usd_wan import_usd_wan trade_balance_usd_wan export_yoy import_yoy "
                             "export_ytd_usd_wan import_ytd_usd_wan export_ytd_yoy import_ytd_yoy source fetched_at",
                             "1", "month"),
        "cn_trade_detail": ("month stat_type dimension item flow value_cny_yi value_yoy qty qty_unit "
                            "qty_yoy note source_url fetched_at", "1", "month stat_type dimension item flow"),
        "cn_trade_release_raw": ("month url title text fetched_at", "1", "month url"),
        "cn_realestate": ("month investment_ytd investment_ytd_yoy construction_area_ytd construction_area_ytd_yoy "
                          "starts_area_ytd starts_area_ytd_yoy completion_area_ytd completion_area_ytd_yoy "
                          "sales_area_ytd sales_area_ytd_yoy sales_amount_ytd sales_amount_ytd_yoy funds_ytd "
                          "funds_ytd_yoy for_sale_area_end for_sale_area_end_yoy", "1", "month"),
        "cn_house_price": ("month new_yoy_index new_mom_index used_yoy_index used_mom_index", "1", "month"),
        "oil_global": ("symbol date close", "symbol IN ('BRENT','WTI')", "symbol date"),
        "us_tycr": ("date y10 y2", "1", "date"),
        "fx_daily": ("trade_date bid_close", "1", "trade_date"),
        "shibor": ("date on", "1", "date"),
        "margin": ("trade_date rzye rqye", "1", "trade_date"),
        "moneyflow_hsgt": ("trade_date north_money", "1", "trade_date"),
    },
    "paper": {
        "daily": ("ts_code trade_date open high low close vol pct_chg", CODES, "ts_code trade_date"),
        "adj_factor": ("ts_code trade_date adj_factor", CODES, "ts_code trade_date"),
        "trade_cal": CALENDAR,
        "fund_daily": ("ts_code trade_date amount", "1", "ts_code trade_date"),
        "etf_share_daily": ("ts_code trade_date shares", "1", "ts_code trade_date"),
        "index_daily": ("ts_code trade_date close high low pct_chg", "ts_code='000001.SH'", "ts_code trade_date"),
    },
}


PAPER_STATE = {
    "daily_snapshot": ("trade_date n_signals n_opened n_closed realized_pnl open_value open_cost n_open",
                       "1", "trade_date"),
    "signal_pool": ("id signal_date strategy ts_code name category close_raw pct_chg heavy vol_confirm "
                    "to_upper entry_date entry_price_raw entry_price_adj shares stop_line_adj status skip_reason off_low",
                    "1", "id"),
    "trades": ("id signal_id ts_code name strategy entry_date exit_date entry_price_raw exit_price_raw "
               "shares cost proceeds pnl ret days reason", "1", "id"),
    "manual_account": ("id initial_capital cash created_at", "id=1", "id"),
    "manual_snapshot": ("trade_date cash market_value net_value realized_pnl n_open bought_today sold_today",
                        "1", "trade_date"),
    "manual_trades": ("id position_id ts_code name source entry_date exit_date entry_price_raw exit_price_raw "
                      "shares cost proceeds pnl ret days reason", "1", "id"),
    "manual_positions": ("id ts_code name source exec_type entry_date entry_price_adj entry_price_raw "
                         "shares cost stop_line_adj status exit_pending trigger_date trigger_price_raw trigger_reason",
                         "status='open'", "id"),
}


def ro_uri(path):
    return path.resolve(strict=True).as_uri() + "?mode=ro"


def get_codes(args):
    if args.codes_file:
        codes = set(args.codes_file.read_text(encoding="utf-8-sig").split())
    else:
        return []
    if not codes or any(not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", code)
                        for code in codes):
        raise ValueError("expected a nonempty list of exchange-qualified stock codes")
    return sorted(codes)


def copy_table(con, table, columns, predicate, index, *, schema="src", params=()):
    names = columns.split()
    types = {row[1]: row[2].upper() for row in con.execute(f'PRAGMA {schema}.table_info("{table}")')}
    # Preserve source affinities without importing source DDL, constraints or triggers.
    allowed_types = {"TEXT", "INTEGER", "REAL", "NUMERIC", "BLOB", "BIGINT", "DOUBLE", ""}
    if not all(name in types and types[name] in allowed_types for name in names):
        raise ValueError(f"unexpected source schema for {table}")
    definitions = ", ".join(f'"{name}" {types[name]}' for name in names)
    projection = ", ".join(f'"{name}"' for name in names)
    con.execute(f'CREATE TABLE "{table}" ({definitions})')
    count = con.execute(
        f'INSERT INTO "{table}" ({projection}) SELECT {projection} FROM {schema}."{table}" WHERE {predicate}',
        params,
    ).rowcount
    keys = ", ".join(f'"{name}"' for name in index.split())
    con.execute(f'CREATE INDEX "consumer_{table}" ON "{table}" ({keys})')
    return count


def macro_coverage(con):
    """Use the slowest daily series; calendar, monthly and quarterly data have their own cadence."""
    maxima = {}
    for table, (columns, _, _) in SPECS["macro"].items():
        field = next(name for name in columns.split() if name in ("date", "trade_date", "month", "quarter"))
        value, = con.execute(f'SELECT MAX("{field}") FROM "{table}"').fetchone()
        maxima[table] = value
    return maxima


def macro_effective_day(maxima):
    for table, value in maxima.items():
        if value is None:
            raise ValueError(f"macro table {table} is empty or has no date")
    daily = ("oil_global", "us_tycr", "fx_daily", "shibor", "margin", "moneyflow_hsgt")
    return min(yyyymmdd(str(maxima[table]).replace("-", "")) for table in daily)


def export(args):
    start = time.monotonic()
    source = ro_uri(args.source_db)
    codes = get_codes(args)
    target = args.output.resolve()
    if target.suffix not in {".db", ".sqlite", ".sqlite3"}:
        raise ValueError("output must be a SQLite file (.db, .sqlite or .sqlite3)")
    protected = {
        path.resolve() for path in (
            args.source_db, args.paper_db, stock_db_path(), board_db_path(),
            data_path("stock.db"), data_path("board_strength.db"), data_path("paper_sim.db"),
        )
    }
    if target in protected or args.codes_file and target == args.codes_file.resolve():
        raise ValueError("output overlaps an input")
    if any(Path(f"{target}{suffix}").exists() for suffix in ("-journal", "-wal", "-shm")):
        raise ValueError("output has SQLite sidecar files")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".part", dir=target.parent)
    os.close(fd)
    staged = Path(name)
    coverage = {}
    try:
        with closing(sqlite3.connect(staged.as_uri(), uri=True)) as con:
            con.execute(f"PRAGMA page_size={PAGE_SIZE}")
            con.execute(f"PRAGMA max_page_count={MAX_BYTES // PAGE_SIZE}")
            con.execute("PRAGMA temp_store=FILE")
            con.execute("PRAGMA cache_size=-8192")
            con.execute("PRAGMA trusted_schema=OFF")
            con.execute("ATTACH DATABASE ? AS src", (source,))
            con.execute("PRAGMA src.cache_size=-8192")
            if args.consumer == "paper":
                con.execute("ATTACH DATABASE ? AS sim", (ro_uri(args.paper_db),))
                con.execute("PRAGMA sim.cache_size=-4096")
            con.execute("CREATE TEMP TABLE requested_codes(code TEXT NOT NULL PRIMARY KEY)")
            con.executemany("INSERT INTO requested_codes VALUES (?)", ((code,) for code in codes))
            con.commit()
            with con:
                con.execute("BEGIN")
                if args.consumer == "paper":
                    con.execute(
                        "INSERT INTO requested_codes "
                        "SELECT ts_code FROM sim.signal_pool UNION SELECT ts_code FROM sim.manual_positions "
                        "UNION SELECT ts_code FROM sim.manual_trades WHERE true "
                        "ON CONFLICT(code) DO NOTHING"
                    )
                code_count = con.execute("SELECT COUNT(*) FROM requested_codes").fetchone()[0]
                specs = SPECS[args.consumer].copy()
                if args.consumer == "paper" and args.from_date:
                    # Keep the last usable earlier quote for each code. A suspended stock can
                    # still need this quote when the consumer values its earliest snapshot.
                    con.execute("CREATE TEMP TABLE prior_quotes(code TEXT PRIMARY KEY, trade_date TEXT)")
                    con.execute(
                        "INSERT INTO prior_quotes "
                        "SELECT code, (SELECT trade_date FROM src.daily "
                        "WHERE ts_code=code AND trade_date<? AND close>0 ORDER BY trade_date DESC LIMIT 1) "
                        "FROM requested_codes", (args.from_date,)
                    )
                    for table in ("daily", "adj_factor"):
                        cols, _, index = specs[table]
                        specs[table] = (
                            cols, f"{CODES} AND (trade_date>=? OR (ts_code, trade_date) "
                            "IN (SELECT code, trade_date FROM prior_quotes))", index
                        )
                counts = {}
                for table, spec in specs.items():
                    params = (args.from_date,) if args.from_date and table in {"daily", "adj_factor"} else ()
                    counts[table] = copy_table(con, table, *spec, params=params)
                if args.consumer == "paper":
                    counts.update({table: copy_table(con, table, *spec, schema="sim")
                                   for table, spec in PAPER_STATE.items()})
                if args.consumer in {"valuation", "paper"}:
                    table = "daily_basic" if args.consumer == "valuation" else "daily"
                    con.execute(f'CREATE INDEX "consumer_{table}_date" ON "{table}" (trade_date)')
                if args.date_policy == "latest-common":
                    maxima = macro_coverage(con)
                    for table, maximum in maxima.items():
                        print(f"macro MAX {table}={maximum}", file=sys.stderr)
                    coverage["effective_day"] = macro_effective_day(maxima)
        size = staged.stat().st_size
        if size > MAX_BYTES:
            raise OverflowError("output exceeds size limit")
        os.replace(staged, target)
    finally:
        if args.consumer != "valuation":
            staged.unlink(missing_ok=True)
    return {"consumer": args.consumer, "bytes": size, "seconds": round(time.monotonic() - start, 3),
            "codes": code_count, "paper_from_date": args.from_date, "rows": counts, "path": str(target), **coverage}


def yyyymmdd(value):
    if not re.fullmatch(r"[0-9]{8}", value):
        raise argparse.ArgumentTypeError("expected YYYYMMDD")
    try:
        date(int(value[:4]), int(value[4:6]), int(value[6:]))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a valid calendar date") from exc
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="consumer", required=True)
    for consumer in SPECS:
        command = commands.add_parser(consumer)
        source_db = board_db_path() if consumer == "strength" else stock_db_path()
        command.add_argument("--source-db", type=Path, default=source_db)
        command.add_argument("--output", type=Path, default=ROOT / "reports/export" / f"{consumer}.db")
        command.add_argument("--paper-db", type=Path, default=data_path("paper_sim.db"))
        if consumer in {"site", "valuation", "paper"}:
            command.add_argument("--codes-file", type=Path, required=consumer != "paper",
                                 help="whitespace-separated exchange-qualified stock codes "
                                      "(additional codes for paper)")
        command.set_defaults(codes_file=None, from_date=None, date_policy=None)
        if consumer == "macro":
            command.add_argument("--date-policy", choices=("latest-common",))
        if consumer == "paper":
            command.add_argument("--from-date", type=yyyymmdd,
                                 help="explicit inclusive K-line lower bound for the approved publishing window")
    try:
        print(json.dumps(export(parser.parse_args()), ensure_ascii=False))
    except (OverflowError, sqlite3.Error) as exc:
        if isinstance(exc, OverflowError) or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
            parser.exit(75, f"export: SQLite size limit ({MAX_BYTES} bytes) or disk capacity reached\n")
        parser.exit(1, f"export: {exc}\n")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"export: {exc}\n")


if __name__ == "__main__":
    main()
