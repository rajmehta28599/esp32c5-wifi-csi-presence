#!/usr/bin/env bash
#
#  run_tests.sh - build and run Step 11's host unit tests with gcc (Linux).
#
#  Usage (from anywhere):
#      bash step11_count_extender/test/run_tests.sh
#      ... run_tests.sh --out DIR      # where binaries go
#                                      # (default ${TMPDIR:-/tmp}/esp32c5_step11_host_tests)
#
#  What is tested: main/reanchor.c (D-184), which includes no ESP-IDF
#  header, on SYNTHETIC lines; main/cal_sched.c (D-195), the calibration
#  slot's arithmetic. main.c is not compiled here (it needs
#  ESP-IDF). Nothing here shows anything about a real room.
#
#  -std=c11 -Wall -Wextra -Werror, as Step 10's runner. Binaries go OUTSIDE
#  the repo (the checkout is shared with Windows over NTFS).
#
set -u

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
main="$(cd "$here/../main" && pwd)"
out="${TMPDIR:-/tmp}/esp32c5_step11_host_tests"

while [ $# -gt 0 ]; do
    case "$1" in
        --out)   [ $# -ge 2 ] || { echo "--out needs a directory" >&2; exit 2; }; out="$2"; shift 2 ;;
        --out=*) out="${1#--out=}"; shift ;;
        -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
        *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
    esac
done

out="$(realpath -m -- "$out")"
case "$out" in
    "$here"/*|"$here") echo "refusing --out inside the test folder: $out" >&2; exit 2 ;;
esac
mkdir -p "$out" || exit 1

failed=()
for name in reanchor cal_sched; do
    exe="$out/test_$name"
    echo "[build] test_$name"
    # -ffp-contract=off: no fused multiply-add, so the host computes the
    # same float operations the C5 (no FPU, soft float) does.
    if ! gcc -std=c11 -O2 -Wall -Wextra -Werror -ffp-contract=off -I "$main" \
            "$here/test_$name.c" "$main/$name.c" -lm -o "$exe"; then
        failed+=("$name (compile)"); continue
    fi
    echo "[run]   test_$name"
    if ! "$exe"; then failed+=("$name"); fi
done

echo ""
if [ ${#failed[@]} -gt 0 ]; then
    echo "FAILED: ${failed[*]}"
    exit 1
fi
echo "ALL STEP 11 HOST TESTS PASSED"
exit 0
