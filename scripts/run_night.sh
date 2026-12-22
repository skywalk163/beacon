#!/usr/bin/env sh
# 灯台 Beacon · 真环境夜跑启动脚本（V-2）
#
# 契约：
#   1) 先跑 `beacon preflight`（五类真服务只读预检），未通过直接退出，不启动夜跑；
#   2) 通过后跑 `beacon run-night`（真 provider 编排循环）；
#   3) 产物落到 reports/night-<date>/：
#        preflight.json       -- preflight 结构化报告（无令牌值）
#        run_night.json       -- run-night 结构化结果
#        run_night.log        -- 人类可读输出
#        daily.md             -- 晨报原文（来自数据根 reports/daily.md）
#        beacon.log           -- 审计日志副本
#        orchestrator_state.json -- 编排状态副本
#        hive_cards.json / hive_results/ / lightmem_records.json
#                             -- 若数据根 evidence/ 提供真服务证据则一并归档
#        service_requests.jsonl -- 脱敏请求 trace（T-0970 零网关证据，reqtrace 产出）
#
# 环境变量（全部可选；token 只走环境变量，不落盘）：
#   BEACON_CODE_ROOT    含 beacon 包的代码根（默认脚本上一级目录）
#   BEACON_DATA_ROOT    goals/drafts/state/reports 所在数据根（默认同代码根）
#   BEACON_REPORT_DIR   产物目录（默认 $BEACON_DATA_ROOT/reports/night-<date>）
#   BEACON_RUN_DATE     夜跑日期标签（默认 date +%Y-%m-%d）
#   BEACON_PYTHON       Python 解释器（默认 python）
#   BEACON_MAX_ITERATIONS / BEACON_MAX_HOURS / BEACON_INTERVAL
#   BEACON_VERIFY       "1"（默认）时跑完调用 verify_night_run.py 生成结论；
#                       存在 service_requests.jsonl 时再跑 verify_nogateway.py（T-0970）
#   BEACON_RUN_MODE     "cycle"（T-1167 分钟级模拟）时给两个验收器透传 --mode cycle；
#                       未设/其他值保持标准夜跑语义（不传 --mode）
#   BEACON_CONFIG       可选：指向数据根内 beacon.yaml（避免误读代码仓配置）
#   BEACON_LIGHTMEM_TOKEN / BEACON_HARNESS_TOKEN 等由调用方环境注入，脚本不打印
#
# 说明：真实夜跑期间还需要真实 agent/worker 领取并完成 hive 卡片，以及把
# hive res 结果桥接回数据根 results/<tid>.json（V-1 closer 只扫本地 results）。
# 这些属于运行环境/服务侧，不在本脚本里伪造；没有 worker 时 run-night 会按
# idle/超时如实退出，验收器也会如实报未达成。
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
CODE_ROOT=${BEACON_CODE_ROOT:-$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)}
DATA_ROOT=${BEACON_DATA_ROOT:-$CODE_ROOT}
DATE_LABEL=${BEACON_RUN_DATE:-$(date +%Y-%m-%d)}
REPORT_DIR=${BEACON_REPORT_DIR:-$DATA_ROOT/reports/night-$DATE_LABEL}
PY=${BEACON_PYTHON:-python}
MAX_ITERATIONS=${BEACON_MAX_ITERATIONS:-12}
MAX_HOURS=${BEACON_MAX_HOURS:-}
INTERVAL=${BEACON_INTERVAL:-}
VERIFY=${BEACON_VERIFY:-1}
# T-1167：分钟级模拟（cycle）由调用方 env BEACON_RUN_MODE=cycle 注入；
# 只有该模式才给验收器透传 --mode cycle，标准夜跑语义逐字不变。
RUN_MODE=${BEACON_RUN_MODE:-night}
MODE_ARGS=""
if [ "$RUN_MODE" = "cycle" ]; then
  MODE_ARGS="--mode cycle"
fi
export RUN_MODE MODE_ARGS

# T-1166 Windows 兼容：CODE_ROOT 在 Windows 是 POSIX 风格路径（G:/...），
# Windows Python 的 PYTHONPATH 用分号分隔且不认 POSIX 盘符路径；优先用调用方
# 已注入的原生 PYTHONPATH（run_night_with_mock.py 传的是 Windows 格式），
# 仅当未注入时才用 CODE_ROOT 兜底（POSIX 环境）。
if [ -z "${PYTHONPATH:-}" ]; then
  PYTHONPATH="$CODE_ROOT"
