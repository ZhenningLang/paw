#!/usr/bin/env python3
"""
Paw - iTerm2 Clipboard Image Paste Plugin
Detects image in clipboard on Cmd+V, saves to file, pastes the path.
Files copied in Finder are typed as their path, several of them as a Markdown list,
the same way paw-tmux-paste.sh does it.
Word segmentation features are handled by paw.zsh (zsh widget layer).
"""

import iterm2
import subprocess
import sys
import os
import json
import logging
import re
import tempfile
import threading
from datetime import datetime
from pathlib import Path

PAW_DIR = os.path.expanduser("~/.config/paw")
LOG_FILE = os.path.join(PAW_DIR, "paw.log")
# Resolved once, like LOG_FILE: this plugin runs for the lifetime of iTerm2 and must not
# follow a HOME that changes underneath it.
CACHE_SCRIPT = Path(PAW_DIR) / "paw_cache.py"
os.makedirs(PAW_DIR, exist_ok=True)

logger = logging.getLogger("paw")


def configure_logging(log_file=LOG_FILE):
    """Keep exactly one open handler for one log path.

    Building a FileHandler and letting basicConfig discard it leaks the open file, which
    is what made repeated imports raise ResourceWarning. Reconfiguring for a new path
    closes the previous handler instead of stacking another one on top.
    """
    logger.setLevel(logging.INFO)
    for handler in list(logger.handlers):
        if getattr(handler, "baseFilename", None) == log_file:
            return
        logger.removeHandler(handler)
        handler.close()
    handler = logging.FileHandler(log_file)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)
    logger.propagate = False


configure_logging()

DEFAULT_CONFIG = {
    "paste_image": {
        "save_directory": "~/.config/paw/images",
        "filename_format": "%Y%m%d_%H%M%S",
        "output_format": "{path}",
    },
}

# Must equal paw_cache.py's DEFAULT_MAX_CACHE_BYTES; a static test asserts they agree.
DEFAULT_MAX_CACHE_BYTES = 1024 * 1024 * 1024

# At most this many Finder paths are typed in one paste. Must equal MAX_CLIPBOARD_FILES in
# paw-tmux-paste.sh and MAX_FILES in the lister below; a static test asserts they agree.
MAX_CLIPBOARD_FILES = 100

# Every file URL on the clipboard, for one osascript call.
#
# Byte for byte the PAW_CLIPBOARD_FILES_JXA of paw-tmux-paste.sh, so both paths read the
# clipboard the same way; a static test asserts the two agree. A raw string, and the newline
# after its last line is part of it: both are what keeps the text identical.
#
# The two AppleScript calls this replaces ("clipboard info", then "the clipboard as furl")
# could only ever name the first of several files copied in Finder. The answer starts with
# a line holding how many usable file URLs the clipboard holds, followed by up to
# MAX_CLIPBOARD_FILES of them, one per line, a folder's path ending in a slash. A file that
# no longer exists, or whose path cannot be typed as one line, is not usable and is left
# out. Nothing but file URLs is read from the clipboard.
PAW_CLIPBOARD_FILES_JXA = r'''ObjC.import("AppKit");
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
'''

QUOTA_FIELDS = {
    "allowed": bool,
    "enforced": bool,
    "size": int,
    "max": int,
    "reason_code": str,
    "reason": str,
}

CLEANUP_STATUS_NOTES = {
    3: "another cleanup is already running",
    4: "stopped at its per-run deletion cap; the cache is still above target",
    6: "deleted nothing because its audit log is unavailable",
}

cleanup_threads = []


def load_config():
    config = json.loads(json.dumps(DEFAULT_CONFIG))
    p = Path.home() / ".config" / "paw" / "config.json"
    if p.exists():
        try:
            # Pinned, like paw_cache.py and pawCache.ts: reading config.json in the
            # locale encoding would make a non-ASCII save_directory fail to decode on a
            # non-UTF-8 system and silently fall back to the defaults.
            with open(p, encoding="utf-8") as f:
                user = json.load(f)
            for k, v in user.items():
                if k in config and isinstance(config[k], dict):
                    # A structurally wrong section (e.g. a list) must not replace the
                    # defaults: every later reader calls .get() on it.
                    if isinstance(v, dict):
                        config[k].update(v)
                    else:
                        logger.error(f"Config section {k!r} is not an object; using defaults")
                else:
                    config[k] = v
        except Exception as e:
            logger.error(f"Config load error: {e}")
    return config


