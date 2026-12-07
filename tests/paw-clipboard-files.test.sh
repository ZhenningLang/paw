#!/usr/bin/env bash

# Runs the file-URL lister embedded in paw-tmux-paste.sh through the real osascript, against
# a private named pasteboard. The general pasteboard (whatever the user last copied) is
# neither read nor changed here, apart from one shape-only check at the very end.
#
# The unit suite (paw-tmux-paste.test.sh) mocks osascript, so it proves what Paw does with
# the lister's answer. This file proves the answer itself: every item is listed, in order,
# named as it is on disk, and what cannot be typed is left out.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPT_PATH="$ROOT_DIR/paw-tmux-paste.sh"

if [ "$(uname -s)" != "Darwin" ]; then
    printf 'ok - not macOS: the lister only exists here (# skipped)\n'
    exit 0
fi

FAILED=0
PASS=0

# run_case <label> <function>
run_case() {
    if "$2"; then
        printf 'ok - %s\n' "$1"
        PASS=$((PASS + 1))
    else
        printf 'not ok - %s\n' "$1" >&2
        FAILED=$((FAILED + 1))
    fi
}

SANDBOX="$(mktemp -d)"
PASTEBOARD="paw-test-$$-$RANDOM"

cleanup() {
    /usr/bin/osascript -l JavaScript - "$PASTEBOARD" <<'JXA' >/dev/null 2>&1 || true
ObjC.import("AppKit");
function run(argv) {
  var pb = $.NSPasteboard.pasteboardWithName(argv[0]);
  try { pb.releaseGlobally; } catch (e) { pb.clearContents; }
  return "";
}
JXA
    rm -rf "$SANDBOX"
}
trap cleanup EXIT

# The lister exactly as the paste script passes it to osascript. The script is sourced in a
# throwaway shell with a sandbox HOME, so the real ~/.config/paw is never read.
JXA="$(HOME="$SANDBOX/home" PAW_TMUX_PASTE_SOURCE_ONLY=1 bash -c 'source "$1"; printf "%s" "$PAW_CLIPBOARD_FILES_JXA"' _ "$SCRIPT_PATH")"
[ -n "$JXA" ]

export PAW_PASTEBOARD_NAME="$PASTEBOARD"

# One pasteboard item per argument. An argument that is not an absolute path becomes a
# plain-text item instead, which is what a copied paragraph looks like.
put_clipboard() {
    # stderr carries a harmless "sandbox_extension_consume" line per file URL on recent macOS.
    osascript -l JavaScript - "$PASTEBOARD" "$@" 2>/dev/null <<'JXA'
ObjC.import("AppKit");
function run(argv) {
  var pb = $.NSPasteboard.pasteboardWithName(argv[0]);
  pb.clearContents;
  var arr = $.NSMutableArray.alloc.init;
  for (var i = 1; i < argv.length; i++) {
    var item = $.NSPasteboardItem.alloc.init;
    if (argv[i].charAt(0) === "/") {
      item.setStringForType($.NSURL.fileURLWithPath(argv[i]).absoluteString, "public.file-url");
    } else {
      item.setStringForType(argv[i], "public.utf8-plain-text");
    }
    arr.addObject(item);
  }
  pb.writeObjects(arr);
  // The items hand their data to the pasteboard server lazily. Read them back and wait a
  // moment before this process exits, or a lister started right after can find them empty.
  var written = pb.pasteboardItems;
  for (var j = 0; j < written.count; j++) written.objectAtIndex(j).stringForType("public.file-url");
  delay(0.3);
  return "";
}
JXA
}

TOTAL=""
LINES=()

read_lister() {
    local answer line
    answer="$(/usr/bin/osascript -l JavaScript -e "$JXA" 2>/dev/null)" || return 1
    TOTAL="$answer"
    LINES=()
    # With nothing to list the answer is the count alone; $(...) drops its newline.
    if [[ "$answer" == *$'\n'* ]]; then
        TOTAL="${answer%%$'\n'*}"
        while IFS= read -r line; do
            LINES+=("$line")
        done <<< "${answer#*$'\n'}"
    fi
}

