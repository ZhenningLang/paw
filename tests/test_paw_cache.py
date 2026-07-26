import json
import os
import importlib.util
import ast
import hashlib
import io
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
CACHE_SCRIPT = ROOT / "paw_cache.py"


def load_cache():
    spec = importlib.util.spec_from_file_location("paw_cache_test", CACHE_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_config(home, **paste_image):
    config_dir = home / ".config" / "paw"
    config_dir.mkdir(parents=True, exist_ok=True)
    config = {
        "save_directory": "~/.config/paw/images",
        "filename_format": "%Y%m%d_%H%M%S",
        "max_cache_bytes": 30000,
        "cleanup_enabled": True,
    }
    config.update(paste_image)
    (config_dir / "config.json").write_text(json.dumps({"paste_image": config}))
    return config_dir / "images"


# A cache under quota pressure is one that has been filling up for weeks. Fixtures have
# to look like that, because K19 refuses to delete anything younger than
# MIN_DELETE_AGE_SECONDS -- files stamped "now" are the case that must survive, not the
# case that exercises deletion.
FIXTURE_AGE_SECONDS = 86400


def png_file(path, payload=b"", age_seconds=FIXTURE_AGE_SECONDS):
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + payload)
    if age_seconds:
        stamp = time.time() - age_seconds
        os.utime(path, (stamp, stamp))


