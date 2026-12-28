#!/usr/bin/env bash
# Tests the age and size limits of deploy/backup.sh (prune_old_backups), without
# a database or age: the function is taken from the script as shipped.
#   tests/backup_prune.sh
set -euo pipefail
cd "$(dirname "$0")/.."

fn="$(mktemp)"
work="$(mktemp -d)"
trap 'rm -rf "$work" "$fn"' EXIT
sed -n '/^prune_old_backups() {/,/^}/p' deploy/backup.sh > "$fn"
[ -s "$fn" ] || { echo "prune_old_backups not found in deploy/backup.sh"; exit 1; }
# shellcheck disable=SC1090
source "$fn"

fail=0
check() {   # description, condition result
    if [ "$2" = yes ]; then echo "ok   $1"; else echo "FAIL $1"; fail=1; fi
}
exists() { [ -e "$1" ] && echo yes || echo no; }

NOW="$(date +%s)"
DAY=86400
MB=$((1024 * 1024))
# make <name> <megabytes-as-bytes> <days-old>
make() {
    local f="$work/$1"
    head -c "$2" /dev/zero > "$f"
    touch -d "@$((NOW - $3 * DAY))" "$f"
    echo "$f"
}

# 1. Age: over 30 days goes, inside stays, the newest is never removed.
a40=$(make branchwarden-20260101-000000.tar.age 100 40)
a10=$(make branchwarden-20260201-000000.tar.age 100 10)
new=$(make branchwarden-20260301-000000.tar.age 100 0)
prune_old_backups "$work" "$new" 30 0 >/dev/null
check "age: 40-day backup removed" "$([ -e "$a40" ] && echo no || echo yes)"
check "age: 10-day backup kept" "$(exists "$a10")"
check "age: newest kept" "$(exists "$new")"

# 2. Size: over the cap, the oldest go first until the total is within it.
rm -f "$work"/*
s1=$(make branchwarden-20260101-000000.tar.age "$MB" 3)
s2=$(make branchwarden-20260102-000000.tar.age "$MB" 2)
s3=$(make branchwarden-20260103-000000.tar.age "$MB" 1)
prune_old_backups "$work" "$s3" 0 2 >/dev/null
check "size: oldest removed when 3 MB is over a 2 MB cap" "$([ -e "$s1" ] && echo no || echo yes)"
check "size: the rest kept once within the cap" "$([ -e "$s2" ] && [ -e "$s3" ] && echo yes || echo no)"

# 3. The newest is never removed, even alone over the cap or past the age limit.
rm -f "$work"/*
only=$(make branchwarden-20260301-000000.tar.age $((3 * MB)) 400)
prune_old_backups "$work" "$only" 30 1 >/dev/null
check "newest kept although over the size cap and the age limit" "$(exists "$only")"

# 4. Symlinks and other files are left alone.
rm -f "$work"/*
outside="$(mktemp)"; trap 'rm -rf "$work" "$fn" "$outside"' EXIT
head -c 100 /dev/zero > "$outside"; touch -d "@$((NOW - 400 * DAY))" "$outside"
ln -s "$outside" "$work/branchwarden-20251201-000000.tar.age"
other="$work/notes.txt"; head -c 100 /dev/zero > "$other"; touch -d "@$((NOW - 400 * DAY))" "$other"
new=$(make branchwarden-20260301-000000.tar.age 100 0)
prune_old_backups "$work" "$new" 30 1 >/dev/null
check "symlink to an old file is not followed or removed" "$([ -L "$work/branchwarden-20251201-000000.tar.age" ] && [ -e "$outside" ] && echo yes || echo no)"
check "other files are left alone" "$(exists "$other")"

if [ "$fail" -eq 0 ]; then echo "backup prune: all checks passed"; else echo "backup prune: FAILED"; exit 1; fi
