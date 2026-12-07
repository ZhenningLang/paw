#!/usr/bin/env bash
# Paw end-to-end acceptance.
#
# The run-level gate: it exercises the shipped writers and the cache component the
# way a user does instead of re-implementing their steps. Everything runs against a
# sandbox HOME, so the real ~/.config/paw is never read or written.
#
# Assertions read paw.log and the filesystem, never the tmux pane. The paste script's
# `tmux send-keys` carries no -t, so its target follows the attached client's active
# pane; scraping a detached test session couples the result to whatever else runs in
# this tmux server and goes flaky. paw.log records exactly which text was handed to
# send-keys, which is the same evidence without the coupling.
#
# Usage: acceptance.sh [repo_root]

set -uo pipefail

REPO_ROOT="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
cd "$REPO_ROOT" || exit 1

PASS=0
FAIL=0
PNG_MAGIC=$'\x89PNG\r\n\x1a\n'

ok()   { printf '  ok   - %s\n' "$1"; PASS=$((PASS + 1)); }
bad()  { printf '  FAIL - %s\n' "$1" >&2; FAIL=$((FAIL + 1)); }
step() { printf '\n== %s\n' "$1"; }

# ---------------------------------------------------------------- real-cache guard
#
# Phase 00 had a guard like this and no later phase kept one. It belongs at run level
# because this script is what spawns real detached cleaner processes, and a detached
# child outliving its sandbox is exactly the shape that could reach the real cache.
#
# (The real cache's modes did change during this project -- 1711 files went 0644 -> 0600
# -- but that was a deliberate one-off the user asked for, taken with a rollback
# snapshot, not something a guard should have caught. This guard is about accidents.)
#
# Strictly read-only: `find` and `stat` walk the directory and read metadata. Nothing
# here opens a file, so it cannot alter the images either.
REAL_PAW_DIR="$HOME/.config/paw"
GUARD_BEFORE="$(mktemp)"
GUARD_AFTER="$(mktemp)"

snapshot_real_paw() {
    # paw.log / paw.pid / paw.sock legitimately change while Paw is in use.
    find "$REAL_PAW_DIR" -mindepth 1 \
        ! -name 'paw.log' ! -name 'paw.pid' ! -name 'paw.sock' ! -name 'paw_cache.lock' \
        -exec stat -f '%N|%i|%p|%z' {} + 2>/dev/null | sort > "$1"
}

check_real_paw_untouched() {
    step "real cache guard: nothing under $REAL_PAW_DIR may change"
    if [ ! -d "$REAL_PAW_DIR" ]; then
        ok "no real Paw directory on this machine; nothing to guard"
        return
    fi
    snapshot_real_paw "$GUARD_AFTER"
    if diff -q "$GUARD_BEFORE" "$GUARD_AFTER" >/dev/null; then
        ok "$(wc -l < "$GUARD_BEFORE" | tr -d ' ') real entries unchanged (name, inode, mode, size)"
    else
        bad "the real Paw directory changed during this run:"
        diff "$GUARD_BEFORE" "$GUARD_AFTER" | head -20 >&2
    fi
}

[ -d "$REAL_PAW_DIR" ] && snapshot_real_paw "$GUARD_BEFORE"

make_sandbox() {
    local box
    box="$(mktemp -d)"
    mkdir -p "$box/.config/paw/images" "$box/bin"
    cp "$REPO_ROOT/paw_cache.py" "$box/.config/paw/paw_cache.py"
    cp "$REPO_ROOT/paw-tmux-paste.sh" "$box/.config/paw/paw-tmux-paste.sh"
    chmod +x "$box/.config/paw/paw-tmux-paste.sh"
    printf '%s' "$box"
}

