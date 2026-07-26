#!/usr/bin/env bash

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPT_PATH="$ROOT_DIR/paw-tmux-paste.sh"

pass() {
    printf 'ok - %s\n' "$1"
}

run_isolated() {
    local test_home mock_prelude calls_file tmux_calls_file
    test_home="$(mktemp -d)"
    mock_prelude="$(mktemp)"
    calls_file="$(mktemp)"
    tmux_calls_file="$(mktemp)"

    # Every production external entry point is mocked before each test body runs.
    # Unconfigured calls fail after recording, so a branch regression cannot reach host tools.
    cat > "$mock_prelude" <<'EOF'
set -euo pipefail

mkdir -p "$HOME/.config/paw"

record_call() {
    printf '%s\n' "$1" >> "$MOCK_CALLS_FILE"
}

call_count() {
    local expected="$1" call count=0
    while IFS= read -r call; do
        if [ "$call" = "$expected" ]; then
            count=$((count + 1))
        fi
    done < "$MOCK_CALLS_FILE"
    printf '%s' "$count"
}

assert_call_count() {
    local expected="$1" count="$2" actual
    actual="$(call_count "$expected")"
    if [ "$actual" != "$count" ]; then
        printf 'unexpected %s calls: got %s, expected %s\n' "$expected" "$actual" "$count" >&2
        return 1
    fi
}

assert_tmux_calls() {
    local expected="$1" actual="" call
    while IFS= read -r call; do
        actual="${actual}${actual:+ }${call}"
    done < "$MOCK_TMUX_CALLS_FILE"
    if [ "$actual" != "$expected" ]; then
        printf 'unexpected tmux calls: got "%s", expected "%s"\n' "$actual" "$expected" >&2
        return 1
    fi
}

assert_main_locals() {
    local name
    for name in has_file file_path FILENAME FILEPATH OUTPUT; do
        if declare -p "$name" >/dev/null 2>&1; then
            printf 'leaked to global scope: %s\n' "$name" >&2
            return 1
        fi
    done
}

command() {
    record_call command
    if [ "$#" -eq 2 ] && [ "$1" = "-v" ] && [ "$2" = "pngpaste" ] && [ "${MOCK_PNGPASTE_AVAILABLE:-0}" = "1" ]; then
        return 0
    fi
    return 1
}

osascript() {
    record_call osascript
    if [[ "${2:-}" == *"clipboard info"* ]] && [ "${MOCK_FURL_INFO_SET:-0}" = "1" ]; then
        printf '%s' "$MOCK_FURL_INFO"
        return 0
    fi
    if [[ "${2:-}" != *"clipboard info"* ]] && [ "${MOCK_FURL_PATH_SET:-0}" = "1" ]; then
        printf '%s' "$MOCK_FURL_PATH"
        return 0
    fi
    return 1
}

pngpaste() {
    record_call pngpaste
    if [ "$#" -ne 1 ]; then
        return 1
    fi
    if [ "$1" = "-" ] && [ "${MOCK_IMAGE_PROBE:-0}" = "1" ]; then
        return 0
    fi
    if [ "$1" != "-" ] && [ "${MOCK_EXPECTED_FILEPATH:-}" = "$1" ]; then
        case "${MOCK_IMAGE_SAVE:-fail}" in
            success)
                : > "$1"
                return 0
                ;;
            partial-fail)
                : > "$1"
                return 1
                ;;
        esac
    fi
    return 1
}

pbpaste() {
    record_call pbpaste
    if [ "${MOCK_PBPASTE_SET:-0}" = "1" ]; then
        printf '%s' "$MOCK_PBPASTE_TEXT"
        return 0
    fi
    return 1
}

date() {
    record_call date
    if [ "$#" -eq 1 ] && [ "$1" = "+%Y-%m-%d %H:%M:%S" ] && [ "${MOCK_LOG_TIMESTAMP_SET:-0}" = "1" ]; then
        printf '2026-07-26 12:00:00'
        return 0
    fi
    if [ "$#" -eq 1 ] && [ "$1" = "+%Y%m%d_%H%M%S" ] && [ "${MOCK_TIMESTAMP_SET:-0}" = "1" ]; then
        printf '%s' "$MOCK_TIMESTAMP"
        return 0
    fi
    return 1
}

