#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
ROOT=/home/qwenpaw/stocks
OUT=$ROOT/reports/rehearsal
HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
PY=$ROOT/venv/bin/python
MIB=1048576
level=L1 day= parallel=0 apply=0 min_available=512 min_running=256 memsw_guard=128
plan() {
  if (( apply )); then return; fi
  printf 'DRY RUN: %s。默认不触碰 UAT；--apply 只允许在 UAT 本机。\n' "$level"
  if (( parallel )); then printf '依次执行单条 board/etf/market，再测三组两两并发；无需三条同时。\n'; fi
  exit 0
}
trap 'rc=$?; printf "演练失败 (exit=%s)，停止本级，不重试；保留报告和 hold 状态。\n" "$rc" >&2; exit "$rc"' ERR

available() { awk '/^MemAvailable:/{print int($2/1024)}' /proc/meminfo; }
host_sample() { awk '/^(MemAvailable|SwapTotal|SwapFree):/{print $1,$2}' /proc/meminfo; }
oom_count() { awk '$1=="oom_kill"{print $2; found=1} END{if(!found) exit 1}' /proc/vmstat; }
hold() { [[ $(cat "$ROOT/control/mode") == hold ]]; }

sample() {
  local value combined rss swap
  read -r value < "$cg/memory.usage_in_bytes" || return 1
  read -r combined < "$cg/memory.memsw.usage_in_bytes" || return 1
  rss=$(awk '$1=="total_rss"{print $2}' "$cg/memory.stat") || return 1
  [[ $value =~ ^[0-9]+$ && $combined =~ ^[0-9]+$ && $rss =~ ^[0-9]+$ ]] || return 1
  swap=$(( combined > value ? combined - value : 0 ))
  if (( baseline < 0 )); then baseline=$swap; memsw_base=$combined; fi
  if (( combined-memsw_base > memsw_delta )); then memsw_delta=$((combined-memsw_base)); fi
  if (( swap-baseline > delta )); then delta=$((swap-baseline)); fi
  if (( rss > rss_peak )); then rss_peak=$rss; fi
  if (( value > charged_peak )); then charged_peak=$value; fi
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$(date -Is)" "$(available)" "$value" "$combined" "$rss" "$memsw_delta" "$delta" >> "$trial/samples.tsv"
  (( memsw_delta <= memsw_guard*MIB && delta <= memsw_guard*MIB ))
}

