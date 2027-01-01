#!/bin/sh
# Run the heavy always-run checks concurrently; report each and fail if any fails.
set -u
log_arch=$(mktemp)
log_alem=$(mktemp)
trap 'rm -f "$log_arch" "$log_alem"' EXIT
trap 'rm -f "$log_arch" "$log_alem"; kill ${pid_arch:-} ${pid_alem:-} 2>/dev/null; exit 130' INT TERM
skip_arch=0
skip_alem=0
skip_list=$(printf %s "${SKIP:-}" | tr -d '[:space:]')
case ",${skip_list}," in *,check-architecture,*) skip_arch=1 ;; esac
case ",${skip_list}," in *,check-alembic-heads,*) skip_alem=1 ;; esac
rc=0
if [ "$skip_arch" -eq 0 ]; then
    uv run python scripts/check_architecture.py >"$log_arch" 2>&1 &
    pid_arch=$!
else
    echo "skipping architecture check (SKIP)" >"$log_arch"
fi
if [ "$skip_alem" -eq 0 ]; then
    uv run python scripts/check_alembic_heads.py >"$log_alem" 2>&1 &
    pid_alem=$!
else
    echo "skipping alembic check (SKIP)" >"$log_alem"
fi
if [ "$skip_arch" -eq 0 ]; then
    wait "$pid_arch" || rc=1
fi
if [ "$skip_alem" -eq 0 ]; then
    wait "$pid_alem" || rc=1
fi
echo "== architecture check =="
cat "$log_arch"
echo
echo "== alembic single head =="
cat "$log_alem"
exit $rc
