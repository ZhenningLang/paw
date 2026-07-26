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


if __name__ == "__main__":
    unittest.main()
