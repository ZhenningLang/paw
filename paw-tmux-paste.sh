#!/usr/bin/env bash
# Paw tmux paste - files, images and text on the clipboard, pasted into tmux.
# Files copied in Finder are sent as their path, several of them as a Markdown list.
# If the clipboard contains an image, saves it and sends the file path.
# Otherwise falls back to normal text paste.

set -euo pipefail

PAW_CONFIG_DIR="$HOME/.config/paw"
PAW_CONFIG_FILE="$PAW_CONFIG_DIR/config.json"
PAW_LOG_FILE="$PAW_CONFIG_DIR/paw.log"
PAW_CACHE_SCRIPT="$PAW_CONFIG_DIR/paw_cache.py"

SAVE_DIR="$PAW_CONFIG_DIR/images"
FILENAME_FORMAT="%Y%m%d_%H%M%S"
FILENAME_FORMAT_VALID=1
CONFIG_READ_VALID=1
OUTPUT_FORMAT="{path}"
# Must equal paw_cache.py's DEFAULT_MAX_CACHE_BYTES; a static test asserts they agree.
DEFAULT_MAX_CACHE_BYTES=1073741824
QUOTA_MAX="$DEFAULT_MAX_CACHE_BYTES"

# At most this many Finder paths are typed in one paste. Must equal MAX_FILES in the
# JavaScript below; a static test asserts they agree.
MAX_CLIPBOARD_FILES=100

# Every file URL on the clipboard, for one osascript call.
#
# The two AppleScript calls this replaces ("clipboard info", then "the clipboard as furl")
# could only ever name the first of several files copied in Finder. The answer starts with
# a line holding how many usable file URLs the clipboard holds, followed by up to
# MAX_FILES of them, one per line, a folder's path ending in a slash. A file that no
# longer exists, or whose path cannot be typed as one line, is not usable and is left
# out. Nothing but file URLs is read from the clipboard.
PAW_CLIPBOARD_FILES_JXA=''
IFS= read -r -d '' PAW_CLIPBOARD_FILES_JXA <<'JXA' || true
ObjC.import("AppKit");
var MAX_FILES = 100;
// Tests point this at a private pasteboard by exporting PAW_PASTEBOARD_NAME; nothing else sets it.
var named = ObjC.unwrap($.NSProcessInfo.processInfo.environment.objectForKey("PAW_PASTEBOARD_NAME"));
var pasteboard = named ? $.NSPasteboard.pasteboardWithName(named) : $.NSPasteboard.generalPasteboard;
var items = pasteboard.pasteboardItems, paths = [], total = 0;
for (var i = 0; items && i < items.count; i++) {
  var s = items.objectAtIndex(i).stringForType("public.file-url");
  if (!s || s.isNil()) continue;
  var u = $.NSURL.URLWithString(s);
  if (!u || u.isNil() || !u.isFileURL) continue;
  var p = ObjC.unwrap(u.path);
  if (typeof p !== "string" || p.charAt(0) !== "/" || /[\n\r]/.test(p)) continue;
  if (!$.NSFileManager.defaultManager.fileExistsAtPath(p)) continue;
  total++;
  if (paths.length < MAX_FILES) paths.push(u.hasDirectoryPath ? p + "/" : p);
}
total + "\n" + paths.join("\n");
JXA

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') [tmux-paste] $*" >> "$PAW_LOG_FILE" 2>/dev/null || true
}

