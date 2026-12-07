"""The iTerm2 path pastes Finder files the way the tmux path does.

One file is typed as its shell-quoted path. Several go in as a Markdown list, one path per
line, inside one bracketed paste, so a shell takes the list into its input instead of
running it line by line. The lister that reads the clipboard is the tmux path's, byte for
byte.

The user's clipboard is never read here. PawTestCase points PAW_PASTEBOARD_NAME at a
private pasteboard nothing ever writes to, so a lister call that gets past a fake finds an
empty board and not whatever the user last copied; the tests that want the real lister fill
a private board of their own. Everything else fakes osascript, and the shell tests drive a
throwaway zsh through a pty.
"""

import asyncio
import fcntl
import importlib.util
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TMUX_SCRIPT = ROOT / "paw-tmux-paste.sh"
START, END = "\x1b[200~", "\x1b[201~"
ZSH = "/bin/zsh"


class Session:
    def __init__(self):
        self.sent = []

    async def async_send_text(self, text):
        self.sent.append(text)


def tmux_lister_source():
    """PAW_CLIPBOARD_FILES_JXA as paw-tmux-paste.sh spells it: the body of its heredoc."""
    shell = TMUX_SCRIPT.read_text()
    match = re.search(r"<<'JXA'[^\n]*\n(.*?)\nJXA\n", shell, re.S)
    if not match:
        raise AssertionError("the lister heredoc is gone from paw-tmux-paste.sh")
    return match.group(1) + "\n"


def run_tmux_script_in_bash(script, *arguments):
    """Run 'script' in bash with paw-tmux-paste.sh sourced under a throwaway HOME."""
    home = tempfile.mkdtemp(prefix="paw-file-paste-bash-")
    try:
        result = subprocess.run(
            ["bash", "-c", 'source "$1"; shift; ' + script, "_", str(TMUX_SCRIPT), *arguments],
            env={"HOME": home, "PATH": "/usr/bin:/bin", "PAW_TMUX_PASTE_SOURCE_ONLY": "1"},
            capture_output=True, timeout=60,
        )
    finally:
        shutil.rmtree(home, ignore_errors=True)
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode("utf-8", "replace"))
    return result.stdout


def tmux_variable(name):
    """A variable of paw-tmux-paste.sh, read the way bash reads it."""
    return run_tmux_script_in_bash('printf "%s" "${!1}"', name).decode("utf-8")


def tmux_shell_quote(paths):
    """shell_quote() of paw-tmux-paste.sh applied to each path, run by bash."""
    script = 'for path in "$@"; do shell_quote "$path"; printf "\\0"; done'
    return run_tmux_script_in_bash(script, *paths).decode("utf-8").split("\0")[:-1]


