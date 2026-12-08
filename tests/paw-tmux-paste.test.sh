#!/usr/bin/env bash

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPT_PATH="$ROOT_DIR/paw-tmux-paste.sh"

pass() {
    printf 'ok - %s\n' "$1"
}

REAL_PYTHON3="$(command -v python3)"

run_isolated() {
    local test_home mock_prelude calls_file tmux_calls_file rm_calls_file
    local cache_calls_file staging_paths_file exclude_state_file
    test_home="$(mktemp -d)"
    mock_prelude="$(mktemp)"
    calls_file="$(mktemp)"
    tmux_calls_file="$(mktemp)"
    rm_calls_file="$(mktemp)"
    cache_calls_file="$(mktemp)"
    staging_paths_file="$(mktemp)"
    exclude_state_file="$(mktemp)"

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
    for name in file_answer file_total file_line file_path file_list file_paths file_shown FILENAME FILEPATH OUTPUT STAGING STAGING_NAME IMAGE_SIZE SEND_STATUS; do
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
    if [ "$#" -eq 2 ] && [ "$1" = "-v" ] && [ "$2" = "python3" ]; then
        return 0
    fi
    return 1
}

osascript() {
    record_call osascript
    # The only osascript call Paw makes is the file-URL lister, handed over as JavaScript
    # source. Anything else (the old AppleScript pair, say) is a regression.
    if [ "$#" -ne 4 ] || [ "$1" != "-l" ] || [ "$2" != "JavaScript" ] || [ "$3" != "-e" ] \
        || [[ "$4" != *"public.file-url"* ]]; then
        printf 'unexpected osascript call: %s\n' "$*" >&2
        return 1
    fi
    if [ "${MOCK_FURL_FAIL:-0}" = "1" ]; then
        return 1
    fi
    if [ "${MOCK_FURL_RAW_SET:-0}" = "1" ]; then
        printf '%s' "$MOCK_FURL_RAW"
        return 0
    fi
    if [ "${MOCK_FURL_TOTAL_SET:-0}" = "1" ]; then
        printf '%s\n%s' "$MOCK_FURL_TOTAL" "$MOCK_FURL_LINES"
        return 0
    fi
    # With nothing configured, the real lister's answer for a clipboard without files.
    printf '0\n'
}

write_staged_png() {
    # Recreate rather than truncate: a tool that unlinks and rewrites its target is the
    # realistic worst case for file mode, and truncating would silently preserve the
    # 0600 that mktemp gave the staging file -- hiding whether the writer enforces it.
    /bin/rm -f "$1"
    printf '\211PNG\r\n\032\n' > "$1"
    if [ "${MOCK_IMAGE_PAD:-0}" -gt 0 ]; then
        head -c "$MOCK_IMAGE_PAD" /dev/zero >> "$1"
    fi
}

pngpaste() {
    record_call pngpaste
    local target_dir target_name
    if [ "$#" -ne 1 ]; then
        return 1
    fi
    if [ "$1" = "-" ] && [ "${MOCK_IMAGE_PROBE:-0}" = "1" ]; then
        return 0
    fi
    target_dir="${1%/*}"
    target_name="${1##*/}"
    # Production stages into a mktemp file inside the save directory, so the mock
    # recognises the transaction temp by shape rather than by an exact path.
    if [ "$1" != "-" ] && [ -n "${MOCK_STAGING_DIR:-}" ] && [ "$target_dir" = "$MOCK_STAGING_DIR" ] \
        && [ "${target_name#.paw-tmp-}" != "$target_name" ]; then
        printf '%s\n' "$1" >> "$MOCK_STAGING_PATHS_FILE"
        case "${MOCK_IMAGE_SAVE:-fail}" in
            success)
                write_staged_png "$1"
                return 0
                ;;
            partial-fail)
                write_staged_png "$1"
                return 1
                ;;
            symlink-fail)
                /bin/rm -f "$1"
                ln -s "$MOCK_PARTIAL_TARGET" "$1"
                return 1
                ;;
            directory-fail)
                /bin/rm -f "$1"
                mkdir "$1"
                return 1
                ;;
        esac
    fi
    return 1
}

staging_path() {
    head -n 1 "$MOCK_STAGING_PATHS_FILE"
}

mock_capture_exclude() {
    local exclude_path=""
    while [ "$#" -gt 0 ]; do
        if [ "$1" = "--exclude-file" ] && [ "$#" -ge 2 ]; then
            exclude_path="$2"
        fi
        shift
    done
    if [ -n "$exclude_path" ] && [ -f "$exclude_path" ]; then
        {
            printf 'path=%s\n' "$exclude_path"
            printf 'mode=%s\n' "$(stat -f '%Lp' "$exclude_path")"
            printf 'bytes='
            od -An -v -tx1 < "$exclude_path" | tr -d ' \n'
            printf '\n'
        } > "$MOCK_EXCLUDE_STATE_FILE"
    fi
}

python3() {
    record_call python3
    if [ "${1:-}" = "-" ]; then
        # Config and realpath helpers run real Python; only the cache component is faked.
        "$REAL_PYTHON3" "$@"
        return $?
    fi
    if [ -n "${MOCK_CACHE_SCRIPT:-}" ] && [ "${1:-}" = "$MOCK_CACHE_SCRIPT" ]; then
        printf '%s\n' "$*" >> "$MOCK_CACHE_CALLS_FILE"
        case "${2:-}" in
            check-quota)
                if [ "${MOCK_QUOTA_JSON_SET:-0}" = "1" ]; then
                    printf '%s' "$MOCK_QUOTA_JSON"
                fi
                return "${MOCK_QUOTA_RC:-0}"
                ;;
            clean)
                mock_capture_exclude "$@"
                return "${MOCK_CLEAN_RC:-0}"
                ;;
        esac
    fi
    return 1
}