def clipboard_files():
    """Every file URL on the clipboard, as the paths to type; a folder's ends in a slash.

    Returns [] when the clipboard holds no usable file URL, when osascript fails or does
    not answer in time, or when its answer is not shaped the way the lister shapes it. The
    caller then goes on to the image and text paths as before.

    Finder also puts the file's icon on the clipboard as an image, so this has to be
    consulted before any image flavour or every file copy writes a junk PNG into the cache.
    "clipboard info" was used for that rather than coercion, which happily turns plain text
    into a bogus file URL; the lister goes further and reads nothing but file URLs.
    """
    try:
        answer = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", PAW_CLIPBOARD_FILES_JXA],
            capture_output=True, timeout=2,
        )
    except Exception as error:
        logger.error(f"Clipboard file check failed: {error}")
        return []
    if answer.returncode != 0:
        detail = answer.stderr.decode("utf-8", "replace").strip()[:200]
        logger.error(f"Clipboard file check failed with status {answer.returncode}: {detail}")
        return []
    try:
        # Bytes, decoded here: osascript writes UTF-8 whatever the locale says, and a path
        # has to come out as it is named on disk.
        lines = answer.stdout.decode("utf-8").split("\n")
    except UnicodeDecodeError as error:
        logger.error(f"Clipboard file list is not UTF-8: {error}")
        return []
    count_line, paths = lines[0], lines[1:]
    if paths and paths[-1] == "":  # osascript ends its output with a newline
        paths.pop()
    if not re.fullmatch(r"[0-9]+", count_line):
        logger.error("Clipboard file list does not start with a count")
        return []
    count = int(count_line)
    # The lister names every usable file up to the limit, and a path always starts with a
    # slash. Anything else is not its answer, and typing a guess would be worse than
    # falling through to the image and text paths.
    if len(paths) != min(count, MAX_CLIPBOARD_FILES) or not all(p.startswith("/") for p in paths):
        logger.error("Clipboard file list does not have the shape the lister produces")
        return []
    if count > MAX_CLIPBOARD_FILES:
        logger.info(f"Clipboard holds {count} files; pasting the first {MAX_CLIPBOARD_FILES}")
    return paths


# The paths that need no quoting when typed into a shell: the rule of shell_quote() in
# paw-tmux-paste.sh.
SHELL_SAFE_PATH = re.compile(r"/[A-Za-z0-9_/.@%+=,:-]+")


def shell_quote(path):
    """One path as a shell needs it: bare when it needs no quoting, single-quoted otherwise.

    The rule of shell_quote() in paw-tmux-paste.sh, which is also what Finder produces when
    a file is dragged into a terminal.
    """
    if SHELL_SAFE_PATH.fullmatch(path):
        return path
    return "'" + path.replace("'", "'\\''") + "'"


def has_clipboard_image():
    # Finder file URLs are rejected before this runs; see clipboard_files().
    for fmt in ("PNGf", "TIFF"):
        try:
            r = subprocess.run(
                ["osascript", "-e",
                 f'try\nclipboard info for «class {fmt}»\nreturn "yes"\n'
                 f'on error\nreturn "no"\nend try'],
                capture_output=True, text=True, timeout=2,
            )
            if "yes" in r.stdout:
                return True
        except Exception:
            pass
    return False


def cache_quota_decision(size):
    """Ask paw_cache.py whether an image of this size may be saved.

    Returns the component's verdict, or None when it cannot answer. None means the
    quota simply is not in force -- a missing or broken cache component must never cost
    the user their paste.
    """
    if not CACHE_SCRIPT.is_file():
        return None
    try:
        result = subprocess.run(
            [sys.executable, str(CACHE_SCRIPT), "check-quota", "--size", str(size), "--json"],
            capture_output=True, text=True, timeout=10,
        )
        payload = json.loads(result.stdout)
    except Exception as error:
        logger.error(f"Cache quota check failed: {error}")
        return None
    if not isinstance(payload, dict) or set(payload) != set(QUOTA_FIELDS):
        logger.error("Cache quota check returned an unexpected payload")
        return None
    if any(type(payload[name]) is not kind for name, kind in QUOTA_FIELDS.items()):
        logger.error("Cache quota check returned unexpected field types")
        return None
    # Only exit code 5 refuses a save. A payload that contradicts its own exit code is an
    # integration fault, not a verdict Paw may act on.
    if payload["allowed"] != (result.returncode != 5):
        logger.error(f"Cache quota check contradicts its exit status {result.returncode}")
        return None
    return payload