def zsh_version():
    try:
        result = subprocess.run([ZSH, "--version"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.match(r"zsh (\d+)\.(\d+)", result.stdout)
    return (int(match.group(1)), int(match.group(2))) if match else None


class PawTestCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="paw-file-paste-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        # No test may read what the user last copied. A lister call that gets past its fake
        # now asks a private pasteboard that nothing has ever written to.
        environment = mock.patch.dict(os.environ, {"PAW_PASTEBOARD_NAME": f"paw-test-untouched-{os.getpid()}"})
        environment.start()
        self.addCleanup(environment.stop)
        stub = types.ModuleType("iterm2")
        spec = importlib.util.spec_from_file_location("paw_file_paste_test", ROOT / "paw.py")
        self.module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(os.environ, {"HOME": str(self.root)}), mock.patch.dict(
            sys.modules, {"iterm2": stub}
        ):
            spec.loader.exec_module(self.module)
        self.addCleanup(self.close_log_handlers)
        self.session = Session()

    def close_log_handlers(self):
        for handler in list(self.module.logger.handlers):
            self.module.logger.removeHandler(handler)
            handler.close()

    def paste(self, lister_answer):
        """Run handle_paste with the lister having printed 'lister_answer' (as bytes)."""
        def run(command, **kwargs):
            if command[:4] == ["osascript", "-l", "JavaScript", "-e"]:
                self.assertEqual(command[4], self.module.PAW_CLIPBOARD_FILES_JXA)
                return types.SimpleNamespace(returncode=0, stdout=lister_answer, stderr=b"")
            self.fail(f"unexpected command: {command}")

        with mock.patch.object(self.module.subprocess, "run", side_effect=run):
            asyncio.run(self.module.handle_paste(self.session, {}))



class SharedListerTests(PawTestCase):
    """Both paste paths read the clipboard with one lister."""

    def test_the_iterm2_lister_is_the_tmux_lister_byte_for_byte(self):
        self.assertEqual(self.module.PAW_CLIPBOARD_FILES_JXA, tmux_lister_source())
        if shutil.which("bash"):
            # Not this file's reading of the heredoc against paw.py's, but bash's: the text
            # the tmux path really hands to osascript.
            self.assertEqual(
                self.module.PAW_CLIPBOARD_FILES_JXA, tmux_variable("PAW_CLIPBOARD_FILES_JXA"))

    def test_the_file_limit_is_one_number_in_all_three_places(self):
        shell = TMUX_SCRIPT.read_text()
        script_limit = re.search(r"^MAX_CLIPBOARD_FILES=([0-9]+)$", shell, re.M)
        lister_limit = re.search(r"^var MAX_FILES = ([0-9]+);$", self.module.PAW_CLIPBOARD_FILES_JXA, re.M)
        self.assertIsNotNone(script_limit)
        self.assertIsNotNone(lister_limit)
        self.assertEqual(script_limit.group(1), lister_limit.group(1))
        self.assertEqual(self.module.MAX_CLIPBOARD_FILES, int(script_limit.group(1)))

    def test_both_paths_hand_the_lister_to_osascript_the_same_way(self):
        # The tmux path, as spelled in the script.
        self.assertIn('osascript -l JavaScript -e "$PAW_CLIPBOARD_FILES_JXA"', TMUX_SCRIPT.read_text())
        # The iTerm2 path, as actually called: self.paste() fails on any other command.
        self.paste(b"0\n")
        self.assertEqual(self.session.sent, [])


class ClipboardListerAnswerTests(PawTestCase):
    """What paw.py makes of the lister's answer."""

    def lister_answered(self, answer, **run_result):
        result = {"return_value": types.SimpleNamespace(returncode=0, stdout=answer, stderr=b"")}
        result.update(run_result)
        run = mock.Mock(**result)
        with mock.patch.object(self.module.subprocess, "run", run), mock.patch.object(
            self.module.logger, "error"
        ) as error:
            paths = self.module.clipboard_files()
        if "side_effect" not in run_result:
            run.assert_called_once_with(
                ["osascript", "-l", "JavaScript", "-e", self.module.PAW_CLIPBOARD_FILES_JXA],
                capture_output=True, timeout=2,
            )
        return paths, error

    def test_one_file_and_a_folder_come_out_as_they_were_listed(self):
        paths, error = self.lister_answered(b"2\n/tmp/plain.txt\n/tmp/folder/\n")
        self.assertEqual(paths, ["/tmp/plain.txt", "/tmp/folder/"])
        error.assert_not_called()

    def test_nothing_on_the_clipboard_is_no_paths_and_no_complaint(self):
        for answer in (b"0\n", b"0"):
            with self.subTest(answer=answer):
                paths, error = self.lister_answered(answer)
                self.assertEqual(paths, [])
                error.assert_not_called()

    def test_a_path_comes_out_as_it_is_named_on_disk(self):
        paths, _ = self.lister_answered("1\n/tmp/中文 名.txt\n".encode("utf-8"))
        self.assertEqual(paths, ["/tmp/中文 名.txt"])

    def test_an_answer_that_is_not_the_listers_is_used_for_nothing(self):
        for answer in (
            b"", b"\n", b"files: 2\n/tmp/a\n", b"1\nrelative/path\n", b"2\n/tmp/a\n",
            b"0\n/tmp/a\n", b"1\n/tmp/a\n/tmp/b\n", b"1\n/tmp/a\n\n/tmp/b\n", b"\xff/tmp/a\n",
        ):
            with self.subTest(answer=answer):
                paths, error = self.lister_answered(answer)
                self.assertEqual(paths, [])
                error.assert_called_once()

    def test_a_lister_that_fails_or_cannot_be_asked_is_logged_and_means_no_files(self):
        cases = {
            "non-zero exit": {"return_value": types.SimpleNamespace(
                returncode=1, stdout=b"", stderr=b"execution error: boom")},
            "timeout": {"side_effect": subprocess.TimeoutExpired(["osascript"], 2)},
            "no osascript": {"side_effect": FileNotFoundError("osascript")},
        }
        for label, result in cases.items():
            with self.subTest(case=label):
                paths, error = self.lister_answered(b"", **result)
                self.assertEqual(paths, [])
                error.assert_called_once()
                self.assertIn("Clipboard file check failed", error.call_args[0][0])

    def test_a_long_finder_selection_is_cut_where_the_lister_cuts_it(self):
        listed = [f"/tmp/f{n:03d}.txt" for n in range(100)]
        answer = ("103\n" + "".join(path + "\n" for path in listed)).encode()
        with mock.patch.object(self.module.logger, "info") as info:
            paths, _ = self.lister_answered(answer)
        self.assertEqual(paths, listed)
        self.assertEqual(info.call_args[0][0], "Clipboard holds 103 files; pasting the first 100")

class FinderFilePasteTests(PawTestCase):
    """Contract v0, terminal style, for files copied in Finder."""

    def test_one_file_is_typed_as_its_shell_quoted_path(self):
        self.paste(b"1\n/tmp/plain.txt\n")
        self.assertEqual(self.session.sent, ["/tmp/plain.txt"])

    def test_a_path_that_needs_quoting_is_single_quoted(self):
        self.paste(b"1\n/tmp/report final.pdf\n")
        self.assertEqual(self.session.sent, ["'/tmp/report final.pdf'"])

    def test_a_folder_keeps_its_slash(self):
        self.paste(b"1\n/tmp/folder/\n")
        self.assertEqual(self.session.sent, ["/tmp/folder/"])

    def test_several_files_go_in_as_one_bracketed_paste_of_a_markdown_list(self):
        # The old path typed the first of these and dropped the rest.
        answer = "3\n/tmp/plain.txt\n/tmp/two words.txt\n/tmp/folder/\n".encode()
        with mock.patch.object(self.module, "has_clipboard_image") as icon, mock.patch.object(
            self.module, "save_clipboard_image"
        ) as save, mock.patch.object(self.module.logger, "info") as info:
            self.paste(answer)
        self.assertEqual(
            self.session.sent,
            [START + "- /tmp/plain.txt\n- /tmp/two words.txt\n- /tmp/folder/" + END],
        )
        icon.assert_not_called()
        save.assert_not_called()
        # paw.log keeps showing exactly what was sent, on one line.
        self.assertEqual(
            info.call_args[0][0],
            "Pasted 3 file paths as a list: - /tmp/plain.txt | - /tmp/two words.txt | - /tmp/folder/",
        )

    def test_a_long_finder_selection_pastes_the_first_hundred(self):
        listed = [f"/tmp/f{n:03d}.txt" for n in range(100)]
        answer = ("103\n" + "".join(path + "\n" for path in listed)).encode()
        self.paste(answer)
        self.assertEqual(self.session.sent, [START + self.module.markdown_list(listed) + END])


# Paths that exercise every character the quoting rule has an opinion about. None of them
# has to exist: both shell_quote()s are pure.
QUOTING_CASES = (
    "/tmp/plain.txt", "/tmp/folder/", "/tmp/a-b_c.d@e%f+g,h:i", "/tmp/-dash",
    "/tmp/report final.pdf", "/tmp/it's.txt", "/tmp/'quoted'", "/tmp/a'b'c", "/tmp/''",
    "/tmp/中文 名.txt", "/tmp/emoji 🐱.txt",
    "/tmp/a$b", "/tmp/a;b", "/tmp/a&b|c", "/tmp/a(b)c", "/tmp/a<b>c", "/tmp/a*b?c",
    "/tmp/a[b]", "/tmp/a{b}", "/tmp/a~b", "/tmp/a#b", "/tmp/a!b", "/tmp/a^b", "/tmp/a=b",
    "/tmp/a\\b", "/tmp/a\tb", "/tmp/ trailing",
)


class ShellQuoteTests(PawTestCase):
    """One path as a shell needs it: the tmux path's safe-character rule, correct quoting."""

    def test_the_rule_itself(self):
        quote = self.module.shell_quote
        self.assertEqual(quote("/tmp/plain.txt"), "/tmp/plain.txt")
        self.assertEqual(quote("/tmp/a-b_c.d@e%f+g,h:i"), "/tmp/a-b_c.d@e%f+g,h:i")
        self.assertEqual(quote("/tmp/report final.pdf"), "'/tmp/report final.pdf'")
        self.assertEqual(quote("/tmp/it's.txt"), "'/tmp/it'\\''s.txt'")
        self.assertEqual(quote("/tmp/中文 名.txt"), "'/tmp/中文 名.txt'")

    @unittest.skipUnless(shutil.which("bash"), "needs bash to run the tmux script's shell_quote")
    def test_it_decides_bare_vs_quoted_exactly_as_the_tmux_path_does(self):
        # The decision -- the safe-character rule -- is what the two paths share, and it
        # agrees on every case. The escaping of an embedded apostrophe is deliberately not
        # compared: the tmux script's ${path//...} replacement is bash-version-sensitive and
        # mis-quotes apostrophes (a pre-existing bug, reported in T3.md). paw.py follows the
        # contract's correct shell quoting, pinned by the round-trip test below.
        mine = [self.module.shell_quote(path).startswith("'") for path in QUOTING_CASES]
        theirs = [quoted.startswith("'") for quoted in tmux_shell_quote(QUOTING_CASES)]
        self.assertEqual(mine, theirs)

    @unittest.skipUnless(shutil.which("bash"), "needs a shell to parse the quoted path")
    def test_a_quoted_path_parses_back_to_the_original(self):
        # The contract is "single-quoted as a shell needs it": whatever paw.py produces must
        # parse back to exactly the path it was given. (The tmux script fails this for
        # apostrophes; paw.py must not.)
        for path in QUOTING_CASES:
            with self.subTest(path=path):
                quoted = self.module.shell_quote(path)
                result = subprocess.run(["bash", "-c", 'printf "%s" ' + quoted],
                                        capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.decode("utf-8"), path)


class TerminalInputTests(PawTestCase):
    """What goes to async_send_text, as terminal_input() decides it."""

    def test_a_single_line_is_typed_as_it_is(self):
        for text in ("plain text", "echo 'quoted' $HOME", "a\tb", "- /tmp/one file.txt"):
            with self.subTest(text=text):
                self.assertEqual(self.module.terminal_input(text), text)

    def test_anything_with_a_line_break_is_one_bracketed_paste(self):
        paragraph = "\n".join(f"line {n}" for n in range(50))
        self.assertEqual(self.module.terminal_input(paragraph), START + paragraph + END)
        self.assertEqual(self.module.terminal_input("a\nb"), START + "a\nb" + END)

    def test_the_markers_are_the_ones_a_terminal_expects(self):
        self.assertEqual((START, END), ("\x1b[200~", "\x1b[201~"))
        self.assertEqual((self.module.BRACKETED_PASTE_START, self.module.BRACKETED_PASTE_END),
                         (START, END))

    def test_line_breaks_at_the_end_are_dropped(self):
        # The tmux path drops them too: $(pbpaste) eats them. A trailing newline would only
        # leave an empty line behind in the shell's input.
        self.assertEqual(self.module.terminal_input("one line\n"), "one line")
        self.assertEqual(self.module.terminal_input("a\nb\n\n\n"), START + "a\nb" + END)

    def test_every_kind_of_line_break_becomes_lf(self):
        # A shell shows a CRLF inside a paste as two line breaks; a native iTerm2 paste
        # sanitizes newlines for the same reason.
        self.assertEqual(self.module.terminal_input("windows\r\nline\r\n"),
                         START + "windows\nline" + END)
        self.assertEqual(self.module.terminal_input("old\rmac"), START + "old\nmac" + END)

    def test_nothing_is_left_for_text_that_is_only_line_breaks(self):
        for text in ("", "\n", "\n\n", "\r\n\n"):
            with self.subTest(text=repr(text)):
                self.assertIsNone(self.module.terminal_input(text))

    def test_an_esc_cannot_ride_along_inside_a_paste(self):
        """An ESC[201~ in the text would end the paste there; the rest would be typed."""
        payload = self.module.terminal_input("line\x1b[201~\necho INJECTED\x03\x07\x1b")
        self.assertEqual(payload, START + "line[201~\necho INJECTED" + END)
        self.assertEqual(payload.count(END), 1)
        self.assertTrue(payload.endswith(END))

    def test_exactly_iterm2s_unsafe_control_codes_are_removed(self):
        # iTermPasteHelper unsafeControlCodeSet: 0x00-0x1f except TAB, LF, FF, CR (and CR is
        # a line break, so it becomes LF here).
        for code in range(32):
            with self.subTest(code=code):
                expected = {9: "\t", 10: "\n", 12: "\x0c", 13: "\n"}.get(code, "")
                payload = self.module.terminal_input("a" + chr(code) + "b\nc")
                self.assertEqual(payload, START + "a" + expected + "b\nc" + END)


class SendGateTests(PawTestCase):
    """The single exit stays single, and paths keep their gate."""

    def test_a_multi_line_block_leaves_in_one_send(self):
        self.assertTrue(asyncio.run(self.module.send_text_to_session(self.session, "a\nb\nc")))
        self.assertEqual(self.session.sent, [START + "a\nb\nc" + END])

    def test_nothing_is_sent_for_nothing(self):
        self.assertTrue(asyncio.run(self.module.send_text_to_session(self.session, "\n\n")))
        self.assertEqual(self.session.sent, [])

    def test_a_path_with_a_carriage_return_is_refused_like_one_with_a_newline(self):
        for path in ("/tmp/a\nrm -rf /tmp/x", "/tmp/a\rrm -rf /tmp/x"):
            with self.subTest(path=repr(path)), mock.patch.object(
                self.module.logger, "error"
            ) as error:
                self.assertFalse(
                    asyncio.run(self.module.send_path_to_session(self.session, path)))
                error.assert_called_once_with("Refusing to send a path containing a newline")
        self.assertEqual(self.session.sent, [])

# One pasteboard item per argument, like the shell suite's put_clipboard: an argument that
# is not an absolute path becomes a plain-text item instead. stderr carries a harmless
# "sandbox_extension_consume" line per file URL on recent macOS.
WRITE_ITEMS = '''ObjC.import("AppKit");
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
'''

RELEASE_BOARD = '''ObjC.import("AppKit");
function run(argv) {
  var pb = $.NSPasteboard.pasteboardWithName(argv[0]);
  try { pb.releaseGlobally; } catch (e) { pb.clearContents; }
  return "";
}
'''


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("osascript"),
                     "the lister only exists on macOS")
class RealListerTests(PawTestCase):
    """paw.py's lister through the real osascript, on a private named pasteboard.

    The shell suite proves the lister itself; this proves paw.py hands it over and reads
    its answer right, end to end. The general pasteboard is neither read nor changed.
    """

    def setUp(self):
        super().setUp()
        self.board = f"paw-test-{os.getpid()}-{os.urandom(4).hex()}"
        self.addCleanup(self.release_board)
        self.files = self.root / "files"
        (self.files / "folder").mkdir(parents=True)

    def release_board(self):
        subprocess.run(["osascript", "-l", "JavaScript", "-", self.board],
                       input=RELEASE_BOARD, capture_output=True, text=True, timeout=30)

    def put_on_board(self, *items):
        result = subprocess.run(["osascript", "-l", "JavaScript", "-", self.board, *items],
                                input=WRITE_ITEMS, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def listed(self):
        with mock.patch.dict(os.environ, {"PAW_PASTEBOARD_NAME": self.board}):
            return self.module.clipboard_files()

    def test_every_item_copied_in_finder_is_listed_as_it_is_named(self):
        paths = [self.files / name for name in
                 ("plain.txt", "two words.txt", "it's.txt", "中文 名.txt", "semi;colon.txt")]
        for path in paths:
            path.write_text("payload")
        self.put_on_board(*(str(p) for p in paths), str(self.files / "folder"))
        self.assertEqual(self.listed(),
                         [*(str(p) for p in paths), str(self.files / "folder") + "/"])

    def test_what_is_not_a_file_on_disk_is_left_out(self):
        kept = self.files / "kept.txt"
        kept.write_text("x")
        self.put_on_board(str(kept), str(self.files / "gone.txt"))
        self.assertEqual(self.listed(), [str(kept)])

    def test_plain_text_and_an_empty_board_are_not_a_file_list(self):
        self.put_on_board("plain text, not a file")
        self.assertEqual(self.listed(), [])
        self.put_on_board()
        self.assertEqual(self.listed(), [])

    def test_a_paste_of_two_files_through_the_real_lister_is_one_bracketed_list(self):
        first = self.files / "first.txt"
        second = self.files / "second file.txt"
        first.write_text("x")
        second.write_text("y")
        self.put_on_board(str(first), str(second))
        with mock.patch.dict(os.environ, {"PAW_PASTEBOARD_NAME": self.board}):
            asyncio.run(self.module.handle_paste(self.session, {}))
        self.assertEqual(self.session.sent,
                         [START + f"- {first}\n- {second}" + END])

# A widget that prints the edit buffer as hex and empties it, bound to ^G. xxd keeps the
# check byte-exact, which is the point: CR vs LF inside the buffer must be distinguishable.
DUMP_BUFFER = r'''showbuf() { print -r -- "BUFHEX=$(print -rn -- "$BUFFER" | xxd -p | tr -d '[:space:]')"; BUFFER=; }; zle -N showbuf; bindkey '^G' showbuf
'''


class ZshInPty:
    """A throwaway interactive zsh (no rc files) at the other end of a pty."""

    PROMPT = "PAWTEST:"

    def __init__(self, home):
        self.seen = b""
        self.closed = False
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            try:
                os.execve(ZSH, [ZSH, "-f", "-i"], {
                    "TERM": "xterm-256color", "PATH": "/usr/bin:/bin",
                    "LANG": "en_US.UTF-8", "HOME": home, "PS1": self.PROMPT,
                })
            finally:
                os._exit(127)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 200, 0, 0))

    def _read(self, wait):
        ready, _, _ = select.select([self.fd], [], [], wait)
        if not ready:
            return b""
        try:
            return os.read(self.fd, 65536)
        except OSError:
            return b""

    def read_until(self, marker, count, timeout=10):
        """Read until the output seen so far holds 'count' occurrences of marker."""
        deadline = time.monotonic() + timeout
        while self.seen.count(marker) < count:
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"{marker!r} x{count} never appeared; last output {self.seen[-300:]!r}")
            self.seen += self._read(0.05)

    def write(self, data):
        """Put all of 'data' on the pty, reading what comes back so nothing can block."""
        view = memoryview(data)
        while view:
            readable, writable, _ = select.select([self.fd], [self.fd], [], 5.0)
            if readable:
                self.seen += self._read(0)
            if writable:
                view = view[os.write(self.fd, view[:4096]):]

    def settle(self, quiet=0.3, timeout=10):
        """Read until nothing has come for 'quiet' seconds."""
        last = time.monotonic()
        deadline = last + timeout
        while time.monotonic() < deadline:
            chunk = self._read(min(0.05, quiet))
            if chunk:
                self.seen += chunk
                last = time.monotonic()
            elif time.monotonic() - last >= quiet:
                return

    def prompts(self):
        return self.seen.count(self.PROMPT.encode())

    def buffer(self):
        """The edit buffer's bytes, by way of the ^G widget."""
        self.write(b"\x07")
        pattern = re.compile(rb"BUFHEX=([0-9a-f]*)\r?\n")
        deadline = time.monotonic() + 10
        while True:
            match = pattern.search(self.seen)
            if match:
                return bytes.fromhex(match.group(1).decode())
            if time.monotonic() > deadline:
                raise AssertionError(f"no buffer dump; last output {self.seen[-300:]!r}")
            self.seen += self._read(0.05)

    def close(self):
        if self.closed:
            return
        self.closed = True
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(self.pid, sig)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                self._read(0.05)
                try:
                    done, _ = os.waitpid(self.pid, os.WNOHANG)
                except ChildProcessError:
                    done = self.pid
                if done:
                    break
        # The master goes last: a child hung in its tty close needs it closed to finish.
        os.close(self.fd)