install_fake_cache_script() {
    MOCK_CACHE_SCRIPT="$HOME/.config/paw/paw_cache.py"
    : > "$MOCK_CACHE_SCRIPT"
}

assert_cache_calls() {
    local expected="$1" actual="" call
    while IFS= read -r call; do
        actual="${actual}${actual:+ | }${call}"
    done < "$MOCK_CACHE_CALLS_FILE"
    if [ "$actual" != "$expected" ]; then
        printf 'unexpected cache calls: got "%s", expected "%s"\n' "$actual" "$expected" >&2
        return 1
    fi
}

exclude_state() {
    grep "^$1=" "$MOCK_EXCLUDE_STATE_FILE" | head -n 1 | cut -d= -f2-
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
    local command_name="$1" received
    record_call tmux
    printf '%s\n' "$command_name" >> "$MOCK_TMUX_CALLS_FILE"

    case "$command_name" in
        # No set-buffer case on purpose: text must arrive on standard input. A paste that
        # goes back to passing it as an argument fails here the way real tmux refuses it.
        load-buffer)
            if [ "$#" -eq 2 ] && [ "$2" = "-" ] && [ "${MOCK_EXPECT_LOAD_BUFFER_SET:-0}" = "1" ]; then
                received="$(cat)"
                if [ "$received" = "$MOCK_EXPECT_LOAD_BUFFER" ]; then
                    return "${MOCK_LOAD_BUFFER_STATUS:-0}"
                fi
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

rm() {
    record_call rm
    printf '%s\n' "$*" >> "$MOCK_RM_CALLS_FILE"
    /bin/rm "$@"
}

assert_rm_calls() {
    local expected="$1" actual="" call
    while IFS= read -r call; do
        actual="${actual}${actual:+ }${call}"
    done < "$MOCK_RM_CALLS_FILE"
    if [ "$actual" != "$expected" ]; then
        printf 'unexpected rm calls: got "%s", expected "%s"\n' "$actual" "$expected" >&2
        return 1
    fi
}
EOF

    if ! HOME="$test_home" SCRIPT_PATH="$SCRIPT_PATH" REAL_PYTHON3="$REAL_PYTHON3" \
        MOCK_CALLS_FILE="$calls_file" MOCK_TMUX_CALLS_FILE="$tmux_calls_file" \
        MOCK_RM_CALLS_FILE="$rm_calls_file" MOCK_CACHE_CALLS_FILE="$cache_calls_file" \
        MOCK_STAGING_PATHS_FILE="$staging_paths_file" MOCK_EXCLUDE_STATE_FILE="$exclude_state_file" \
        BASH_ENV="$mock_prelude" bash -s; then
        rm -f "$mock_prelude"
        rm -f "$calls_file" "$tmux_calls_file" "$rm_calls_file" "$cache_calls_file" \
            "$staging_paths_file" "$exclude_state_file"
        rm -rf "$test_home"
        return 1
    fi

    rm -f "$mock_prelude"
    rm -f "$calls_file" "$tmux_calls_file" "$rm_calls_file" "$cache_calls_file" \
        "$staging_paths_file" "$exclude_state_file"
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
MOCK_EXPECT_LOAD_BUFFER_SET=1
MOCK_EXPECT_LOAD_BUFFER="$expected"
MOCK_EXPECT_PASTE_BUFFER=1
MOCK_PNGPASTE_AVAILABLE=1
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
main

assert_tmux_calls "load-buffer paste-buffer"
assert_call_count command 1
assert_call_count osascript 1
assert_call_count pngpaste 1
assert_call_count pbpaste 1
assert_call_count tmux 2
assert_call_count date 1
EOF
}

test_paste_text_fails_closed_when_paste_buffer_fails() {
    run_isolated <<'EOF'
expected="fallback text"
MOCK_PBPASTE_SET=1
MOCK_PBPASTE_TEXT="$expected"
MOCK_EXPECT_LOAD_BUFFER_SET=1
MOCK_EXPECT_LOAD_BUFFER="$expected"
MOCK_EXPECT_PASTE_BUFFER=1
MOCK_PASTE_BUFFER_STATUS=1
    MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
    if paste_text; then
        printf 'paste_text unexpectedly succeeded\n' >&2
        exit 1
    fi

    assert_tmux_calls "load-buffer paste-buffer"
assert_call_count command 0
assert_call_count osascript 0
assert_call_count pngpaste 0
assert_call_count pbpaste 1
    assert_call_count tmux 2
    assert_call_count date 1
    grep -F "tmux paste-buffer failed; refusing to send text" "$PAW_LOG_FILE"
EOF
}

test_send_text_rejects_newline() {
    run_isolated <<'EOF'
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
if send_text_to_tmux $'first\nsecond'; then
    printf 'send_text_to_tmux unexpectedly succeeded\n' >&2
    exit 1
fi

assert_tmux_calls ""
assert_call_count tmux 0
grep -F "Refusing to send text containing a newline" "$PAW_LOG_FILE"
EOF
}

test_malicious_config_is_not_evaluated() {
    run_isolated <<'EOF'
cat > "$HOME/.config/paw/config.json" <<'JSON'
{"paste_image":{"save_directory":"/tmp/x\"; touch $HOME/PWNED; echo \""}}
JSON

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"

[ ! -e "$HOME/PWNED" ]
[ "$SAVE_DIR" = '/tmp/x"; touch $HOME/PWNED; echo "' ]
EOF
}

