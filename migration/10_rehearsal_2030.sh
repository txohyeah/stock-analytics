#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
ROOT=/home/qwenpaw/stocks
PY=$ROOT/venv/bin/python
trap 'rc=$?; printf "20:30 回放中止 (exit=%s)，保留报告，不改调度。\n" "$rc" >&2; exit "$rc"' ERR

run_2030() {
  local f
  for f in check_etf_sentinel_cron.py sync_etf_sentinel.py sync_board_strength.py cron-original.txt; do
    [[ -f $OUT/fixtures/$f && ! -L $OUT/fixtures/$f ]]
  done
  [[ -s $ROOT/control/tushare.token ]]
  # Each market pass starts from the same baseline. Preparation is measured separately.
  local bytes free
  bytes=$(stat -c %s "$ROOT/data/stock.db")
  free=$(df -PB1 "$OUT" | awk 'NR==2{print $4}')
  (( free >= 2*bytes + 2*MIB*1024 ))
  measure prep_baseline 128 900 prep baseline
  measure single_board 256 180 single board
  measure single_etf 256 90 single etf
  measure prep_market_1 128 900 prep market
  measure single_market 256 240 single market
  measure pair_board_etf 256 180 pair board etf
  measure prep_market_2 128 900 prep market
  measure pair_board_market 256 240 pair board market
  measure prep_market_3 128 900 prep market
  measure pair_etf_market 256 240 pair etf market
}

prep() {
  local step=$1 base="$RUN/stock-baseline.db" work="$RUN/market-work"
  case "$step" in
    baseline)
      sqlite3 -readonly -cmd '.timeout 60000' "$ROOT/data/stock.db" ".backup '$base'"
      [[ $(sqlite3 "$base" 'PRAGMA journal_mode=DELETE;') == delete ]]
      chmod 0400 "$base"
      mkdir -m 0700 -p "$work"/{data,home}
      cp -a -- "$ROOT/repo/app" "$work/app"
      chown -R qwenpaw:qwenpaw "$work"
      ;;
    market)
      rm -f -- "$work/data/stock.db" "$work/data/stock.db-wal" "$work/data/stock.db-shm" "$work/data/stock.db-journal"
      cp --reflink=auto -- "$base" "$work/data/stock.db"
      chown qwenpaw:qwenpaw "$work/data/stock.db"; chmod 0600 "$work/data/stock.db"
      ;;
    *) return 64 ;;
  esac
}

job() {
  local f=$1 scratch="$trial/artifacts/$1"
  mkdir -m 0700 "$scratch"; chown qwenpaw:qwenpaw "$scratch"
  local -a clean=(env -i PATH=/usr/bin:/bin "HOME=$scratch" "TMPDIR=$scratch" "MPLCONFIGDIR=$scratch" TZ=Asia/Shanghai PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1)
  case "$f" in
    board|etf)
      if [[ $f == board ]]; then
        sqlite3 -readonly -cmd '.timeout 60000' "$ROOT/data/board_strength.db" ".backup '$scratch/board_strength.db'"
        chown qwenpaw:qwenpaw "$scratch/board_strength.db"
      fi
      for name in check_etf_sentinel_cron.py sync_etf_sentinel.py sync_board_strength.py cron-original.txt; do
        install -m 0400 -o qwenpaw -g qwenpaw "$ROOT/reports/rehearsal/fixtures/$name" "$scratch/$name"
      done
      /usr/bin/time -f 'max_rss_kib=%M elapsed_s=%e exit=%x' -o "$trial/$f.time" \
        runuser -u qwenpaw -- "${clean[@]}" "$PY" - "$ROOT" "$scratch" "$day" "$f" <<'PY'
from pathlib import Path
import importlib, sqlite3, sys, types