stub_tools() {
    local bin="$1" mode="$2" payload="${3:-}" count="${4:-1}"
    case "$mode" in
        image)
            printf '#!/bin/sh\nif [ "$1" = "-" ]; then exit 0; fi\nprintf "\\211PNG\\r\\n\\032\\n" > "$1"\nhead -c 1016 /dev/zero | tr "\\0" x >> "$1"\nexit 0\n' > "$bin/pngpaste"
            printf '#!/bin/sh\nprintf "0\\n"\n' > "$bin/osascript"
            printf '#!/bin/sh\nprintf ""\n' > "$bin/pbpaste"
            ;;
        text)
            printf '#!/bin/sh\nexit 1\n' > "$bin/pngpaste"
            printf '#!/bin/sh\nprintf "0\\n"\n' > "$bin/osascript"
            printf '#!/bin/sh\nprintf "%%s" "%s"\n' "$payload" > "$bin/pbpaste"
            ;;
        finder)
            # The lister's answer for files copied in Finder: the usable count on the first
            # line, the line to type on the second (already quoted the way the lister does it).
            printf '#!/bin/sh\nexit 1\n' > "$bin/pngpaste"
            printf '#!/bin/sh\nprintf "%%s\\n%%s\\n" "%s" "%s"\n' "$count" "$payload" > "$bin/osascript"
            printf '#!/bin/sh\nprintf X\n' > "$bin/pbpaste"
            ;;
        longtext)
            printf '#!/bin/sh\nexit 1\n' > "$bin/pngpaste"
            printf '#!/bin/sh\nprintf "0\\n"\n' > "$bin/osascript"
            printf '#!/bin/sh\nhead -c 1000000 /dev/zero | tr "\\0" a\n' > "$bin/pbpaste"
            ;;
    esac
    chmod +x "$bin"/*
}

write_config() {
    cat > "$1/.config/paw/config.json" <<JSON
{"paste_image":{"save_directory":"$1/.config/paw/images","max_cache_bytes":$2,"cleanup_enabled":true}}
JSON
}

# Every tmux call here goes to a PRIVATE server (-L), never the user's.
#
# This matters more than it looks: paw-tmux-paste.sh calls `tmux send-keys -l`
# with no -t, so the text lands in the attached client's active pane. Driving the
# script from a detached session on the *shared* server therefore types the
# sandbox path straight into whatever terminal the user is sitting in. A private
# server has no attached client of the user's, so the writes stay contained.
ACC_TMUX_SOCKET="paw-acceptance-$$"
acctmux() { tmux -L "$ACC_TMUX_SOCKET" "$@"; }
cleanup_acc_server() { acctmux kill-server 2>/dev/null || true; }
trap cleanup_acc_server EXIT

paste_in_tmux() {
    local box="$1" session="acc$RANDOM"
    acctmux new-session -d -s "$session" -x 110 -y 12 "zsh -f" 2>/dev/null || return 1
    sleep 1.2
    acctmux run-shell -t "$session" \
        "PATH=$box/bin:\$PATH HOME=$box TMUX_TMPDIR= $box/.config/paw/paw-tmux-paste.sh"
    sleep 4
    acctmux kill-session -t "$session" 2>/dev/null || true
}

# What did the writer hand to the terminal on its last run?
last_sent() {
    grep -E 'Pasted (image|([0-9]+ )?file)' "$1/.config/paw/paw.log" 2>/dev/null | tail -1
}

# Backdated on purpose: K19 never deletes a file younger than MIN_DELETE_AGE_SECONDS, so
# a cache written this second is the case that must survive, not the case that proves
# deletion works. A real over-quota cache is months old.
mk() {
    printf '%s' "$PNG_MAGIC" > "$1"
    head -c "$2" /dev/zero | tr '\0' x >> "$1"
    touch -t 202601010101 "$1"
}

# ------------------------------------------------------------------ A6 scenarios
step "A6 the user scenarios must not regress"

box="$(make_sandbox)"; write_config "$box" 1073741824
stub_tools "$box/bin" image
paste_in_tmux "$box"
sent="$(last_sent "$box")"
if printf '%s' "$sent" | grep -qE 'Pasted image:.*[0-9]{8}_[0-9]{6}\.png' \
   && [ "$(ls -1 "$box/.config/paw/images" | wc -l | tr -d ' ')" -eq 1 ]; then
    ok "scenario 1: pasting an image saved one file and sent its path"
else
    bad "scenario 1: expected one saved image and a sent path, got: ${sent:-<nothing>}"
fi
rm -rf "$box"

box="$(make_sandbox)"; write_config "$box" 1073741824
target="$box/a file with spaces.png"; printf '%s' "$PNG_MAGIC" > "$target"
# The lister names the path as it is; the script quotes it for the shell when needed.
stub_tools "$box/bin" finder "$target"
paste_in_tmux "$box"
sent="$(last_sent "$box")"
if printf '%s' "$sent" | grep -qF "Pasted file path: '$target'"; then
    ok "scenario 2: a Finder path with spaces was sent, quoted for the shell"
else
    bad "scenario 2: the Finder path was not sent, got: ${sent:-<nothing>}"
fi
if [ -z "$(ls -A "$box/.config/paw/images")" ]; then
    ok "scenario 2: the file's icon was not saved as a PNG"
else
    bad "scenario 2: a file copy left an image in the cache"
fi
rm -rf "$box"

box="$(make_sandbox)"; write_config "$box" 1073741824
one="$box/one.png"; two="$box/two words.png"; three="$box/folder"
: > "$one"; : > "$two"; mkdir "$three"
# The lister's answer: the usable count, then the paths one per line (a folder ends in a slash).
stub_tools "$box/bin" finder "$one"$'\n'"$two"$'\n'"$three/" 3
paste_in_tmux "$box"
sent="$(last_sent "$box")"
if printf '%s' "$sent" | grep -qF "Pasted 3 file paths as a list: - $one | - $two | - $three/"; then
    ok "scenario 2b: several Finder files went in as a Markdown list, not only the first"
else
    bad "scenario 2b: several Finder files did not all arrive, got: ${sent:-<nothing>}"
fi
rm -rf "$box"

marker="/tmp/paw-acceptance-$$"; rm -f "$marker"
box="$(make_sandbox)"; write_config "$box" 1073741824
stub_tools "$box/bin" text "touch $marker\necho second"
paste_in_tmux "$box"
if [ -e "$marker" ]; then
    bad "scenario 3: multi-line clipboard text was EXECUTED"
else
    ok "scenario 3: multi-line text stayed in the buffer, unexecuted"
fi
rm -f "$marker"; rm -rf "$box"

box="$(make_sandbox)"; write_config "$box" 1073741824
# 1 MB. tmux takes only a few tens of KB as one command argument (16 KB passes, 32 KB is
# "command too long"), and the script used to hand it the whole clipboard as one. The text
# has to go in through standard input; a refusal is written to paw.log, nothing is typed.
stub_tools "$box/bin" longtext
paste_in_tmux "$box"
if grep -q 'paste-buffer failed' "$box/.config/paw/paw.log" 2>/dev/null; then
    bad "scenario 4: a 1 MB text paste was refused"
else
    ok "scenario 4: a 1 MB text paste went through the tmux buffer"
fi
rm -rf "$box"

# ------------------------------------------------------------------ A1 rm safety
step "A1 cleanup deletes only Paw's own output"

box="$(make_sandbox)"
images="$box/.config/paw/images"
for i in $(seq -w 1 10); do mk "$images/202601${i}_010101.png" 1016; done
echo "not a png"                 > "$images/20260301_010101.png"
ln -sf /etc/passwd                 "$images/20260302_020202.png"
mk "$images/_hardlink.png" 100; ln "$images/_hardlink.png" "$images/20260303_030303.png"
mkdir -p "$images/subdir";      mk "$images/subdir/inner.png" 100
mk "$images/20260305_050505.tiff" 100
mkdir -p "$images/20260306_060606.png"
mkfifo "$images/20260307_070707.png" 2>/dev/null || true
mk "$images/20260405_110005_30-50KB.png" 100
echo "my notes"                  > "$images/notes.txt"

passwd_before="$(shasum /etc/passwd | cut -d' ' -f1)"
write_config "$box" 999999999
owned="$(HOME="$box" python3 "$box/.config/paw/paw_cache.py" status --json \
    | python3 -c 'import sys,json; print(json.load(sys.stdin)["owned_bytes"])')"
write_config "$box" $(( owned * 100 / 105 ))

before="$(ls -1 "$images" | grep -cE '^202601[0-9]{2}_010101\.png$')"
HOME="$box" python3 "$box/.config/paw/paw_cache.py" clean >/dev/null 2>&1
after="$(ls -1 "$images" | grep -cE '^202601[0-9]{2}_010101\.png$')"

if [ "$after" -lt "$before" ]; then
    ok "cleanup actually deleted Paw output ($before -> $after)"
else
    bad "cleanup deleted nothing; the rest of A1 would be vacuous"
fi

survivors=0
for name in 20260301_010101.png 20260302_020202.png 20260303_030303.png \
            20260305_050505.tiff 20260306_060606.png 20260307_070707.png \
            20260405_110005_30-50KB.png notes.txt subdir _hardlink.png; do
    if [ -e "$images/$name" ] || [ -L "$images/$name" ]; then
        survivors=$((survivors + 1))
    else
        bad "cleanup removed a protected entry: $name"
    fi
done
[ "$survivors" -eq 10 ] && ok "all 10 protected entry kinds survived"
if [ "$passwd_before" = "$(shasum /etc/passwd | cut -d' ' -f1)" ]; then
    ok "/etc/passwd untouched (the symlink was not followed)"
else
    bad "/etc/passwd CHANGED"
fi
rm -rf "$box"

# ------------------------------------------------------------------ A2 boundary
step "A2 dangerous save_directory disables cleanup"

for label in documents root config_paw; do
    box="$(make_sandbox)"
    case "$label" in
        documents)  target="$box/Documents"; mkdir -p "$target" ;;
        root)       target="/" ;;
        config_paw) target="$box/.config/paw" ;;
    esac
    sentinel=""
    if [ "$target" != "/" ]; then
        sentinel="$target/acceptance-sentinel.png"
        printf '%s' "$PNG_MAGIC" > "$sentinel"
    fi
    cat > "$box/.config/paw/config.json" <<JSON
{"paste_image":{"save_directory":"$target","max_cache_bytes":1,"cleanup_enabled":true}}
JSON
    HOME="$box" python3 "$box/.config/paw/paw_cache.py" clean >/dev/null 2>&1
    rc=$?
    if [ "$rc" -eq 2 ]; then
        ok "save_directory=$label refused with rc2"
    else
        bad "save_directory=$label returned rc$rc (expected 2)"
    fi
    if [ -n "$sentinel" ] && [ ! -e "$sentinel" ]; then
        bad "save_directory=$label deleted its sentinel"
    fi
    rm -rf "$box"
done

# ------------------------------------------------------------------ A9 dry-run
step "A9 dry-run changes nothing"

box="$(make_sandbox)"; images="$box/.config/paw/images"
for i in $(seq -w 1 20); do mk "$images/202601${i}_010101.png" 1016; done
write_config "$box" 999999999
owned="$(HOME="$box" python3 "$box/.config/paw/paw_cache.py" status --json \
    | python3 -c 'import sys,json; print(json.load(sys.stdin)["owned_bytes"])')"
write_config "$box" $(( owned * 100 / 105 ))
before="$(ls -1 "$images" | wc -l | tr -d ' ')"
HOME="$box" python3 "$box/.config/paw/paw_cache.py" clean --dry-run >/dev/null 2>&1
after="$(ls -1 "$images" | wc -l | tr -d ' ')"
[ "$before" = "$after" ] && ok "dry-run left all $before files in place" \
                         || bad "dry-run removed files ($before -> $after)"
rm -rf "$box"

# ------------------------------------------------------------------ A10 exclude
step "A10 the image just pasted is never the one deleted"

box="$(make_sandbox)"; images="$box/.config/paw/images"
for i in $(seq -w 1 10); do mk "$images/202601${i}_010101.png" 1016; done
write_config "$box" 20480
stub_tools "$box/bin" image
ls -1 "$images" | sort > "$box/before.txt"
paste_in_tmux "$box"
ls -1 "$images" | sort > "$box/after.txt"
added="$(comm -13 "$box/before.txt" "$box/after.txt")"
removed="$(comm -23 "$box/before.txt" "$box/after.txt")"
if [ -n "$added" ] && [ "$added" != "$removed" ]; then
    ok "added '$added', deleted '$removed' -- the new image survived"
else
    bad "the newly pasted image was deleted by its own cleanup"
fi
rm -rf "$box"

# ------------------------------------------------------------------ K17 contract
step "K17 check-quota answers are directly usable by writers"

check_row() {
    local label="$1" config="$2" size="$3" want_rc="$4" want_allowed="$5"
    local sandbox payload rc allowed
    sandbox="$(mktemp -d)"; mkdir -p "$sandbox/.config/paw/images"
    printf '%s' "$config" > "$sandbox/.config/paw/config.json"
    payload="$(HOME="$sandbox" python3 "$REPO_ROOT/paw_cache.py" check-quota --size "$size" --json 2>&1)"
    rc=$?
    allowed="$(printf '%s' "$payload" | python3 -c 'import sys,json; print(json.load(sys.stdin)["allowed"])' 2>/dev/null)"
    if [ "$rc" = "$want_rc" ] && [ "$allowed" = "$want_allowed" ]; then
        ok "$label -> rc$rc allowed=$allowed"
    else
        bad "$label -> rc$rc allowed=$allowed (expected rc$want_rc allowed=$want_allowed)"
    fi
    rm -rf "$sandbox"
}
check_row "normal"            '{"paste_image":{}}' 1000 0 True
check_row "cleanup disabled"  '{"paste_image":{"cleanup_enabled":false,"max_cache_bytes":1024}}' 999999 0 True
check_row "single over quota" '{"paste_image":{"max_cache_bytes":1024}}' 999999 5 False
check_row "custom directory"  '{"paste_image":{"save_directory":"/tmp/elsewhere"}}' 1000 2 True
check_row "invalid config"    '{"paste_image":{"max_cache_bytes":"abc"}}' 1000 2 True

# ------------------------------------------------------------------ A8 install
step "A8 a fresh install ships the cache component"

box="$(mktemp -d)"
HOME="$box" bash "$REPO_ROOT/install.sh" >/dev/null 2>&1
for name in paw_cache.py paw-tmux-paste.sh paw_cli.py paw_segmenter.py paw.zsh paw.py; do
    [ -f "$box/.config/paw/$name" ] && ok "install.sh shipped $name" \
                                    || bad "install.sh did not ship $name"
done
rm -rf "$box"

check_real_paw_untouched
rm -f "$GUARD_BEFORE" "$GUARD_AFTER"

printf '\n== acceptance: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