def configured_max_bytes(cfg):
    """The configured limit, or None when it cannot be trusted."""
    value = cfg.get("max_cache_bytes", DEFAULT_MAX_CACHE_BYTES)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def staged_image_is_allowed(temp_path, cfg):
    """Decide on the staged bytes, before anything can appear at the final path."""
    try:
        size = os.path.getsize(temp_path)
    except OSError as error:
        logger.error(f"Cannot measure the staged image: {error}")
        return False
    # Of the five K17 rows, only single-file-over-quota refuses, and it requires
    # size > max. Below the configured limit every row saves, so there is nothing to ask
    # and the paste pays no subprocess. The component still owns every refusal.
    limit = configured_max_bytes(cfg)
    if limit is not None and size <= limit:
        return True
    decision = cache_quota_decision(size)
    if decision is None:
        return True
    if decision["allowed"]:
        if decision["reason_code"] == "invalid-config":
            logger.error(
                f"Paw config is invalid ({decision['reason']}); the cache quota is not enforced"
            )
        return True
    logger.error(
        f"Refusing to save image: {decision['reason']} "
        f"(size={decision['size']} max={decision['max']})"
    )
    return False


def publish_staged_image(temp_path, filepath):
    """Move a staged PNG to its final name, private to the user.

    The mode is set explicitly rather than inherited: `sips --out` rebuilds its target
    (so the mode falls back to 0666 & ~umask), and there is no guarantee pngpaste writes
    in place either. README promises 0600 unconditionally, so the writer has to enforce
    it rather than hope the external tool preserved mkstemp's.
    """
    os.chmod(temp_path, 0o600)
    os.replace(temp_path, filepath)


