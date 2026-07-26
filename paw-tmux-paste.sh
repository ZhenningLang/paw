#!/usr/bin/env bash
# Paw tmux paste - clipboard image detection and paste for tmux
# If clipboard contains an image, saves it and sends the file path.
# Otherwise falls back to normal text paste.

set -euo pipefail

PAW_CONFIG_DIR="$HOME/.config/paw"
PAW_CONFIG_FILE="$PAW_CONFIG_DIR/config.json"
PAW_LOG_FILE="$PAW_CONFIG_DIR/paw.log"

SAVE_DIR="$PAW_CONFIG_DIR/images"
FILENAME_FORMAT="%Y%m%d_%H%M%S"
FILENAME_FORMAT_VALID=1
CONFIG_READ_VALID=1
OUTPUT_FORMAT="{path}"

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
    if not isinstance(config, dict):
        config = {}
    config_read_valid = True
except Exception:
    config = {}
    config_read_valid = False

save_directory = config.get("save_directory") or defaults[0]
output_format = config.get("output_format") or defaults[2]
filename_format = config.get("filename_format", defaults[1])
filename_valid = isinstance(filename_format, str) and not any(
    value in filename_format for value in ("/", "..", "\n", "\0")
)

if not isinstance(save_directory, str) or "\0" in save_directory:
    save_directory = defaults[0]
if not isinstance(output_format, str) or "\0" in output_format:
    output_format = defaults[2]
if not filename_valid:
    filename_format = ""

for value in (
    save_directory,
    "1" if filename_valid else "0",
    "1" if config_read_valid else "0",
    filename_format,
    output_format,
):
    os.write(1, value.encode("utf-8") + b"\0")
PY
)

    if [ "${#config_values[@]}" -eq 5 ]; then
        SAVE_DIR="${config_values[0]}"
        FILENAME_FORMAT_VALID="${config_values[1]}"
        CONFIG_READ_VALID="${config_values[2]}"
        FILENAME_FORMAT="${config_values[3]}"
        OUTPUT_FORMAT="${config_values[4]}"
        if [ "$CONFIG_READ_VALID" != "1" ]; then
            log "Invalid config; using defaults"
        fi
    else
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

paste_text() {
    local text
    text="$(pbpaste 2>/dev/null)" || true
    if [ -z "$text" ]; then
        return 0
    fi

    if tmux set-buffer -- "$text" && tmux paste-buffer -dp; then
        return 0
    fi

    log "tmux paste-buffer failed; refusing to send text"
    return 1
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

main() {
    local has_file file_path FILENAME FILEPATH OUTPUT

    if ! command -v pngpaste &>/dev/null; then
        log "pngpaste not found, falling back to text paste"
        paste_text
        return 0
    fi

    # Check if clipboard contains a file reference (e.g. file copied in Finder)
    # Must come before pngpaste check, because Finder also puts the file icon
    # as an image into the clipboard.
    # Use "clipboard info" to verify the type exists, not coercion which can
    # convert plain text into a bogus file URL.
    has_file=$(osascript -e 'try
clipboard info for «class furl»
return "yes"
on error
return "no"
end try' 2>/dev/null) || true

    if [ "$has_file" = "yes" ]; then
        file_path=$(osascript -e 'try
return POSIX path of (the clipboard as «class furl»)
on error
return ""
end try' 2>/dev/null) || true

        if [ -n "$file_path" ] && [ -e "$file_path" ]; then
            log "Pasted file path: $file_path"
            send_text_to_tmux "$file_path"
            return 0
        fi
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

        if pngpaste "$FILEPATH" 2>/dev/null && [ -f "$FILEPATH" ]; then
            OUTPUT="${OUTPUT_FORMAT//\{path\}/$FILEPATH}"
            OUTPUT="${OUTPUT//\{filename\}/$FILENAME}"
            OUTPUT="${OUTPUT//\{dir\}/$SAVE_DIR}"

            log "Pasted image: $OUTPUT"
            send_text_to_tmux "$OUTPUT"
        else
            safe_failed_image_cleanup "$FILEPATH" "$SAVE_DIR" "$FILENAME"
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