tmux() {
    local command_name="$1"
    record_call tmux
    printf '%s\n' "$command_name" >> "$MOCK_TMUX_CALLS_FILE"

    case "$command_name" in
        set-buffer)
            if [ "$#" -eq 3 ] && [ "$2" = "--" ] && [ "${MOCK_EXPECT_SET_BUFFER_SET:-0}" = "1" ] && [ "$3" = "$MOCK_EXPECT_SET_BUFFER" ]; then
                return "${MOCK_SET_BUFFER_STATUS:-0}"
            fi
            ;;
        paste-buffer)
            if [ "$#" -eq 2 ] && [ "$2" = "-dp" ] && [ "${MOCK_EXPECT_PASTE_BUFFER:-0}" = "1" ]; then
                return "${MOCK_PASTE_BUFFER_STATUS:-0}"
            fi
            ;;
        send-keys)
            if [ "$#" -eq 4 ] && [ "$2" = "-l" ] && [ "$3" = "--" ] && [ "${MOCK_EXPECT_SEND_KEYS_SET:-0}" = "1" ] && [ "$4" = "$MOCK_EXPECT_SEND_KEYS" ]; then
                return "${MOCK_SEND_KEYS_STATUS:-0}"
            fi
            ;;
    esac

    return 1
}
EOF

    if ! HOME="$test_home" SCRIPT_PATH="$SCRIPT_PATH" MOCK_CALLS_FILE="$calls_file" MOCK_TMUX_CALLS_FILE="$tmux_calls_file" BASH_ENV="$mock_prelude" bash -s; then
        rm -f "$mock_prelude"
        rm -f "$calls_file" "$tmux_calls_file"
        rm -rf "$test_home"
        return 1
    fi

    rm -f "$mock_prelude"
    rm -f "$calls_file" "$tmux_calls_file"
    rm -rf "$test_home"
}

test_paste_text_uses_tmux_buffer() {
    run_isolated <<'EOF'
expected=""
line=$'large text line with spaces and an internal newline\n'
for ((index = 0; index < 2048; index++)); do
    expected="${expected}${line}"
done
expected="${expected%$'\n'}"
[ "${#expected}" -gt 65536 ]

MOCK_PBPASTE_SET=1
MOCK_PBPASTE_TEXT="$expected"
MOCK_EXPECT_SET_BUFFER_SET=1
MOCK_EXPECT_SET_BUFFER="$expected"
MOCK_EXPECT_PASTE_BUFFER=1
MOCK_PNGPASTE_AVAILABLE=1
MOCK_FURL_INFO_SET=1
MOCK_FURL_INFO="no"
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
main

assert_tmux_calls "set-buffer paste-buffer"
assert_call_count command 1
assert_call_count osascript 1
assert_call_count pngpaste 1
assert_call_count pbpaste 1
assert_call_count tmux 2
assert_call_count date 1
EOF
}

test_paste_text_falls_back_to_send_keys_when_paste_buffer_fails() {
    run_isolated <<'EOF'
expected="fallback text"
MOCK_PBPASTE_SET=1
MOCK_PBPASTE_TEXT="$expected"
MOCK_EXPECT_SET_BUFFER_SET=1
MOCK_EXPECT_SET_BUFFER="$expected"
MOCK_EXPECT_PASTE_BUFFER=1
MOCK_PASTE_BUFFER_STATUS=1
MOCK_EXPECT_SEND_KEYS_SET=1
MOCK_EXPECT_SEND_KEYS="$expected"
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
paste_text

assert_tmux_calls "set-buffer paste-buffer send-keys"
assert_call_count command 0
assert_call_count osascript 0
assert_call_count pngpaste 0
assert_call_count pbpaste 1
assert_call_count tmux 3
assert_call_count date 1
EOF
}

test_paste_text_skips_tmux_when_clipboard_is_empty() {
    run_isolated <<'EOF'
MOCK_PBPASTE_SET=1
MOCK_PBPASTE_TEXT=""

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
paste_text

assert_tmux_calls ""
assert_call_count command 0
assert_call_count osascript 0
assert_call_count pngpaste 0
assert_call_count pbpaste 1
assert_call_count tmux 0
assert_call_count date 0
EOF
}

test_pngpaste_missing_falls_back_to_text() {
    run_isolated <<'EOF'
expected="clipboard text"
MOCK_PBPASTE_SET=1
MOCK_PBPASTE_TEXT="$expected"
MOCK_EXPECT_SET_BUFFER_SET=1
MOCK_EXPECT_SET_BUFFER="$expected"
MOCK_EXPECT_PASTE_BUFFER=1
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
main

assert_tmux_calls "set-buffer paste-buffer"
assert_call_count command 1
assert_call_count osascript 0
assert_call_count pngpaste 0
assert_call_count pbpaste 1
assert_call_count tmux 2
assert_call_count date 1
EOF
}

test_finder_file_path_is_sent() {
    run_isolated <<'EOF'
finder_path="$HOME/finder file.txt"
touch "$finder_path"
MOCK_PNGPASTE_AVAILABLE=1
MOCK_FURL_INFO_SET=1
MOCK_FURL_INFO="yes"
MOCK_FURL_PATH_SET=1
MOCK_FURL_PATH="$finder_path"
MOCK_EXPECT_SEND_KEYS_SET=1
MOCK_EXPECT_SEND_KEYS="$finder_path"
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
unset has_file file_path FILENAME FILEPATH OUTPUT
main

assert_tmux_calls "send-keys"
assert_call_count command 1
assert_call_count osascript 2
assert_call_count pngpaste 0
assert_call_count pbpaste 0
assert_call_count tmux 1
assert_call_count date 1
assert_main_locals
EOF
}

