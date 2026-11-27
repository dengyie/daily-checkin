#!/bin/zsh
# launchd entry for the daily-checkin project's own scheduler.
# Invoked by com.mango.daily-checkin (LaunchAgents) every day at 08:10.
# This script belongs INSIDE the check-in project so scheduling logic is
# self-contained (not owned by Hermes or any external platform).
#
# Behaviour:
#   - sources the STAGING env (independent DB/log/cred; CDP_HTTP=127.0.0.1:9222
#     reuse of the logged-in profile).
#   - execs scripts/daily-checkin-cron.py which does CDP preflight itself:
#       * if 9222 is unreachable -> writes last-attempt.json with
#         reason=cdp_down and exits 3 (NO auto-launch of Chrome).
#       * holds the run lock; a second concurrent batch exits 4.
#       * runs the full business batch (--source cron), writes logs + DB.
#       * exit 0 only if every site succeeded.
set -uo pipefail

# Common tool paths that launchd's minimal env does not provide.
export PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"

ENV_FILE="${DAILY_CHECKIN_ENV_FILE:-$HOME/daily-checkin-staging/env.sh}"
if [[ ! -f "$ENV_FILE" ]]; then
  echo "FATAL: env file not found: $ENV_FILE" >&2
  exit 2
fi
set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

ROOT="${DAILY_CHECKIN_ROOT:-}"
if [[ -z "$ROOT" || ! -x "$ROOT/.venv/bin/python" ]]; then
  echo "FATAL: DAILY_CHECKIN_ROOT invalid or venv missing: ${ROOT:-}" >&2
  exit 2
fi

LOG_DIR="${DAILY_CHECKIN_LOG_DIR:-}"
[[ -n "$LOG_DIR" ]] && mkdir -p "$LOG_DIR"

cd "$ROOT" || { echo "FATAL: cannot cd $ROOT" >&2; exit 2; }
"$ROOT/.venv/bin/python" "$ROOT/scripts/daily-checkin-cron.py" --source cron "$@"
EXIT_CODE=$?

# SPA 慢渲染瞬态兜底 (2026-11-20 win 实证: relayfor/apikey.casa 单次尝试预算内
# 不收敛, 10~20s 后重跑立即成)。晨批 rc=1 (存在 FAIL) 时延迟后用 --retry-auto-fail
# 只补跑标注了 #auto-fail 的失败行, 一次, 不递归。rc=2/3/4 是 infra/preflight/锁
# 冲突, 补跑无意义, 直接放行。
# 兜底条件: ①本次调用未带 --only (retry 分支在 runner 里优先于 only, 带 --only
# 的定向跑兜底会越权重试全站); ②今日确有 #auto-fail 标注行 (0 行补跑是 no-op
# 返回 0, 若翻绿会掩盖首跑真实失败 — 假绿)。
if [[ "$EXIT_CODE" -eq 1 ]]; then
  if [[ " $* " == *" --only "* ]]; then
    echo "--only targeted run: skip auto-retry pass"
  elif "$ROOT/.venv/bin/python" "$ROOT/scripts/count-autofail-tags.py" > /tmp/autofail-count.$$ 2>/dev/null && [[ "$(cat /tmp/autofail-count.$$)" -gt 0 ]]; then
    echo "batch had FAILures; scheduling --retry-auto-fail second pass in 120s..."
    sleep 120
    "$ROOT/.venv/bin/python" "$ROOT/scripts/daily-checkin-cron.py" --source cron --retry-auto-fail "$@"
    RETRY_EXIT=$?
    echo "second pass exit=$RETRY_EXIT"
    # 业务结论以补跑后为准 (补跑全绿则视为成功); infra 错误不掩盖首次 rc=1。
    if [[ "$RETRY_EXIT" -eq 0 ]]; then
      EXIT_CODE=0
    fi
  else
    echo "no #auto-fail tagged rows; skip auto-retry pass (first-pass rc=1 stands)"
  fi
  rm -f /tmp/autofail-count.$$
fi

# 自动将最新打卡账本与状态增量同步至面板宿主(tencent-vps/tencent-lh 同机)生产 Web 看板（原子 mv，防撕裂读）
if [[ -f "${DAILY_CHECKIN_DB:-}" ]]; then
  "$ROOT/scripts/sync-db-to-panel-mac.sh" || true
fi

exit $EXIT_CODE