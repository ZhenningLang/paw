import importlib.util
import asyncio
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def load_paw(home):
    stub = types.ModuleType("iterm2")
    spec = importlib.util.spec_from_file_location("paw_image_write_test", ROOT / "paw.py")
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, {"HOME": str(home)}), mock.patch.dict(
        sys.modules, {"iterm2": stub}
    ):
        spec.loader.exec_module(module)
    return module


class ImageWriteSafetyTests(unittest.TestCase):
    def test_dangerous_filename_formats_are_rejected_before_writes(self):
        for filename_format in ("nested/%Y", "../%Y", "line\n%Y", "nul\0%Y"):
            with self.subTest(filename_format=repr(filename_format)), tempfile.TemporaryDirectory() as root:
                module = load_paw(Path(root))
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
                for handler in list(module.logging.getLogger().handlers):
                    handler.close()
                    module.logging.getLogger().removeHandler(handler)

    def test_dangerous_strftime_expansions_are_rejected_before_writes(self):
        for filename_format in ("%n", "%x", "%D"):
            with self.subTest(filename_format=filename_format), tempfile.TemporaryDirectory() as root:
                module = load_paw(Path(root))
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
                for handler in list(module.logging.getLogger().handlers):
                    handler.close()
                    module.logging.getLogger().removeHandler(handler)

    def test_send_gate_rejects_newline_from_image_output_format(self):
        class Session:
            def __init__(self):
                self.sent = []

            async def async_send_text(self, text):
                self.sent.append(text)

        with tempfile.TemporaryDirectory() as root:
            module = load_paw(Path(root))
            session = Session()
            image_path = str(Path(root) / "image.png")
            config = {"paste_image": {"output_format": "{path}\nrm -rf /tmp/evil"}}
            with mock.patch.object(module, "has_clipboard_image", return_value=True), mock.patch.object(
                module, "save_clipboard_image", return_value=image_path
            ), mock.patch.object(module.logger, "error") as error:
                asyncio.run(module.handle_paste(session, config))
            self.assertEqual(session.sent, [])
            error.assert_called_once_with("Refusing to send text containing a newline")
            for handler in list(module.logging.getLogger().handlers):
                handler.close()
                module.logging.getLogger().removeHandler(handler)

    def test_send_gate_preserves_single_line_text(self):
        class Session:
            def __init__(self):
                self.sent = []

            async def async_send_text(self, text):
                self.sent.append(text)

        with tempfile.TemporaryDirectory() as root:
            module = load_paw(Path(root))
            session = Session()
            self.assertTrue(asyncio.run(module.send_text_to_session(session, "safe path with spaces.png")))
            self.assertEqual(session.sent, ["safe path with spaces.png"])

    def test_tiff_fallback_uses_scoped_temp_file_when_directory_contains_png(self):
        with tempfile.TemporaryDirectory() as root:
            module = load_paw(Path(root))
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
            module = load_paw(Path(root))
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
            module = load_paw(Path(root))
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
            module = load_paw(Path(root))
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
            module = load_paw(Path(root))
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
            module = load_paw(Path(root))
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
            module = load_paw(Path(root))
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


if __name__ == "__main__":
    unittest.main()
