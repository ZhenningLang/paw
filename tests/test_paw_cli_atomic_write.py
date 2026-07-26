import importlib.util
import copy
import io
import builtins
import os
import plistlib
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def load_cli(home):
    spec = importlib.util.spec_from_file_location("paw_cli_atomic_test", ROOT / "paw_cli.py")
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, {"HOME": str(home)}):
        spec.loader.exec_module(module)
    return module


class AtomicConfigWriteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name) / "home"
        self.home.mkdir()
        self.cli = load_cli(self.home)

    def tearDown(self):
        self.temp.cleanup()

    def backups_for(self, path):
        return sorted(path.parent.glob(f"{path.name}.paw-backup-*"))

    def assert_inside_sandbox(self, path):
        sandbox = os.path.realpath(self.temp.name)
        candidate = os.path.realpath(os.fspath(path))
        self.assertEqual(os.path.commonpath((sandbox, candidate)), sandbox)

    def test_zshrc_add_and_remove_backup_previous_contents(self):
        self.cli.ZSHRC.write_text("export PATH=/bin\n")
        self.cli.ZSHRC.chmod(0o600)
        with mock.patch.object(self.cli.os, "replace", wraps=self.cli.os.replace) as replace:
            self.cli._add_to_zshrc()
        source, target = map(Path, replace.call_args.args)
        self.assertEqual(source.parent, self.cli.ZSHRC.resolve().parent)
        self.assertEqual(target, self.cli.ZSHRC.resolve())
        backups = self.backups_for(self.cli.ZSHRC)
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), "export PATH=/bin\n")
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
        self.assertIn("paw.zsh", self.cli.ZSHRC.read_text())

        previous = self.cli.ZSHRC.read_text()
        with mock.patch.object(self.cli.os, "replace", wraps=self.cli.os.replace) as replace:
            self.cli._remove_from_zshrc()
        source, target = map(Path, replace.call_args.args)
        self.assertEqual(source.parent, self.cli.ZSHRC.resolve().parent)
        self.assertEqual(target, self.cli.ZSHRC.resolve())
        backups = self.backups_for(self.cli.ZSHRC)
        self.assertEqual(len(backups), 2)
        self.assertEqual(backups[-1].read_text(), previous)
        self.assertNotIn("paw.zsh", self.cli.ZSHRC.read_text())

    def test_symlink_logical_path_stays_a_symlink_and_metadata_is_preserved(self):
        target_dir = Path(self.temp.name) / "dotfiles"
        target_dir.mkdir()
        target = target_dir / "zshrc"
        target.write_text("export EDITOR=vi\n")
        target.chmod(0o640)
        self.cli.ZSHRC.symlink_to(target)
        before_link = os.readlink(self.cli.ZSHRC)
        before = target.stat()

        with mock.patch.object(self.cli.os, "replace", wraps=self.cli.os.replace) as replace:
            self.cli._add_to_zshrc()

        self.assertTrue(self.cli.ZSHRC.is_symlink())
        self.assertEqual(os.readlink(self.cli.ZSHRC), before_link)
        self.assertIn("paw.zsh", target.read_text())
        after = target.stat()
        self.assertEqual(stat.S_IMODE(after.st_mode), stat.S_IMODE(before.st_mode))
        self.assertEqual(after.st_uid, before.st_uid)
        self.assertEqual(after.st_gid, before.st_gid)
        source, target_path = map(Path, replace.call_args.args)
        self.assertEqual(source.parent.resolve(), target.parent.resolve())
        self.assertEqual(target_path.resolve(), target.resolve())
        backup = self.backups_for(self.cli.ZSHRC)[0]
        self.assertFalse(backup.is_symlink())
        self.assertEqual(backup.read_text(), "export EDITOR=vi\n")

    def test_replace_failure_keeps_original_and_cleans_temp(self):
        self.cli.ZSHRC.write_text("original\n")
        before = self.cli.ZSHRC.stat()
        with mock.patch.object(self.cli.os, "replace", side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                self.cli._add_to_zshrc()
        self.assertEqual(self.cli.ZSHRC.read_text(), "original\n")
        self.assertEqual(self.cli.ZSHRC.stat().st_ino, before.st_ino)
        self.assertEqual(len(self.backups_for(self.cli.ZSHRC)), 1)
        self.assertEqual(
            [path for path in self.home.glob(".zshrc.paw-*") if "paw-backup-" not in path.name],
            [],
        )

    def test_replace_failure_preserves_symlink_identity_and_propagates_to_caller(self):
        target_dir = Path(self.temp.name) / "dotfiles"
        target_dir.mkdir()
        target = target_dir / "zshrc"
        target.write_text("original\n")
        self.cli.ZSHRC.symlink_to(target)
        link_before = os.readlink(self.cli.ZSHRC)
        inode_before = target.stat().st_ino

        with mock.patch.object(self.cli.os, "replace", side_effect=OSError("replace failed")):
            with self.assertRaisesRegex(OSError, "replace failed"):
                self.cli._add_to_zshrc()

        self.assertTrue(self.cli.ZSHRC.is_symlink())
        self.assertEqual(os.readlink(self.cli.ZSHRC), link_before)
        self.assertEqual(target.read_text(), "original\n")
        self.assertEqual(target.stat().st_ino, inode_before)
        self.assertEqual(
            [path for path in target_dir.glob(".zshrc.paw-*") if "paw-backup-" not in path.name],
            [],
        )

    def test_backup_pruning_only_removes_owned_regular_files(self):
        logical = self.cli.ZSHRC
        logical.write_text("content\n")
        names = [f".zshrc.paw-backup-20260726{index:02d}" for index in range(5)]
        for name in names:
            (self.home / name).write_text(name)
        similar = self.home / ".zshrc.paw-backupish-2026072600"
        similar.write_text("keep")
        directory = self.home / ".zshrc.paw-backup-directory"
        directory.mkdir()
        symlink_target = self.home / "symlink-target"
        symlink_target.write_text("keep")
        symlink = self.home / ".zshrc.paw-backup-symlink"
        symlink.symlink_to(symlink_target)

        self.cli._prune_paw_backups(logical)

        self.assertFalse((self.home / names[0]).exists())
        self.assertFalse((self.home / names[1]).exists())
        for name in names[2:]:
            self.assertTrue((self.home / name).is_file())
        self.assertTrue(similar.exists())
        self.assertTrue(directory.is_dir())
        self.assertTrue(symlink.is_symlink())
        self.assertEqual(symlink_target.read_text(), "keep")

    def test_plist_updates_are_backed_up_and_keep_profile_count(self):
        self.cli.ITERM2_PLIST.parent.mkdir(parents=True)
        original = {
            "New Bookmarks": [
                {"Name": "one", "Keyboard Map": {"existing": {"Action": 1}}, "Other": "keep"},
                {"Name": "two", "Keyboard Map": {}, "Other": "keep"},
            ],
            "Global": "unchanged",
        }
        with open(self.cli.ITERM2_PLIST, "wb") as handle:
            plistlib.dump(original, handle, fmt=plistlib.FMT_BINARY)

        self.cli.enable_cmd_z()
        with open(self.cli.ITERM2_PLIST, "rb") as handle:
            enabled = plistlib.load(handle)
        self.assertEqual(len(enabled["New Bookmarks"]), 2)
        self.assertTrue(all("0x7a-0x100000-0x6" in profile["Keyboard Map"] for profile in enabled["New Bookmarks"]))
        expected_enabled = copy.deepcopy(original)
        for profile in expected_enabled["New Bookmarks"]:
            profile["Keyboard Map"]["0x7a-0x100000-0x6"] = {
                "Action": 11,
                "Text": "0x1f",
                "Version": 2,
                "Apply Mode": 0,
                "Escaping": 2,
            }
        self.assertEqual(enabled, expected_enabled)
        self.assertEqual(len(self.backups_for(self.cli.ITERM2_PLIST)), 1)

        self.cli.disable_cmd_z()
        with open(self.cli.ITERM2_PLIST, "rb") as handle:
            disabled = plistlib.load(handle)
        self.assertEqual(len(disabled["New Bookmarks"]), 2)
        self.assertTrue(all("0x7a-0x100000-0x6" not in profile["Keyboard Map"] for profile in disabled["New Bookmarks"]))
        self.assertEqual(disabled, original)
        self.assertEqual(len(self.backups_for(self.cli.ITERM2_PLIST)), 2)

    def test_plist_replace_failure_prints_no_success_message(self):
        self.cli.ITERM2_PLIST.parent.mkdir(parents=True)
        original = {"New Bookmarks": [{"Name": "one", "Keyboard Map": {}}]}
        with open(self.cli.ITERM2_PLIST, "wb") as handle:
            plistlib.dump(original, handle, fmt=plistlib.FMT_BINARY)

        output = io.StringIO()
        with mock.patch.object(self.cli.os, "replace", side_effect=OSError("replace failed")):
            with redirect_stdout(output), self.assertRaisesRegex(OSError, "replace failed"):
                self.cli.enable_cmd_z()

        self.assertNotIn('added to profile "one"', output.getvalue())
        with open(self.cli.ITERM2_PLIST, "rb") as handle:
            self.assertEqual(plistlib.load(handle), original)

    def test_plist_disable_replace_failure_prints_no_success_message(self):
        self.cli.ITERM2_PLIST.parent.mkdir(parents=True)
        key = "0x7a-0x100000-0x6"
        original = {"New Bookmarks": [{"Name": "one", "Keyboard Map": {key: {"Action": 11}}}]}
        with open(self.cli.ITERM2_PLIST, "wb") as handle:
            plistlib.dump(original, handle, fmt=plistlib.FMT_BINARY)

        output = io.StringIO()
        with mock.patch.object(self.cli.os, "replace", side_effect=OSError("replace failed")):
            with redirect_stdout(output), self.assertRaisesRegex(OSError, "replace failed"):
                self.cli.disable_cmd_z()

        self.assertNotIn('removed from profile "one"', output.getvalue())
        with open(self.cli.ITERM2_PLIST, "rb") as handle:
            self.assertEqual(plistlib.load(handle), original)

    def test_tmux_enable_disable_and_diagnose_use_atomic_writer(self):
        self.cli.TMUX_CONF.write_text("set -g mouse on\n")
        self.cli.enable_tmux_paw()
        self.assertIn(self.cli.TMUX_BINDING_LINE, self.cli.TMUX_CONF.read_text())
        self.assertEqual(self.cli.TMUX_CONF.read_text().count(self.cli.TMUX_BINDING_LINE), 1)
        self.assertEqual(len(self.backups_for(self.cli.TMUX_CONF)), 1)

        self.cli.enable_tmux_paw()
        self.assertEqual(self.cli.TMUX_CONF.read_text().count(self.cli.TMUX_BINDING_LINE), 1)
        self.assertEqual(len(self.backups_for(self.cli.TMUX_CONF)), 1)

        self.cli.disable_tmux_paw()
        self.assertNotIn(self.cli.TMUX_BINDING_LINE, self.cli.TMUX_CONF.read_text())
        self.assertEqual(len(self.backups_for(self.cli.TMUX_CONF)), 2)

        self.cli.TMUX_PASTE_SCRIPT.parent.mkdir(parents=True, exist_ok=True)
        self.cli.TMUX_PASTE_SCRIPT.write_text("#!/usr/bin/env bash\n")
        before = self.cli.TMUX_CONF.read_text()
        with mock.patch.object(self.cli, "_prompt", return_value=True):
            self.cli.diagnose({"shell_name": "bash", "has_iterm2": False, "has_tabby": False, "has_tmux": True})
        self.assertIn(self.cli.TMUX_BINDING_LINE, self.cli.TMUX_CONF.read_text())
        self.assertEqual(self.cli.TMUX_CONF.read_text().count(self.cli.TMUX_BINDING_LINE), 1)
        self.assertNotEqual(self.cli.TMUX_CONF.read_text(), before)
        self.assertEqual(len(self.backups_for(self.cli.TMUX_CONF)), 3)

    def test_staged_validation_failure_preserves_target_and_cleans_temp(self):
        self.cli.ZSHRC.write_text("original\n")

        def reject_staged(_):
            raise ValueError("invalid staged content")

        with self.assertRaisesRegex(ValueError, "invalid staged content"):
            self.cli._backup_and_atomic_replace(self.cli.ZSHRC, b"replacement\n", reject_staged)
        self.assertEqual(self.cli.ZSHRC.read_text(), "original\n")
        self.assertEqual(len(self.backups_for(self.cli.ZSHRC)), 1)
        self.assertEqual(
            [path for path in self.home.glob(".zshrc.paw-*") if "paw-backup-" not in path.name],
            [],
        )

    def test_failed_replacements_and_validators_keep_only_three_backups(self):
        self.cli.ZSHRC.write_text("original\n")
        with mock.patch.object(self.cli.os, "replace", side_effect=OSError("replace failed")):
            for _ in range(5):
                with self.assertRaisesRegex(OSError, "replace failed"):
                    self.cli._add_to_zshrc()
        self.assertEqual(len(self.backups_for(self.cli.ZSHRC)), 3)

        def reject_staged(_):
            raise ValueError("invalid staged content")

        for _ in range(5):
            with self.assertRaisesRegex(ValueError, "invalid staged content"):
                self.cli._backup_and_atomic_replace(self.cli.ZSHRC, b"replacement\n", reject_staged)
        self.assertEqual(len(self.backups_for(self.cli.ZSHRC)), 3)

    def test_config_write_and_unlink_targets_stay_in_the_test_sandbox(self):
        self.cli.ZSHRC.write_text("shell\n")
        self.cli.TMUX_CONF.write_text("tmux\n")
        self.cli.ITERM2_PLIST.parent.mkdir(parents=True)
        with open(self.cli.ITERM2_PLIST, "wb") as handle:
            plistlib.dump({"New Bookmarks": [{"Name": "one", "Keyboard Map": {}}]}, handle)

        original_replace = self.cli.os.replace
        original_unlink = Path.unlink
        original_copy2 = self.cli.shutil.copy2
        original_open = builtins.open
        original_named_temporary_file = self.cli.tempfile.NamedTemporaryFile
        original_chmod = self.cli.os.chmod
        original_chown = self.cli.os.chown

        def audited_replace(source, target):
            self.assert_inside_sandbox(source)
            self.assert_inside_sandbox(target)
            return original_replace(source, target)

        def audited_unlink(path, *args, **kwargs):
            self.assert_inside_sandbox(path)
            return original_unlink(path, *args, **kwargs)

        def audited_copy2(source, target, *args, **kwargs):
            self.assert_inside_sandbox(target)
            return original_copy2(source, target, *args, **kwargs)

        def audited_open(file, mode="r", *args, **kwargs):
            if not isinstance(file, int) and any(flag in mode for flag in ("w", "a", "x", "+")):
                self.assert_inside_sandbox(file)
            return original_open(file, mode, *args, **kwargs)

        def audited_named_temporary_file(*args, **kwargs):
            self.assert_inside_sandbox(kwargs["dir"])
            return original_named_temporary_file(*args, **kwargs)

        def audited_chmod(path, *args, **kwargs):
            self.assert_inside_sandbox(path)
            return original_chmod(path, *args, **kwargs)

        def audited_chown(path, *args, **kwargs):
            self.assert_inside_sandbox(path)
            return original_chown(path, *args, **kwargs)

        with mock.patch.object(self.cli.os, "replace", side_effect=audited_replace), mock.patch.object(
            Path, "unlink", new=audited_unlink
        ), mock.patch.object(self.cli.shutil, "copy2", side_effect=audited_copy2), mock.patch(
            "builtins.open", side_effect=audited_open
        ), mock.patch.object(
            self.cli.tempfile, "NamedTemporaryFile", side_effect=audited_named_temporary_file
        ), mock.patch.object(self.cli.os, "chmod", side_effect=audited_chmod), mock.patch.object(
            self.cli.os, "chown", side_effect=audited_chown
        ):
            self.cli._add_to_zshrc()
            self.cli._remove_from_zshrc()
            self.cli.enable_tmux_paw()
            self.cli.disable_tmux_paw()
            self.cli.enable_cmd_z()
            self.cli.disable_cmd_z()


if __name__ == "__main__":
    unittest.main()