# Are the listed paths exactly these, in this order?
listed_paths_are() {
    [ "${#LINES[@]}" -eq "$#" ] || return 1
    local line
    for line in "${LINES[@]}"; do
        [ "$line" = "$1" ] || return 1
        shift
    done
}

FILES="$SANDBOX/files"
mkdir -p "$FILES/folder"
: > "$FILES/plain.txt"
: > "$FILES/two words.txt"
: > "$FILES/it's.txt"
: > "$FILES/中文 名.txt"
: > "$FILES/semi;colon.txt"

case_every_item_copied_in_finder_is_listed() {
    put_clipboard "$FILES/plain.txt" "$FILES/two words.txt" "$FILES/it's.txt" \
        "$FILES/中文 名.txt" "$FILES/semi;colon.txt" "$FILES/folder"
    read_lister
    # Paths come out as they are named on disk, one per line. Only a folder is marked, by a
    # trailing slash; quoting for a shell is the paste script's job, not the lister's.
    [ "$TOTAL" = "6" ] && listed_paths_are "$FILES/plain.txt" "$FILES/two words.txt" "$FILES/it's.txt" \
        "$FILES/中文 名.txt" "$FILES/semi;colon.txt" "$FILES/folder/"
}

case_a_file_that_no_longer_exists_is_left_out() {
    put_clipboard "$FILES/plain.txt" "$FILES/gone.txt" "$FILES/two words.txt"
    read_lister
    [ "$TOTAL" = "2" ] && listed_paths_are "$FILES/plain.txt" "$FILES/two words.txt"
}

case_plain_text_is_not_a_file_list() {
    put_clipboard "plain text, not a file"
    read_lister
    [ "$TOTAL" = "0" ] && [ "${#LINES[@]}" -eq 0 ]
}

case_an_empty_clipboard_is_not_a_file_list() {
    put_clipboard
    read_lister
    [ "$TOTAL" = "0" ] && [ "${#LINES[@]}" -eq 0 ]
}

case_a_long_finder_selection_is_cut_at_the_limit() {
    local paths=() expected=() index
    for index in $(seq -w 1 103); do
        : > "$FILES/f$index.txt"
        paths+=("$FILES/f$index.txt")
        if [ "$index" -le 100 ]; then
            expected+=("$FILES/f$index.txt")
        fi
    done
    put_clipboard "${paths[@]}"
    read_lister
    # 100 is MAX_CLIPBOARD_FILES in the paste script and MAX_FILES in the lister.
    [ "$TOTAL" = "103" ] && listed_paths_are "${expected[@]}"
}

case_without_the_test_hook_the_lister_reads_the_general_clipboard() {
    # Shape only: this must not depend on what the user last copied.
    local answer
    answer="$(env -u PAW_PASTEBOARD_NAME /usr/bin/osascript -l JavaScript -e "$JXA" 2>/dev/null)" || return 1
    [[ "${answer%%$'\n'*}" =~ ^[0-9]+$ ]]
}

run_case "every item copied in Finder is listed, in order, as it is named" case_every_item_copied_in_finder_is_listed
run_case "a file that no longer exists is left out" case_a_file_that_no_longer_exists_is_left_out
run_case "plain text on the clipboard is not a file list" case_plain_text_is_not_a_file_list
run_case "an empty clipboard is not a file list" case_an_empty_clipboard_is_not_a_file_list
run_case "a long Finder selection is cut at the limit" case_a_long_finder_selection_is_cut_at_the_limit
run_case "without the test hook the lister reads the general clipboard" case_without_the_test_hook_the_lister_reads_the_general_clipboard

printf '1..%d\n' "$((PASS + FAILED))"
[ "$FAILED" -eq 0 ]