fi
export PYTHONPATH
# T-1047：Windows 计划任务/非交互进程默认 cp936 控制台编码，hive 状态 JSON
# 含 Unicode 符号时会 UnicodeEncodeError 导致 preflight 假红；统一 UTF-8。
PYTHONUTF8=${PYTHONUTF8:-1}
PYTHONIOENCODING=${PYTHONIOENCODING:-utf-8}
export PYTHONUTF8 PYTHONIOENCODING
# T-1047：closer 写 lightmem 记录要求 tenant/user 非空（不静默用空值）。
# 非交互/计划任务进程可能没有这两个变量，按部署约定回落但不写进日志。
if [ -z "${BEACON_LIGHTMEM_TENANT:-}" ]; then
  BEACON_LIGHTMEM_TENANT=$(basename "$CODE_ROOT")
  export BEACON_LIGHTMEM_TENANT
fi
if [ -z "${BEACON_LIGHTMEM_USER:-}" ]; then
  BEACON_LIGHTMEM_USER="${USER:-${USERNAME:-$(id -un 2>/dev/null || echo operator)}}"
  export BEACON_LIGHTMEM_USER
fi
if [ -n "${BEACON_CONFIG:-}" ]; then
  export BEACON_CONFIG
fi

mkdir -p "$DATA_ROOT/goals" "$DATA_ROOT/drafts" "$DATA_ROOT/results" \
  "$DATA_ROOT/state" "$DATA_ROOT/reports" "$DATA_ROOT/evidence" || exit 1

# T-0970 零网关证据：reqtrace 只认 BEACON_TRACE_PATH；每次夜跑全新 trace，
# 不追加历史残留（旧文件先清掉，保证证据只来自本次运行）。
TRACE_JSONL="$DATA_ROOT/evidence/service_requests.jsonl"
rm -f "$TRACE_JSONL"
export BEACON_TRACE_PATH="$TRACE_JSONL"
REPORT_DIR=${BEACON_REPORT_DIR:-$DATA_ROOT/reports/night-$DATE_LABEL}
mkdir -p "$REPORT_DIR" || exit 1
# 切到数据根：V-1 部分模块（dispatcher/report）把审计写到相对 cwd 的
# beacon.log，切到数据根可保证日志与业务数据都落在数据根而不污染代码仓。
cd "$DATA_ROOT" || exit 1

echo "[run_night] code=$CODE_ROOT data=$DATA_ROOT report=$REPORT_DIR"

# 0) 值守凭据状态（T-1018）：只归档脱敏来源/长度，绝不写值。
#    真正的取值由 `beacon.cli` 启动时的 credential.load_into_environ() 完成，
#    所以这里只做证据留档；缺凭据时 preflight 会明确报错。
"$PY" -m beacon.credential --status --json \
  > "$REPORT_DIR/credentials.json" 2> "$REPORT_DIR/credentials.err" || true
if [ -s "$REPORT_DIR/credentials.err" ]; then
  cat "$REPORT_DIR/credentials.err" >&2
fi

# 1) 真服务连通性预检：未通过不启动夜跑
PREFLIGHT_JSON="$REPORT_DIR/preflight.json"
"$PY" -m beacon.cli preflight --root "$DATA_ROOT" --json \
  > "$PREFLIGHT_JSON" 2> "$REPORT_DIR/preflight.err"
PREFLIGHT_RC=$?
if [ "$PREFLIGHT_RC" -ne 0 ]; then
  echo "[run_night] preflight 未通过（rc=${PREFLIGHT_RC}），拒绝启动夜跑。" >&2
  if [ -s "$REPORT_DIR/preflight.err" ]; then
    cat "$REPORT_DIR/preflight.err" >&2
  fi
  # T-1019：无人值守时没人看 stderr，预检失败必须走告警通道留痕。
  "$PY" -m beacon.alert --level error \
    --title 'beacon preflight 未通过，夜跑未启动' \
    --message "preflight rc=${PREFLIGHT_RC}；详见 $PREFLIGHT_JSON" \
    --alerts-path "$DATA_ROOT/alerts.jsonl" \
    --log-file "$DATA_ROOT/beacon.log" > /dev/null 2>&1 || true
  exit "$PREFLIGHT_RC"
fi
echo "[run_night] preflight 通过"

# 2) 真夜跑：run-night 循环（JSON 结果 + 人类可读日志双写）
RUN_JSON="$REPORT_DIR/run_night.json"
RUN_LOG="$REPORT_DIR/run_night.log"
set -- --root "$DATA_ROOT" --json --max-iterations "$MAX_ITERATIONS"
if [ -n "$MAX_HOURS" ]; then
  set -- "$@" --max-hours "$MAX_HOURS"
fi
if [ -n "$INTERVAL" ]; then
  set -- "$@" --interval "$INTERVAL"
fi

"$PY" -m beacon.cli run-night "$@" > "$RUN_JSON" 2> "$RUN_LOG"
RUN_RC=$?

# 3) 归档产物
if [ -f "$DATA_ROOT/reports/daily.md" ]; then
  cp "$DATA_ROOT/reports/daily.md" "$REPORT_DIR/daily.md"