root, scratch = map(Path, sys.argv[1:3])
day, kind = sys.argv[3:]
iso_day = f"{day[:4]}-{day[4:6]}-{day[6:]}"
sys.path[:0] = [str(scratch), str(root / "repo")]
# Inject the local SQLite transport before importing either production publisher.
with sqlite3.connect(scratch / "d1-simulator.sqlite") as out:
    out.row_factory = sqlite3.Row

    def execute(_db, sql):
        cursor = out.execute(sql)
        return True, [dict(r) for r in cursor.fetchall()], {}, []

    def batch(db, statements):
        for statement in statements:
            execute(db, statement)

    sys.modules["cf_d1"] = types.SimpleNamespace(find_db=lambda: "rehearsal-only",
                                                 execute_sql=execute, exec_list=batch)
    if kind == "board":
        b = importlib.import_module("scripts.board_strength_db")
        db = scratch / "board_strength.db"
        with sqlite3.connect(db) as board:
            fixture = board.execute(
                "SELECT code,name,value,zt_count FROM board_strength WHERE date=? "
                "AND source IN ('live','direct') ORDER BY rank,name", (iso_day,)).fetchall()
            if len(fixture) < 100:
                raise SystemExit("该日板块历史快照不足 100 行，换有完整历史快照的真实交易日")
            board.execute("DELETE FROM board_strength WHERE date>?", (iso_day,))
            board.execute("DELETE FROM mainline_state WHERE date>?", (iso_day,))
        b.DB, b.STOCK_DB = db, root / "data/stock.db"
        b.latest_trade_date = lambda: iso_day
        b.fetch_live = lambda: fixture

        def blocked(*_args, **_kwargs):
            raise RuntimeError("历史回放不允许退回实时供应商")

        b.direct_snapshot = blocked
        b.snapshot()
        mainline = importlib.import_module("scripts.mainline_monitor")
        sys.argv = ["mainline_monitor.py", "--db", str(db), "--run", iso_day]
        mainline.main()
        publish = importlib.import_module("sync_board_strength")
        publish.SRC = db
        out.execute(publish.DDL)
        sys.argv = ["sync_board_strength.py", "--days", "7", "--require-date", day, "--verify"]
    else:
        guard = importlib.import_module("check_etf_sentinel_cron")
        sys.argv = ["check_etf_sentinel_cron.py", "--file", str(scratch / "cron-original.txt")]
        if guard.main() != 0:
            raise SystemExit("原调度文本未通过 ETF 校验")
        publish = importlib.import_module("sync_etf_sentinel")
        stock = root / "data/stock.db"

        def bounded_connect(*_args, **_kwargs):
            con = sqlite3.connect(stock.as_uri() + "?mode=ro", uri=True)
            con.execute(f"CREATE TEMP VIEW fund_daily AS SELECT * FROM main.fund_daily WHERE trade_date <= '{day}'")
            con.execute("PRAGMA query_only=ON")
            return con

        publish.SRC = stock
        publish.sqlite3 = types.SimpleNamespace(connect=bounded_connect)
        out.execute(publish.DDL)
        sys.argv = ["sync_etf_sentinel.py", "--days", "7", "--verify"]
    if publish.main() != 0:
        raise SystemExit("历史结果本地读回失败")
    if kind == "etf" and not out.execute("SELECT 1 FROM etf_sentinel_daily WHERE date=?", (day,)).fetchone():
        raise SystemExit("ETF 历史日期不足，不能把其他交易日结果计为通过")
PY
      ;;
    market)
      local token
      IFS= read -r token < "$ROOT/control/tushare.token"
      [[ $token =~ ^[a-zA-Z0-9_-]+$ ]]
      cd "$RUN/market-work"
      # Pass the secret only on stdin, not argv. Drop raw supplier responses.
      printf '%s\n' "$token" | /usr/bin/time -f 'max_rss_kib=%M elapsed_s=%e exit=%x' -o "$trial/$f.time" \
        runuser -u qwenpaw -- "${clean[@]}" "DB_DRIVER=sqlite" "DB_SQLITE_PATH=$PWD/data/stock.db" \
        /bin/bash -c 'IFS= read -r TUSHARE_TOKEN; export TUSHARE_TOKEN; exec "$@"' _ \
        "$PY" -m app.cli sync market --start "$day" --end "$day" --mode daily >/dev/null 2>&1
      unset token
      local t status base
      base=$(sqlite3 -readonly "$RUN/stock-baseline.db" 'SELECT coalesce(max(id),0) FROM sync_run;')
      for t in daily daily_basic adj_factor moneyflow; do
        status=$(sqlite3 -readonly "$PWD/data/stock.db" "SELECT status FROM sync_run WHERE id>$base AND dataset='$t' AND start_date='$day' AND end_date='$day' ORDER BY id DESC LIMIT 1;")
        [[ $status == success ]]
      done
      ;;
    *) return 64 ;;
  esac
}

pair() {
  local left=$1 right=$2 a b rc=0 code status
  (trap 'printf "%s\n" "$?" > "$trial/$left.status.part"; mv "$trial/$left.status.part" "$trial/$left.status"' EXIT
    job "$left") >"$trial/$left.log" 2>&1 & a=$!
  (trap 'printf "%s\n" "$?" > "$trial/$right.status.part"; mv "$trial/$right.status.part" "$trial/$right.status"' EXIT
    job "$right") >"$trial/$right.log" 2>&1 & b=$!
  while :; do
    for status in "$trial/$left.status" "$trial/$right.status"; do
      if [[ -s $status ]]; then read -r code < "$status"; (( code == 0 )) || return "$code"; fi
    done
    if [[ -s $trial/$left.status && -s $trial/$right.status ]]; then break; fi
    if [[ ! -s $trial/$left.status ]]; then kill -0 "$a" 2>/dev/null || return 1; fi
    if [[ ! -s $trial/$right.status ]]; then kill -0 "$b" 2>/dev/null || return 1; fi
    sleep 0.2
  done
  wait "$a" || rc=$?; wait "$b" || rc=$?; return "$rc"
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  if [[ ${1:-} == --work ]]; then
    [[ $EUID == 0 && ${2:-} == "$ROOT/reports/rehearsal"/run-*/* && ${3:-} =~ ^[0-9]{8}$ ]]
    [[ $(cat "$ROOT/control/mode") == hold ]]
    grep -Eq ':[^:]*memory[^:]*:.*sa-rehearsal-' /proc/self/cgroup
    findmnt -n -o OPTIONS --mountpoint "$ROOT/data" | grep -Eq '(^|,)ro(,|$)'
    trial=$2 day=$3 action=$4; shift 4
    case "$action" in
      prep) prep "$@" ;;
      single) job "$1" >"$trial/$1.log" 2>&1 ;;
      pair) pair "$@" ;;
      *) exit 64 ;;
    esac
  else
    exec "$BASH" "$HERE/09_rehearsal_lowmem.sh" --parallel "$@"
  fi
fi