if [ -f "$PAW_CONFIG_FILE" ] && command -v python3 &>/dev/null; then
    config_values=()
    while IFS= read -r -d '' config_value; do
        config_values[${#config_values[@]}]="$config_value"
    done < <(python3 - "$PAW_CONFIG_FILE" <<'PY' 2>/dev/null
import json
import os
import sys

defaults = ("~/.config/paw/images", "%Y%m%d_%H%M%S", "{path}")
try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        config = json.load(handle).get("paste_image", {})
    config_read_valid = isinstance(config, dict)
    if not config_read_valid:
        config = {}
except Exception:
    config = {}
    config_read_valid = False

max_cache_bytes = config.get("max_cache_bytes", 1073741824)
if isinstance(max_cache_bytes, bool) or not isinstance(max_cache_bytes, int) or max_cache_bytes <= 0:
    # Not trustworthy: leave it empty so the writer asks paw_cache.py rather than guessing.
    # Guessing the default here could skip a call the component would have refused.
    config_read_valid = False
    max_cache_bytes = ""

# A wrong-typed field is an invalid config, not a silent substitution: K17 says such a
# config still saves, but the user has to be told, so it clears config_read_valid too.
MISSING = object()


def read_string(key, default):
    global config_read_valid
    value = config.get(key, MISSING)
    # An absent key is "not configured"; an explicit null is a wrong-typed value, and the
    # other two writers already report it as one.
    if value is MISSING:
        return default
    if not isinstance(value, str) or "\0" in value:
        config_read_valid = False
        return default
    return value


save_directory = read_string("save_directory", defaults[0]) or defaults[0]
output_format = read_string("output_format", defaults[2]) or defaults[2]
filename_format = config.get("filename_format", MISSING)
if filename_format is MISSING:
    filename_format = defaults[1]
elif not isinstance(filename_format, str):
    config_read_valid = False
    filename_format = defaults[1]
filename_valid = not any(
    value in filename_format for value in ("/", "..", "\n", "\0")
)
if not filename_valid:
    filename_format = ""

cleanup_enabled = config.get("cleanup_enabled", MISSING)
if cleanup_enabled is not MISSING and not isinstance(cleanup_enabled, bool):
    config_read_valid = False

for value in (
    save_directory,
    "1" if filename_valid else "0",
    "1" if config_read_valid else "0",
    filename_format,
    output_format,
    str(max_cache_bytes),
):
    os.write(1, value.encode("utf-8") + b"\0")
PY
)

    if [ "${#config_values[@]}" -eq 6 ]; then
        SAVE_DIR="${config_values[0]}"
        FILENAME_FORMAT_VALID="${config_values[1]}"
        CONFIG_READ_VALID="${config_values[2]}"
        FILENAME_FORMAT="${config_values[3]}"
        OUTPUT_FORMAT="${config_values[4]}"
        QUOTA_MAX="${config_values[5]}"
        if [ "$CONFIG_READ_VALID" != "1" ]; then
            log "Invalid config; using defaults"
        fi
    else
        # A partial or failed read is "I could not learn the limit", not "there is no
        # limit configured". Leaving the numeric default in QUOTA_MAX would let the hot
        # path shortcut below skip a call the component would have refused (K18), so the
        # limit is cleared and the writer has to ask.
        QUOTA_MAX=""
        CONFIG_READ_VALID=0
        log "Could not read config safely; using defaults"
    fi
fi

SAVE_DIR="${SAVE_DIR/#\~/$HOME}"

trap 'log "Unexpected failure at line $LINENO: $BASH_COMMAND"' ERR

send_text_to_tmux() {
    local text="$1"
    if [[ "$text" == *$'\n'* ]]; then
        log "Refusing to send text containing a newline"
        return 1
    fi
    tmux send-keys -l -- "$text"
}

# Put text in front of the terminal through the tmux buffer and bracketed paste.
send_buffer() {
    local text="$1" what="$2"

    # The text goes in on standard input, never as an argument. tmux carries a command's
    # arguments through its client/server channel, which caps one argument far below a
    # long clipboard: 16 KB is accepted, 32 KB comes back "command too long", and the paste
    # ended with nothing typed. The buffer itself has no such limit.
    if printf '%s' "$text" | tmux load-buffer - && tmux paste-buffer -dp; then
        return 0
    fi

    log "tmux paste-buffer failed; refusing to send $what"
    return 1
}

paste_text() {
    local text
    text="$(pbpaste 2>/dev/null)" || true
    if [ -z "$text" ]; then
        return 0
    fi

    send_buffer "$text" "text"
}

# One path as a shell needs it: bare when it needs no quoting, single-quoted otherwise,
# which is the form Finder produces when a file is dragged into a terminal.
shell_quote() {
    local path="$1" quoted
    if [[ "$path" =~ ^/[A-Za-z0-9_/.@%+=,:-]+$ ]]; then
        printf '%s' "$path"
    else
        # An apostrophe cannot go inside single quotes, so it is written as '\'': the quotes
        # close, the apostrophe is escaped, and they open again. sed does the replacing because
        # bash 3.2 and bash 5 take the backslashes in a "${path//...}" replacement differently,
        # and neither takes them as this needs.
        quoted="$(printf '%s' "$path" | sed "s/'/'\\\\''/g")"
        printf "'%s'" "$quoted"
    fi
}

safe_failed_image_cleanup() {
    local filepath="$1" save_dir="$2" filename="$3"
    local default_dir="$PAW_CONFIG_DIR/images" real_save_dir real_default_dir

    if [ "$FILENAME_FORMAT_VALID" != "1" ]; then
        log "Skipping failed image cleanup: invalid filename_format"
        return 0
    fi
    if [ -z "$filename" ] || [ "$filepath" != "$save_dir/$filename" ] \
        || [[ "$filename" == *"/"* || "$filename" == *".."* || "$filename" == *$'\n'* ]]; then
        log "Skipping failed image cleanup: invalid generated filename"
        return 0
    fi
    if [ -L "$save_dir" ] || [ ! -d "$save_dir" ]; then
        log "Skipping failed image cleanup: cache boundary rejected"
        return 0
    fi
    if ! real_save_dir="$(python3 - "$save_dir" <<'PY'
import os
import sys
print(os.path.realpath(sys.argv[1]))
PY
)" || ! real_default_dir="$(python3 - "$default_dir" <<'PY'
import os
import sys
print(os.path.realpath(sys.argv[1]))
PY
)" || [ "$real_save_dir" != "$real_default_dir" ]; then
        log "Skipping failed image cleanup: cache boundary rejected"
        return 0
    fi
    if [ -f "$filepath" ] && [ ! -L "$filepath" ]; then
        rm -f -- "$filepath"
        return 0
    fi
    log "Skipping failed image cleanup: target is not a regular file"
}

# Ask paw_cache.py whether an image of this size may be saved.
# The verdict is the component's `allowed` field, which by contract is true for every
# exit code except 5 -- a non-zero status on its own is never a refusal. A missing
# component or an unusable answer keeps the pre-cache behaviour: save the image.
cache_allows_save() {
    local size="$1"
    local quota_json quota_rc=0 quota_field allowed reason_code reason quota_size quota_max
    local quota_fields=()

    # Of the five K17 rows, only single-file-over-quota refuses, and it requires
    # size > max. Below the configured limit the answer is "save" no matter what the
    # boundary or cleanup_enabled say, so the hot path pays nothing to learn it. The
    # component is still the only thing that can produce a refusal.
    if [ -n "$QUOTA_MAX" ] && [ "$size" -le "$QUOTA_MAX" ]; then
        return 0
    fi

    if [ ! -f "$PAW_CACHE_SCRIPT" ] || ! command -v python3 &>/dev/null; then
        log "Cache quota check unavailable: paw_cache.py is not installed; saving image"
        return 0
    fi

    quota_json="$(python3 "$PAW_CACHE_SCRIPT" check-quota --size "$size" --json 2>/dev/null)" \
        || quota_rc=$?

    while IFS= read -r -d '' quota_field; do
        quota_fields[${#quota_fields[@]}]="$quota_field"
    done < <(python3 - "$quota_json" "$quota_rc" <<'PY' 2>/dev/null
import json
import os
import sys

FIELDS = {
    "allowed": bool,
    "enforced": bool,
    "size": int,
    "max": int,
    "reason_code": str,
    "reason": str,
}


def emit(*values):
    for value in values:
        os.write(1, value.encode("utf-8") + b"\0")


try:
    payload = json.loads(sys.argv[1])
    status = int(sys.argv[2])
except Exception:
    emit("0", "", "", "", "", "")
    raise SystemExit(0)

usable = isinstance(payload, dict) and set(payload) == set(FIELDS)
usable = usable and all(type(payload[name]) is kind for name, kind in FIELDS.items())
# Only exit code 5 refuses a save. A payload that contradicts its own exit code is an
# integration fault, not a verdict Paw may act on.
usable = usable and payload["allowed"] == (status != 5)
if not usable:
    emit("0", "", "", "", "", "")
    raise SystemExit(0)

emit(
    "1",
    "1" if payload["allowed"] else "0",
    payload["reason_code"],
    payload["reason"],
    str(payload["size"]),
    str(payload["max"]),
)
PY
)

    if [ "${#quota_fields[@]}" -ne 6 ] || [ "${quota_fields[0]}" != "1" ]; then
        log "Cache quota check returned an unusable answer (status $quota_rc); saving image"
        return 0
    fi
    allowed="${quota_fields[1]}"
    reason_code="${quota_fields[2]}"
    reason="${quota_fields[3]}"
    quota_size="${quota_fields[4]}"
    quota_max="${quota_fields[5]}"

    if [ "$reason_code" = "invalid-config" ]; then
        log "Paw config is invalid ($reason); cache quota is not enforced"
    fi
    if [ "$allowed" = "1" ]; then
        return 0
    fi
    log "Refusing to save image: $reason (size=$quota_size max=$quota_max)"
    return 1
}

# Hand the disk budget back to paw_cache.py. The exclude file names the image this run
# just published so the cleaner cannot delete it (K11/S8).
#
# This machine has no setsid, so the phase spec's exact detach spike does not hold and
# the call is synchronous. The formatted path has already been sent by this point, so
# cleanup never sits in front of what the user sees.
trigger_cache_cleanup() {
    local name="$1" exclude_file clean_rc=0

    if [ ! -f "$PAW_CACHE_SCRIPT" ] || ! command -v python3 &>/dev/null; then
        log "Cache cleanup skipped: paw_cache.py is not installed"
        return 0
    fi
    if ! exclude_file="$(mktemp "${TMPDIR:-/tmp}/paw-exclude-XXXXXX")"; then
        log "Cache cleanup skipped: cannot create the exclude file"
        return 0
    fi
    if ! printf '%s\0' "$name" > "$exclude_file"; then
        log "Cache cleanup skipped: cannot write the exclude file"
        rm -f -- "$exclude_file"
        return 0
    fi

    python3 "$PAW_CACHE_SCRIPT" clean --exclude-file "$exclude_file" >/dev/null 2>&1 \
        || clean_rc=$?
    case "$clean_rc" in
        0) ;;
        3) log "Cache cleanup skipped: another cleanup is already running" ;;
        4) log "Cache cleanup stopped at its per-run deletion cap; cache is still above target" ;;
        6) log "Cache cleanup deleted nothing: its audit log is unavailable" ;;
        *) log "Cache cleanup failed with status $clean_rc" ;;
    esac
    rm -f -- "$exclude_file"
}