def remove_exclude_file(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as error:
        logger.error(f"Could not remove the cache exclude file: {error}")


def reap_cache_cleanup(child, exclude_path):
    """Wait for the detached cleaner, then reclaim its exclude file.

    The file must outlive the spawn call: unlinking it immediately would race the child
    to its own argument.
    """
    try:
        status = child.wait()
        if status:
            note = CLEANUP_STATUS_NOTES.get(status, f"failed with status {status}")
            logger.info(f"Cache cleanup {note}")
    finally:
        remove_exclude_file(exclude_path)


def trigger_cache_cleanup(name):
    """Hand the disk budget back to paw_cache.py without blocking the paste.

    The exclude file names the image just published so the cleaner cannot delete it
    (K11/S8). Returns the reaper thread.
    """
    cleanup_threads[:] = [thread for thread in cleanup_threads if thread.is_alive()]
    if not CACHE_SCRIPT.is_file():
        logger.info("Paw cache component is not installed; skipping cleanup")
        return None
    try:
        handle, exclude_path = tempfile.mkstemp(prefix="paw-exclude-")
        with os.fdopen(handle, "wb") as exclude_file:
            exclude_file.write(os.fsencode(name) + b"\0")
    except OSError as error:
        logger.error(f"Cache cleanup skipped; cannot write the exclude file: {error}")
        return None
    try:
        child = subprocess.Popen(
            [sys.executable, str(CACHE_SCRIPT), "clean", "--exclude-file", exclude_path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as error:
        logger.error(f"Cache cleanup could not start: {error}")
        remove_exclude_file(exclude_path)
        return None
    thread = threading.Thread(target=reap_cache_cleanup, args=(child, exclude_path), daemon=True)
    cleanup_threads.append(thread)
    thread.start()
    return thread


def paste_image_settings(config):
    """The paste_image section with every wrong-typed field replaced by its default.

    A field of the wrong type is an invalid config, not a crash and not a silent
    substitution: K17 says such a config still saves, but the user has to be told. Both
    the section and each field are checked, because either can come from hand-edited JSON.
    """
    section = config.get("paste_image", {})
    if not isinstance(section, dict):
        logger.error("Invalid paste_image config section; using defaults")
        section = {}
    settings = {}
    for name, default in DEFAULT_CONFIG["paste_image"].items():
        value = section.get(name, default)
        if isinstance(value, type(default)) and not isinstance(value, bool):
            settings[name] = value
            continue
        logger.error(f"Invalid paste_image.{name} in config ({type(value).__name__}); using the default")
        settings[name] = default
    # Carried through unvalidated on purpose: configured_max_bytes() decides whether it is
    # trustworthy, and an untrustworthy limit must mean "ask paw_cache.py", never "assume
    # the 1 GiB default" -- that would let the writer skip a call the component would have
    # refused.
    if "max_cache_bytes" in section:
        settings["max_cache_bytes"] = section["max_cache_bytes"]
    return settings


def save_clipboard_image(config):
    cfg = paste_image_settings(config)
    filename_format = cfg["filename_format"]
    if any(value in filename_format for value in ("/", "..", "\n", "\0")):
        logger.error("Invalid filename_format; refusing to save clipboard image")
        return None

    filename = datetime.now().strftime(filename_format) + ".png"
    if any(value in filename for value in ("/", "..", "\n", "\0")):
        logger.error("Invalid generated filename; refusing to save clipboard image")
        return None

    save_dir = os.path.expanduser(cfg["save_directory"])
    os.makedirs(save_dir, exist_ok=True)
    filepath = os.path.join(save_dir, filename)
    temp_png_path = None
    temp_tiff_path = None

    try:
        temp_fd, temp_png_path = tempfile.mkstemp(prefix=".paw-tmp-", dir=save_dir)
        os.close(temp_fd)
        try:
            r = subprocess.run(["pngpaste", temp_png_path], capture_output=True, timeout=10)
        except FileNotFoundError:
            r = None
        if r is not None and r.returncode == 0 and os.path.exists(temp_png_path):
            if not staged_image_is_allowed(temp_png_path, cfg):
                return None
            publish_staged_image(temp_png_path, filepath)
            temp_png_path = None
            trigger_cache_cleanup(filename)
            return filepath

        temp_fd, temp_tiff_path = tempfile.mkstemp(prefix=".paw-tmp-", dir=save_dir)
        os.close(temp_fd)
        script = (
            f'set theFile to POSIX file "{temp_tiff_path}"\n'
            f'try\n'
            f'set theData to the clipboard as «class TIFF»\n'
            f'set fileRef to open for access theFile with write permission\n'
            f'write theData to fileRef\n'
            f'close access fileRef\n'
            f'return "ok"\n'
            f'on error errMsg\nreturn "err: " & errMsg\nend try'
        )
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and "ok" in r.stdout:
            converted = subprocess.run(
                ["sips", "-s", "format", "png", temp_tiff_path, "--out", temp_png_path],
                capture_output=True,
                timeout=10,
            )
            if converted.returncode == 0 and os.path.exists(temp_png_path):
                if not staged_image_is_allowed(temp_png_path, cfg):
                    return None
                publish_staged_image(temp_png_path, filepath)
                temp_png_path = None
                trigger_cache_cleanup(filename)
                return filepath
    except Exception as e:
        logger.error(f"Save error: {e}")
    finally:
        for temp_path in (temp_tiff_path, temp_png_path):
            if not temp_path:
                continue
            try:
                os.unlink(temp_path)
            except FileNotFoundError:
                pass
            except OSError as e:
                logger.error(f"Failed to remove temporary image: {e}")
    return None


# What a terminal with bracketed paste mode turned on receives around a paste. iTerm2's own
# ⌘V puts them there (PTYSession pasteString:flags:); the Python API's async_send_text does
# not, it only types what it is given.
BRACKETED_PASTE_START = "\x1b[200~"
BRACKETED_PASTE_END = "\x1b[201~"

# The control characters iTerm2's own paste removes (iTermPasteHelper's
# unsafeControlCodeSet): everything below 0x20 except tab, line feed, form feed and
# carriage return. Inside a bracketed paste an ESC is not text: an ESC[201~ in it ends the
# paste right there, and whatever follows arrives as keystrokes.
UNSAFE_CONTROL_CODES = re.compile("[\x00-\x08\x0b\x0e-\x1f]")


def terminal_input(text):
    """What one paste of this text should put on the terminal, or None for nothing.

    A single line is typed as it is. Anything with a line break goes in as one bracketed
    paste, the way iTerm2's own ⌘V sends it, so a shell takes the whole block into its input
    instead of running it a line at a time.

    Line breaks are sent as LF: a shell takes CR and LF alike inside a paste, but shows a
    CRLF as two line breaks. Line breaks at the very end are dropped, as the tmux path drops
    them; they would only leave an empty line behind.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    if not text:
        return None
    if "\n" not in text:
        return text
    return BRACKETED_PASTE_START + UNSAFE_CONTROL_CODES.sub("", text) + BRACKETED_PASTE_END


async def send_text_to_session(session, text):
    """The single place anything reaches the terminal.

    Deliberately unfiltered: the user's third non-negotiable scenario is "paste a large
    block of text", and a large block of text has newlines in it. Refusing them here is
    what silently swallowed every multi-line paste in iTerm2.

    How text goes in matters as much as whether. async_send_text types what it is given
    and iTerm2 does not wrap it in a bracketed paste (3.6.6: iTermAPIHelper's
    apiServerSendText hands the text straight to PTYSession writeTask). Typed, a newline is
    Enter, so a shell ran a pasted block one line at a time. terminal_input() decides what
    is typed and what is pasted; nothing is ever sent line by line.
    """
    payload = terminal_input(text)
    if payload is None:
        return True
    await session.async_send_text(payload)
    return True


async def send_path_to_session(session, path):
    """Send a path Paw itself produced.

    Paths are the case the newline gate exists for: iTerm2 has no `send-keys` boundary,
    so a newline inside a generated path would arrive as a second command line, and no
    legitimate path or output_format expansion contains one. A carriage return is Enter
    the same way, so it is refused too.
    """
    if "\n" in path or "\r" in path:
        logger.error("Refusing to send a path containing a newline")
        return False
    return await send_text_to_session(session, path)


def markdown_list(paths):
    """Several paths as Hermes Desktop shows several files: one block per file."""
    return "\n".join(f"- {path}" for path in paths)


async def handle_paste(session, config):
    paths = clipboard_files()
    if len(paths) == 1:
        line = shell_quote(paths[0])
        logger.info(f"Pasted file path: {line}")
        await send_path_to_session(session, line)
        return
    if len(paths) > 1:
        # One bracketed paste, never typed: the list has newlines, and a typed newline is
        # Enter. paw.log keeps showing exactly what was sent, on one line.
        listing = markdown_list(paths)
        logger.info(f"Pasted {len(paths)} file paths as a list: {listing.replace(chr(10), ' | ')}")
        await send_text_to_session(session, listing)
        return
    if has_clipboard_image():
        filepath = save_clipboard_image(config)
        if filepath:
            fmt = paste_image_settings(config)["output_format"]
            output = fmt.format(
                path=filepath,
                filename=os.path.basename(filepath),
                dir=os.path.dirname(filepath),
            )
            logger.info(f"Pasted image: {output}")
            await send_path_to_session(session, output)
            return
    try:
        r = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=2)
        if r.stdout:
            await send_text_to_session(session, r.stdout)
    except Exception as e:
        logger.error(f"Text paste error: {e}")


async def paste_for_session(session):
    """One config read per paste.

    This plugin lives as long as iTerm2 does -- days, sometimes. A config read once at
    startup freezes max_cache_bytes, save_directory and filename_format for that whole
    time, while paw_cache.py re-reads on every call. Lowering the limit would then leave
    the writer permanently more permissive than the component (K18), which is the one
    thing the quota shortcut may never be.
    """
    await handle_paste(session, load_config())


async def main(connection):
    logger.info("Paw image paste plugin starting...")

    pattern = iterm2.KeystrokePattern()
    pattern.required_modifiers = [iterm2.Modifier.COMMAND]
    pattern.keycodes = [iterm2.Keycode.ANSI_V]

    try:
        async with iterm2.KeystrokeFilter(connection, [pattern]):
            async with iterm2.KeystrokeMonitor(connection) as monitor:
                logger.info("Ready. Listening for Cmd+V...")
                while True:
                    keystroke = await monitor.async_get()
                    if (keystroke.keycode == iterm2.Keycode.ANSI_V
                            and iterm2.Modifier.COMMAND in keystroke.modifiers):
                        app = await iterm2.async_get_app(connection)
                        window = app.current_terminal_window
                        if not window:
                            continue
                        session = window.current_tab.current_session
                        if session:
                            await paste_for_session(session)
    except Exception as e:
        logger.error(f"Plugin error: {e}", exc_info=True)
        raise


if __name__ == "__main__":
    iterm2.run_forever(main)