test_invalid_config_uses_defaults_with_log() {
    run_isolated <<'EOF'
printf '{not json}\n' > "$HOME/.config/paw/config.json"
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"

[ "$SAVE_DIR" = "$HOME/.config/paw/images" ]
[ "$FILENAME_FORMAT" = "%Y%m%d_%H%M%S" ]
grep -F "Invalid config; using defaults" "$PAW_LOG_FILE"
EOF
}

test_invalid_filename_formats_are_rejected_before_save() {
    local config_json
    for config_json in \
        '{"paste_image":{"filename_format":"nested/%Y"}}' \
        '{"paste_image":{"filename_format":"../%Y"}}' \
        '{"paste_image":{"filename_format":"line\n%Y"}}' \
        '{"paste_image":{"filename_format":"nul\u0000%Y"}}'
    do
        run_isolated <<EOF || return 1
mkdir -p "\$HOME/.config/paw"
printf '%s\n' '$config_json' > "\$HOME/.config/paw/config.json"
MOCK_PNGPASTE_AVAILABLE=1
MOCK_IMAGE_PROBE=1
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "\$SCRIPT_PATH"
if main; then
    printf 'main unexpectedly succeeded for invalid filename_format\n' >&2
    exit 1
fi

assert_call_count pngpaste 1
assert_call_count rm 0
assert_tmux_calls ""
grep -F "Invalid filename_format; refusing image write" "\$PAW_LOG_FILE"
EOF
    done
}

test_failed_image_cleanup_skips_symlink_and_directory() {
    local image_save
    for image_save in symlink-fail directory-fail; do
        run_isolated <<EOF || return 1
filename="20260726_115100.png"
expected_path="\$HOME/.config/paw/images/\$filename"
sentinel="\$HOME/sentinel"
printf 'keep' > "\$sentinel"
MOCK_PNGPASTE_AVAILABLE=1
MOCK_IMAGE_PROBE=1
MOCK_IMAGE_SAVE="$image_save"
MOCK_PARTIAL_TARGET="\$sentinel"
MOCK_STAGING_DIR="\$HOME/.config/paw/images"
MOCK_TIMESTAMP_SET=1
MOCK_TIMESTAMP="20260726_115100"
MOCK_PBPASTE_SET=1
MOCK_PBPASTE_TEXT="fallback"
MOCK_EXPECT_LOAD_BUFFER_SET=1
MOCK_EXPECT_LOAD_BUFFER="fallback"
MOCK_EXPECT_PASTE_BUFFER=1
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "\$SCRIPT_PATH"
main

[ ! -e "\$expected_path" ]
[ -e "\$(staging_path)" ]
[ "\$(cat "\$sentinel")" = "keep" ]
assert_call_count rm 0
grep -F "target is not a regular file" "\$PAW_LOG_FILE"
EOF
    done
}

test_failed_image_cleanup_rejects_custom_and_symlink_roots() {
    local root_kind
    for root_kind in custom symlink; do
        run_isolated <<EOF || return 1
target_root="\$HOME/custom-root"
mkdir -p "\$target_root"
if [ "$root_kind" = symlink ]; then
    ln -s "\$target_root" "\$HOME/cache-root"
    configured_root="\$HOME/cache-root"
else
    configured_root="\$target_root"
fi
printf '{"paste_image":{"save_directory":"%s"}}\n' "\$configured_root" > "\$HOME/.config/paw/config.json"
filename="20260726_115100.png"
expected_path="\$configured_root/\$filename"
MOCK_PNGPASTE_AVAILABLE=1
MOCK_IMAGE_PROBE=1
MOCK_IMAGE_SAVE=partial-fail
MOCK_STAGING_DIR="\$configured_root"
MOCK_TIMESTAMP_SET=1
MOCK_TIMESTAMP="20260726_115100"
MOCK_PBPASTE_SET=1
MOCK_PBPASTE_TEXT="fallback"
MOCK_EXPECT_LOAD_BUFFER_SET=1
MOCK_EXPECT_LOAD_BUFFER="fallback"
MOCK_EXPECT_PASTE_BUFFER=1
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "\$SCRIPT_PATH"
main

[ ! -e "\$expected_path" ]
[ -f "\$(staging_path)" ]
assert_call_count rm 0
grep -F "cache boundary rejected" "\$PAW_LOG_FILE"
EOF
    done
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
MOCK_EXPECT_LOAD_BUFFER_SET=1
MOCK_EXPECT_LOAD_BUFFER="$expected"
MOCK_EXPECT_PASTE_BUFFER=1
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
main

assert_tmux_calls "load-buffer paste-buffer"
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
finder_path="$HOME/finder-file.txt"
touch "$finder_path"
MOCK_PNGPASTE_AVAILABLE=1
MOCK_FURL_TOTAL_SET=1
MOCK_FURL_TOTAL=1
MOCK_FURL_LINES="$finder_path"
MOCK_EXPECT_SEND_KEYS_SET=1
MOCK_EXPECT_SEND_KEYS="$finder_path"
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
unset file_answer file_total file_line file_path file_list file_paths file_shown FILENAME FILEPATH OUTPUT
main

assert_tmux_calls "send-keys"
assert_call_count command 1
assert_call_count osascript 1
assert_call_count pngpaste 0
assert_call_count pbpaste 0
assert_call_count tmux 1
assert_call_count date 1
grep -F "Pasted file path: $finder_path" "$PAW_LOG_FILE"
assert_main_locals
EOF
}