# The file URLs on the clipboard: a first line with how many usable ones there are, then
# one path per line. Prints nothing when there are none, when osascript fails, or when the
# answer does not have that shape, so the caller goes on to the image and text paths as
# before.
clipboard_files() {
    local answer total
    answer="$(osascript -l JavaScript -e "$PAW_CLIPBOARD_FILES_JXA" 2>/dev/null)" || return 0
    total="${answer%%$'\n'*}"
    case "$total" in
        ''|*[!0-9]*) return 0 ;;
    esac
    if [ "$total" = "0" ] || [[ "$answer" != *$'\n'* ]]; then
        return 0
    fi
    # The length check keeps a nonsensical count from overflowing the comparison.
    if [ "${#total}" -le 9 ] && [ "$total" -gt "$MAX_CLIPBOARD_FILES" ]; then
        log "Clipboard holds $total files; pasting the first $MAX_CLIPBOARD_FILES"
    fi
    printf '%s' "$answer"
}

main() {
    local file_answer file_total file_line file_path file_list file_paths file_shown
    local FILENAME FILEPATH OUTPUT STAGING STAGING_NAME IMAGE_SIZE SEND_STATUS

    if ! command -v pngpaste &>/dev/null; then
        log "pngpaste not found, falling back to text paste"
        paste_text
        return 0
    fi

    # Check if the clipboard contains file references (files or folders copied in Finder).
    # Must come before pngpaste check, because Finder also puts the file icon
    # as an image into the clipboard.
    file_answer="$(clipboard_files)" || true
    file_total="${file_answer%%$'\n'*}"
    file_paths=()
    if [ -n "$file_answer" ] && [ "$file_total" != "0" ]; then
        while IFS= read -r file_path; do
            file_paths+=("$file_path")
        done <<< "${file_answer#*$'\n'}"
    fi

    if [ "${#file_paths[@]}" -eq 1 ]; then
        file_line="$(shell_quote "${file_paths[0]}")"
        log "Pasted file path: $file_line"
        send_text_to_tmux "$file_line"
        return 0
    fi
    if [ "${#file_paths[@]}" -gt 1 ]; then
        # Several files go in as a Markdown list, one per line, the way Hermes Desktop shows
        # one block per file. The list has newlines, so it takes the bracketed-paste path and
        # never send-keys.
        file_list=""
        for file_path in "${file_paths[@]}"; do
            file_list="${file_list}- ${file_path}"$'\n'
        done
        # paw.log keeps showing exactly what was sent, on one line.
        file_shown="${file_list%$'\n'}"
        file_shown="${file_shown//$'\n'/ | }"
        log "Pasted ${#file_paths[@]} file paths as a list: $file_shown"
        send_buffer "${file_list%$'\n'}" "file list"
        return 0
    fi

    if pngpaste - > /dev/null 2>&1; then
        if [ "$FILENAME_FORMAT_VALID" != "1" ]; then
            log "Invalid filename_format; refusing image write"
            return 1
        fi
        mkdir -p "$SAVE_DIR"
        FILENAME="$(date +"$FILENAME_FORMAT").png"
        if [[ "$FILENAME" == *"/"* || "$FILENAME" == *".."* || "$FILENAME" == *$'\n'* ]]; then
            log "Invalid generated filename; refusing image write"
            return 1
        fi
        FILEPATH="$SAVE_DIR/$FILENAME"

        # Stage inside the cache directory first. The quota verdict has to be known
        # before an oversized image can ever exist at its final path.
        if ! STAGING="$(mktemp "$SAVE_DIR/.paw-tmp-XXXXXX")"; then
            log "Could not create a staging file, falling back to text paste"
            paste_text
            return 0
        fi
        STAGING_NAME="${STAGING##*/}"

        if pngpaste "$STAGING" 2>/dev/null && [ -f "$STAGING" ]; then
            IMAGE_SIZE=$(( $(wc -c < "$STAGING") ))
            if ! cache_allows_save "$IMAGE_SIZE"; then
                safe_failed_image_cleanup "$STAGING" "$SAVE_DIR" "$STAGING_NAME"
                paste_text
                return 0
            fi
            # Explicit, not inherited from mktemp: there is no guarantee pngpaste writes
            # in place rather than recreating the file, and README promises 0600.
            chmod 600 "$STAGING"
            if ! mv -f -- "$STAGING" "$FILEPATH"; then
                safe_failed_image_cleanup "$STAGING" "$SAVE_DIR" "$STAGING_NAME"
                log "Failed to publish image, falling back to text paste"
                paste_text
                return 0
            fi

            OUTPUT="${OUTPUT_FORMAT//\{path\}/$FILEPATH}"
            OUTPUT="${OUTPUT//\{filename\}/$FILENAME}"
            OUTPUT="${OUTPUT//\{dir\}/$SAVE_DIR}"

            log "Pasted image: $OUTPUT"
            SEND_STATUS=0
            send_text_to_tmux "$OUTPUT" || SEND_STATUS=$?
            trigger_cache_cleanup "$FILENAME"
            return "$SEND_STATUS"
        else
            safe_failed_image_cleanup "$STAGING" "$SAVE_DIR" "$STAGING_NAME"
            log "Failed to save image, falling back to text paste"
            paste_text
        fi
    else
        log "No image in clipboard, pasting text"
        paste_text
    fi
}

if [ "${PAW_TMUX_PASTE_SOURCE_ONLY:-0}" != "1" ] && [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main "$@"
fi
