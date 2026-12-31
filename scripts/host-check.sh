#!/usr/bin/env bash
# DragonOS host check: which lane tools exist on this host.
# Prints "<tool>: OK <version>" or "<tool>: MISSING" per tool, then "summary: <ok>/<total>".
# Always exits 0; a missing tool is a result, not an error.
set -u

ok=0
total=0
have_timeout=0
command -v timeout >/dev/null 2>&1 && have_timeout=1

# run a command with a 10 s limit when `timeout` exists; first output line only
ver() {
  if [ "$have_timeout" -eq 1 ]; then
    timeout 10 "$@" 2>&1 </dev/null | head -n 1
  else
    "$@" 2>&1 </dev/null | head -n 1
  fi
}

report() { # label, version-string-or-empty-for-missing
  total=$((total + 1))
  if [ -n "${2:-}" ]; then
    ok=$((ok + 1))
    printf '%s: OK %s\n' "$1" "$2"
  else
    printf '%s: MISSING\n' "$1"
  fi
}

# check <label> <version-arg> <candidate>...  (first candidate found wins)
check() {
  label=$1; varg=$2; shift 2
  for cand in "$@"; do
    if command -v "$cand" >/dev/null 2>&1 || { [ "${cand#./}" != "$cand" ] && [ -x "$cand" ]; }; then
      v=$(ver "$cand" $varg)
      # the Windows Store python3 stub is on PATH but is not an interpreter
      case "$v" in *"was not found"*) continue ;; esac
      [ -z "$v" ] && v="(found, no version output)"
      report "$label" "$cand $v"
      return
    fi
  done
  report "$label" ""
}

check claude --version claude
check node --version node
check npm --version npm
check python3 --version python3
check chromium --version chromium chromium-browser google-chrome
check gradle --version gradle ./gradlew

# playwright: never installs (--no-install)
if command -v npx >/dev/null 2>&1; then
  v=$(ver npx --no-install playwright --version)
  case "$v" in
    Version*|[0-9]*) report playwright "$v" ;;
    *) report playwright "" ;;
  esac
else
  report playwright ""
fi

check piper --version piper
check tailscale --version tailscale

echo "summary: $ok/$total"
exit 0