test_missing_finder_path_continues_to_image_paste() {
    run_isolated <<'EOF'
filename="20260726_115100.png"
expected_path="$HOME/.config/paw/images/$filename"
MOCK_PNGPASTE_AVAILABLE=1
# The lister leaves out a file that no longer exists, so its answer has nothing to send.
MOCK_FURL_TOTAL_SET=1
MOCK_FURL_TOTAL=0
MOCK_FURL_LINES=""
MOCK_IMAGE_PROBE=1
MOCK_IMAGE_SAVE=success
MOCK_STAGING_DIR="$HOME/.config/paw/images"
MOCK_TIMESTAMP_SET=1
MOCK_TIMESTAMP="20260726_115100"
MOCK_EXPECT_SEND_KEYS_SET=1
MOCK_EXPECT_SEND_KEYS="$expected_path"
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
main

[ -f "$expected_path" ]
[ ! -e "$(staging_path)" ]
assert_tmux_calls "send-keys"
assert_call_count command 1
assert_call_count osascript 1
assert_call_count pngpaste 2
assert_call_count pbpaste 0
assert_call_count tmux 1
EOF
}

test_image_paste_saves_and_sends_formatted_output() {
    run_isolated <<'EOF'
filename="20260726_115100.png"
expected_path="$HOME/.config/paw/images/$filename"
expected_output="path=$expected_path; filename=$filename; dir=$HOME/.config/paw/images"
MOCK_PNGPASTE_AVAILABLE=1
MOCK_IMAGE_PROBE=1
MOCK_IMAGE_SAVE=success
MOCK_STAGING_DIR="$HOME/.config/paw/images"
MOCK_TIMESTAMP_SET=1
MOCK_TIMESTAMP="20260726_115100"
MOCK_EXPECT_SEND_KEYS_SET=1
MOCK_EXPECT_SEND_KEYS="$expected_output"
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
OUTPUT_FORMAT="path={path}; filename={filename}; dir={dir}"
unset file_answer file_total file_line file_path file_list file_paths file_shown FILENAME FILEPATH OUTPUT STAGING STAGING_NAME IMAGE_SIZE SEND_STATUS
main

[ -f "$expected_path" ]
[ ! -e "$(staging_path)" ]
# No cache component installed: the pre-cache paste behaviour must be untouched.
assert_cache_calls ""
assert_tmux_calls "send-keys"
assert_call_count command 1
assert_call_count osascript 1
assert_call_count pngpaste 2
assert_call_count pbpaste 0
assert_call_count tmux 1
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
MOCK_IMAGE_PROBE=1
MOCK_IMAGE_SAVE=partial-fail
MOCK_STAGING_DIR="$HOME/.config/paw/images"
MOCK_TIMESTAMP_SET=1
MOCK_TIMESTAMP="20260726_115100"
MOCK_PBPASTE_SET=1
MOCK_PBPASTE_TEXT="$fallback_text"
MOCK_EXPECT_LOAD_BUFFER_SET=1
MOCK_EXPECT_LOAD_BUFFER="$fallback_text"
MOCK_EXPECT_PASTE_BUFFER=1
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
    mkdir -p "$SAVE_DIR"
    printf 'sentinel content' > "$sentinel"
    sentinel_inode="$(stat -f %i "$sentinel")"
    main

    [ ! -e "$expected_path" ]
    [ ! -e "$(staging_path)" ]
    [ -f "$sentinel" ]
    [ "$(stat -f %i "$sentinel")" = "$sentinel_inode" ]
    [ "$(cat "$sentinel")" = "sentinel content" ]
    assert_rm_calls "-f -- $(staging_path)"
    assert_tmux_calls "load-buffer paste-buffer"
assert_call_count command 1
assert_call_count osascript 1
assert_call_count pngpaste 2
assert_call_count pbpaste 1
assert_call_count tmux 2
EOF
}

image_paste_prelude() {
    cat <<'EOF'
filename="20260726_115100.png"
expected_path="$HOME/.config/paw/images/$filename"
MOCK_PNGPASTE_AVAILABLE=1
MOCK_IMAGE_PROBE=1
MOCK_IMAGE_SAVE=success
MOCK_IMAGE_PAD=120
MOCK_STAGING_DIR="$HOME/.config/paw/images"
MOCK_TIMESTAMP_SET=1
MOCK_TIMESTAMP="20260726_115100"
MOCK_EXPECT_SEND_KEYS_SET=1
MOCK_EXPECT_SEND_KEYS="$expected_path"
MOCK_LOG_TIMESTAMP_SET=1
mkdir -p "$HOME/.config/paw/images"
install_fake_cache_script
EOF
}

# Quota fixtures must configure a limit the 128-byte image actually exceeds, otherwise the
# writer short-circuits and never consults the component.
tiny_limit_config() {
    cat <<'EOF'
printf '{"paste_image":{"max_cache_bytes":4}}\n' > "$HOME/.config/paw/config.json"
EOF
}

