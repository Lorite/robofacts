#!/usr/bin/env bash
# =============================================================================
# Shared helpers for the modular pre-flight checks
# =============================================================================
# Every check script sources this, parses key=value arguments, and exits with:
#
#   0  PASS  - verified good, right now
#   1  FAIL  - verified bad, or unverifiable (UNREADABLE IS A FAIL, never a skip)
#   3  SKIP  - genuinely not applicable to this experiment (e.g. no camera)
#
# Exit code 2 is reserved for usage errors (bad arguments), which are also a
# no-go: a check that cannot run has not passed.
#
# Design rules, each learned from an incident:
#   - Every check samples FRESH data at run time. A check that passed minutes
#     ago is worthless; T-0 means seconds before arming.
#   - "Node is up" is never evidence. Measure the data actually flowing.
#   - Unreadable == FAIL. Silence must never be mistaken for consent.
# =============================================================================

# Numbers in the C locale. Under a locale with a decimal comma (LC_NUMERIC=en_DK.UTF-8, de_DE.UTF-8, ...) awk and
# printf write 1.25 as "1,250" and read it back as 1, so a check would misjudge a rate, a value or a threshold, and
# a JSON line it prints would be invalid. Every check sources this file, so they all compute in the C locale.
export LC_NUMERIC=C

# --- exit codes ---------------------------------------------------------------
PF_PASS=0
PF_FAIL=1
PF_USAGE=2
PF_SKIP=3

# --- result helpers -----------------------------------------------------------
pf_pass() { echo "PASS: $*"; exit "$PF_PASS"; }
pf_fail() { echo "FAIL: $*"; exit "$PF_FAIL"; }
pf_skip() { echo "SKIP: $*"; exit "$PF_SKIP"; }
pf_usage_error() { echo "USAGE: $*" >&2; exit "$PF_USAGE"; }

# --- argument parsing ---------------------------------------------------------
# Checks are called as:  check.sh topic=/poses min_hz=85
# pf_parse_args "$@" populates PF_ARG_<key>; pf_arg <key> [default] reads it.
declare -A PF_ARGS=()

pf_parse_args() {
    local kv
    for kv in "$@"; do
        case "$kv" in
            --help|-h) pf_print_help; exit 0 ;;
            *=*) PF_ARGS["${kv%%=*}"]="${kv#*=}" ;;
            *) pf_usage_error "arguments must be key=value (got '$kv')" ;;
        esac
    done
}

# Abort unless every named argument was supplied.
#
# This MUST be called from the check's main shell, before the pf_arg reads.
# pf_arg is almost always used as CF="$(pf_arg cf)", i.e. inside a command
# substitution, so an `exit` from within it only kills that subshell and the
# check carries on with an empty value - it still fails, but with a misleading
# message and the wrong exit code.
pf_require_args() {
    local key
    local -a missing=()
    for key in "$@"; do
        [ -n "${PF_ARGS[$key]+x}" ] || missing+=("$key=")
    done
    [ ${#missing[@]} -gt 0 ] && pf_usage_error "missing required argument(s): ${missing[*]}"
    return 0
}

pf_arg() {
    local key="$1" default="${2-}"
    if [ -n "${PF_ARGS[$key]+x}" ]; then
        printf '%s' "${PF_ARGS[$key]}"
    elif [ $# -ge 2 ]; then
        printf '%s' "$default"
    else
        pf_usage_error "missing required argument '$key='"
    fi
}

# Checks override this to document themselves; run_preflight.sh --list uses it.
pf_print_help() { echo "${PF_HELP:-No help available for this check.}"; }

# --- measurement helpers ------------------------------------------------------
# Numeric comparison without relying on bash arithmetic (values are floats).
#   pf_ge <a> <b>  -> true when a >= b
pf_ge() { awk -v a="$1" -v b="$2" 'BEGIN{exit !(a>=b)}'; }

# --- process counting ---------------------------------------------------------
# Ourselves and everything we run inside of (the driver, the shell, the VS Code
# server). A process-counting check must never count these: the check script's
# own argv contains the very patterns it searches for, so a naive `pgrep -f`
# always finds at least itself and reports a phantom leftover.

# Parent PID of <pid>, read from /proc rather than by forking ps.
#
# Fewer forks matters here: every fork is itself a process that inherits our
# command line and can show up in the pgrep results below. /proc is also
# authoritative inside the container, where `ps -o ppid=` on the top-level shell
# reports 0 because its real parent lives outside the PID namespace.
#
# Returns non-zero when the process is gone.
pf_ppid() {
    local stat
    stat="$(cat "/proc/$1/stat" 2>/dev/null)" || return 1
    [ -z "$stat" ] && return 1
    # Fields: pid (comm) state ppid ... — comm may contain spaces and ')', so
    # strip everything through the LAST ') ' before splitting.
    stat="${stat##*) }"
    set -- $stat
    printf '%s' "${2:-}"
}

declare -A PF_ANCESTORS=()
pf_init_ancestors() {
    local probe=$$ guard=0
    while [ -n "$probe" ] && [ "$probe" -gt 1 ] 2>/dev/null && [ "$guard" -lt 64 ]; do
        PF_ANCESTORS["$probe"]=1
        probe="$(pf_ppid "$probe")" || break
        guard=$((guard + 1))
    done
}

# True when <pid> is us, one of our ancestors, or one of our descendants.
#
# Descendants matter as much as ancestors here: `n="$(pf_count_processes ...)"`
# forks a subshell that INHERITS this script's argv, so pgrep finds a second
# process whose command line contains the pattern. It is not an ancestor, so an
# ancestors-only filter still reports a phantom leftover.
#
# Siblings are deliberately NOT excluded: a stale node launched earlier from the
# same terminal is exactly what this is meant to catch.
pf_is_own_process() {
    local pid="$1" probe="$1" guard=0
    [ -n "${PF_ANCESTORS[$pid]+x}" ] && return 0
    while [ -n "$probe" ] && [ "$probe" -gt 1 ] 2>/dev/null && [ "$guard" -lt 64 ]; do
        [ "$probe" = "$$" ] && return 0
        probe="$(pf_ppid "$probe")" || return 1
        guard=$((guard + 1))
    done
    return 1
}

# Count processes whose command line contains <pattern>, excluding our own
# process tree. Always echoes an integer.
#
# The existence re-checks are not paranoia. pgrep reports a snapshot, and our
# own short-lived forks (command substitution, process substitution) inherit
# this script's command line, so they MATCH the pattern and can exit before we
# can walk their parent chain. Without the re-check a vanished fork is
# indistinguishable from a real leftover, which produced an intermittent false
# NO-GO - reproducible inside the dev container, invisible on the host.
# A process that no longer exists cannot be holding the camera or a UDP port.
#   pf_count_processes <pattern>
pf_count_processes() {
    local pattern="$1" pid count=0
    [ ${#PF_ANCESTORS[@]} -eq 0 ] && pf_init_ancestors
    while read -r pid; do
        [ -z "$pid" ] && continue
        [ -d "/proc/$pid" ] || continue          # already gone when we looked
        pf_is_own_process "$pid" && continue
        [ -d "/proc/$pid" ] || continue          # exited while we walked its chain
        count=$((count + 1))
    done < <(pgrep -f -- "$pattern" 2>/dev/null)
    printf '%d' "$count"
}
