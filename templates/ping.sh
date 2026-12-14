#!/usr/bin/env bash
set -euo pipefail
umask 077

# Detach from any controlling terminal so `timeout` + `agy` never trigger SIGTTIN/SIGTTOU
# when ping.sh is invoked interactively (cron already has no controlling terminal).
if [[ -z ${PING_DETACHED:-} ]] && command -v setsid >/dev/null 2>&1; then
    if { : </dev/tty; } 2>/dev/null; then
        exec env PING_DETACHED=1 setsid -w -- "$0" "$@" </dev/null
    fi
fi

export PATH="$HOME/.local/bin:$HOME/bin:/usr/local/bin:/usr/bin:/bin"
cd -- "$(dirname -- "$0")"

if [[ -f ./account.env ]]; then
    set -a
    # shellcheck disable=SC1091
    . ./account.env
    set +a
fi

exec 9>.lock
flock -n 9 || exit 0

AGY="${AGY_BIN:-$HOME/.local/bin/agy}"
AGY_HOME="${AGY_HOME:-$HOME}"
AGY_CLI_DISABLE_AUTO_UPDATE="${AGY_CLI_DISABLE_AUTO_UPDATE:-true}"
GEMINI_MODEL="${AGY_GEMINI_MODEL:-gemini-4-neon-low}"
GEMINI_EFFORT="${AGY_GEMINI_EFFORT:-low}"
CLAUDE_MODEL="${AGY_CLAUDE_MODEL:-claude-sonnet-5-5-low}"
CLAUDE_EFFORT="${AGY_CLAUDE_EFFORT:-low}"
PROMPT="${AGY_PROMPT:-hi}"
LOG_LINES=2000

log() { printf '%s  %s\n' "$(date -u +%FT%TZ)" "$*" >>keepalive.log; }
schedule() {
    local target=$1 val=$2
    printf '%s\n' "$val" >"next-run.${target}.tmp" && mv "next-run.${target}.tmp" "next-run.${target}"
}

read_reset() {
    AGY_BIN="$AGY" \
    AGY_HOME="$AGY_HOME" \
    AGY_CLI_DISABLE_AUTO_UPDATE="$AGY_CLI_DISABLE_AUTO_UPDATE" \
    timeout -k 3 35 python3 ./reset.py "$1" </dev/null
}

trim_log() {
    if [[ -f keepalive.log ]] && (( $(wc -l <keepalive.log) > LOG_LINES )); then
        tail -n "$LOG_LINES" keepalive.log >keepalive.log.tmp && mv keepalive.log.tmp keepalive.log
    fi
}