test_quota_allows_save_then_triggers_cleanup_with_exclude_file() {
    run_isolated <<EOF
$(image_paste_prelude)
$(tiny_limit_config)
MOCK_QUOTA_JSON_SET=1
MOCK_QUOTA_JSON='{"allowed":true,"enforced":true,"size":128,"max":4096,"reason_code":"within-cache-limit","reason":"size is within the cache limit"}'
MOCK_QUOTA_RC=0

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "\$SCRIPT_PATH"
main

[ -f "\$expected_path" ]
[ ! -e "\$(staging_path)" ]
exclude_file="\$(exclude_state path)"
[ -n "\$exclude_file" ]
# The quota verdict comes first, the image is published, and only then is the cleaner
# asked to run -- with this run's basename excluded.
assert_cache_calls "\$MOCK_CACHE_SCRIPT check-quota --size 128 --json | \$MOCK_CACHE_SCRIPT clean --exclude-file \$exclude_file"
[ "\$(exclude_state mode)" = "600" ]
expected_bytes="\$(printf '%s\0' "\$filename" | od -An -v -tx1 | tr -d ' \n')"
[ "\$(exclude_state bytes)" = "\$expected_bytes" ]
# The child has read it by the time the synchronous call returns; nothing is left behind.
[ ! -e "\$exclude_file" ]
assert_tmux_calls "send-keys"
EOF
}

test_quota_refusal_publishes_nothing_and_falls_back_to_text() {
    run_isolated <<EOF
$(image_paste_prelude)
$(tiny_limit_config)
sentinel="\$HOME/.config/paw/images/20250101_000000.png"
printf 'neighbour' > "\$sentinel"
MOCK_QUOTA_JSON_SET=1
MOCK_QUOTA_JSON='{"allowed":false,"enforced":true,"size":128,"max":64,"reason_code":"single-file-over-quota","reason":"this single file is larger than the whole cache limit"}'
MOCK_QUOTA_RC=5
MOCK_PBPASTE_SET=1
MOCK_PBPASTE_TEXT="fallback clipboard text"
MOCK_EXPECT_LOAD_BUFFER_SET=1
MOCK_EXPECT_LOAD_BUFFER="fallback clipboard text"
MOCK_EXPECT_PASTE_BUFFER=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "\$SCRIPT_PATH"
main

[ ! -e "\$expected_path" ]
[ ! -e "\$(staging_path)" ]
[ "\$(cat "\$sentinel")" = "neighbour" ]
assert_rm_calls "-f -- \$(staging_path)"
assert_cache_calls "\$MOCK_CACHE_SCRIPT check-quota --size 128 --json"
assert_tmux_calls "load-buffer paste-buffer"
grep -F "Refusing to save image:" "\$PAW_LOG_FILE"
grep -F "size=128 max=64" "\$PAW_LOG_FILE"
EOF
}

test_every_non_refusing_reason_code_still_saves() {
    local payload rc expect_config_warning
    while IFS='|' read -r payload rc expect_config_warning; do
        [ -n "$payload" ] || continue
        run_isolated <<EOF || return 1
$(image_paste_prelude)
$(tiny_limit_config)
MOCK_QUOTA_JSON_SET=1
MOCK_QUOTA_JSON='$payload'
MOCK_QUOTA_RC=$rc

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "\$SCRIPT_PATH"
main

[ -f "\$expected_path" ]
assert_tmux_calls "send-keys"
if [ "$expect_config_warning" = "yes" ]; then
    grep -F "Paw config is invalid" "\$PAW_LOG_FILE"
else
    if grep -qF "Paw config is invalid" "\$PAW_LOG_FILE"; then
        printf 'unexpected config warning for rc=%s\n' "$rc" >&2
        exit 1
    fi
fi
if grep -qF "Refusing to save image" "\$PAW_LOG_FILE"; then
    printf 'allowed payload was treated as a refusal\n' >&2
    exit 1
fi
EOF
    done <<'CASES'
{"allowed":true,"enforced":true,"size":128,"max":4096,"reason_code":"within-cache-limit","reason":"ok"}|0|no
{"allowed":true,"enforced":false,"size":128,"max":64,"reason_code":"cleanup-disabled","reason":"cleanup is disabled by config"}|0|no
{"allowed":true,"enforced":false,"size":128,"max":64,"reason_code":"boundary-not-cache-root","reason":"save_directory is not the Paw cache root"}|2|no
{"allowed":true,"enforced":false,"size":128,"max":1073741824,"reason_code":"invalid-config","reason":"invalid config: max_cache_bytes must be a positive integer"}|2|yes
CASES
}

test_quota_integration_faults_do_not_block_saving() {
    local label payload rc
    while IFS='|' read -r label payload rc; do
        [ -n "$label" ] || continue
        run_isolated <<EOF || return 1
$(image_paste_prelude)
$(tiny_limit_config)
MOCK_QUOTA_JSON_SET=1
MOCK_QUOTA_JSON='$payload'
MOCK_QUOTA_RC=$rc

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "\$SCRIPT_PATH"
main

[ -f "\$expected_path" ] || { printf 'case %s lost the image\n' "$label" >&2; exit 1; }
assert_tmux_calls "send-keys"
grep -F "Cache quota check returned an unusable answer" "\$PAW_LOG_FILE"
if grep -qF "Refusing to save image" "\$PAW_LOG_FILE"; then
    printf 'case %s was reported as a quota refusal\n' "$label" >&2
    exit 1
fi
EOF
    done <<'CASES'
empty-output||1
malformed-json|not json at all|0
missing-field|{"allowed":true,"size":128,"max":4096,"reason_code":"within-cache-limit","reason":"ok"}|0
wrong-type|{"allowed":"true","enforced":true,"size":128,"max":4096,"reason_code":"within-cache-limit","reason":"ok"}|0
contradicts-exit-code|{"allowed":true,"enforced":true,"size":128,"max":64,"reason_code":"single-file-over-quota","reason":"too big"}|5
CASES
}

