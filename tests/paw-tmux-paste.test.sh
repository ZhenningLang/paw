#!/usr/bin/env bash

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPT_PATH="$ROOT_DIR/paw-tmux-paste.sh"

pass() {
    echo "ok - $1"
}

fail() {
    echo "not ok - $1" >&2
    exit 1
}

assert_contains() {
    local haystack="$1"
    local needle="$2"
    [[ "$haystack" == *"$needle"* ]]
}

test_paste_text_uses_tmux_buffer() {
    local calls_file test_home output
    calls_file="$(mktemp)"
    test_home="$(mktemp -d)"

    output="$(
        HOME="$test_home" CALLS_FILE="$calls_file" SCRIPT_PATH="$SCRIPT_PATH" bash <<'EOF'
set -euo pipefail
mkdir -p "$HOME/.config/paw"
pbpaste() { printf 'hello world'; }
tmux() { printf '%s\n' "$*" >> "$CALLS_FILE"; }
export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
paste_text
cat "$CALLS_FILE"
EOF
    )"

    rm -f "$calls_file"
    rm -rf "$test_home"

    assert_contains "$output" "set-buffer -- hello world" &&
        assert_contains "$output" "paste-buffer -dp"
}

test_paste_text_falls_back_to_send_keys_when_paste_buffer_fails() {
    local calls_file test_home output
    calls_file="$(mktemp)"
    test_home="$(mktemp -d)"

    output="$(
        HOME="$test_home" CALLS_FILE="$calls_file" SCRIPT_PATH="$SCRIPT_PATH" bash <<'EOF'
set -euo pipefail
mkdir -p "$HOME/.config/paw"
pbpaste() { printf 'fallback text'; }
tmux() {
    printf '%s\n' "$*" >> "$CALLS_FILE"
    if [ "$1" = "paste-buffer" ]; then
        return 1
    fi
}
export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
paste_text
cat "$CALLS_FILE"
EOF
    )"

    rm -f "$calls_file"
    rm -rf "$test_home"

    assert_contains "$output" "set-buffer -- fallback text" &&
        assert_contains "$output" "paste-buffer -dp" &&
        assert_contains "$output" "send-keys -l -- fallback text"
}

test_paste_text_skips_tmux_when_clipboard_is_empty() {
    local calls_file test_home output
    calls_file="$(mktemp)"
    test_home="$(mktemp -d)"

    output="$(
        HOME="$test_home" CALLS_FILE="$calls_file" SCRIPT_PATH="$SCRIPT_PATH" bash <<'EOF'
set -euo pipefail
mkdir -p "$HOME/.config/paw"
pbpaste() { return 0; }
tmux() { printf '%s\n' "$*" >> "$CALLS_FILE"; }
export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
paste_text
if [ -f "$CALLS_FILE" ]; then
    cat "$CALLS_FILE"
fi
EOF
    )"

    rm -f "$calls_file"
    rm -rf "$test_home"

    [ -z "$output" ]
}

test_paste_text_uses_tmux_buffer && pass "plain text uses tmux buffer"
test_paste_text_falls_back_to_send_keys_when_paste_buffer_fails && pass "plain text falls back to send-keys"
test_paste_text_skips_tmux_when_clipboard_is_empty && pass "empty clipboard is a no-op"