class PtySession:
    """Stands in for iterm2.Session: async_send_text writes to the pty, as iTerm2 writes
    to the tty. Nothing between paw.py and the shell is faked but the transport."""

    def __init__(self, shell):
        self.shell = shell
        self.sent = []

    async def async_send_text(self, text):
        self.sent.append(text)
        self.shell.write(text.encode("utf-8"))


@unittest.skipUnless(zsh_version() and zsh_version() >= (5, 1) and shutil.which("xxd"),
                     "needs zsh 5.1+ (bracketed paste on by default) and xxd")
class ZshBracketedPasteTests(PawTestCase):
    """The premise and the payoff, checked against the shell instead of a fake.

    async_send_text only types what it is given, so what matters is what zsh does with the
    bytes paw hands it. A throwaway zsh sits at the other end of a pty; PtySession stands
    in for iterm2.Session and writes straight to that pty.
    """

    def setUp(self):
        super().setUp()
        self.zsh = ZshInPty(str(self.root))
        self.addCleanup(self.zsh.close)
        self.zsh.read_until(b"\x1b[?2004h", 1)  # the shell turned bracketed paste on
        self.zsh.read_until(self.zsh.PROMPT.encode(), 1)
        self.zsh.write(DUMP_BUFFER.encode())
        self.zsh.read_until(self.zsh.PROMPT.encode(), 2)

    def test_typed_as_it_is_a_list_is_run_one_line_at_a_time(self):
        """Why the markers exist: without them the shell runs the list."""
        session = PtySession(self.zsh)
        asyncio.run(session.async_send_text("- /tmp/paw-a\n- /tmp/paw-b/"))
        self.zsh.settle()
        self.assertEqual(self.zsh.prompts(), 3)  # a new prompt: the first line was run
        self.assertIn(b"/tmp/paw-a", self.zsh.seen)
        self.assertEqual(self.zsh.buffer(), b"- /tmp/paw-b/")  # the second still waits

    def test_what_paw_sends_for_several_files_is_taken_as_one_block_and_runs_nothing(self):
        session = PtySession(self.zsh)
        paths = ["/tmp/two words.txt", "/tmp/it's.txt", "/tmp/中文 目录/"]
        asyncio.run(self.module.send_text_to_session(
            session, self.module.markdown_list(paths)))
        self.zsh.settle()
        self.assertEqual(self.zsh.prompts(), 2)  # just the two that were there before
        self.assertEqual(
            self.zsh.buffer(),
            "- /tmp/two words.txt\n- /tmp/it's.txt\n- /tmp/中文 目录/".encode("utf-8"))

    def test_multi_line_text_goes_in_the_same_way(self):
        session = PtySession(self.zsh)
        asyncio.run(self.module.send_text_to_session(session, "first line\nsecond line\n"))
        self.zsh.settle()
        self.assertEqual(self.zsh.prompts(), 2)
        self.assertEqual(self.zsh.buffer(), b"first line\nsecond line")


if __name__ == "__main__":
    unittest.main()