test_cleanup_status_codes_never_affect_the_published_image() {
    local clean_rc message
    while IFS='|' read -r clean_rc message; do
        [ -n "$clean_rc" ] || continue
        run_isolated <<EOF || return 1
$(image_paste_prelude)
$(tiny_limit_config)
MOCK_QUOTA_JSON_SET=1
MOCK_QUOTA_JSON='{"allowed":true,"enforced":true,"size":128,"max":4096,"reason_code":"within-cache-limit","reason":"ok"}'
MOCK_QUOTA_RC=0
MOCK_CLEAN_RC=$clean_rc

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "\$SCRIPT_PATH"
main

[ -f "\$expected_path" ]
assert_tmux_calls "send-keys"
[ ! -e "\$(exclude_state path)" ]
grep -F "$message" "\$PAW_LOG_FILE"
EOF
    done <<'CASES'
3|Cache cleanup skipped: another cleanup is already running
4|Cache cleanup stopped at its per-run deletion cap
6|Cache cleanup deleted nothing: its audit log is unavailable
1|Cache cleanup failed with status 1
CASES
}

test_an_image_under_the_limit_costs_no_quota_subprocess() {
    run_isolated <<EOF
$(image_paste_prelude)
printf '{"paste_image":{"max_cache_bytes":4096}}\n' > "\$HOME/.config/paw/config.json"
MOCK_QUOTA_JSON_SET=1
MOCK_QUOTA_JSON='{"allowed":true,"enforced":true,"size":128,"max":4096,"reason_code":"within-cache-limit","reason":"ok"}'
MOCK_QUOTA_RC=0

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "\$SCRIPT_PATH"
main

[ -f "\$expected_path" ]
assert_tmux_calls "send-keys"
# Only a refusal needs the component, and a refusal needs size > max. Below the limit the
# paste must not pay for a subprocess it cannot learn anything from.
exclude_file="\$(exclude_state path)"
assert_cache_calls "\$MOCK_CACHE_SCRIPT clean --exclude-file \$exclude_file"
EOF
}

test_an_untrustworthy_limit_still_consults_the_component() {
    local raw
    for raw in '"4096"' '0' '-1' 'null'; do
        run_isolated <<EOF || return 1
$(image_paste_prelude)
printf '{"paste_image":{"max_cache_bytes":$raw}}\n' > "\$HOME/.config/paw/config.json"
MOCK_QUOTA_JSON_SET=1
MOCK_QUOTA_JSON='{"allowed":true,"enforced":true,"size":128,"max":1073741824,"reason_code":"within-cache-limit","reason":"ok"}'
MOCK_QUOTA_RC=0

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "\$SCRIPT_PATH"
[ -z "\$QUOTA_MAX" ] || { printf 'limit %s was trusted\n' '$raw' >&2; exit 1; }
main

[ -f "\$expected_path" ]
grep -F "check-quota --size 128" "\$MOCK_CACHE_CALLS_FILE"
EOF
    done
}

test_wrong_typed_config_fields_are_reported_and_defaulted() {
    local document
    while IFS= read -r document; do
        [ -n "$document" ] || continue
        run_isolated <<EOF || return 1
printf '%s\n' '$document' > "\$HOME/.config/paw/config.json"
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "\$SCRIPT_PATH"

# A wrong-typed field must fall back to the default and say so, not be taken silently.
[ "\$SAVE_DIR" = "\$HOME/.config/paw/images" ]
[ "\$FILENAME_FORMAT" = "%Y%m%d_%H%M%S" ]
[ "\$OUTPUT_FORMAT" = "{path}" ]
grep -F "Invalid config; using defaults" "\$PAW_LOG_FILE"
EOF
    done <<'CASES'
{"paste_image":{"save_directory":[]}}
{"paste_image":{"save_directory":7}}
{"paste_image":{"filename_format":7}}
{"paste_image":{"output_format":null,"save_directory":7}}
{"paste_image":{"cleanup_enabled":"yes"}}
{"paste_image":{"max_cache_bytes":"4096"}}
{"paste_image":{"max_cache_bytes":0}}
{"paste_image":[]}
CASES
}

test_the_published_image_is_private_to_the_user() {
    run_isolated <<EOF
$(image_paste_prelude)

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "\$SCRIPT_PATH"
main

# Through the production main(): staging, quota, publish. README promises 0600, and the
# mode must not depend on how pngpaste happens to write its output.
[ -f "\$expected_path" ]
mode="\$(stat -f '%Lp' "\$expected_path")"
if [ "\$mode" != "600" ]; then
    printf 'published image mode is %s, expected 600\n' "\$mode" >&2
    exit 1
fi
EOF
}

test_long_clipboard_text_travels_on_stdin_not_as_an_argument() {
    run_isolated <<'EOF'
# Far past what tmux accepts as one command argument: 16 KB passes, 32 KB is refused.
expected=""
line="0123456789 0123456789 0123456789 0123456789 0123456789 0123456789 0123456789 0123456789\n"
for ((index = 0; index < 4096; index++)); do
    expected="${expected}${line}"
done
expected="${expected%$'\n'}"
[ "${#expected}" -gt 300000 ]

MOCK_PBPASTE_SET=1
MOCK_PBPASTE_TEXT="$expected"
MOCK_EXPECT_LOAD_BUFFER_SET=1
MOCK_EXPECT_LOAD_BUFFER="$expected"
MOCK_EXPECT_PASTE_BUFFER=1
MOCK_PNGPASTE_AVAILABLE=1
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
main

# The tmux mock answers "load-buffer -" only when standard input carries exactly this
# text, and refuses every set-buffer call, so getting here means it arrived intact.
assert_tmux_calls "load-buffer paste-buffer"
assert_call_count tmux 2
if grep -F "refusing to send text" "$PAW_LOG_FILE"; then
    printf 'the long paste was refused\n' >&2
    exit 1
fi
EOF
}