measure() {
  local name=$1 limit=$2 deadline=$3 action=$4
  shift 4
  local trial="$RUN/$name" unit="sa-rehearsal-$name-$(date +%s%N)" pid cg=
  local start baseline=-1 memsw_base=0 memsw_delta=0 delta=0 rss_peak=0 charged_peak=0 rc=0 fail= startup=0 worker_code=
  local oom_before oom_after final_charge
  oom_before=$(oom_count)
  hold; (( $(available) >= min_available ))
  mkdir -m 0700 "$trial"
  host_sample > "$trial/host-before.txt"
  printf 'time\tavailable_mib\tmemory_bytes\tmemsw_bytes\trss_bytes\tpeak_memsw_delta_bytes\tpeak_swap_delta_bytes\n' > "$trial/samples.tsv"
  start=$SECONDS
  systemd-run --quiet --scope --unit "$unit" -p "MemoryMax=${limit}M" \
    "$BASH" "$HERE/09_rehearsal_lowmem.sh" --worker "$trial" "$limit" "$day" "$action" "$@" \
    > "$trial/worker.log" 2>&1 &
  pid=$!
  trap 'systemctl stop "$unit.scope" >/dev/null 2>&1 || true; wait "$pid" 2>/dev/null || true; exit 130' INT TERM HUP
  # Do not start work before the controller is found and the first sample is saved.
  while [[ ! -s $trial/cgroup ]]; do
    if ! kill -0 "$pid" 2>/dev/null; then fail=scope_start; break; fi
    if (( ++startup >= 20 )); then fail=scope_start; break; fi
    sleep 0.5
  done
  if [[ -z $fail ]]; then
    read -r cg < "$trial/cgroup"
    if [[ $cg != /sys/fs/cgroup/* || ! -r $cg/memory.memsw.usage_in_bytes ]]; then fail=missing_memsw
    elif ! sample; then fail=initial_sample
    else : > "$trial/go"; fi
  fi
  while [[ -z $fail && ! -s $trial/done ]]; do
    if ! kill -0 "$pid" 2>/dev/null; then fail=scope_exit
    elif ! hold; then fail=not_hold
    elif (( $(available) < min_running )); then fail=host_memory
    elif (( SECONDS-start >= deadline )); then fail=timeout
    elif ! sample; then fail=swap_or_sampling
    else sleep 2; fi
  done
  if [[ -z $fail ]]; then
    if ! hold || (( $(available) < min_running )) || ! sample; then fail=final_guard
    else
      read -r worker_code < "$trial/done"
      if [[ $worker_code != 0 ]]; then fail=workload_exit; fi
      if [[ -r $cg/memory.failcnt ]]; then cat "$cg/memory.failcnt" > "$trial/memory.failcnt"; fi
      oom_after=$(oom_count) || oom_after=unavailable
      printf '%s %s\n' "$oom_before" "$oom_after" > "$trial/oom-counter.txt"
      if [[ $oom_after != "$oom_before" ]]; then fail=host_oom_counter; fi
      if [[ -r $cg/memory.oom_control ]] && awk '$1=="oom_kill" && $2>0{hit=1} END{exit !hit}' "$cg/memory.oom_control"; then fail=oom; fi
    fi
  fi
  if [[ -z $fail ]]; then
    if ! read -r charged_peak < "$cg/memory.max_usage_in_bytes"; then
      systemctl stop "$unit.scope" >/dev/null 2>&1 || true; wait "$pid" 2>/dev/null || true; return 1
    fi
    : > "$trial/ack"; wait "$pid" || rc=$?
  else
    if [[ -n $cg && -r $cg/memory.max_usage_in_bytes ]]; then
      read -r final_charge < "$cg/memory.max_usage_in_bytes" || final_charge=0
      if [[ $final_charge =~ ^[0-9]+$ ]] && (( final_charge > charged_peak )); then charged_peak=$final_charge; fi
    fi
    systemctl stop "$unit.scope" >/dev/null 2>&1 || kill -TERM "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
    rc=1
  fi
  trap - INT TERM HUP
  host_sample > "$trial/host-after.txt"
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$name" "$((SECONDS-start))" "$rss_peak" "$charged_peak" "$memsw_delta" "$delta" "$rc" "${fail:-none}" | tee -a "$RUN/summary.tsv"
  (( rc == 0 ))
}

worker() {
  local trial=$1 limit=$2 work_day=$3 action=$4
  shift 4
  local mountpoint group cg code=0
  group=$(awk -F: '$2 ~ /(^|,)memory(,|$)/{print $3; exit}' /proc/self/cgroup)
  mountpoint=$(awk '$3=="cgroup" && $4 ~ /(^|,)memory(,|$)/{print $2; exit}' /proc/mounts)
  [[ -n $group && $mountpoint == /sys/fs/cgroup/* ]]
  cg="$mountpoint$group"
  [[ $(cat "$cg/memory.limit_in_bytes") == "$((limit*MIB))" && -r $cg/memory.memsw.usage_in_bytes ]]
  printf '%s\n' "$cg" > "$trial/cgroup.part"; mv -- "$trial/cgroup.part" "$trial/cgroup"
  while [[ ! -e $trial/go ]]; do sleep 0.1; done
  # Mount changes are private to this worker; production data is read-only in this namespace.
  unshare --mount --propagation private "$BASH" "$HERE/09_rehearsal_lowmem.sh" --sandbox "$trial" "$work_day" "$action" "$@" || code=$?
  printf '%s\n' "$code" > "$trial/done.part"; mv -- "$trial/done.part" "$trial/done"
  while [[ ! -e $trial/ack ]]; do sleep 0.1; done
  return "$code"
}

sandbox() {
  local trial=$1 work_day=$2 action=$3
  shift 3
  hold
  grep -Eq ':[^:]*memory[^:]*:.*sa-rehearsal-' /proc/self/cgroup
  mount -n --bind "$ROOT/data" "$ROOT/data"
  mount -n -o remount,bind,ro "$ROOT/data"
  findmnt -n -o OPTIONS --mountpoint "$ROOT/data" | grep -Eq '(^|,)ro(,|$)'
  mkdir -m 0700 "$trial/artifacts"
  chown qwenpaw:qwenpaw "$trial/artifacts"
  chmod 0711 "$RUN" "$trial"
  if [[ $action == prep || $action == single || $action == pair ]]; then
    "$BASH" "$HERE/10_rehearsal_2030.sh" --work "$trial" "$work_day" "$action" "$@"
    return
  fi
  cd "$ROOT/repo"
  local -a command
  case "$action" in
    L1) command=(-c 'import pandas,numpy,tushare,matplotlib,sqlite3') ;;
    L2)
      local codes
      codes=$(sqlite3 -readonly "$ROOT/data/stock.db" "SELECT group_concat(ts_code,',') FROM (SELECT DISTINCT ts_code FROM daily WHERE trade_date='$work_day' ORDER BY ts_code LIMIT 500)")
      [[ $(awk -F, '{print NF}' <<< "$codes") == 500 ]]
      command=(-m app.cli screen --strategy golden_bull_position_rating --codes "$codes" --date "$work_day" --lookback-days 200 --database "$ROOT/data/stock.db" --output "$trial/artifacts/screen.md") ;;
    L3) command=(-m app.cli screen --strategy golden_bull_position_rating --universe a_share --date "$work_day" --lookback-days 200 --database "$ROOT/data/stock.db" --output "$trial/artifacts/screen.md") ;;
    *) return 64 ;;
  esac
  /usr/bin/time -f 'max_rss_kib=%M elapsed_s=%e exit=%x' -o "$trial/process.time" \
    runuser -u qwenpaw -- env -i PATH=/usr/bin:/bin HOME="$trial/artifacts" TMPDIR="$trial/artifacts" TZ=Asia/Shanghai \
    MPLCONFIGDIR="$trial/artifacts" PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
    "$PY" "${command[@]}" > "$trial/process.out"
  if [[ $action != L1 ]]; then
    "$PY" - "$trial/process.out" "$work_day" "$action" <<'PY'
import json, sys
from pathlib import Path
value = json.loads(Path(sys.argv[1]).read_text())
assert value["ok"] and str(value["trade_date"]).replace("-", "") == sys.argv[2]
assert value["input_count"] == 500 if sys.argv[3] == "L2" else value["input_count"] > 500
PY
  fi
}

main() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --level) level=${2:?需指定 L1、L2 或 L3}; shift 2 ;;
      --day) day=${2:?需指定 YYYYMMDD}; shift 2 ;;
      --min-available) min_available=${2:?}; shift 2 ;;
      --min-running) min_running=${2:?}; shift 2 ;;
      --memsw-guard) memsw_guard=${2:?}; shift 2 ;;
      --parallel) parallel=1; shift ;;
      --apply) apply=1; shift ;;
      --dry-run) apply=0; shift ;;
      *) printf '未知参数: %s\n' "$1" >&2; exit 64 ;;
    esac
  done
  [[ $level =~ ^L[123]$ && ( -z $day || $day =~ ^[0-9]{8}$ ) ]]
  plan
  [[ $EUID == 0 && -d $ROOT/control && -d $ROOT/data && ! -e /sys/fs/cgroup/cgroup.controllers ]]
  for cmd in systemd-run systemctl unshare mount findmnt flock sqlite3 runuser; do command -v "$cmd" >/dev/null; done
  [[ -x /usr/bin/time && -x $PY && ! -L $ROOT/reports && ! -L $OUT ]]
  # Open existing lock read-only. Never wait on a running import.
  exec 9< "$ROOT/control/queue.lock"; flock -n 9
  hold; host_sample; (( $(available) >= min_available ))
  local today open
  today=$(TZ=Asia/Shanghai date +%Y%m%d)
  if [[ -z $day ]]; then day=$(sqlite3 -readonly "$ROOT/data/stock.db" "SELECT max(trade_date) FROM daily WHERE trade_date<'$today'"); fi
  [[ $day =~ ^[0-9]{8}$ && $day < $today ]]
  open=$(sqlite3 -readonly "$ROOT/data/stock.db" "SELECT count(*) FROM trade_cal WHERE cal_date='$day' AND is_open=1")
  (( open > 0 ))
  mkdir -p -m 0711 "$OUT"; chmod 0711 "$OUT"; RUN=$(mktemp -d "$OUT/run-$day-XXXXXX")
  export RUN; chmod 0711 "$RUN"
  printf 'case\telapsed_s\tsampled_peak_rss_bytes\tpeak_charge_bytes\tpeak_memsw_delta_bytes\tpeak_swap_delta_bytes\texit\treason\n' > "$RUN/summary.tsv"
  case "$level" in
    L1) measure L1 128 30 L1 ;;
    L2) measure L1 128 30 L1; measure L2 192 45 L2 ;;
    L3) measure L1 128 30 L1; measure L2 192 45 L2; measure L3 256 90 L3 ;;
  esac
  if (( parallel )); then
    source "$HERE/10_rehearsal_2030.sh"
    run_2030
  fi
  printf '演练报告目录: %s\n' "$RUN"
}
case "${1:-}" in
  --worker|--sandbox)
    [[ $EUID == 0 && ${2:-} == "$OUT"/run-*/* ]] || exit 77
    sub=$1; shift
    if [[ $sub == --worker ]]; then worker "$@"; else sandbox "$@"; fi ;;
  *) main "$@" ;;
esac