ping_once() {
    local model=$1 effort=$2 latest_file=$3
    local rc=0
    timeout -k 10s 120s env \
        HOME="$AGY_HOME" \
        DBUS_SESSION_BUS_ADDRESS="" \
        SSH_CONNECTION="${SSH_CONNECTION:-1}" \
        AGY_CLI_DISABLE_AUTO_UPDATE="$AGY_CLI_DISABLE_AUTO_UPDATE" \
        "$AGY" \
        --model "$model" \
        --effort "$effort" \
        --disable-slash-commands \
        --output-format json \
        -p "$PROMPT" </dev/null >"$latest_file" 2>&1 || rc=$?

    if (( rc != 0 )); then
        PING_FAIL_REASON="exit=${rc}"
        return "$rc"
    fi

    local conv_id="" status_val="" parsed=""
    if parsed=$(python3 -c '
import json, sys
try:
    d = json.load(open(sys.argv[1]))
    print(d.get("status", ""))
    print(d.get("conversation_id", ""))
except Exception:
    sys.exit(1)
' "$latest_file" 2>/dev/null); then
        status_val=$(printf '%s\n' "$parsed" | sed -n '1p')
        conv_id=$(printf '%s\n' "$parsed" | sed -n '2p')
    fi

    if [[ -n $conv_id ]]; then
        timeout -k 3 15 env \
            HOME="$AGY_HOME" \
            DBUS_SESSION_BUS_ADDRESS="" \
            SSH_CONNECTION="${SSH_CONNECTION:-1}" \
            AGY_CLI_DISABLE_AUTO_UPDATE="$AGY_CLI_DISABLE_AUTO_UPDATE" \
            "$AGY" conversations clean --yes "$conv_id" </dev/null >/dev/null 2>&1 || true
    fi

    if [[ $status_val != SUCCESS ]]; then
        PING_FAIL_REASON="status=${status_val:-unknown}"
        return 1
    fi

    PING_FAIL_REASON=""
    return 0
}

run_target() {
    local target=$1 model=$2 effort=$3 force=$4
    local next_file="next-run.${target}"
    local refresh_file="refresh-since.${target}"
    local usage_retry_file="usage-retry.${target}"
    local ping_retry_file="ping-retry.${target}"
    local latest_file="latest.${target}.log"
    local now due=0

    now=$(date +%s)
    if [[ -f $next_file ]]; then read -r due <"$next_file" || due=0; fi
    [[ $due =~ ^[0-9]+$ ]] || due=0

    if (( ! force && now < due )); then
        return 0
    fi

    if (( ! force )); then
        local reset_info="" reset reset_iso remaining
        local usage_ok=0
        if reset_info=$(read_reset "$target"); then
            usage_ok=1
        elif [[ ! -f $usage_retry_file ]]; then
            sleep 2
            if reset_info=$(read_reset "$target"); then
                usage_ok=1
            fi
        fi

        if (( ! usage_ok )); then
            now=$(date +%s)
            schedule "$target" "$((now + 300))"
            if [[ -f $usage_retry_file ]]; then
                log "FAIL  [${target}] agy usage check failed after 5m retry; retry in five minutes"
            else
                printf '%s\n' "$now" >"$usage_retry_file"
                log "WARN  [${target}] agy usage check failed twice; retry in five minutes"
            fi
            return 1
        fi
        rm -f "$usage_retry_file"
        read -r reset reset_iso remaining <<<"$reset_info"

        now=$(date +%s)
        if (( reset > now )); then
            schedule "$target" "$((reset + 60))"
            rm -f "$refresh_file" "$ping_retry_file"
            log "OK  [${target}] verified five-hour reset=${reset_iso} (${reset}) remaining=${remaining}"
            return 0
        fi

        if [[ -f $refresh_file ]]; then
            local since=0
            read -r since <"$refresh_file" || since=0
            [[ $since =~ ^[0-9]+$ ]] || since=0
            if (( since > 0 && now - since < 300 )); then
                schedule "$target" "$((now + 60))"
                return 0
            fi
            rm -f "$refresh_file"
            schedule "$target" "$((now + 1800))"
            log "FAIL  [${target}] five-hour reset not populated after ping; retry in thirty minutes"
            return 1
        fi
    fi

    PING_FAIL_REASON=""
    local ping_ok=0
    if ping_once "$model" "$effort" "$latest_file"; then
        ping_ok=1
    elif [[ ! -f $ping_retry_file ]]; then
        sleep 2
        if ping_once "$model" "$effort" "$latest_file"; then
            ping_ok=1
        fi
    fi

    now=$(date +%s)
    if (( ! ping_ok )); then
        if [[ -f $ping_retry_file ]]; then
            schedule "$target" "$((now + 600))"
            log "FAIL  [${target}] model=${model} ${PING_FAIL_REASON:-failed} after 5m retry; retry in ten minutes"
        else
            printf '%s\n' "$now" >"$ping_retry_file"
            schedule "$target" "$((now + 300))"
            log "WARN  [${target}] model=${model} ${PING_FAIL_REASON:-failed} twice; retry in five minutes"
        fi
        return 1
    fi
    rm -f "$usage_retry_file" "$ping_retry_file"

    sleep 2
    local reset_info reset reset_iso remaining
    if reset_info=$(read_reset "$target" 2>/dev/null); then
        read -r reset reset_iso remaining <<<"$reset_info"
        if (( reset > now )); then
            rm -f "$refresh_file"
            schedule "$target" "$((reset + 60))"
            log "OK  [${target}] model=${model} effort=${effort} reset=${reset_iso} (${reset}) remaining=${remaining}"
            return 0
        fi
    fi

    printf '%s\n' "$now" >"$refresh_file"
    schedule "$target" "$((now + 60))"
    log "OK  [${target}] model=${model} effort=${effort} exit=0 (verifying reset)"
    return 0
}

force=0
if [[ ${1:-} == --now ]]; then
    force=1
fi

overall_rc=0
run_target gemini "$GEMINI_MODEL" "$GEMINI_EFFORT" "$force" || overall_rc=1
run_target claude "$CLAUDE_MODEL" "$CLAUDE_EFFORT" "$force" || overall_rc=1
trim_log
exit "$overall_rc"