test_several_finder_files_go_in_as_a_markdown_list() {
    run_isolated <<'EOF'
# The lister's answer for three items copied in Finder: two files, one with a space in
# its name, and a folder.
one="$HOME/one.txt"
two="$HOME/two words.txt"
three="$HOME/folder/"
answer="$one"$'\n'"$two"$'\n'"$three"
list="- $one"$'\n'"- $two"$'\n'"- $three"
MOCK_PNGPASTE_AVAILABLE=1
MOCK_FURL_TOTAL_SET=1
MOCK_FURL_TOTAL=3
MOCK_FURL_LINES="$answer"
MOCK_EXPECT_LOAD_BUFFER_SET=1
MOCK_EXPECT_LOAD_BUFFER="$list"
MOCK_EXPECT_PASTE_BUFFER=1
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
unset file_answer file_total file_line file_path file_list file_paths file_shown FILENAME FILEPATH OUTPUT
main

# A list has newlines, so it takes the buffer (bracketed paste) and never send-keys.
# The tmux mock only answers load-buffer when standard input carries exactly this list.
assert_tmux_calls "load-buffer paste-buffer"
assert_call_count command 1
assert_call_count osascript 1
assert_call_count pngpaste 0
assert_call_count pbpaste 0
assert_call_count tmux 2
assert_call_count date 1
grep -F "Pasted 3 file paths as a list: - $one | - $two | - $three" "$PAW_LOG_FILE"
assert_main_locals
EOF
}

test_a_single_finder_path_with_spaces_is_sent_shell_quoted() {
    run_isolated <<'EOF'
finder_path="$HOME/finder file.txt"
touch "$finder_path"
MOCK_PNGPASTE_AVAILABLE=1
MOCK_FURL_TOTAL_SET=1
MOCK_FURL_TOTAL=1
MOCK_FURL_LINES="$finder_path"
MOCK_EXPECT_SEND_KEYS_SET=1
MOCK_EXPECT_SEND_KEYS="'$finder_path'"
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
unset file_answer file_total file_line file_path file_list file_paths file_shown FILENAME FILEPATH OUTPUT
main

assert_tmux_calls "send-keys"
assert_call_count tmux 1
grep -F "Pasted file path: '$finder_path'" "$PAW_LOG_FILE"
assert_main_locals
EOF
}

test_a_single_finder_path_with_an_apostrophe_is_sent_shell_quoted() {
    run_isolated <<'EOF'
finder_path="$HOME/it's.txt"
touch "$finder_path"
MOCK_PNGPASTE_AVAILABLE=1
MOCK_FURL_TOTAL_SET=1
MOCK_FURL_TOTAL=1
MOCK_FURL_LINES="$finder_path"
MOCK_EXPECT_SEND_KEYS_SET=1
MOCK_EXPECT_SEND_KEYS="'$HOME/it'\\''s.txt'"
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
unset file_answer file_total file_line file_path file_list file_paths file_shown FILENAME FILEPATH OUTPUT
main

assert_tmux_calls "send-keys"
assert_call_count tmux 1
grep -F "Pasted file path: '$HOME/it'\\''s.txt'" "$PAW_LOG_FILE"
# The pinned payload must parse back to the exact path, not merely look quoted.
parsed="$(env -u BASH_ENV bash -c "printf '%s' $MOCK_EXPECT_SEND_KEYS")"
[ "$parsed" = "$finder_path" ]
assert_main_locals
EOF
}

