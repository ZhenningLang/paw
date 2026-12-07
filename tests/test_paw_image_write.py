import importlib.util
import ast
import asyncio
import contextlib
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]

# A stand-in for paw_cache.py. It answers check-quota from a canned payload and records
# what `clean` was actually given, so the writer contract is exercised against a real
# child process rather than a patched function.
FAKE_CACHE_SOURCE = '''\
import os
import sys
import time

QUOTA_STDOUT = {quota_stdout!r}
QUOTA_EXIT = {quota_exit!r}
CLEAN_EXIT = {clean_exit!r}
RECORD = {record!r}
BARRIER = {barrier!r}

arguments = sys.argv[1:]
if arguments and arguments[0] == "check-quota":
    sys.stdout.write(QUOTA_STDOUT)
    raise SystemExit(QUOTA_EXIT)

while BARRIER and os.path.exists(BARRIER):
    time.sleep(0.005)

payload = b""
if "--exclude-file" in arguments:
    with open(arguments[arguments.index("--exclude-file") + 1], "rb") as handle:
        payload = handle.read()
if RECORD:
    with open(RECORD, "wb") as handle:
        handle.write("\\0".join(arguments).encode("utf-8") + b"\\n")
        handle.write(payload)
raise SystemExit(CLEAN_EXIT)
'''


def write_fake_cache(home, quota_stdout="", quota_exit=0, clean_exit=0, record=None, barrier=None):
    script = home / ".config" / "paw" / "paw_cache.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        FAKE_CACHE_SOURCE.format(
            quota_stdout=quota_stdout,
            quota_exit=quota_exit,
            clean_exit=clean_exit,
            record=str(record) if record else None,
            barrier=str(barrier) if barrier else None,
        )
    )
    return script


def quota_json(allowed=True, enforced=True, size=8, maximum=4096, reason_code="within-cache-limit"):
    return json.dumps(
        {
            "allowed": allowed,
            "enforced": enforced,
            "size": size,
            "max": maximum,
            "reason_code": reason_code,
            "reason": f"{reason_code} explanation",
        }
    )


@contextlib.contextmanager
def isolated_tempdir(root):
    """Put exclude temps inside the sandbox so assertions cannot see other runs.

    Scoped rather than registered as a cleanup: a subTest loop would otherwise keep
    pointing tempfile at the previous iteration's deleted directory.
    """
    directory = root / "tmp"
    directory.mkdir(parents=True, exist_ok=True)
    with mock.patch.object(tempfile, "tempdir", str(directory)):
        yield directory


def load_paw(home):
    stub = types.ModuleType("iterm2")
    spec = importlib.util.spec_from_file_location("paw_image_write_test", ROOT / "paw.py")
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, {"HOME": str(home)}), mock.patch.dict(
        sys.modules, {"iterm2": stub}
    ):
        spec.loader.exec_module(module)
    return module


class Session:
    def __init__(self):
        self.sent = []

    async def async_send_text(self, text):
        self.sent.append(text)


class PawModuleTestCase(unittest.TestCase):
    def load_paw(self, home):
        """Load paw.py against a sandbox HOME and close its log handler afterwards.

        Leaving the handler open is what produced the ResourceWarning noise; the tests
        release it explicitly instead of muting the warning.
        """
        module = load_paw(home)
        self.addCleanup(self.close_log_handlers, module)
        return module

    @staticmethod
    def close_log_handlers(module):
        for handler in list(module.logger.handlers):
            module.logger.removeHandler(handler)
            handler.close()



class ImageWriteSafetyTests(PawModuleTestCase):
    def test_dangerous_filename_formats_are_rejected_before_writes(self):
        for filename_format in ("nested/%Y", "../%Y", "line\n%Y", "nul\0%Y"):
            with self.subTest(filename_format=repr(filename_format)), tempfile.TemporaryDirectory() as root:
                module = self.load_paw(Path(root))
                config = {
                    "paste_image": {
                        "save_directory": str(Path(root) / "images"),
                        "filename_format": filename_format,
                    }
                }
                with mock.patch.object(module.os, "makedirs") as makedirs, mock.patch.object(
                    module.subprocess, "run"
                ) as run, mock.patch.object(module.logger, "error") as error:
                    self.assertIsNone(module.save_clipboard_image(config))
                makedirs.assert_not_called()
                run.assert_not_called()
                error.assert_called_once()

    def test_dangerous_strftime_expansions_are_rejected_before_writes(self):
        for filename_format in ("%n", "%x", "%D"):
            with self.subTest(filename_format=filename_format), tempfile.TemporaryDirectory() as root:
                module = self.load_paw(Path(root))
                config = {
                    "paste_image": {
                        "save_directory": str(Path(root) / "images"),
                        "filename_format": filename_format,
                    }
                }
                with mock.patch.object(module.os, "makedirs") as makedirs, mock.patch.object(
                    module.subprocess, "run"
                ) as run, mock.patch.object(module.logger, "error") as error:
                    self.assertIsNone(module.save_clipboard_image(config))
                makedirs.assert_not_called()
                run.assert_not_called()
                error.assert_called_once()

    def test_send_gate_rejects_newline_from_image_output_format(self):
        """The newline gate alone, with every clipboard probe faked.

        handle_paste asks clipboard_files before the image branch. Left real, that
        call read the user's clipboard, and a Finder file on it made handle_paste send
        the file's path and return before the gate was reached.
        """
        with tempfile.TemporaryDirectory() as root:
            module = self.load_paw(Path(root))
            session = Session()
            image_path = str(Path(root) / "image.png")
            config = {"paste_image": {"output_format": "{path}\nrm -rf /tmp/evil"}}
            with mock.patch.object(module, "clipboard_files", return_value=[]), \
                    mock.patch.object(module, "has_clipboard_image", return_value=True), \
                    mock.patch.object(module, "save_clipboard_image", return_value=image_path), \
                    mock.patch.object(module.logger, "error") as error:
                asyncio.run(module.handle_paste(session, config))
            self.assertEqual(session.sent, [])
            error.assert_called_once_with("Refusing to send a path containing a newline")

    def test_send_gate_preserves_single_line_text(self):
        with tempfile.TemporaryDirectory() as root:
            module = self.load_paw(Path(root))
            session = Session()
            self.assertTrue(asyncio.run(module.send_path_to_session(session, "safe path with spaces.png")))
            self.assertEqual(session.sent, ["safe path with spaces.png"])