def run_cache(home, *arguments, timeout=None):
    return subprocess.run(
        [sys.executable, str(CACHE_SCRIPT), *arguments],
        cwd=ROOT,
        env={**os.environ, "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def run_cli(home, *arguments, script=ROOT / "paw_cli.py"):
    return subprocess.run(
        [sys.executable, str(script), "cache", *arguments],
        cwd=ROOT,
        env={**os.environ, "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
    )


def file_snapshot(root):
    snapshot = {}
    for path in sorted(root.rglob("*")):
        relative = os.fspath(path.relative_to(root))
        details = os.lstat(path)
        if path.is_symlink():
            content = os.readlink(path).encode()
        elif path.is_file():
            content = path.read_bytes()
        else:
            content = b""
        snapshot[relative] = (
            details.st_ino,
            details.st_mode,
            details.st_mtime_ns,
            hashlib.sha256(content).hexdigest(),
        )
    return snapshot


def delete_lines(output):
    return [line.split()[1] for line in output.splitlines() if line.startswith("DELETE ")]


def expected_status_fields():
    return {
        "cleanup_enabled",
        "boundary_ok",
        "disabled_reason",
        "cache_directory",
        "max_cache_bytes",
        "target_bytes",
        "owned_bytes",
        "unowned_bytes",
        "skipped_bytes",
        "total_bytes",
        "owned_files",
        "unowned_files",
        "skipped_entries",
        "over_limit",
    }


QUOTA_FIELDS = {"allowed", "enforced", "size", "max", "reason_code", "reason"}


class CacheQuotaTests(unittest.TestCase):
    """K17 (Phase 03 T1a): `allowed` is the writer's save decision and always agrees with rc."""

    def assert_quota_result(self, result, code, allowed, enforced, size, maximum, reason_code):
        self.assertEqual(result.returncode, code, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(set(payload), QUOTA_FIELDS)
        self.assertIsInstance(payload["allowed"], bool)
        self.assertIsInstance(payload["enforced"], bool)
        self.assertIsInstance(payload["size"], int)
        self.assertIsInstance(payload["max"], int)
        self.assertIsInstance(payload["reason_code"], str)
        self.assertIsInstance(payload["reason"], str)
        self.assertTrue(payload["reason"])
        self.assertEqual(
            (payload["allowed"], payload["enforced"], payload["size"], payload["max"], payload["reason_code"]),
            (allowed, enforced, size, maximum, reason_code),
        )
        # The writer contract: only exit code 5 refuses a save, and `allowed` says so too.
        self.assertEqual(payload["allowed"], code != 5)
        return payload

    def assert_writer_would_save(self, payload, expected):
        """`allowed` must be directly usable as "should the writer save this file?"."""
        self.assertEqual(payload["allowed"], expected)

    def test_qa1_quota_enforced_and_size_at_limit_is_accepted_without_side_effects(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=4096)
            images.mkdir()
            (images / "sentinel").write_text("unchanged")
            before = file_snapshot(home)

            smaller = run_cache(home, "check-quota", "--size", "4095", "--json")
            equal = run_cache(home, "check-quota", "--size", "4096", "--json")

            self.assert_writer_would_save(
                self.assert_quota_result(smaller, 0, True, True, 4095, 4096, "within-cache-limit"), True
            )
            self.assert_writer_would_save(
                self.assert_quota_result(equal, 0, True, True, 4096, 4096, "within-cache-limit"), True
            )
            self.assertEqual(file_snapshot(home), before)

    def test_qa2_cleanup_disabled_does_not_enforce_the_quota(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=4096, cleanup_enabled=False)
            images.mkdir()
            before = file_snapshot(home)

            result = run_cache(home, "check-quota", "--size", "4097", "--json")

            payload = self.assert_quota_result(result, 0, True, False, 4097, 4096, "cleanup-disabled")
            self.assert_writer_would_save(payload, True)
            self.assertEqual(file_snapshot(home), before)

    def test_qa3_single_file_over_quota_is_the_only_refusal(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=4096)
            images.mkdir()
            before = file_snapshot(home)

            result = run_cache(home, "check-quota", "--size", "4097", "--json")

            payload = self.assert_quota_result(result, 5, False, True, 4097, 4096, "single-file-over-quota")
            self.assert_writer_would_save(payload, False)
            self.assertEqual(file_snapshot(home), before)

    def test_qa3_default_one_gib_limit_applies_when_max_is_missing(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            write_config(home, max_cache_bytes=4096)
            config_path = home / ".config" / "paw" / "config.json"
            document = json.loads(config_path.read_text())
            del document["paste_image"]["max_cache_bytes"]
            config_path.write_text(json.dumps(document))

            equal = run_cache(home, "check-quota", "--size", "1073741824", "--json")
            above = run_cache(home, "check-quota", "--size", "1073741825", "--json")

            self.assert_quota_result(equal, 0, True, True, 1073741824, 1073741824, "within-cache-limit")
            self.assert_quota_result(
                above, 5, False, True, 1073741825, 1073741824, "single-file-over-quota"
            )

    def test_qa4_custom_save_directory_is_a_legitimate_unenforced_configuration(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            documents = home / "Documents"
            documents.mkdir(parents=True)
            sentinel = documents / "sentinel.png"
            png_file(sentinel, b"do not touch")
            write_config(home, save_directory="~/Documents", max_cache_bytes=4096)
            before = file_snapshot(home)

            result = run_cache(home, "check-quota", "--size", "4097", "--json")

            payload = self.assert_quota_result(
                result, 2, True, False, 4097, 4096, "boundary-not-cache-root"
            )
            self.assert_writer_would_save(payload, True)
            self.assertEqual(sentinel.read_bytes(), b"\x89PNG\r\n\x1a\ndo not touch")
            self.assertEqual(file_snapshot(home), before)

            status = run_cache(home, "status", "--json")
            self.assertEqual(status.returncode, 2)
            self.assertFalse(json.loads(status.stdout)["boundary_ok"])

    def test_qa5_invalid_config_is_distinguishable_and_still_allows_saving(self):
        cases = (
            ("malformed-json", "{not json}"),
            ("max-is-string", json.dumps({"paste_image": {"max_cache_bytes": "4096"}})),
            ("max-is-zero", json.dumps({"paste_image": {"max_cache_bytes": 0}})),
            ("max-is-negative", json.dumps({"paste_image": {"max_cache_bytes": -1}})),
            ("cleanup-flag-not-bool", json.dumps({"paste_image": {"cleanup_enabled": "yes"}})),
            ("paste-image-not-object", json.dumps({"paste_image": []})),
        )
        for label, document in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as root:
                home = Path(root) / "home"
                config_dir = home / ".config" / "paw"
                (config_dir / "images").mkdir(parents=True)
                (config_dir / "config.json").write_text(document)
                before = file_snapshot(home)

                result = run_cache(home, "check-quota", "--size", "4097", "--json")

                payload = self.assert_quota_result(
                    result, 2, True, False, 4097, 1073741824, "invalid-config"
                )
                self.assert_writer_would_save(payload, True)
                self.assertIn("invalid config", payload["reason"])
                self.assertNotEqual(payload["reason_code"], "boundary-not-cache-root")
                self.assertGreater(payload["max"], 0)
                self.assertEqual(file_snapshot(home), before)


class CacheCleanTests(unittest.TestCase):
    def test_qa1_dangerous_root_matrix_stops_before_scanning_or_unlinking(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            paw_root = home / ".config" / "paw"
            paw_root.mkdir(parents=True)
            documents = home / "Documents"
            documents.mkdir()
            for unsafe_directory in ("~/Documents", "/", "~/.config/paw"):
                with self.subTest(save_directory=unsafe_directory):
                    write_config(home, save_directory=unsafe_directory)
                    sentinel = documents / f"{len(unsafe_directory)}.sentinel"
                    sentinel.write_text("unchanged")
                    module = load_cache()
                    with mock.patch.dict(os.environ, {"HOME": str(home)}), mock.patch.object(
                        module, "scan_directory", side_effect=AssertionError("must not scan")
                    ), mock.patch.object(module.os, "unlink", side_effect=AssertionError("must not unlink")):
                        stderr = io.StringIO()
                        with redirect_stderr(stderr):
                            result = module.command_clean(False, None)
                    self.assertEqual(result, 2)
                    self.assertIn("cleanup is disabled", stderr.getvalue())
                    self.assertEqual(sentinel.read_text(), "unchanged")

            external = Path(root) / "outside"
            external.mkdir()
            cache_link = paw_root / "images"
            cache_link.symlink_to(external, target_is_directory=True)
            write_config(home)
            self.assertEqual(run_cache(home, "clean").returncode, 2)
            self.assertEqual(list(external.iterdir()), [])

    def test_qa1_same_directory_alias_is_checked_but_operations_use_expected_fd(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=31_000)
            images.mkdir()
            for number in range(8):
                png_file(images / f"20260101_00000{number}.png")
            alias = home / "alias"
            alias.symlink_to(images, target_is_directory=True)
            write_config(home, save_directory=str(alias), max_cache_bytes=31_000)

            result = run_cache(home, "clean")

            self.assertEqual(result.returncode, 2)
            self.assertEqual(len(list(images.iterdir())), 8)

    def test_qa4_status_uses_blocks_and_classifies_every_entry(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=10_000_000)
            images.mkdir()
            owned = images / "20260101_000000.png"
            png_file(owned, b"x")
            invalid_png = images / "20260101_000001.png"
            invalid_png.write_bytes(b"not-png")
            unowned = images / "manual.png"
            png_file(unowned)
            source = images / "source"
            png_file(source)
            hardlink = images / "20260101_000002.png"
            os.link(source, hardlink)
            link = images / "20260101_000003.png"
            link.symlink_to(source)
            nested = images / "nested"
            nested.mkdir()

            result = run_cache(home, "status", "--json")

            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            blocks = lambda path: os.lstat(path).st_blocks * 512
            self.assertEqual(payload["owned_bytes"], blocks(owned))
            self.assertEqual(payload["unowned_bytes"], blocks(invalid_png) + blocks(unowned) + blocks(source))
            self.assertEqual(payload["skipped_bytes"], blocks(hardlink) + blocks(link) + blocks(nested))
            self.assertEqual(payload["total_bytes"], payload["owned_bytes"] + payload["unowned_bytes"] + payload["skipped_bytes"])
            self.assertEqual(payload["owned_files"], 1)
            self.assertEqual(payload["unowned_files"], 3)
            self.assertEqual(payload["skipped_entries"], 3)
            self.assertNotEqual(payload["owned_bytes"], owned.stat().st_size)

    def test_qa4_blocks_accounting_mutation_changes_status(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=10_000_000)
            images.mkdir()
            owned = images / "20260101_000000.png"
            png_file(owned, b"x")
            module = load_cache()
            with mock.patch.dict(os.environ, {"HOME": str(home)}), mock.patch.object(
                module, "allocated_bytes", side_effect=lambda file_stat: file_stat.st_size
            ):
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(module.command_status(True), 0)
            self.assertNotEqual(json.loads(output.getvalue())["owned_bytes"], os.lstat(owned).st_blocks * 512)

    def test_qa5_deletion_order_ignores_mtime_in_fast_tier(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=31_000)
            images.mkdir()
            names = [f"20260101_00000{number}.png" for number in range(8)]
            for index, name in enumerate(names):
                path = images / name
                png_file(path)
                os.utime(path, (1000 - index, 1000 - index))

            result = run_cache(home, "clean", "--dry-run")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(delete_lines(result.stdout), [json.dumps(name) for name in names[:2]])

    def test_qa7_actual_clean_reaches_waterline_and_under_limit_is_no_op(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=31_000)
            images.mkdir()
            for number in range(8):
                png_file(images / f"20260101_00000{number}.png")

            actual = run_cache(home, "clean")
            status = run_cache(home, "status", "--json")

            self.assertEqual(actual.returncode, 0, actual.stderr)
            payload = json.loads(status.stdout)
            self.assertEqual(payload["target_bytes"], 31_000 * 80 // 100)
            self.assertLessEqual(payload["owned_bytes"], payload["target_bytes"])
            before = file_snapshot(images)
            no_op = run_cache(home, "clean")
            self.assertEqual(no_op.returncode, 0)
            self.assertNotIn("DELETE ", no_op.stdout)
            self.assertEqual(file_snapshot(images), before)

    def test_qa8_count_cap_precedes_byte_cap_for_heterogeneous_fixture(self):
        module = load_cache()
        small = [
            module.Entry(f"20200101_{number:06d}.png", "owned", "owned", 4096)
            for number in range(100)
        ]
        large = [
            module.Entry(f"20290101_{number:06d}.png", "owned", "owned", 5_000_000)
            for number in range(2)
        ]

        plan = module.build_plan(tuple(small + large), 9_000_000)

        count_cap = 102 * 50 // 100
        byte_cap = 9_000_000 * 30 // 100
        self.assertEqual(plan.exit_code, 4)
        self.assertEqual(len(plan.entries), count_cap)
        self.assertLess(plan.released_bytes, byte_cap)
        self.assertEqual(plan.entries[-1].name, small[count_cap - 1].name)

    def test_qa8_count_cap_mutation_changes_the_plan(self):
        module = load_cache()
        owned = tuple(
            module.Entry(f"20200101_{number:06d}.png", "owned", "owned", 4096)
            for number in range(100)
        ) + tuple(
            module.Entry(f"20290101_{number:06d}.png", "owned", "owned", 5_000_000)
            for number in range(2)
        )
        baseline = module.build_plan(owned, 9_000_000)
        with mock.patch.object(module, "MAX_DELETE_FILE_PERCENT", 90):
            mutated = module.build_plan(owned, 9_000_000)
        self.assertEqual(len(baseline.entries), 51)
        self.assertGreater(len(mutated.entries), len(baseline.entries))

    def test_qa9_byte_cap_precedes_count_cap_for_large_old_candidate(self):
        module = load_cache()
        owned = tuple(
            module.Entry(f"20200101_{number:06d}.png", "owned", "owned", 4096)
            for number in range(10)
        )
        plan = module.build_plan(owned, 15_000)
        self.assertEqual(plan.exit_code, 4)
        self.assertEqual(len(plan.entries), 1)
        self.assertEqual(plan.released_bytes, 4096)
        self.assertLess(len(plan.entries), len(owned) * 50 // 100)
        self.assertLessEqual(plan.released_bytes, 15_000 * 30 // 100)

    def test_qa10_dry_run_is_unchanged_and_actual_logs_each_planned_delete(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=31_000)
            images.mkdir()
            for number in range(8):
                png_file(images / f"20260101_00000{number}.png")
            before_cache = file_snapshot(images)

            dry_run = run_cache(home, "clean", "--dry-run")

            self.assertEqual(dry_run.returncode, 0, dry_run.stderr)
            planned = delete_lines(dry_run.stdout)
            self.assertEqual(file_snapshot(images), before_cache)
            self.assertFalse((home / ".config" / "paw" / "paw.log").exists())

            actual = run_cache(home, "clean")
            log = (home / ".config" / "paw" / "paw.log").read_text()

            self.assertEqual(actual.returncode, 0, actual.stderr)
            self.assertEqual(delete_lines(actual.stdout), planned)
            self.assertIn("paw cache cleanup plan: " + ", ".join(planned), log)
            for name in planned:
                self.assertIn(f"paw cache deleted {name} bytes=4096", log)

    def test_qa10_unavailable_audit_log_refuses_actual_clean_without_affecting_dry_run(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=31_000)
            images.mkdir()
            names = [f"20260101_00000{number}.png" for number in range(8)]
            for name in names:
                png_file(images / name)
            external_sentinel = Path(root) / "external-log"
            external_sentinel.write_text("must not be followed")
            log_path = home / ".config" / "paw" / "paw.log"
            log_path.unlink(missing_ok=True)
            log_path.symlink_to(external_sentinel)

            before_cache = file_snapshot(images)
            dry_run = run_cache(home, "clean", "--dry-run")
            status = run_cache(home, "status", "--json")
            actual = run_cache(home, "clean")

            self.assertEqual(dry_run.returncode, 0, dry_run.stderr)
            self.assertEqual(status.returncode, 0, status.stderr)
            self.assertEqual(actual.returncode, 6)
            self.assertIn("audit log", actual.stderr)
            self.assertEqual(file_snapshot(images), before_cache)
            self.assertEqual(external_sentinel.read_text(), "must not be followed")

    def test_qa10_fifo_audit_log_refuses_clean_without_blocking(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=31_000)
            images.mkdir()
            for number in range(8):
                png_file(images / f"20260101_00000{number}.png")
            log_path = home / ".config" / "paw" / "paw.log"
            os.mkfifo(log_path)

            before_cache = file_snapshot(images)
            actual = run_cache(home, "clean", timeout=5)

            self.assertEqual(actual.returncode, 6)
            self.assertIn("audit log", actual.stderr)
            self.assertEqual(file_snapshot(images), before_cache)

    def test_qa10_audit_write_or_sync_failure_refuses_first_unlink(self):
        failure_operations = {
            "write": ("write", OSError(28, "simulated no space")),
            "fsync": ("fsync", OSError(5, "simulated sync failure")),
        }
        for label, (operation, failure) in failure_operations.items():
            with self.subTest(operation=label), tempfile.TemporaryDirectory() as root:
                home = Path(root) / "home"
                images = write_config(home, max_cache_bytes=31_000)
                images.mkdir()
                for number in range(8):
                    png_file(images / f"20260101_00000{number}.png")
                module = load_cache()
                before_cache = file_snapshot(images)

                with mock.patch.dict(os.environ, {"HOME": str(home)}), mock.patch.object(
                    module.os, operation, side_effect=failure
                ):
                    stderr = io.StringIO()
                    with redirect_stderr(stderr):
                        self.assertEqual(module.command_clean(False, None), 6)

                self.assertIn("audit log", stderr.getvalue())
                self.assertEqual(file_snapshot(images), before_cache)

    def test_qa10_audit_log_replacement_after_plan_refuses_first_unlink(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=31_000)
            images.mkdir()
            for number in range(8):
                png_file(images / f"20260101_00000{number}.png")
            log_path = home / ".config" / "paw" / "paw.log"
            replacement_log = Path(root) / "replacement-log"
            replacement_log.write_text("replacement must not receive audit records")
            module = load_cache()
            original_write = module.AuditLog.write
            replaced = False

            def write_plan_then_replace(audit_log, message):
                nonlocal replaced
                result = original_write(audit_log, message)
                if not replaced and message.startswith("paw cache cleanup plan:"):
                    os.replace(replacement_log, log_path)
                    replaced = True
                return result

            before_cache = file_snapshot(images)
            with mock.patch.dict(os.environ, {"HOME": str(home)}), mock.patch.object(
                module.AuditLog, "write", new=write_plan_then_replace
            ):
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    self.assertEqual(module.command_clean(False, None), 6)

            self.assertTrue(replaced)
            self.assertIn("audit log", stderr.getvalue())
            self.assertEqual(file_snapshot(images), before_cache)
            self.assertEqual(log_path.read_text(), "replacement must not receive audit records")

    def test_qa11_exclude_file_accepts_nul_basename_values_and_rejects_invalid_input_before_scan(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=31_000)
            images.mkdir()
            names = [f"20260101_00000{number}.png" for number in range(8)]
            for name in names:
                png_file(images / name)
            exclude_file = home / "exclude.bin"
            exclude_file.write_bytes(
                names[0].encode() + b"\0name with spaces\0line\nname\0"
            )
            module = load_cache()
            self.assertEqual(
                module.parse_exclude_file(exclude_file),
                frozenset({names[0], "name with spaces", "line\nname"}),
            )
            actual = run_cache(home, "clean", "--exclude-file", str(exclude_file))
            self.assertEqual(actual.returncode, 0, actual.stderr)
            self.assertTrue((images / names[0]).exists())

            invalid = home / "invalid.bin"
            invalid.write_bytes(b"safe\0nested/name\0")
            with mock.patch.dict(os.environ, {"HOME": str(home)}), mock.patch.object(
                module, "scan_directory", side_effect=AssertionError("must not scan")
            ):
                self.assertEqual(module.command_clean(False, str(invalid)), 1)
                self.assertEqual(module.command_clean(False, str(home / "missing.bin")), 1)

            unreadable = home / "unreadable.bin"
            unreadable.mkdir()
            with mock.patch.dict(os.environ, {"HOME": str(home)}), mock.patch.object(
                module, "scan_directory", side_effect=AssertionError("must not scan")
            ):
                self.assertEqual(module.command_clean(False, str(unreadable)), 1)

    def test_qa12_config_default_disabled_and_invalid_matrix_fails_closed(self):
        invalid_values = {
            "malformed": "{",
            "max-bool": {"paste_image": {"max_cache_bytes": True}},
            "max-zero": {"paste_image": {"max_cache_bytes": 0}},
            "max-negative": {"paste_image": {"max_cache_bytes": -1}},
            "max-string": {"paste_image": {"max_cache_bytes": "1"}},
            "directory-number": {"paste_image": {"save_directory": 1}},
            "format-number": {"paste_image": {"filename_format": 1}},
            "enabled-number": {"paste_image": {"cleanup_enabled": 1}},
        }
        for label, document in invalid_values.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as root:
                home = Path(root) / "home"
                images = write_config(home)
                images.mkdir()
                owned = images / "20260101_000000.png"
                png_file(owned)
                config_path = home / ".config" / "paw" / "config.json"
                config_path.write_text(document if isinstance(document, str) else json.dumps(document))

                status = run_cache(home, "status", "--json")
                clean = run_cache(home, "clean")

                self.assertEqual(status.returncode, 1)
                self.assertFalse(json.loads(status.stdout)["cleanup_enabled"])
                self.assertEqual(clean.returncode, 1)
                self.assertTrue(owned.exists())

        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = home / ".config" / "paw" / "images"
            images.mkdir(parents=True)
            missing_config_status = run_cache(home, "status", "--json")
            self.assertEqual(missing_config_status.returncode, 0, missing_config_status.stderr)
            missing_config_payload = json.loads(missing_config_status.stdout)
            self.assertEqual(missing_config_payload["max_cache_bytes"], 1073741824)
            self.assertTrue(missing_config_payload["cleanup_enabled"])
            self.assertEqual(run_cache(home, "check-quota", "--size", "1", "--json").returncode, 0)

            config_path = home / ".config" / "paw" / "config.json"
            config_path.write_text(json.dumps({"paste_image": {}}))
            empty_config_status = run_cache(home, "status", "--json")
            self.assertEqual(empty_config_status.returncode, 0, empty_config_status.stderr)
            empty_config_payload = json.loads(empty_config_status.stdout)
            self.assertEqual(empty_config_payload["max_cache_bytes"], 1073741824)
            self.assertTrue(empty_config_payload["cleanup_enabled"])

        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            config_dir = home / ".config" / "paw"
            config_dir.mkdir(parents=True)
            images = config_dir / "images"
            images.mkdir()
            config_path = config_dir / "config.json"
            config_path.write_text(json.dumps({"paste_image": {"save_directory": "~/.config/paw/images"}}))
            status = run_cache(home, "status", "--json")
            self.assertEqual(status.returncode, 0, status.stderr)
            payload = json.loads(status.stdout)
            self.assertEqual(payload["max_cache_bytes"], 1073741824)
            self.assertTrue(payload["cleanup_enabled"])

    def test_qa13_cli_propagates_cache_exit_codes_and_missing_component_is_rc1(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            write_config(home, save_directory="~/Documents")
            self.assertEqual(run_cli(home, "clean").returncode, 2)

            images = write_config(home, max_cache_bytes=30_000)
            images.mkdir()
            status_human = run_cli(home, "status")
            status_json = run_cli(home, "status", "--json")
            self.assertEqual(status_human.returncode, 0, status_human.stderr)
            for label in ("owned_bytes:", "unowned_bytes:", "skipped_bytes:", "total_bytes:"):
                self.assertIn(label, status_human.stdout)
            self.assertEqual(set(json.loads(status_json.stdout)), expected_status_fields())
            for number in range(8):
                png_file(images / f"20260101_00000{number}.png")
            self.assertEqual(run_cli(home, "clean", "--dry-run").returncode, 4)
            self.assertEqual(run_cli(home, "clean", "--bad-option").returncode, 1)

            external_sentinel = Path(root) / "external-log"
            external_sentinel.write_text("must not be followed")
            log_path = home / ".config" / "paw" / "paw.log"
            log_path.unlink(missing_ok=True)
            log_path.symlink_to(external_sentinel)
            audit_failure = run_cli(home, "clean")
            self.assertEqual(audit_failure.returncode, 6)
            self.assertIn("audit log", audit_failure.stderr)
            self.assertEqual(len(list(images.glob("*.png"))), 8)
            self.assertEqual(external_sentinel.read_text(), "must not be followed")
            log_path.unlink()

            fake_install = Path(root) / "install"
            fake_install.mkdir()
            fake_cli = fake_install / "paw_cli.py"
            fake_cli.write_text((ROOT / "paw_cli.py").read_text())
            missing = run_cli(home, "status", script=fake_cli)
            self.assertEqual(missing.returncode, 1)
            self.assertIn("not installed", missing.stderr)

            release_read, release_write = os.pipe()
            locker = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import fcntl, os, pathlib, sys; "
                    "p = pathlib.Path.home() / '.config' / 'paw' / 'paw_cache.lock'; "
                    "fd = os.open(p, os.O_CREAT | os.O_RDWR, 0o600); "
                    "fcntl.flock(fd, fcntl.LOCK_EX); print('locked', flush=True); os.read(int(sys.argv[1]), 1)",
                    str(release_read),
                ],
                env={**os.environ, "HOME": str(home)},
                stdout=subprocess.PIPE,
                text=True,
                pass_fds=(release_read,),
            )
            try:
                self.assertEqual(locker.stdout.readline().strip(), "locked")
                self.assertEqual(run_cli(home, "clean").returncode, 3)
            finally:
                os.write(release_write, b"x")
                os.close(release_read)
                os.close(release_write)
                locker.wait(timeout=5)
                locker.stdout.close()

    def test_qa15_all_unsupported_format_directives_fall_back_with_warning(self):
        for filename_format in ("%j", "%%", "%F", "%-d"):
            with self.subTest(filename_format=filename_format), tempfile.TemporaryDirectory() as root:
                home = Path(root) / "home"
                images = write_config(home, filename_format=filename_format)
                images.mkdir()
                candidate = images / "123.png"
                png_file(candidate)
                status = run_cache(home, "status", "--json")
                self.assertEqual(status.returncode, 0)
                self.assertIn("unsupported filename_format", status.stderr)
                self.assertEqual(json.loads(status.stdout)["owned_files"], 0)

    def test_qa16_static_guards_require_fd_relative_candidate_operations(self):
        source = CACHE_SCRIPT.read_text()
        tree = ast.parse(source)
        open_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "open"
        ]
        candidate_calls = [
            call
            for call in open_calls
            if call.args
            and isinstance(call.args[0], ast.Name)
            and call.args[0].id == "name"
            and len(call.args) > 1
            and "O_RDONLY" in ast.unparse(call.args[1])
        ]
        self.assertEqual(len(candidate_calls), 1)
        candidate = candidate_calls[0]
        self.assertTrue(any(keyword.arg == "dir_fd" for keyword in candidate.keywords))
        self.assertIn("os.O_NOFOLLOW", ast.unparse(candidate))
        lstat_calls = [
            call
            for call in ast.walk(tree)
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "lstat"
            and call.args
            and isinstance(call.args[0], ast.Name)
            and call.args[0].id == "name"
        ]
        self.assertTrue(lstat_calls)
        self.assertTrue(all(any(keyword.arg == "dir_fd" for keyword in call.keywords) for call in lstat_calls))

    def test_qa19_subprocesses_are_worktree_bound_and_home_sandboxed(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=31_000)
            images.mkdir()
            for number in range(8):
                png_file(images / f"20260101_00000{number}.png")
            module = load_cache()
            opened = []
            unlinked = []
            original_open = module.os.open
            original_unlink = module.os.unlink
            original_fstat = module.os.fstat
            allowed_parent_ids = {
                (os.stat(directory).st_dev, os.stat(directory).st_ino)
                for directory in (
                    home,
                    home / ".config",
                    home / ".config" / "paw",
                    images,
                )
            }

            def audit_open(path, flags, mode=0o777, *, dir_fd=None):
                parent_id = None if dir_fd is None else (original_fstat(dir_fd).st_dev, original_fstat(dir_fd).st_ino)
                opened.append((path, parent_id))
                return original_open(path, flags, mode, dir_fd=dir_fd)

            def audit_unlink(path, *, dir_fd=None):
                parent_id = None if dir_fd is None else (original_fstat(dir_fd).st_dev, original_fstat(dir_fd).st_ino)
                unlinked.append((path, parent_id))
                return original_unlink(path, dir_fd=dir_fd)

            with mock.patch.dict(os.environ, {"HOME": str(home)}), mock.patch.object(
                module.os, "open", side_effect=audit_open
            ), mock.patch.object(module.os, "unlink", side_effect=audit_unlink):
                self.assertEqual(module.command_clean(False, None), 0)

            self.assertEqual(CACHE_SCRIPT.resolve().parent, ROOT.resolve())
            self.assertTrue(unlinked)
            self.assertTrue(all(isinstance(name, str) and parent in allowed_parent_ids for name, parent in unlinked))
            self.assertTrue(
                any(name == "paw_cache.lock" and parent in allowed_parent_ids for name, parent in opened)
            )
            self.assertTrue(
                all(
                    parent in allowed_parent_ids
                    if not os.path.isabs(path)
                    else os.path.commonpath((os.path.realpath(path), os.path.realpath(home)))
                    == os.path.realpath(home)
                    for path, parent in opened
                )
            )

    def test_qa3_real_directory_replacement_after_binding_cannot_redirect_actual_clean(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=31000)
            images.mkdir()
            original_names = [f"20260101_00000{number}.png" for number in range(8)]
            for name in original_names:
                png_file(images / name)

            external_paw = Path(root) / "external-paw"
            external_images = external_paw / "images"
            external_images.mkdir(parents=True)
            external_names = [f"20250101_00000{number}.png" for number in range(8)]
            for name in external_names:
                png_file(external_images / name)

            module = load_cache()
            paw_root = home / ".config" / "paw"
            original_paw = paw_root.with_name("paw-original")
            original_bind = module.bind_cache_root

            def bind_then_replace_parent(config):
                bound = original_bind(config)
                paw_root.rename(original_paw)
                external_paw.rename(paw_root)
                return bound

            with mock.patch.dict(os.environ, {"HOME": str(home)}), mock.patch.object(
                module, "bind_cache_root", side_effect=bind_then_replace_parent
            ):
                self.assertEqual(module.command_clean(False, None), 0)

            self.assertEqual(sum((original_paw / "images" / name).exists() for name in original_names), 6)
            self.assertEqual(sum((paw_root / "images" / name).exists() for name in external_names), 8)

    def test_qa3_validation_never_precedes_the_fd_binding_lifecycle(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=31_000)
            images.mkdir()
            original_names = [f"20260101_00000{number}.png" for number in range(8)]
            for name in original_names:
                png_file(images / name)

            replacement_paw = Path(root) / "replacement-paw"
            replacement_images = replacement_paw / "images"
            replacement_images.mkdir(parents=True)
            replacement_names = [f"20250101_00000{number}.png" for number in range(8)]
            for name in replacement_names:
                png_file(replacement_images / name)

            module = load_cache()
            paw_root = home / ".config" / "paw"
            original_paw = paw_root.with_name("paw-original")
            original_validate = module.validate_configured_directory

            def validate_then_replace(config, cache_fd=None):
                result = original_validate(config, cache_fd)
                if cache_fd is None:
                    paw_root.rename(original_paw)
                    replacement_paw.rename(paw_root)
                return result

            with mock.patch.dict(os.environ, {"HOME": str(home)}), mock.patch.object(
                module, "validate_configured_directory", side_effect=validate_then_replace
            ):
                self.assertEqual(module.command_clean(False, None), 0)

            self.assertFalse(original_paw.exists())
            self.assertEqual(sum((paw_root / "images" / name).exists() for name in original_names), 6)
            self.assertEqual(sum((replacement_paw / "images" / name).exists() for name in replacement_names), 8)

    def test_clean_deletes_only_four_factor_owned_regular_files(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=31000)
            images.mkdir()
            owned = images / "20260101_000000.png"
            png_file(owned, b"owned")
            for number in range(1, 8):
                png_file(images / f"20260101_00000{number}.png", bytes([number]))
            protected = images / "20260405_110005_30-50KB.png"
            png_file(protected)
            non_png = images / "20250101_000000.png"
            non_png.write_text("not a png")
            tiff = images / "original.tiff"
            tiff.write_text("tiff")
            nested = images / "nested"
            nested.mkdir()
            nested_owned = nested / "20240101_000000.png"
            png_file(nested_owned)
            link = images / "20240101_000001.png"
            link.symlink_to("/etc/passwd")
            hardlink_source = images / "hardlink-source"
            png_file(hardlink_source)
            hardlink = images / "20240101_000002.png"
            os.link(hardlink_source, hardlink)

            result = run_cache(home, "clean")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(owned.exists())
            self.assertTrue(protected.exists())
            self.assertTrue(non_png.exists())
            self.assertTrue(tiff.exists())
            self.assertTrue(nested_owned.exists())
            self.assertTrue(link.is_symlink())
            self.assertEqual((images / "20240101_000002.png").stat().st_nlink, 2)
            self.assertTrue(Path("/etc/passwd").exists())

    def test_clean_respects_count_cap_and_exclude_file_without_mutating_dry_run(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=31000)
            images.mkdir()
            names = []
            for number in range(8):
                name = f"20260101_00000{number}.png"
                names.append(name)
                png_file(images / name, bytes([number]))
            excluded = home / "excluded.bin"
            excluded.write_bytes(names[0].encode() + b"\0")
            before = {path.name: (path.stat().st_ino, path.read_bytes()) for path in images.iterdir()}

            dry_run = run_cache(home, "clean", "--dry-run", "--exclude-file", str(excluded))

            self.assertEqual(dry_run.returncode, 0, dry_run.stderr)
            self.assertIn(f'SKIP "{names[0]}" excluded', dry_run.stdout)
            self.assertEqual(
                {path.name: (path.stat().st_ino, path.read_bytes()) for path in images.iterdir()},
                before,
            )
            actual = run_cache(home, "clean", "--exclude-file", str(excluded))
            self.assertEqual(actual.returncode, 0, actual.stderr)
            self.assertTrue((images / names[0]).exists())
            self.assertEqual(sum(path.exists() for path in images.iterdir()), 6)

    def test_clean_refuses_dangerous_root_and_invalid_exclude_before_scanning(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            documents = home / "Documents"
            documents.mkdir(parents=True)
            sentinel = documents / "sentinel"
            sentinel.write_text("keep")
            write_config(home, save_directory="~/Documents")
            boundary = run_cache(home, "clean")
            self.assertEqual(boundary.returncode, 2)
            self.assertEqual(sentinel.read_text(), "keep")

            images = write_config(home)
            images.mkdir()
            png_file(images / "20260101_000000.png")
            invalid = home / "invalid.bin"
            invalid.write_bytes(b"nested/name\0")
            rejected = run_cache(home, "clean", "--exclude-file", str(invalid))
            self.assertEqual(rejected.returncode, 1)
            self.assertTrue((images / "20260101_000000.png").exists())

    def test_clean_refuses_a_symlink_at_the_default_cache_root(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            write_config(home)
            external = Path(root) / "external"
            external.mkdir()
            sentinel = external / "20260101_000000.png"
            png_file(sentinel)
            expected = home / ".config" / "paw" / "images"
            expected.symlink_to(external)

            result = run_cache(home, "clean")

            self.assertEqual(result.returncode, 2)
            self.assertTrue(sentinel.exists())

    def test_derived_custom_filename_pattern_and_unsupported_fallback_are_visible(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, filename_format="paw_%Y%m%d_%H%M%S", max_cache_bytes=31000)
            images.mkdir()
            png_file(images / "paw_20260101_000000.png")
            for number in range(1, 8):
                png_file(images / f"paw_20260101_00000{number}.png")
            deleted = run_cache(home, "clean")
            self.assertEqual(deleted.returncode, 0, deleted.stderr)
            self.assertFalse((images / "paw_20260101_000000.png").exists())

            images = write_config(home, filename_format="%j")
            images.mkdir(exist_ok=True)
            unsupported = images / "123.png"
            png_file(unsupported)
            status = run_cache(home, "status", "--json")
            self.assertEqual(status.returncode, 0)
            self.assertIn("unsupported filename_format", status.stderr)
            self.assertTrue(unsupported.exists())

    def test_identity_change_is_not_unlinked(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=31_000)
            images.mkdir()
            for number in range(8):
                png_file(images / f"20260101_00000{number}.png")
            module = load_cache()
            with mock.patch.dict(os.environ, {"HOME": str(home)}):
                original_lstat = module.os.lstat
                lstat_calls = 0

                def replace_before_unlink(name, *, dir_fd=None):
                    nonlocal lstat_calls
                    if name == "20260101_000000.png" and dir_fd is not None:
                        lstat_calls += 1
                    if name == "20260101_000000.png" and lstat_calls == 2:
                        os.unlink(images / name)
                        png_file(images / name, b"replacement")
                    return original_lstat(name, dir_fd=dir_fd)

                with mock.patch.object(module.os, "lstat", side_effect=replace_before_unlink):
                    self.assertEqual(module.command_clean(False, None), 4)
            self.assertTrue((images / "20260101_000000.png").exists())

    def test_invalid_config_is_visible_and_clean_fails_closed(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=True)
            images.mkdir()
            owned = images / "20260101_000000.png"
            png_file(owned)

            status = run_cache(home, "status", "--json")
            clean = run_cache(home, "clean")

            payload = json.loads(status.stdout)
            self.assertFalse(payload["cleanup_enabled"])
            self.assertIn("max_cache_bytes", payload["disabled_reason"])
            self.assertEqual(clean.returncode, 1)
            self.assertTrue(owned.exists())

    def test_explicitly_disabled_cleanup_is_a_visible_no_op(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, cleanup_enabled=False)
            images.mkdir()
            owned = images / "20260101_000000.png"
            png_file(owned)

            status = run_cache(home, "status", "--json")
            clean = run_cache(home, "clean")

            self.assertEqual(status.returncode, 0)
            self.assertFalse(json.loads(status.stdout)["cleanup_enabled"])
            self.assertIn("disabled by config", json.loads(status.stdout)["disabled_reason"])
            self.assertEqual(clean.returncode, 0)
            self.assertTrue(owned.exists())

    def test_qa6_second_cleaner_returns_lock_contention_without_waiting(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home)
            images.mkdir()
            png_file(images / "20260101_000000.png")
            release_read, release_write = os.pipe()
            locker = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import fcntl, os, pathlib, sys; "
                    "p = pathlib.Path.home() / '.config' / 'paw' / 'paw_cache.lock'; "
                    "fd = os.open(p, os.O_CREAT | os.O_RDWR, 0o600); "
                    "fcntl.flock(fd, fcntl.LOCK_EX); print('locked', flush=True); os.read(int(sys.argv[1]), 1)",
                    str(release_read),
                ],
                env={**os.environ, "HOME": str(home)},
                stdout=subprocess.PIPE,
                text=True,
                pass_fds=(release_read,),
            )
            try:
                self.assertEqual(locker.stdout.readline().strip(), "locked")
                result = run_cache(home, "clean")
            finally:
                os.write(release_write, b"x")
                os.close(release_read)
                os.close(release_write)
                locker.wait(timeout=5)
                locker.stdout.close()

            self.assertEqual(result.returncode, 3)
            self.assertTrue((images / "20260101_000000.png").exists())

    def test_qa6_cold_start_two_real_cleaners_match_single_plan(self):
        for trial in range(12):
            with self.subTest(trial=trial), tempfile.TemporaryDirectory() as root:
                home = Path(root) / "home"
                images = write_config(home, max_cache_bytes=150_000)
                images.mkdir()
                for number in range(40):
                    png_file(images / f"20260101_{number:06d}.png")

                baseline = run_cache(home, "clean", "--dry-run")
                expected_deletes = len(delete_lines(baseline.stdout))
                self.assertGreater(expected_deletes, 0)
                lock_path = home / ".config" / "paw" / "paw_cache.lock"
                lock_path.unlink()
                self.assertFalse(lock_path.exists())

                start_read, start_write = os.pipe()
                wrapper = (
                    "import os, sys; os.read(int(sys.argv[2]), 1); "
                    "os.execve(sys.executable, [sys.executable, sys.argv[1], 'clean'], os.environ)"
                )
                processes = [
                    subprocess.Popen(
                        [sys.executable, "-c", wrapper, str(CACHE_SCRIPT), str(start_read)],
                        cwd=ROOT,
                        env={**os.environ, "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"},
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        pass_fds=(start_read,),
                    )
                    for _ in range(2)
                ]
                try:
                    os.close(start_read)
                    os.write(start_write, b"go")
                finally:
                    os.close(start_write)
                results = [process.communicate(timeout=10) for process in processes]
                return_codes = [process.returncode for process in processes]

                self.assertTrue(set(return_codes).issubset({0, 3, 4}), results)
                remaining = len(list(images.glob("*.png")))
                self.assertEqual(40 - remaining, expected_deletes)

    def test_qa6_lock_retries_transient_enoent_during_cold_start(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            images = write_config(home, max_cache_bytes=30_000)
            images.mkdir()
            for number in range(8):
                png_file(images / f"20260101_00000{number}.png")
            module = load_cache()
            original_open = module.os.open
            failed_once = False

            def transient_lock_enoent(path, flags, mode=0o777, *, dir_fd=None):
                nonlocal failed_once
                if path == "paw_cache.lock" and flags & os.O_CREAT and not failed_once:
                    failed_once = True
                    raise OSError(module.errno.ENOENT, "simulated cold-start race")
                return original_open(path, flags, mode, dir_fd=dir_fd)

            with mock.patch.dict(os.environ, {"HOME": str(home)}), mock.patch.object(
                module.os, "open", side_effect=transient_lock_enoent
            ):
                self.assertIn(module.command_clean(False, None), {0, 4})

            self.assertTrue(failed_once)
            self.assertTrue((home / ".config" / "paw" / "paw_cache.lock").exists())

    def test_qa14_full_mixed_manifest_dry_run_and_actual_follow_oracle(self):
        if os.environ.get("VERIFY_TIER") == "fast":
            self.skipTest("QA14 is full-tier only")
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            file_count = 1711
            max_bytes = 5_600_000
            images = write_config(home, max_cache_bytes=max_bytes)
            images.mkdir()
            owned_names = []
            expected_skipped = {}
            for number in range(1400):
                name = f"20250000_{number:06d}.png"
                owned_names.append(name)
                path = images / name
                png_file(path, bytes([number % 256]))
                os.utime(path, (file_count - number, file_count - number))
            for number in range(170):
                name = f"manual-{number:04d}.png"
                png_file(images / name)
                expected_skipped[name] = "filename-not-allowlisted"
            for number in range(50):
                name = f"20240000_{number:06d}.png"
                (images / name).write_bytes(b"not png")
                expected_skipped[name] = "invalid-png-signature"
            for number in range(30):
                name = f"linked-{number:04d}"
                source = images / name
                png_file(source)
                expected_skipped[name] = "filename-not-allowlisted"
                linked = images / f"20230000_{number:06d}.png"
                os.link(source, linked)
                expected_skipped[linked.name] = "hardlink"
            for number in range(21):
                name = f"directory-{number:04d}"
                (images / name).mkdir()
                expected_skipped[name] = "directory"
            for number in range(10):
                name = f"20220000_{number:06d}.png"
                (images / name).symlink_to("/etc/passwd")
                expected_skipped[name] = "symlink"
            self.assertEqual(len(list(images.iterdir())), file_count)
            before = file_snapshot(images)
            block_bytes = os.lstat(images / owned_names[0]).st_blocks * 512
            expected_initial = len(owned_names) * block_bytes
            expected_target = max_bytes * 80 // 100
            expected_count = (expected_initial - expected_target + block_bytes - 1) // block_bytes
            expected_names = sorted(owned_names)[:expected_count]

            dry_run = run_cache(home, "clean", "--dry-run")

            self.assertEqual(dry_run.returncode, 0, dry_run.stderr)
            self.assertEqual(delete_lines(dry_run.stdout), [json.dumps(name) for name in expected_names])
            skip_lines = {
                line.split()[1]: line.split(maxsplit=2)[2]
                for line in dry_run.stdout.splitlines()
                if line.startswith("SKIP ")
                and " deletion-limit" not in line
                and " filename-not-allowlisted" not in line
            }
            self.assertEqual(
                skip_lines,
                {
                    json.dumps(name): reason
                    for name, reason in expected_skipped.items()
                    if reason != "filename-not-allowlisted"
                },
            )
            unowned_lines = {
                line.split()[1]: line.split(maxsplit=2)[2]
                for line in dry_run.stdout.splitlines()
                if line.startswith("SKIP ") and " filename-not-allowlisted" in line
            }
            self.assertEqual(
                unowned_lines,
                {
                    json.dumps(name): reason
                    for name, reason in expected_skipped.items()
                    if reason == "filename-not-allowlisted"
                },
            )
            self.assertIn(f"release={expected_count * block_bytes}", dry_run.stdout)
            self.assertEqual(file_snapshot(images), before)

            actual = run_cache(home, "clean")
            remaining_owned = expected_initial - expected_count * block_bytes

            self.assertEqual(actual.returncode, 0, actual.stderr)
            self.assertEqual([name for name in expected_names if (images / name).exists()], [])
            self.assertEqual(len(list(images.iterdir())), file_count - expected_count)
            status = json.loads(run_cache(home, "status", "--json").stdout)
            self.assertEqual(status["owned_bytes"], remaining_owned)
            log = (home / ".config" / "paw" / "paw.log").read_text()
            for name in expected_names:
                self.assertIn(f"paw cache deleted {json.dumps(name)} bytes={block_bytes}", log)


class CacheStaticSafetyTests(unittest.TestCase):
    def test_cache_module_has_no_root_override_or_dangerous_deletion_primitives(self):
        source = CACHE_SCRIPT.read_text()
        tree = ast.parse(source)
        self.assertNotIn("--root", source)
        self.assertNotIn("--dir", source)
        self.assertNotIn("rmtree", source)
        self.assertNotIn("shell=True", source)
        self.assertNotIn("glob(", source)
        self.assertNotIn("PAW_IMAGES_DIR", source)
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
        unlink_calls = [
            call
            for call in calls
            if isinstance(call.func, ast.Attribute) and call.func.attr == "unlink"
        ]
        self.assertTrue(unlink_calls)
        self.assertTrue(
            all(any(keyword.arg == "dir_fd" for keyword in call.keywords) for call in unlink_calls)
        )
        candidate_open_calls = [
            call
            for call in calls
            if isinstance(call.func, ast.Attribute)
            and call.func.attr == "open"
            and any(keyword.arg == "dir_fd" for keyword in call.keywords)
        ]
        self.assertTrue(candidate_open_calls)
        self.assertIn("os.O_NOFOLLOW", source)


class CacheCliTests(unittest.TestCase):
    def test_paw_cache_cli_forwards_without_environment_detection(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            write_config(home)
            result = subprocess.run(
                [sys.executable, str(ROOT / "paw_cli.py"), "cache", "status", "--json"],
                cwd=ROOT,
                env={**os.environ, "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("owned_bytes", json.loads(result.stdout))

            unsupported = subprocess.run(
                [sys.executable, str(ROOT / "paw_cli.py"), "cache", "check-quota", "--size", "1"],
                cwd=ROOT,
                env={**os.environ, "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(unsupported.returncode, 1)


if __name__ == "__main__":
    unittest.main()