fi
if [ -f "$DATA_ROOT/beacon.log" ]; then
  cp "$DATA_ROOT/beacon.log" "$REPORT_DIR/beacon.log"
fi
if [ -f "$DATA_ROOT/state/orchestrator.json" ]; then
  cp "$DATA_ROOT/state/orchestrator.json" "$REPORT_DIR/orchestrator_state.json"
fi
if [ -d "$DATA_ROOT/evidence" ]; then
  if [ -f "$DATA_ROOT/evidence/hive_cards.json" ]; then
    cp "$DATA_ROOT/evidence/hive_cards.json" "$REPORT_DIR/hive_cards.json"
  fi
  if [ -f "$DATA_ROOT/evidence/lightmem_records.json" ]; then
    cp "$DATA_ROOT/evidence/lightmem_records.json" "$REPORT_DIR/lightmem_records.json"
  fi
  if [ -f "$TRACE_JSONL" ]; then
    cp "$TRACE_JSONL" "$REPORT_DIR/service_requests.jsonl"
  fi
  if [ -d "$DATA_ROOT/evidence/hive_results" ]; then
    mkdir -p "$REPORT_DIR/hive_results"
    cp "$DATA_ROOT/evidence/hive_results/"*.json "$REPORT_DIR/hive_results/" 2>/dev/null || true
  fi
fi

# 4) 可选验收（有证据文件时自动跑）
# T-1047 退出码语义：
#   0  = 夜跑成功且验收通过（或 BEACON_VERIFY=0 明确跳过验收）
#   20 = 夜跑成功但验收未通过（verify_night_run / verify_nogateway rc≠0）
#   21 = 夜跑成功但验收不可得（缺 hive_cards.json / service_requests.jsonl，无法执行对应验收）
#   其余 = 夜跑失败（preflight/run-night 原退出码），与「夜跑成功但验收问题」区分开
VERIFY_RC=0
NOGATEWAY_RC=0
VERIFY_UNAVAILABLE=""
if [ "$VERIFY" = "1" ]; then
  if [ -f "$REPORT_DIR/hive_cards.json" ]; then
    "$PY" "$SCRIPT_DIR/verify_night_run.py" "$REPORT_DIR" --json $MODE_ARGS \
      > "$REPORT_DIR/verify.json" 2> "$REPORT_DIR/verify.err"
    VERIFY_RC=$?
    [ -s "$REPORT_DIR/verify.err" ] && cat "$REPORT_DIR/verify.err" >&2
    echo "[run_night] verify rc=${VERIFY_RC}（见 $REPORT_DIR/verify.json）"
  else
    VERIFY_UNAVAILABLE="hive_cards.json"
    echo "[run_night] verify 不可得：缺少 $REPORT_DIR/hive_cards.json" >&2
  fi
else
  echo "[run_night] BEACON_VERIFY=${VERIFY}，跳过验收"
fi

if [ "$RUN_RC" -ne 0 ]; then
  echo "[run_night] 夜跑失败：run-night 退出码 $RUN_RC" >&2
  exit "$RUN_RC"
fi

# 5) 零网关验收（T-0970）：P0 门禁 + 零网关判据，有 trace 证据时自动跑
if [ "$VERIFY" = "1" ]; then
  if [ -f "$REPORT_DIR/service_requests.jsonl" ] || [ "$RUN_MODE" = "cycle" ]; then
    "$PY" "$SCRIPT_DIR/verify_nogateway.py" "$REPORT_DIR" --json $MODE_ARGS \
      > "$REPORT_DIR/verify_nogateway.json" 2> "$REPORT_DIR/verify_nogateway.err"
    NOGATEWAY_RC=$?
    [ -s "$REPORT_DIR/verify_nogateway.err" ] && cat "$REPORT_DIR/verify_nogateway.err" >&2
    echo "[run_night] verify_nogateway rc=${NOGATEWAY_RC}（见 $REPORT_DIR/verify_nogateway.json）"
  else
    [ -z "$VERIFY_UNAVAILABLE" ] && VERIFY_UNAVAILABLE="service_requests.jsonl"
    echo "[run_night] verify_nogateway 不可得：缺少 $REPORT_DIR/service_requests.jsonl" >&2
  fi
fi

if [ "$VERIFY_RC" -ne 0 ] || [ "$NOGATEWAY_RC" -ne 0 ]; then
  echo "[run_night] 夜跑成功但验收未通过（verify rc=${VERIFY_RC}，verify_nogateway rc=${NOGATEWAY_RC}）" >&2
  exit 20
fi
if [ -n "$VERIFY_UNAVAILABLE" ]; then
  echo "[run_night] 夜跑成功但验收不可得（缺 ${VERIFY_UNAVAILABLE}）" >&2
  exit 21
fi
echo "[run_night] 完成：$REPORT_DIR"
exit 0