test_missing_finder_path_continues_to_image_paste() {
    run_isolated <<'EOF'
filename="20260726_115100.png"
expected_path="$HOME/.config/paw/images/$filename"
MOCK_PNGPASTE_AVAILABLE=1
MOCK_FURL_INFO_SET=1
MOCK_FURL_INFO="yes"
MOCK_FURL_PATH_SET=1
MOCK_FURL_PATH="$HOME/missing finder file.txt"
MOCK_IMAGE_PROBE=1
MOCK_IMAGE_SAVE=success
MOCK_EXPECTED_FILEPATH="$expected_path"
MOCK_TIMESTAMP_SET=1
MOCK_TIMESTAMP="20260726_115100"
MOCK_EXPECT_SEND_KEYS_SET=1
MOCK_EXPECT_SEND_KEYS="$expected_path"
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
main

[ -f "$expected_path" ]
assert_tmux_calls "send-keys"
assert_call_count command 1
assert_call_count osascript 2
assert_call_count pngpaste 2
assert_call_count pbpaste 0
assert_call_count tmux 1
assert_call_count date 2
EOF
}

test_image_paste_saves_and_sends_formatted_output() {
    run_isolated <<'EOF'
filename="20260726_115100.png"
expected_path="$HOME/.config/paw/images/$filename"
expected_output="path=$expected_path; filename=$filename; dir=$HOME/.config/paw/images"
MOCK_PNGPASTE_AVAILABLE=1
MOCK_FURL_INFO_SET=1
MOCK_FURL_INFO="no"
MOCK_IMAGE_PROBE=1
MOCK_IMAGE_SAVE=success
MOCK_EXPECTED_FILEPATH="$expected_path"
MOCK_TIMESTAMP_SET=1
MOCK_TIMESTAMP="20260726_115100"
MOCK_EXPECT_SEND_KEYS_SET=1
MOCK_EXPECT_SEND_KEYS="$expected_output"
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
OUTPUT_FORMAT="path={path}; filename={filename}; dir={dir}"
unset has_file file_path FILENAME FILEPATH OUTPUT
main

[ -f "$expected_path" ]
assert_tmux_calls "send-keys"
assert_call_count command 1
assert_call_count osascript 1
assert_call_count pngpaste 2
assert_call_count pbpaste 0
assert_call_count tmux 1
assert_call_count date 2
assert_main_locals
EOF
}

test_failed_image_save_cleans_up_and_falls_back() {
    run_isolated <<'EOF'
filename="20260726_115100.png"
expected_path="$HOME/.config/paw/images/$filename"
sentinel="$HOME/.config/paw/images/keep.txt"
fallback_text="fallback clipboard text"
MOCK_PNGPASTE_AVAILABLE=1
MOCK_FURL_INFO_SET=1
MOCK_FURL_INFO="no"
MOCK_IMAGE_PROBE=1
MOCK_IMAGE_SAVE=partial-fail
MOCK_EXPECTED_FILEPATH="$expected_path"
MOCK_TIMESTAMP_SET=1
MOCK_TIMESTAMP="20260726_115100"
MOCK_PBPASTE_SET=1
MOCK_PBPASTE_TEXT="$fallback_text"
MOCK_EXPECT_SET_BUFFER_SET=1
MOCK_EXPECT_SET_BUFFER="$fallback_text"
MOCK_EXPECT_PASTE_BUFFER=1
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
mkdir -p "$SAVE_DIR"
: > "$sentinel"
main

[ ! -e "$expected_path" ]
[ -f "$sentinel" ]
assert_tmux_calls "set-buffer paste-buffer"
assert_call_count command 1
assert_call_count osascript 1
assert_call_count pngpaste 2
assert_call_count pbpaste 1
assert_call_count tmux 2
assert_call_count date 2
EOF
}

failed=0
run_test() {
    local test_name="$1" label="$2"
    if "$test_name"; then
        pass "$label"
    else
        printf 'not ok - %s\n' "$label" >&2
        failed=$((failed + 1))
    fi
}

run_test test_paste_text_uses_tmux_buffer "plain text uses tmux buffer"
run_test test_paste_text_falls_back_to_send_keys_when_paste_buffer_fails "plain text falls back to send-keys"
run_test test_paste_text_skips_tmux_when_clipboard_is_empty "empty clipboard is a no-op"
run_test test_pngpaste_missing_falls_back_to_text "pngpaste missing falls back to text"
run_test test_finder_file_path_is_sent "Finder file path is sent"
run_test test_missing_finder_path_continues_to_image_paste "missing Finder path continues to image paste"
run_test test_image_paste_saves_and_sends_formatted_output "image paste saves and sends formatted output"
run_test test_failed_image_save_cleans_up_and_falls_back "failed image save cleans up and falls back"

if [ "$failed" -ne 0 ]; then
    exit 1
fi