test_shell_quote_round_trips_apostrophes() {
    run_isolated <<'EOF'
export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"

# The canonical form of the reported case, pinned exactly.
[ "$(shell_quote "/tmp/it's.txt")" = "'/tmp/it'\\''s.txt'" ]
# A path that needs no quoting stays bare.
[ "$(shell_quote "/tmp/plain.txt")" = "/tmp/plain.txt" ]

for path in \
    "/tmp/it's.txt" \
    "/tmp/'leading.txt" \
    "/tmp/trailing'.txt" \
    "/tmp/a''b.txt" \
    "/tmp/it's a 'file'.txt" \
    "/tmp/with space.txt"
do
    quoted="$(shell_quote "$path")"
    parsed="$(env -u BASH_ENV bash -c "printf '%s' $quoted")"
    if [ "$parsed" != "$path" ]; then
        printf 'round-trip failed for %s: quoted=%s parsed=%s\n' "$path" "$quoted" "$parsed" >&2
        exit 1
    fi
done
EOF
}

test_a_finder_list_over_the_limit_is_cut_and_logged() {
    run_isolated <<'EOF'
answer=""
list=""
for ((index = 0; index < 100; index++)); do
    path="$HOME/file-$index.txt"
    answer="$answer"$'\n'"$path"
    list="$list"$'\n'"- $path"
done
answer="${answer#*$'\n'}"
list="${list#*$'\n'}"
MOCK_PNGPASTE_AVAILABLE=1
MOCK_FURL_TOTAL_SET=1
MOCK_FURL_TOTAL=150
MOCK_FURL_LINES="$answer"
MOCK_EXPECT_LOAD_BUFFER_SET=1
MOCK_EXPECT_LOAD_BUFFER="$list"
MOCK_EXPECT_PASTE_BUFFER=1
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
unset file_answer file_total file_line file_path file_list file_paths file_shown FILENAME FILEPATH OUTPUT
main

assert_tmux_calls "load-buffer paste-buffer"
grep -F "Clipboard holds 150 files; pasting the first 100" "$PAW_LOG_FILE"
grep -F "Pasted 100 file paths as a list: " "$PAW_LOG_FILE"
assert_main_locals
EOF
}

test_an_answer_that_is_not_a_file_list_is_ignored() {
    run_isolated <<'EOF'
# Whatever osascript prints is acted on only when it has the lister's two-line shape.
MOCK_PNGPASTE_AVAILABLE=1
MOCK_FURL_RAW_SET=1
MOCK_FURL_RAW="yes"
MOCK_PBPASTE_SET=1
MOCK_PBPASTE_TEXT="clipboard text"
MOCK_EXPECT_LOAD_BUFFER_SET=1
MOCK_EXPECT_LOAD_BUFFER="clipboard text"
MOCK_EXPECT_PASTE_BUFFER=1
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
main

assert_tmux_calls "load-buffer paste-buffer"
if grep -F "Pasted file path" "$PAW_LOG_FILE"; then
    printf 'a non-list answer was typed into the terminal\n' >&2
    exit 1
fi
EOF
}

test_a_failing_lister_leaves_the_paste_untouched() {
    run_isolated <<'EOF'
MOCK_PNGPASTE_AVAILABLE=1
MOCK_FURL_FAIL=1
MOCK_PBPASTE_SET=1
MOCK_PBPASTE_TEXT="clipboard text"
MOCK_EXPECT_LOAD_BUFFER_SET=1
MOCK_EXPECT_LOAD_BUFFER="clipboard text"
MOCK_EXPECT_PASTE_BUFFER=1
MOCK_LOG_TIMESTAMP_SET=1

export PAW_TMUX_PASTE_SOURCE_ONLY=1
source "$SCRIPT_PATH"
main

assert_tmux_calls "load-buffer paste-buffer"
assert_call_count osascript 1
EOF
}

test_the_script_and_its_javascript_agree_on_the_file_limit() {
    local script_limit javascript_limit
    script_limit="$(sed -n -E 's/^MAX_CLIPBOARD_FILES=([0-9]+)$/\1/p' "$SCRIPT_PATH")"
    javascript_limit="$(sed -n -E 's/^var MAX_FILES = ([0-9]+);$/\1/p' "$SCRIPT_PATH")"
    [ -n "$script_limit" ] && [ "$script_limit" = "$javascript_limit" ]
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
run_test test_paste_text_fails_closed_when_paste_buffer_fails "plain text fails closed when paste-buffer fails"
run_test test_send_text_rejects_newline "send-keys rejects newline text"
run_test test_malicious_config_is_not_evaluated "malicious config is not evaluated"
run_test test_invalid_config_uses_defaults_with_log "invalid config uses defaults with log"
run_test test_invalid_filename_formats_are_rejected_before_save "invalid filename formats are rejected before save"
run_test test_failed_image_cleanup_skips_symlink_and_directory "failed image cleanup skips symlink and directory"
run_test test_failed_image_cleanup_rejects_custom_and_symlink_roots "failed image cleanup rejects unsafe roots"
run_test test_paste_text_skips_tmux_when_clipboard_is_empty "empty clipboard is a no-op"
run_test test_pngpaste_missing_falls_back_to_text "pngpaste missing falls back to text"
run_test test_finder_file_path_is_sent "Finder file path is sent"
run_test test_missing_finder_path_continues_to_image_paste "missing Finder path continues to image paste"
run_test test_several_finder_files_go_in_as_a_markdown_list "several Finder files go in as a Markdown list"
run_test test_a_single_finder_path_with_spaces_is_sent_shell_quoted "a single Finder path with spaces is sent shell-quoted"
run_test test_a_single_finder_path_with_an_apostrophe_is_sent_shell_quoted "a single Finder path with an apostrophe is sent shell-quoted"
run_test test_shell_quote_round_trips_apostrophes "shell_quote round-trips apostrophes through a shell parse"
run_test test_a_finder_list_over_the_limit_is_cut_and_logged "a Finder list over the limit is cut and logged"
run_test test_an_answer_that_is_not_a_file_list_is_ignored "an answer that is not a file list is ignored"
run_test test_a_failing_lister_leaves_the_paste_untouched "a failing lister leaves the paste untouched"
run_test test_long_clipboard_text_travels_on_stdin_not_as_an_argument "long clipboard text travels on stdin, not as an argument"
run_test test_the_script_and_its_javascript_agree_on_the_file_limit "the script and its JavaScript agree on the file limit"
run_test test_image_paste_saves_and_sends_formatted_output "image paste saves and sends formatted output"
run_test test_failed_image_save_cleans_up_and_falls_back "failed image save cleans up and falls back"
run_test test_quota_allows_save_then_triggers_cleanup_with_exclude_file "quota allows save then triggers cleanup with exclude file"
run_test test_quota_refusal_publishes_nothing_and_falls_back_to_text "quota refusal publishes nothing and falls back to text"
run_test test_every_non_refusing_reason_code_still_saves "every non-refusing reason code still saves"
run_test test_quota_integration_faults_do_not_block_saving "quota integration faults do not block saving"
run_test test_cleanup_status_codes_never_affect_the_published_image "cleanup status codes never affect the published image"
run_test test_an_image_under_the_limit_costs_no_quota_subprocess "an image under the limit costs no quota subprocess"
run_test test_an_untrustworthy_limit_still_consults_the_component "an untrustworthy limit still consults the component"
run_test test_wrong_typed_config_fields_are_reported_and_defaulted "wrong-typed config fields are reported and defaulted"
run_test test_the_published_image_is_private_to_the_user "published image is private to the user"

if [ "$failed" -ne 0 ]; then
    exit 1
fi