class PlainTextPasteTests(PawModuleTestCase):
    """Scenario 3 of the user's three: pasting a large block of text still works.

    The newline gate belongs to paths. Applying it to clipboard text made every
    multi-line paste in iTerm2 do nothing at all -- no text, no error, just a log line.
    """

    def paste_clipboard(self, module, session, text):
        def run(command, **kwargs):
            self.assertEqual(command, ["pbpaste"])
            return types.SimpleNamespace(returncode=0, stdout=text)

        with mock.patch.object(module, "clipboard_files", return_value=[]), \
                mock.patch.object(module, "has_clipboard_image", return_value=False), \
                mock.patch.object(module.subprocess, "run", side_effect=run):
            asyncio.run(module.handle_paste(session, {}))

    def test_multi_line_clipboard_text_is_pasted_rather_than_swallowed(self):
        """And it goes in whole: the block sits between the paste markers, in one send.

        How the markers keep a shell from running the block a line at a time, and what is
        dropped on the way, is pinned in test_paw_file_paste.py.
        """
        start, end = "\x1b[200~", "\x1b[201~"
        paragraph = "\n".join(f"line {n}" for n in range(50))
        for label, text, sent in (
            ("two lines", "line one\nline two\n", start + "line one\nline two" + end),
            ("a paragraph", paragraph, start + paragraph + end),
            ("trailing newline only", "just one line\n", "just one line"),
            ("crlf", "windows\r\nline\r\n", start + "windows\nline" + end),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as root:
                module = self.load_paw(Path(root))
                session = Session()
                with mock.patch.object(module.logger, "error") as error:
                    self.paste_clipboard(module, session, text)
                self.assertEqual(session.sent, [sent], label)
                error.assert_not_called()

    def test_single_line_clipboard_text_is_unchanged(self):
        with tempfile.TemporaryDirectory() as root:
            module = self.load_paw(Path(root))
            session = Session()
            self.paste_clipboard(module, session, "plain text")
            self.assertEqual(session.sent, ["plain text"])

    def test_a_generated_path_with_a_newline_is_still_refused(self):
        """Narrowing the gate must not remove it: paths keep the check."""
        with tempfile.TemporaryDirectory() as root:
            module = self.load_paw(Path(root))
            session = Session()
            copied = f"{root}/evil\nrm -rf /tmp/x"
            with mock.patch.object(module, "clipboard_files", return_value=[copied]), \
                    mock.patch.object(module.logger, "error") as error:
                asyncio.run(module.handle_paste(session, {}))
            self.assertEqual(session.sent, [])
            error.assert_called_once_with("Refusing to send a path containing a newline")

    def test_there_is_still_exactly_one_way_out_to_the_terminal(self):
        """iTerm2 has no send-keys boundary, so the exit point stays single and named."""
        source = (ROOT / "paw.py").read_text()
        self.assertEqual(source.count("session.async_send_text("), 1)
        self.assertIn("async def send_text_to_session(session, text):", source)
        self.assertIn("async def send_path_to_session(session, path):", source)


class ConfigFreshnessTests(PawModuleTestCase):
    """The plugin outlives any single config read (K18).

    iTerm2 keeps this process alive for days. A config loaded once at startup freezes the
    limit the quota shortcut trusts, so lowering max_cache_bytes would leave the writer
    permanently more permissive than paw_cache.py.
    """

    def write_config(self, home, **paste_image):
        (home / ".config" / "paw").mkdir(parents=True, exist_ok=True)
        (home / ".config" / "paw" / "config.json").write_text(
            json.dumps({"paste_image": paste_image})
        )

    def test_each_paste_reads_the_config_again(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            self.write_config(home, output_format="first {path}")
            module = self.load_paw(home)
            session = Session()
            seen = []

            with mock.patch.dict(os.environ, {"HOME": str(home)}), \
                    mock.patch.object(module, "clipboard_files", return_value=[]), \
                    mock.patch.object(module, "has_clipboard_image", return_value=True), \
                    mock.patch.object(module, "save_clipboard_image",
                                      side_effect=lambda config: seen.append(config) or "/i.png"):
                asyncio.run(module.paste_for_session(session))
                # The user edits config.json while iTerm2 keeps running.
                self.write_config(home, output_format="second {path}")
                asyncio.run(module.paste_for_session(session))

            self.assertEqual(session.sent, ["first /i.png", "second /i.png"])
            self.assertEqual(
                [config["paste_image"]["output_format"] for config in seen],
                ["first {path}", "second {path}"],
            )

    def test_the_keystroke_loop_holds_no_config_of_its_own(self):
        """A behavioural test cannot drive iterm2's monitor loop; this pins the shape."""
        tree = ast.parse((ROOT / "paw.py").read_text())
        main = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "main"
        )
        calls = [
            node.func.id for node in ast.walk(main)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        ]
        self.assertNotIn("load_config", calls, "main() must not cache a config across pastes")
        self.assertNotIn("handle_paste", calls, "main() must go through paste_for_session")
        self.assertIn("paste_for_session", calls)

    def test_tiff_fallback_uses_scoped_temp_file_when_directory_contains_png(self):
        with tempfile.TemporaryDirectory() as root:
            module = self.load_paw(Path(root))
            save_dir = Path(root) / "my.png.cache"
            calls = []

            def run(command, **kwargs):
                calls.append(command)
                if command[0] == "pngpaste":
                    Path(command[1]).write_bytes(b"partial")
                    return types.SimpleNamespace(returncode=1, stdout="")
                if command[0] == "osascript":
                    self.assertIn(str(save_dir), command[2])
                    self.assertNotIn("my.tiff.cache", command[2])
                    return types.SimpleNamespace(returncode=0, stdout="ok")
                if command[0] == "sips":
                    self.assertTrue(Path(command[4]).name.startswith(".paw-tmp-"))
                    self.assertFalse(Path(command[4]).name.endswith(".tiff"))
                    Path(command[-1]).write_bytes(b"png")
                    return types.SimpleNamespace(returncode=0, stdout="")
                self.fail(f"unexpected command: {command}")

            with mock.patch.object(module.subprocess, "run", side_effect=run):
                result = module.save_clipboard_image(
                    {"paste_image": {"save_directory": str(save_dir)}}
                )

            self.assertEqual(result, str(save_dir / Path(result).name))
            self.assertTrue(Path(result).exists())
            self.assertEqual(list(save_dir.glob(".paw-tmp-*")), [])
            self.assertEqual(len(calls), 3)

    def test_tiff_fallback_cleans_partial_output_and_temp_when_conversion_fails(self):
        with tempfile.TemporaryDirectory() as root:
            module = self.load_paw(Path(root))
            save_dir = Path(root) / "images"
            sentinel = save_dir / "keep.tiff"
            save_dir.mkdir()
            sentinel.write_text("do not touch")
            final_path = save_dir / "20260101_000000.png"

            def run(command, **kwargs):
                if command[0] == "pngpaste":
                    Path(command[1]).write_bytes(b"partial from pngpaste")
                    return types.SimpleNamespace(returncode=1, stdout="")
                if command[0] == "osascript":
                    return types.SimpleNamespace(returncode=0, stdout="ok")
                if command[0] == "sips":
                    Path(command[-1]).write_bytes(b"partial from sips")
                    return types.SimpleNamespace(returncode=1, stdout="")
                self.fail(f"unexpected command: {command}")

            with mock.patch.object(module.subprocess, "run", side_effect=run):
                self.assertIsNone(
                    module.save_clipboard_image(
                        {"paste_image": {"save_directory": str(save_dir)}}
                    )
                )

            self.assertFalse(final_path.exists())
            self.assertEqual(list(save_dir.glob(".paw-tmp-*")), [])
            self.assertEqual(sentinel.read_text(), "do not touch")

    def test_tiff_fallback_failure_does_not_remove_preexisting_final_file(self):
        with tempfile.TemporaryDirectory() as root:
            module = self.load_paw(Path(root))
            save_dir = Path(root) / "images"
            save_dir.mkdir()
            existing = save_dir / "20260101_000000.png"
            existing.write_bytes(b"existing")

            def run(command, **kwargs):
                if command[0] == "pngpaste":
                    return types.SimpleNamespace(returncode=1, stdout="")
                if command[0] == "osascript":
                    return types.SimpleNamespace(returncode=0, stdout="ok")
                if command[0] == "sips":
                    return types.SimpleNamespace(returncode=1, stdout="")
                self.fail(f"unexpected command: {command}")

            with mock.patch.object(module, "datetime") as now, mock.patch.object(
                module.subprocess, "run", side_effect=run
            ):
                now.now.return_value.strftime.return_value = "20260101_000000"
                self.assertIsNone(
                    module.save_clipboard_image(
                        {"paste_image": {"save_directory": str(save_dir)}}
                    )
                )

            self.assertEqual(existing.read_bytes(), b"existing")

    def test_pngpaste_timeout_cleans_partial_output_and_returns_none(self):
        with tempfile.TemporaryDirectory() as root:
            module = self.load_paw(Path(root))
            save_dir = Path(root) / "images"
            save_dir.mkdir()
            final_path = save_dir / "20260101_000000.png"

            def run(command, **kwargs):
                if command[0] == "pngpaste":
                    Path(command[1]).write_bytes(b"partial")
                    raise module.subprocess.TimeoutExpired(command, 10)
                self.fail(f"unexpected fallback command: {command}")

            with mock.patch.object(module, "datetime") as now, mock.patch.object(
                module.subprocess, "run", side_effect=run
            ), mock.patch.object(module.logger, "error") as error:
                now.now.return_value.strftime.return_value = "20260101_000000"
                self.assertIsNone(
                    module.save_clipboard_image(
                        {"paste_image": {"save_directory": str(save_dir)}}
                    )
                )

            self.assertFalse(final_path.exists())
            error.assert_called()

    def test_tiff_fallback_handles_osascript_failure_and_unique_temps(self):
        with tempfile.TemporaryDirectory() as root:
            module = self.load_paw(Path(root))
            save_dir = Path(root) / "images"
            save_dir.mkdir()
            observed_temp_paths = []

            def run(command, **kwargs):
                if command[0] == "pngpaste":
                    return types.SimpleNamespace(returncode=1, stdout="")
                if command[0] == "osascript":
                    observed_temp_paths.append(command[2].split('POSIX file "')[1].split('"')[0])
                    return types.SimpleNamespace(returncode=1, stdout="err: no TIFF")
                self.fail(f"unexpected command: {command}")

            with mock.patch.object(module.subprocess, "run", side_effect=run):
                self.assertIsNone(module.save_clipboard_image({"paste_image": {"save_directory": str(save_dir)}}))
                self.assertIsNone(module.save_clipboard_image({"paste_image": {"save_directory": str(save_dir)}}))

            self.assertEqual(len(observed_temp_paths), 2)
            self.assertNotEqual(*observed_temp_paths)
            self.assertEqual(list(save_dir.glob(".paw-tmp-*")), [])

    def test_tiff_fallback_cleans_transaction_files_when_sips_raises(self):
        with tempfile.TemporaryDirectory() as root:
            module = self.load_paw(Path(root))
            save_dir = Path(root) / "images"
            save_dir.mkdir()

            def run(command, **kwargs):
                if command[0] == "pngpaste":
                    return types.SimpleNamespace(returncode=1, stdout="")
                if command[0] == "osascript":
                    return types.SimpleNamespace(returncode=0, stdout="ok")
                if command[0] == "sips":
                    raise module.subprocess.TimeoutExpired(command, 10)
                self.fail(f"unexpected command: {command}")

            with mock.patch.object(module, "datetime") as now, mock.patch.object(
                module.subprocess, "run", side_effect=run
            ):
                now.now.return_value.strftime.return_value = "20260101_000000"
                self.assertIsNone(module.save_clipboard_image({"paste_image": {"save_directory": str(save_dir)}}))

            self.assertEqual(list(save_dir.glob(".paw-tmp-*")), [])

    def test_tiff_failure_leaves_another_writer_final_file_untouched(self):
        with tempfile.TemporaryDirectory() as root:
            module = self.load_paw(Path(root))
            save_dir = Path(root) / "images"
            save_dir.mkdir()
            final_path = save_dir / "20260101_000000.png"

            def run(command, **kwargs):
                if command[0] == "pngpaste":
                    return types.SimpleNamespace(returncode=1, stdout="")
                if command[0] == "osascript":
                    # Model a concurrent writer that publishes the same second's final name.
                    final_path.write_bytes(b"other writer output")
                    return types.SimpleNamespace(returncode=1, stdout="err: no TIFF")
                self.fail(f"unexpected command: {command}")

            with mock.patch.object(module, "datetime") as now, mock.patch.object(
                module.subprocess, "run", side_effect=run
            ):
                now.now.return_value.strftime.return_value = "20260101_000000"
                self.assertIsNone(module.save_clipboard_image({"paste_image": {"save_directory": str(save_dir)}}))

            self.assertEqual(final_path.read_bytes(), b"other writer output")
            self.assertEqual(list(save_dir.glob(".paw-tmp-*")), [])


class ClipboardFileUrlTests(PawModuleTestCase):
    """QA11 -- Finder puts the file icon on the clipboard as an image too."""

    def osascript_responses(self, module, lister_answer, image_flavour=True):
        """The lister printed 'lister_answer' (as bytes); the clipboard does or does not
        also hold a Finder icon."""
        def run(command, **kwargs):
            if command[:4] == ["osascript", "-l", "JavaScript", "-e"]:
                self.assertEqual(command[4], module.PAW_CLIPBOARD_FILES_JXA)
                return types.SimpleNamespace(returncode=0, stdout=lister_answer, stderr=b"")
            if "clipboard info" in command[2]:
                return types.SimpleNamespace(returncode=0, stdout="yes" if image_flavour else "no")
            self.fail(f"unexpected command: {command}")

        return mock.patch.object(module.subprocess, "run", side_effect=run)

    def test_finder_file_url_wins_over_the_icon_image(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            module = self.load_paw(home)
            copied = home / "report final.pdf"
            copied.write_text("payload")
            session = Session()
            saved = []

            with self.osascript_responses(module, f"1\n{copied}\n".encode()), mock.patch.object(
                module, "save_clipboard_image", side_effect=lambda config: saved.append(config)
            ):
                asyncio.run(module.handle_paste(session, {}))

            # One file: its path as a shell needs it. The icon is never saved.
            self.assertEqual(session.sent, [f"'{copied}'"])
            self.assertEqual(saved, [])

    def test_plain_image_without_a_file_url_still_takes_the_image_path(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            module = self.load_paw(home)
            session = Session()
            image_path = str(home / "images" / "20260101_000000.png")

            with self.osascript_responses(module, b"0\n"), mock.patch.object(
                module, "save_clipboard_image", return_value=image_path
            ):
                asyncio.run(module.handle_paste(session, {}))

            self.assertEqual(session.sent, [image_path])

    def test_an_answer_that_is_not_the_listers_falls_through_to_the_image_path(self):
        """The lister leaves a file that no longer exists out itself. Should its answer not
        look like its answer at all, nothing from it is typed."""
        for answer in (b"1\nnot-an-absolute-path\n", b"2\n/only-one\n", b"1\n", b"one\n/a\n"):
            with self.subTest(answer=answer), tempfile.TemporaryDirectory() as root:
                home = Path(root)
                module = self.load_paw(home)
                session = Session()
                image_path = str(home / "images" / "20260101_000000.png")

                with self.osascript_responses(module, answer), mock.patch.object(
                    module, "save_clipboard_image", return_value=image_path
                ), mock.patch.object(module.logger, "error") as error:
                    asyncio.run(module.handle_paste(session, {}))

                self.assertEqual(session.sent, [image_path], answer)
                error.assert_called_once()


class MalformedConfigTests(PawModuleTestCase):
    """K17 says a broken config still saves. That has to survive the real load chain."""

    def write_config(self, home, document):
        (home / ".config" / "paw").mkdir(parents=True, exist_ok=True)
        (home / ".config" / "paw" / "config.json").write_text(document)

    def test_a_structurally_invalid_section_falls_back_instead_of_raising(self):
        for document in (
            json.dumps({"paste_image": []}),
            json.dumps({"paste_image": "nope"}),
            json.dumps({"paste_image": 7}),
        ):
            with self.subTest(document=document), tempfile.TemporaryDirectory() as root:
                home = Path(root)
                self.write_config(home, document)
                module = self.load_paw(home)
                save_dir = home / ".config" / "paw" / "images"
                save_dir.mkdir(parents=True, exist_ok=True)

                # load_config resolves HOME at call time, so the redirect has to be live
                # for the call -- otherwise this reads the ambient config and passes for
                # the wrong reason.
                with mock.patch.dict(os.environ, {"HOME": str(home)}):
                    config = module.load_config()
                # The default section must survive a wrong-typed override.
                self.assertIsInstance(config["paste_image"], dict)
                self.assertEqual(config["paste_image"]["filename_format"], "%Y%m%d_%H%M%S")

                real_run = module.subprocess.run

                def run(command, **kwargs):
                    if command[0] == "pngpaste":
                        Path(command[1]).write_bytes(b"\x89PNG\r\n\x1a\n")
                        return types.SimpleNamespace(returncode=0, stdout="")
                    return real_run(command, **kwargs)

                # save_directory is expanded at call time, so HOME has to stay redirected
                # for the call as well as for the import.
                with mock.patch.dict(os.environ, {"HOME": str(home)}), \
                        mock.patch.object(module.subprocess, "run", side_effect=run), \
                        mock.patch.object(module, "datetime") as now:
                    now.now.return_value.strftime.return_value = "20260101_000000"
                    result = module.save_clipboard_image(config)

                self.assertEqual(result, str(save_dir / "20260101_000000.png"))

    def test_the_writer_guards_the_section_itself_not_only_the_loader(self):
        """Defence in depth: a config built anywhere else must not crash the paste."""
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            module = self.load_paw(home)
            save_dir = home / ".config" / "paw" / "images"
            save_dir.mkdir(parents=True)

            real_run = module.subprocess.run

            def run(command, **kwargs):
                if command[0] == "pngpaste":
                    Path(command[1]).write_bytes(b"\x89PNG\r\n\x1a\n")
                    return types.SimpleNamespace(returncode=0, stdout="")
                return real_run(command, **kwargs)

            # Bypasses load_config entirely, the way another caller could.
            with mock.patch.dict(os.environ, {"HOME": str(home)}), \
                    mock.patch.object(module.subprocess, "run", side_effect=run), \
                    mock.patch.object(module, "datetime") as now:
                now.now.return_value.strftime.return_value = "20260101_000000"
                result = module.save_clipboard_image({"paste_image": []})

            self.assertEqual(result, str(save_dir / "20260101_000000.png"))

    def test_a_wrong_typed_field_falls_back_loudly_instead_of_raising(self):
        """A hand-edited config with one bad field is the ordinary broken-config shape."""
        cases = (
            ("save_directory", []),
            ("save_directory", 7),
            ("filename_format", 7),
            ("filename_format", None),
            ("output_format", 7),
            ("output_format", {"a": 1}),
        )
        for field, value in cases:
            with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as root:
                home = Path(root)
                self.write_config(home, json.dumps({"paste_image": {field: value}}))
                module = self.load_paw(home)
                save_dir = home / ".config" / "paw" / "images"
                save_dir.mkdir(parents=True, exist_ok=True)

                real_run = module.subprocess.run

                def run(command, **kwargs):
                    if command[0] == "pngpaste":
                        Path(command[1]).write_bytes(b"\x89PNG\r\n\x1a\n")
                        return types.SimpleNamespace(returncode=0, stdout="")
                    return real_run(command, **kwargs)

                with mock.patch.dict(os.environ, {"HOME": str(home)}):
                    config = module.load_config()
                    with mock.patch.object(module.logger, "error") as error, \
                            mock.patch.object(module.subprocess, "run", side_effect=run), \
                            mock.patch.object(module, "datetime") as now:
                        now.now.return_value.strftime.return_value = "20260101_000000"
                        result = module.save_clipboard_image(config)

                # Saves (K17), uses the default, and says so.
                self.assertEqual(result, str(save_dir / "20260101_000000.png"))
                self.assertIn(
                    f"Invalid paste_image.{field}",
                    " ".join(str(call) for call in error.call_args_list),
                )

    def test_a_wrong_typed_output_format_still_sends_a_path(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            module = self.load_paw(home)
            session = Session()
            image_path = str(home / "images" / "20260101_000000.png")

            with mock.patch.object(module, "clipboard_files", return_value=[]), \
                    mock.patch.object(module, "has_clipboard_image", return_value=True), \
                    mock.patch.object(module, "save_clipboard_image", return_value=image_path):
                asyncio.run(module.handle_paste(session, {"paste_image": {"output_format": 7}}))

            self.assertEqual(session.sent, [image_path])

    def test_an_untrusted_limit_survives_field_sanitisation(self):
        """The limit must reach configured_max_bytes unchanged, or the shortcut is unsafe."""
        with tempfile.TemporaryDirectory() as root:
            module = self.load_paw(Path(root))
            settings = module.paste_image_settings({"paste_image": {"max_cache_bytes": 4096}})
            self.assertEqual(module.configured_max_bytes(settings), 4096)
            for bad in ("4096", 0, -1, True, None):
                self.assertIsNone(
                    module.configured_max_bytes(
                        module.paste_image_settings({"paste_image": {"max_cache_bytes": bad}})
                    ),
                    bad,
                )

    def test_a_structurally_invalid_section_still_sends_the_path(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            self.write_config(home, json.dumps({"paste_image": []}))
            module = self.load_paw(home)
            session = Session()
            image_path = str(home / "images" / "20260101_000000.png")

            with mock.patch.object(module, "clipboard_files", return_value=[]), \
                    mock.patch.object(module, "has_clipboard_image", return_value=True), \
                    mock.patch.object(module, "save_clipboard_image", return_value=image_path):
                asyncio.run(module.handle_paste(session, {"paste_image": []}))

            self.assertEqual(session.sent, [image_path])


class QuotaAndCleanupTests(PawModuleTestCase):
    def stage_and_save(self, module, save_dir, payload=b"\x89PNG\r\n\x1a\n", max_cache_bytes=None):
        """Drive the real save path with pngpaste faked and the cache child left real.

        `max_cache_bytes` must be below the payload size for the component to be consulted
        at all -- below the limit the writer answers from the config alone.
        """
        real_run = module.subprocess.run

        def run(command, **kwargs):
            if command[0] == "pngpaste":
                Path(command[1]).write_bytes(payload)
                return types.SimpleNamespace(returncode=0, stdout="")
            return real_run(command, **kwargs)

        section = {"save_directory": str(save_dir)}
        if max_cache_bytes is not None:
            section["max_cache_bytes"] = max_cache_bytes
        with mock.patch.object(module.subprocess, "run", side_effect=run), mock.patch.object(
            module, "datetime"
        ) as now:
            now.now.return_value.strftime.return_value = "20260101_000000"
            return module.save_clipboard_image({"paste_image": section})

    def join_cleanups(self, module):
        for thread in list(module.cleanup_threads):
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())

    def test_published_image_is_excluded_from_the_cleanup_it_triggers(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            module = self.load_paw(home)
            save_dir = home / ".config" / "paw" / "images"
            save_dir.mkdir(parents=True)
            record = home / "clean-record"
            barrier = home / "barrier"
            barrier.write_text("held")
            script = write_fake_cache(home, quota_stdout=quota_json(), record=record, barrier=barrier)

            with isolated_tempdir(home) as temps:
                result = self.stage_and_save(module, save_dir)

            self.assertEqual(result, str(save_dir / "20260101_000000.png"))
            self.assertTrue(Path(result).is_file())
            self.assertEqual(list(save_dir.glob(".paw-tmp-*")), [])

            # The child is still blocked, so its exclude file must not have been reclaimed.
            self.assertEqual(len(module.cleanup_threads), 1)
            excludes = list(temps.glob("paw-exclude-*"))
            self.assertTrue(excludes)
            barrier.unlink()
            self.join_cleanups(module)

            argv, _, payload = record.read_bytes().partition(b"\n")
            self.assertEqual(
                argv.split(b"\0"),
                [b"clean", b"--exclude-file", os.fsencode(str(excludes[0]))],
            )
            self.assertEqual(payload, b"20260101_000000.png\0")
            self.assertFalse(excludes[0].exists())
            self.assertTrue(script.is_file())

    def test_exclude_file_is_written_with_the_narrowest_mode(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            module = self.load_paw(home)
            barrier = home / "barrier"
            barrier.write_text("held")
            write_fake_cache(home, barrier=barrier)

            with isolated_tempdir(home) as temps:
                thread = module.trigger_cache_cleanup("20260101_000000.png")

            excludes = list(temps.glob("paw-exclude-*"))
            self.assertEqual(len(excludes), 1)
            self.assertEqual(excludes[0].stat().st_mode & 0o777, 0o600)
            barrier.unlink()
            thread.join(timeout=10)
            self.assertFalse(excludes[0].exists())

    def test_oversized_image_is_never_published_and_leaves_no_temp(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            module = self.load_paw(home)
            save_dir = home / ".config" / "paw" / "images"
            save_dir.mkdir(parents=True)
            neighbour = save_dir / "20250101_000000.png"
            neighbour.write_bytes(b"\x89PNG\r\n\x1a\nkeep")
            write_fake_cache(
                home,
                quota_stdout=quota_json(
                    allowed=False, size=8, maximum=4, reason_code="single-file-over-quota"
                ),
                quota_exit=5,
            )

            with mock.patch.object(module.logger, "error") as error:
                result = self.stage_and_save(module, save_dir, max_cache_bytes=4)

            self.assertIsNone(result)
            self.assertFalse((save_dir / "20260101_000000.png").exists())
            self.assertEqual(list(save_dir.glob(".paw-tmp-*")), [])
            self.assertEqual(neighbour.read_bytes(), b"\x89PNG\r\n\x1a\nkeep")
            self.assertEqual(module.cleanup_threads, [])
            message = " ".join(str(call) for call in error.call_args_list)
            self.assertIn("Refusing to save image", message)
            self.assertIn("size=8", message)
            self.assertIn("max=4", message)

    def test_oversized_image_falls_back_to_text_paste(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            module = self.load_paw(home)
            session = Session()

            def run(command, **kwargs):
                if command[0] == "pbpaste":
                    return types.SimpleNamespace(returncode=0, stdout="clipboard text")
                self.fail(f"unexpected command: {command}")

            with mock.patch.object(module, "clipboard_files", return_value=[]), mock.patch.object(
                module, "has_clipboard_image", return_value=True
            ), mock.patch.object(
                module, "save_clipboard_image", return_value=None
            ), mock.patch.object(module.subprocess, "run", side_effect=run):
                asyncio.run(module.handle_paste(session, {}))

            self.assertEqual(session.sent, ["clipboard text"])

    def test_every_non_refusing_reason_code_still_publishes(self):
        cases = (
            (quota_json(reason_code="within-cache-limit"), 0, False),
            (quota_json(enforced=False, reason_code="cleanup-disabled"), 0, False),
            (quota_json(enforced=False, reason_code="boundary-not-cache-root"), 2, False),
            (quota_json(enforced=False, reason_code="invalid-config"), 2, True),
        )
        for stdout, exit_code, expect_config_warning in cases:
            with self.subTest(payload=stdout), tempfile.TemporaryDirectory() as root:
                home = Path(root)
                module = self.load_paw(home)
                save_dir = home / ".config" / "paw" / "images"
                save_dir.mkdir(parents=True)
                write_fake_cache(home, quota_stdout=stdout, quota_exit=exit_code)

                with mock.patch.object(module.logger, "error") as error:
                    result = self.stage_and_save(module, save_dir, max_cache_bytes=4)

                self.assertEqual(result, str(save_dir / "20260101_000000.png"))
                self.join_cleanups(module)
                message = " ".join(str(call) for call in error.call_args_list)
                self.assertNotIn("Refusing to save image", message)
                self.assertEqual("Paw config is invalid" in message, expect_config_warning)

    def test_integration_faults_never_masquerade_as_a_quota_refusal(self):
        cases = (
            ("no-output", "", 0),
            ("malformed-json", "not json", 0),
            ("missing-field", json.dumps({"allowed": True, "size": 8, "max": 4096}), 0),
            (
                "wrong-type",
                json.dumps(
                    {
                        "allowed": "true",
                        "enforced": True,
                        "size": 8,
                        "max": 4096,
                        "reason_code": "within-cache-limit",
                        "reason": "ok",
                    }
                ),
                0,
            ),
            ("contradicts-exit-code", quota_json(reason_code="within-cache-limit"), 5),
        )
        for label, stdout, exit_code in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as root:
                home = Path(root)
                module = self.load_paw(home)
                save_dir = home / ".config" / "paw" / "images"
                save_dir.mkdir(parents=True)
                write_fake_cache(home, quota_stdout=stdout, quota_exit=exit_code)

                with mock.patch.object(module.logger, "error") as error:
                    result = self.stage_and_save(module, save_dir, max_cache_bytes=4)

                self.assertEqual(result, str(save_dir / "20260101_000000.png"))
                self.join_cleanups(module)
                message = " ".join(str(call) for call in error.call_args_list)
                self.assertNotIn("Refusing to save image", message)
                self.assertIn("Cache quota check", message)

    def test_an_image_under_the_limit_costs_no_quota_subprocess(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            module = self.load_paw(home)
            save_dir = home / ".config" / "paw" / "images"
            save_dir.mkdir(parents=True)
            write_fake_cache(home, quota_stdout=quota_json())

            with mock.patch.object(module, "cache_quota_decision") as consulted:
                result = self.stage_and_save(module, save_dir)
                self.join_cleanups(module)

            self.assertEqual(result, str(save_dir / "20260101_000000.png"))
            # Only a refusal needs the component, and a refusal needs size > max.
            consulted.assert_not_called()

    def test_a_size_above_the_limit_does_consult_the_component(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            module = self.load_paw(home)
            save_dir = home / ".config" / "paw" / "images"
            save_dir.mkdir(parents=True)
            write_fake_cache(home, quota_stdout=quota_json())

            real_run = module.subprocess.run

            def run(command, **kwargs):
                if command[0] == "pngpaste":
                    Path(command[1]).write_bytes(b"\x89PNG\r\n\x1a\n")
                    return types.SimpleNamespace(returncode=0, stdout="")
                return real_run(command, **kwargs)

            with mock.patch.object(module, "cache_quota_decision") as consulted, \
                    mock.patch.object(module.subprocess, "run", side_effect=run), \
                    mock.patch.object(module, "datetime") as now:
                consulted.return_value = None
                now.now.return_value.strftime.return_value = "20260101_000000"
                module.save_clipboard_image(
                    {"paste_image": {"save_directory": str(save_dir), "max_cache_bytes": 4}}
                )
                self.join_cleanups(module)

            consulted.assert_called_once_with(8)

    def test_an_untrustworthy_limit_always_consults_the_component(self):
        for value in ("4096", 0, -1, None, True):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as root:
                home = Path(root)
                module = self.load_paw(home)
                self.assertIsNone(module.configured_max_bytes({"max_cache_bytes": value}))

    def test_a_missing_cache_component_keeps_the_pre_cache_behaviour(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            module = self.load_paw(home)
            save_dir = home / ".config" / "paw" / "images"
            save_dir.mkdir(parents=True)

            with isolated_tempdir(home) as temps:
                result = self.stage_and_save(module, save_dir)

            self.assertEqual(result, str(save_dir / "20260101_000000.png"))
            self.assertEqual(module.cleanup_threads, [])
            self.assertEqual(list(temps.glob("paw-exclude-*")), [])

    def test_cleanup_exit_codes_never_touch_the_published_image(self):
        for exit_code, note in (
            (3, "another cleanup is already running"),
            (4, "stopped at its per-run deletion cap"),
            (6, "audit log is unavailable"),
            (1, "failed with status 1"),
        ):
            with self.subTest(exit_code=exit_code), tempfile.TemporaryDirectory() as root:
                home = Path(root)
                module = self.load_paw(home)
                save_dir = home / ".config" / "paw" / "images"
                save_dir.mkdir(parents=True)
                write_fake_cache(home, quota_stdout=quota_json(), clean_exit=exit_code)

                with isolated_tempdir(home) as temps, mock.patch.object(module.logger, "info") as info:
                    result = self.stage_and_save(module, save_dir)
                    self.join_cleanups(module)

                self.assertTrue(Path(result).is_file())
                self.assertIn(note, " ".join(str(call) for call in info.call_args_list))
                self.assertEqual(list(temps.glob("paw-exclude-*")), [])

    def test_a_cleanup_that_cannot_start_still_reclaims_its_exclude_file(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            module = self.load_paw(home)
            write_fake_cache(home)

            with isolated_tempdir(home) as temps, mock.patch.object(
                module.subprocess, "Popen", side_effect=OSError("no exec")
            ), mock.patch.object(module.logger, "error") as error:
                self.assertIsNone(module.trigger_cache_cleanup("20260101_000000.png"))

            self.assertEqual(list(temps.glob("paw-exclude-*")), [])
            self.assertIn("Cache cleanup could not start", str(error.call_args))


if __name__ == "__main__":
    unittest.main()
