"""Phase 03: writers, installer and `paw status` against the real cache component.

Everything here runs against a sandbox HOME. The real `~/.config/paw/images/` is never
read and never deleted from.
"""

import ast
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
CACHE_SCRIPT = ROOT / "paw_cache.py"
TMUX_SCRIPT = ROOT / "paw-tmux-paste.sh"
FULL_TIER = os.environ.get("VERIFY_TIER", "full") != "fast"
CONCURRENCY_ROUNDS = 10 if FULL_TIER else 2

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# See test_paw_cache.py: a fixture cache has to be old, because K19 protects anything
# younger than MIN_DELETE_AGE_SECONDS and a "now" timestamp would make every deletion
# fixture vacuous.
FIXTURE_AGE_SECONDS = 86400


def png(path, payload=b"", age_seconds=FIXTURE_AGE_SECONDS):
    Path(path).write_bytes(PNG_MAGIC + payload)
    if age_seconds:
        stamp = time.time() - age_seconds
        os.utime(path, (stamp, stamp))


def sandbox_env(home):
    """HOME and TMPDIR both redirected.

    Exclude files are created in the system temp directory, so without TMPDIR they land
    outside the sandbox -- which both litters the shared temp directory and makes any
    "nothing leaked" assertion scoped to the sandbox vacuously true.
    """
    temp = Path(home) / "tmp"
    temp.mkdir(parents=True, exist_ok=True)
    return {
        **os.environ,
        "HOME": str(home),
        "TMPDIR": str(temp),
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def run_python(script, *arguments, home, **kwargs):
    return subprocess.run(
        [sys.executable, str(script), *arguments],
        cwd=str(ROOT),
        env=sandbox_env(home),
        capture_output=True,
        text=True,
        timeout=300,
        **kwargs,
    )


class SandboxTestCase(unittest.TestCase):
    def sandbox(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        home = Path(root.name) / "home"
        (home / ".config" / "paw" / "images").mkdir(parents=True)
        return home

    def write_config(self, home, **paste_image):
        settings = {
            "save_directory": "~/.config/paw/images",
            "filename_format": "%Y%m%d_%H%M%S",
            "max_cache_bytes": 40000,
            "cleanup_enabled": True,
        }
        settings.update(paste_image)
        (home / ".config" / "paw" / "config.json").write_text(
            json.dumps({"paste_image": settings})
        )

    def install_cache_component(self, home):
        target = home / ".config" / "paw" / "paw_cache.py"
        shutil.copy2(CACHE_SCRIPT, target)
        return target

    def load_cli(self, home, repo_dir=ROOT):
        """Load paw_cli.py with a sandbox HOME; its paths are resolved at import."""
        spec = importlib.util.spec_from_file_location(
            f"paw_cli_test_{id(home)}", Path(repo_dir) / "paw_cli.py"
        )
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            spec.loader.exec_module(module)
        return module


class InstallDistributionTests(SandboxTestCase):
    """QA15 -- every path that can write images has to ship the cleaner."""

    def test_install_sh_distributes_an_executable_cache_component(self):
        home = self.sandbox()
        # Pre-create the venv directory so the installer skips its network step.
        (home / ".config" / "paw" / "venv" / "bin").mkdir(parents=True)

        result = subprocess.run(
            ["bash", str(ROOT / "install.sh")],
            cwd=str(ROOT),
            env=sandbox_env(home),
            capture_output=True,
            text=True,
            timeout=300,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        installed = home / ".config" / "paw" / "paw_cache.py"
        self.assertTrue(installed.is_file())
        self.assertTrue(installed.stat().st_mode & 0o111, "cache component is not executable")
        self.assertEqual(digest(installed), digest(CACHE_SCRIPT))

        facade = run_python(home / ".config" / "paw" / "paw_cli.py", "cache", "status", "--json", home=home)
        self.assertEqual(facade.returncode, 0, facade.stderr)
        self.assertIn("owned_bytes", json.loads(facade.stdout))

    def test_every_enable_path_distributes_the_cache_component(self):
        for feature in ("enable_tmux_paw", "enable_image_paste", "enable_tabby_paw"):
            with self.subTest(feature=feature):
                home = self.sandbox()
                module = self.load_cli(home)
                installed = home / ".config" / "paw" / "paw_cache.py"
                self.assertFalse(installed.exists())

                with mock.patch.object(module, "_iterm2_api_enabled", return_value=True), \
                        mock.patch.object(module, "_build_tabby_plugin", return_value=False):
                    getattr(module, feature)()

                self.assertTrue(installed.is_file(), feature)
                self.assertTrue(installed.stat().st_mode & 0o111, feature)
                self.assertEqual(digest(installed), digest(CACHE_SCRIPT), feature)

    def test_a_missing_source_is_reported_rather_than_claimed_as_success(self):
        home = self.sandbox()
        lonely = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, lonely)
        shutil.copy2(ROOT / "paw_cli.py", lonely / "paw_cli.py")
        module = self.load_cli(home, repo_dir=lonely)

        with mock.patch("builtins.print") as printed:
            self.assertFalse(module._copy_cache_component())

        self.assertFalse((home / ".config" / "paw" / "paw_cache.py").exists())
        self.assertIn("paw_cache.py not found", " ".join(str(c) for c in printed.call_args_list))

    def test_an_already_installed_component_does_not_excuse_a_missing_source(self):
        """A stale installed copy can predate the writers about to be installed."""
        home = self.sandbox()
        stale = home / ".config" / "paw" / "paw_cache.py"
        stale.write_text("# an older component\n")
        lonely = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, lonely)
        shutil.copy2(ROOT / "paw_cli.py", lonely / "paw_cli.py")
        module = self.load_cli(home, repo_dir=lonely)

        with mock.patch("builtins.print") as printed:
            self.assertFalse(module._copy_cache_component())

        self.assertIn("paw_cache.py not found", " ".join(str(c) for c in printed.call_args_list))
        self.assertEqual(stale.read_text(), "# an older component\n", "the stale copy was touched")

    def test_no_enable_path_claims_success_when_the_component_cannot_be_shipped(self):
        """A writer installed without its cleaner would silently never enforce the quota."""
        expectations = {
            "enable_tmux_paw": ("paw-tmux-paste.sh", "tmux paste script installed"),
            "enable_image_paste": ("paw.py", "image paste plugin installed"),
            "enable_tabby_paw": ("tabby-paw", "tabby-paw plugin installed"),
        }
        for feature, (artifact, success_line) in expectations.items():
            with self.subTest(feature=feature):
                home = self.sandbox()
                lonely = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, lonely)
                for name in ("paw_cli.py", "paw.py", "paw-tmux-paste.sh"):
                    shutil.copy2(ROOT / name, lonely / name)
                shutil.copytree(ROOT / "tabby-paw" / "src", lonely / "tabby-paw" / "src")
                # Everything but the cache component is present.
                module = self.load_cli(home, repo_dir=lonely)

                with mock.patch("builtins.print") as printed, \
                        mock.patch.object(module, "_iterm2_api_enabled", return_value=True), \
                        mock.patch.object(module, "_build_tabby_plugin", return_value=False):
                    getattr(module, feature)()

                output = " ".join(str(call) for call in printed.call_args_list)
                self.assertIn("paw_cache.py not found", output, feature)
                self.assertNotIn(success_line, output, f"{feature} claimed success without the cleaner")
                self.assertFalse((home / ".config" / "paw" / "paw_cache.py").exists(), feature)

    def test_install_sh_fails_loudly_when_a_required_file_is_absent(self):
        home = self.sandbox()
        lonely = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, lonely)
        for name in ("install.sh", "paw_cli.py", "paw_segmenter.py", "paw.zsh", "paw.py",
                     "paw-tmux-paste.sh"):
            shutil.copy2(ROOT / name, lonely / name)
        (home / ".config" / "paw" / "venv" / "bin").mkdir(parents=True)

        result = subprocess.run(
            ["bash", str(lonely / "install.sh")],
            env=sandbox_env(home),
            capture_output=True, text=True, timeout=300,
        )

        self.assertNotEqual(result.returncode, 0, "a missing required file must fail the install")
        self.assertIn("paw_cache.py", result.stderr)
        self.assertFalse((home / ".config" / "paw" / "paw_cache.py").exists())


class StatusVisibilityTests(SandboxTestCase):
    """QA16 -- one set of numbers, and a disabled cleanup is never invisible."""

    def status_text(self, home, repo_dir=ROOT):
        result = run_python(Path(repo_dir) / "paw_cli.py", "status", home=home)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_the_status_schema_lists_every_field_print_cache_reads(self):
        """A hand-kept schema drifts; this makes the drift fail rather than crash."""
        source = (ROOT / "paw_cli.py").read_text()
        tree = ast.parse(source)
        printer = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "print_cache"
        )
        read = set()
        for node in ast.walk(printer):
            if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) \
                    and node.value.id == "payload" and isinstance(node.slice, ast.Constant):
                read.add(node.slice.value)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr == "get" and isinstance(node.func.value, ast.Name) \
                    and node.func.value.id == "payload" and node.args:
                read.add(node.args[0].value)

        module = self.load_cli(self.sandbox())
        self.assertTrue(read, "no payload field reads were found")
        self.assertEqual(read - set(module.CACHE_STATUS_SCHEMA), set())

    def test_paw_status_reports_the_cache_components_own_numbers(self):
        home = self.sandbox()
        self.write_config(home)
        images = home / ".config" / "paw" / "images"
        for index in range(3):
            png(images / f"2026010{index + 1}_000000.png", b"x" * 100)
        (images / "notes.txt").write_text("unowned")
        # A skipped entry, so the denominator assertion below can tell the two spellings
        # apart: with skipped_entries == 0 it passes for owned+unowned as well.
        (images / "a-subdirectory").mkdir()

        payload = json.loads(
            run_python(CACHE_SCRIPT, "status", "--json", home=home).stdout
        )
        module = self.load_cli(home)
        text = self.status_text(home)

        self.assertIn(payload["cache_directory"], text)
        self.assertIn(module._human_bytes(payload["owned_bytes"]), text)
        self.assertIn(module._human_bytes(payload["total_bytes"]), text)
        self.assertIn(module._human_bytes(payload["max_cache_bytes"]), text)
        self.assertGreater(payload["skipped_entries"], 0, "the fixture must produce a skipped entry")
        self.assertIn(
            f"{payload['owned_files']} of "
            f"{payload['owned_files'] + payload['unowned_files'] + payload['skipped_entries']}",
            text,
        )
        self.assertNotIn(
            f"{payload['owned_files']} of {payload['owned_files'] + payload['unowned_files']} ",
            text,
        )
        self.assertIn("enabled", text)

    def test_a_custom_directory_is_shown_as_a_legitimate_disabled_reason(self):
        home = self.sandbox()
        (home / "Documents").mkdir()
        self.write_config(home, save_directory="~/Documents")

        text = self.status_text(home)

        self.assertIn("disabled", text)
        self.assertIn("cache root", text)
        self.assertNotIn("fix your config", text)

    def test_cleanup_disabled_by_config_is_shown_without_alarm(self):
        home = self.sandbox()
        self.write_config(home, cleanup_enabled=False)

        text = self.status_text(home)

        self.assertIn("disabled by config", text)
        self.assertNotIn("fix your config", text)

    def test_an_invalid_config_is_shown_as_a_config_error(self):
        home = self.sandbox()
        (home / ".config" / "paw" / "config.json").write_text("{not json}")

        text = self.status_text(home)

        self.assertIn("fix your config", text)

    def test_a_missing_or_broken_component_is_visible_rather_than_silent(self):
        # A partial payload is the realistic version-mismatch shape: it passes a
        # single-key probe and then blows up on the first field the printer reads.
        partial = "import json; print(json.dumps({'owned_bytes': 0}))\n"


        def payload_with(**overrides):
            fields = {
                "owned_bytes": 0, "total_bytes": 0, "owned_files": 0, "unowned_files": 0,
                "skipped_entries": 0, "max_cache_bytes": 1, "target_bytes": 1,
                "cache_directory": "/tmp", "cleanup_enabled": True, "over_limit": False,
                "disabled_reason": None,
            }
            fields.update(overrides)
            return f"import json; print(json.dumps({fields!r}))\n"

        cases = [
            ("missing", None),
            ("unreadable-output", "print('not json')\n"),
            ("unexpected-payload", "import json; print(json.dumps({'hello': 1}))\n"),
            ("partial-schema", partial),
            ("crashing", "raise SystemExit('boom')\n"),
            # Python's isinstance(True, int) is True, so a bool must be rejected explicitly
            # or `owned_bytes: true` prints as "1 B".
            ("bool-as-number", payload_with(owned_bytes=True)),
            ("string-as-number", payload_with(total_bytes="x")),
            ("number-as-directory", payload_with(cache_directory=123)),
            # "false" is truthy, so this would render as a green "enabled".
            ("string-as-cleanup-flag", payload_with(cleanup_enabled="false")),
            ("number-as-over-limit", payload_with(over_limit=1)),
            ("number-as-disabled-reason", payload_with(disabled_reason=7)),
        ]
        for label, source in cases:
            with self.subTest(case=label):
                home = self.sandbox()
                lonely = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, lonely)
                shutil.copy2(ROOT / "paw_cli.py", lonely / "paw_cli.py")
                if source is not None:
                    (lonely / "paw_cache.py").write_text(source)

                text = self.status_text(home, repo_dir=lonely)

                self.assertIn("Image cache", text)
                self.assertRegex(text, r"cache (component is not installed|status)")
                self.assertNotIn("Cleanup     ", text)


class RealCleanupTriggerTests(SandboxTestCase):
    """QA13 -- the image a writer just published survives the cleanup it triggers."""

    def over_limit_fixture(self, home, current):
        """An over-limit cache in which the just-published file sorts oldest.

        Deletion order is by filename, so putting this run's file first is what makes the
        exclude the only thing that can save it. A file that sorted newest would survive
        whether or not the exclude was honoured, and prove nothing.
        """
        images = home / ".config" / "paw" / "images"
        for index in range(1, 13):
            png(images / f"20260101_0000{index:02d}.png", b"x" * 8000)
        png(images / current, b"x" * 8000)
        (images / "keep-me.txt").write_text("unowned")
        png(images / "20260405_110005_30-50KB.png", b"x" * 8000)
        self.write_config(home, max_cache_bytes=40000)

    def exclude_file(self, home, name):
        path = home / "exclude"
        path.write_bytes(os.fsencode(name) + b"\0")
        return path

    def oracle_deletions(self, current):
        """What a single cleanup would delete, computed on an identical twin sandbox."""
        twin = self.sandbox()
        self.over_limit_fixture(twin, current)
        result = run_python(
            CACHE_SCRIPT, "clean", "--dry-run", "--exclude-file",
            str(self.exclude_file(twin, current)), home=twin,
        )
        self.assertIn(result.returncode, (0, 4), result.stderr)
        return {
            json.loads(line.split(" ", 2)[1])
            for line in result.stdout.splitlines()
            if line.startswith("DELETE ")
        }

    def surviving(self, home):
        return sorted(p.name for p in (home / ".config" / "paw" / "images").iterdir())

    def test_the_tmux_writer_protects_the_file_it_just_published(self):
        current = "20200101_000000.png"
        home = self.sandbox()
        self.over_limit_fixture(home, current)
        self.install_cache_component(home)
        before = self.surviving(home)

        result = subprocess.run(
            ["bash", "-c",
             f'PAW_TMUX_PASTE_SOURCE_ONLY=1 source "{TMUX_SCRIPT}"; trigger_cache_cleanup "{current}"'],
            env=sandbox_env(home),
            capture_output=True, text=True, timeout=300,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        after = self.surviving(home)
        self.assertIn(current, after)
        self.assertIn("keep-me.txt", after)
        self.assertIn("20260405_110005_30-50KB.png", after)
        self.assertEqual(set(before) - set(after), self.oracle_deletions(current))
        self.assertFalse(list(home.glob("**/paw-exclude*")), "an exclude file leaked")

    def test_the_iterm2_writer_protects_the_file_it_just_published(self):
        current = "20200101_000000.png"
        home = self.sandbox()
        self.over_limit_fixture(home, current)
        self.install_cache_component(home)
        before = self.surviving(home)

        driver = textwrap.dedent(
            """
            import importlib.util, sys, types
            sys.modules["iterm2"] = types.ModuleType("iterm2")
            spec = importlib.util.spec_from_file_location("paw_driver", sys.argv[1])
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            thread = module.trigger_cache_cleanup(sys.argv[2])
            assert thread is not None, "cleanup was not triggered"
            thread.join(60)
            assert not thread.is_alive(), "cleanup did not finish"
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", driver, str(ROOT / "paw.py"), current],
            env=sandbox_env(home),
            capture_output=True, text=True, timeout=300,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        after = self.surviving(home)
        self.assertIn(current, after)
        self.assertIn("keep-me.txt", after)
        self.assertEqual(set(before) - set(after), self.oracle_deletions(current))

    def test_a_cleanup_that_cannot_audit_leaves_the_cache_untouched(self):
        current = "20200101_000000.png"
        home = self.sandbox()
        self.over_limit_fixture(home, current)
        self.install_cache_component(home)
        # A directory where the audit log belongs makes the log unwritable.
        (home / ".config" / "paw" / "paw.log").mkdir()
        before = self.surviving(home)

        result = run_python(
            CACHE_SCRIPT, "clean", "--exclude-file", str(self.exclude_file(home, current)),
            home=home,
        )

        self.assertEqual(result.returncode, 6, result.stdout)
        self.assertEqual(self.surviving(home), before)


class ConcurrentWriterTests(SandboxTestCase):
    """QA14 -- two production writers triggering at once must not over-delete.

    The fixture is calibrated so a single cleanup reaches the water line without hitting
    the K15 per-run cap. That matters: with a cap-limited fixture two *serialised* runs
    each legitimately apply the cap, which would mask the behaviour under test.
    """

    def fixture(self, home, names, max_cache_bytes=10 ** 9):
        images = home / ".config" / "paw" / "images"
        for index in range(1, 21):
            png(images / f"20260101_0000{index:02d}.png", b"x" * 64)
        for name in names:
            png(images / name, b"x" * 64)
        (images / "keep-me.txt").write_text("unowned")
        self.write_config(home, max_cache_bytes=max_cache_bytes)

    def calibrated_limit(self, names):
        """A limit the cache exceeds by ~5%, so one run reaches target inside the cap."""
        twin = self.sandbox()
        self.fixture(twin, names)
        payload = json.loads(run_python(CACHE_SCRIPT, "status", "--json", home=twin).stdout)
        return payload["owned_bytes"] * 100 // 105

    def exclude_for(self, home, names):
        path = home / "exclude"
        path.write_bytes(b"".join(os.fsencode(name) + b"\0" for name in names))
        return path

    def single_plan(self, names, limit):
        twin = self.sandbox()
        self.fixture(twin, names, max_cache_bytes=limit)
        result = run_python(
            CACHE_SCRIPT, "clean", "--dry-run", "--exclude-file",
            str(self.exclude_for(twin, names)), home=twin,
        )
        self.assertEqual(result.returncode, 0, f"the fixture must not hit the per-run cap: {result.stdout}")
        names_to_delete = {
            json.loads(line.split(" ", 2)[1])
            for line in result.stdout.splitlines()
            if line.startswith("DELETE ")
        }
        # The component reports where one plan lands; anything below that is over-deletion.
        summary = next(line for line in result.stdout.splitlines() if line.startswith("plan: "))
        remaining = int(dict(part.split("=") for part in summary[len("plan: "):].split())["remaining"])
        return names_to_delete, remaining

    def test_two_real_writers_racing_delete_no_more_than_one_plan(self):
        # Realistic naming: a just-written file sorts newest. Each writer excludes only
        # its own basename, so a name that sorted oldest would let the other writer's
        # cleaner delete it -- see the concurrent-exclude entry in BACKLOG.md.
        tmux_name, iterm_name = "20270101_000000.png", "20270101_000001.png"
        names = [tmux_name, iterm_name]
        limit = self.calibrated_limit(names)
        plan, planned_remaining = self.single_plan(names, limit)
        self.assertGreater(len(plan), 0, "the fixture must actually be over the limit")
        self.assertLessEqual(planned_remaining, limit * 80 // 100, "one plan must reach the target")

        for round_number in range(CONCURRENCY_ROUNDS):
            with self.subTest(round=round_number):
                home = self.sandbox()
                self.fixture(home, names, max_cache_bytes=limit)
                self.install_cache_component(home)
                barrier = home / "barrier"
                barrier.write_text("held")
                # The lock file starts absent on every round, so the cold-start path is
                # exercised rather than assumed.
                self.assertFalse((home / ".config" / "paw" / "paw_cache.lock").exists())
                before = sorted(p.name for p in (home / ".config" / "paw" / "images").iterdir())

                children = [
                    self.spawn_tmux_writer(home, barrier, tmux_name),
                    self.spawn_iterm_writer(home, barrier, iterm_name),
                ]
                barrier.unlink()
                statuses = [child.wait(timeout=300) for child in children]

                self.assertEqual(statuses, [0, 0], "a writer failed outright")
                after = sorted(p.name for p in (home / ".config" / "paw" / "images").iterdir())
                self.assertIn(tmux_name, after)
                self.assertIn(iterm_name, after)
                self.assertIn("keep-me.txt", after)
                self.assertEqual(set(before) - set(after), plan, "deletions strayed from a single plan")
                remaining = json.loads(
                    run_python(CACHE_SCRIPT, "status", "--json", home=home).stdout
                )["owned_bytes"]
                self.assertEqual(remaining, planned_remaining, "the cache was driven past one plan")
                # Only meaningful because sandbox_env redirects TMPDIR into `home`.
                self.assertFalse(list(home.glob("**/paw-exclude*")), "an exclude file leaked")

    def spawn_tmux_writer(self, home, barrier, name):
        script = (
            f'while [ -e "{barrier}" ]; do sleep 0.005; done; '
            f'PAW_TMUX_PASTE_SOURCE_ONLY=1 source "{TMUX_SCRIPT}"; '
            f'trigger_cache_cleanup "{name}"'
        )
        return subprocess.Popen(
            ["bash", "-c", script],
            env=sandbox_env(home),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def spawn_iterm_writer(self, home, barrier, name):
        driver = textwrap.dedent(
            """
            import importlib.util, os, sys, time, types
            barrier = sys.argv[3]
            sys.modules["iterm2"] = types.ModuleType("iterm2")
            spec = importlib.util.spec_from_file_location("paw_driver", sys.argv[1])
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            while os.path.exists(barrier):
                time.sleep(0.005)
            thread = module.trigger_cache_cleanup(sys.argv[2])
            assert thread is not None
            thread.join(120)
            assert not thread.is_alive()
            """
        )
        return subprocess.Popen(
            [sys.executable, "-c", driver, str(ROOT / "paw.py"), name, str(barrier)],
            env=sandbox_env(home),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )


class RecentFileFloorTests(SandboxTestCase):
    """K19 -- the gap `--exclude-file` structurally cannot close.

    Each writer names only its own file in the exclude, so writer A's cleanup was free to
    delete the image writer B published a moment earlier. The trigger needs three things
    at once (over limit, near-simultaneous pastes, and the new names not sorting last --
    a rolled-back clock or a non-monotonic filename_format), which is exactly what K11
    was written to survive.
    """

    def over_limit_fixture(self, home, max_cache_bytes=40000):
        images = home / ".config" / "paw" / "images"
        for index in range(1, 13):
            png(images / f"20260101_0000{index:02d}.png", b"x" * 8000)
        self.write_config(home, max_cache_bytes=max_cache_bytes)
        return images

    def clean(self, home, exclude=()):
        arguments = ["clean"]
        if exclude:
            path = home / "exclude"
            path.write_bytes(b"".join(os.fsencode(name) + b"\0" for name in exclude))
            arguments += ["--exclude-file", str(path)]
        return run_python(CACHE_SCRIPT, *arguments, home=home)

    def test_another_writers_fresh_image_survives_a_cleanup_it_did_not_trigger(self):
        """The reproduction, at the level the defect lives on.

        Both new names sort oldest, so filename order offers no protection and the
        exclude only covers one of them. Without the age floor the other one is deleted.
        """
        home = self.sandbox()
        images = self.over_limit_fixture(home)
        mine, theirs = "20200101_000000.png", "20200101_000001.png"
        png(images / mine, b"x" * 8000, age_seconds=0)
        png(images / theirs, b"x" * 8000, age_seconds=0)

        result = self.clean(home, exclude=[mine])

        self.assertIn(result.returncode, (0, 4), result.stderr)
        self.assertTrue((images / mine).exists(), "the excluded file was deleted")
        self.assertTrue(
            (images / theirs).exists(),
            "a fresh image from another writer was deleted by this cleanup",
        )
        self.assertIn(f"SKIP {json.dumps(theirs)} too-recent", result.stdout)
        # The point of the fixture: the run really did delete, so survival means
        # something. An empty plan would make the assertions above vacuous.
        self.assertIn("DELETED ", result.stdout)

    def test_the_floor_does_not_stop_an_aged_cache_from_being_reclaimed(self):
        """Protection has to be bounded, or the quota stops working entirely."""
        home = self.sandbox()
        images = self.over_limit_fixture(home)
        before = len(list(images.iterdir()))

        result = self.clean(home)

        self.assertIn(result.returncode, (0, 4), result.stderr)
        self.assertLess(len(list(images.iterdir())), before)

    def test_a_cache_of_only_fresh_files_reports_the_excess_instead_of_deleting(self):
        home = self.sandbox()
        images = home / ".config" / "paw" / "images"
        for index in range(1, 13):
            png(images / f"20260101_0000{index:02d}.png", b"x" * 8000, age_seconds=0)
        self.write_config(home, max_cache_bytes=40000)
        before = sorted(p.name for p in images.iterdir())

        result = self.clean(home)

        self.assertEqual(result.returncode, 4, result.stdout)
        self.assertEqual(sorted(p.name for p in images.iterdir()), before)
        self.assertIn("remaining owned cache bytes above target", result.stderr)

    def test_a_file_stamped_in_the_future_is_protected_not_deleted_first(self):
        """A rolled-back clock makes the newest file look oldest; K11's original case."""
        home = self.sandbox()
        images = self.over_limit_fixture(home)
        rolled_back = images / "20200101_000000.png"
        png(rolled_back, b"x" * 8000, age_seconds=-3600)

        result = self.clean(home)

        self.assertIn(result.returncode, (0, 4), result.stderr)
        self.assertTrue(rolled_back.exists(), "a future-stamped file was treated as old")

    def test_fresh_files_still_count_against_the_quota(self):
        """Protected from deletion is not the same as invisible to the accounting.

        Dropping them out of owned_bytes would make `paw status` under-report and let the
        cache sit over its limit while claiming it is not.
        """
        home = self.sandbox()
        images = self.over_limit_fixture(home)
        fresh = images / "20990101_000000.png"
        png(fresh, b"x" * 8000, age_seconds=0)

        payload = json.loads(run_python(CACHE_SCRIPT, "status", "--json", home=home).stdout)

        self.assertEqual(payload["owned_files"], 13)
        self.assertTrue(payload["over_limit"])


# Files that are allowed to delete, and the exact call sites they may use. Anything else
# in a non-Python writer is a boundary violation, whether or not it happens to be safe:
# this gate is the only automated enforcement of the user's first non-negotiable
# constraint, so it has to fail closed rather than enumerate today's known-bad spellings.
NON_PYTHON_WRITERS = (
    "paw-tmux-paste.sh",
    "tabby-paw/src/pawCache.ts",
    "tabby-paw/src/terminalDecorator.ts",
    "tabby-paw/src/configProvider.ts",
    "tabby-paw/src/hotkeyProvider.ts",
    "tabby-paw/src/index.ts",
)

# Primitives that can remove or enumerate more than one named file, per language.
# `force:` suppresses "this was not what I thought it was" errors, which is exactly the
# signal that must not be suppressed near a delete.
FORBIDDEN_BY_SUFFIX = {
    ".ts": (
        "rmSync", "rmdirSync", "readdirSync", "readdir(", "fs.rm(", "fs.rmdir(",
        "fs.unlink(", "rimraf", "force:", "force =",
        # Banning the fs primitives pushes the next author toward shelling out, and this
        # module already imports child_process, so that exit has to be closed too.
        "execSync", "execFileSync", "'rm'", '"rm"', "rm -r", "rm -f", "'unlink'",
    ),
    ".sh": (
        "rm -r", "rm -R", "rm -fr", "rm -rf", "rm -Rf", "xargs rm", "find ",
        "rm -f *", "rm *",
        # The same reasoning in the other direction: bash can delete through Python.
        "os.unlink", "os.remove", "shutil.rmtree", "os.rmdir", ".unlink(",
        "import glob", "glob.glob", "glob(",
    ),
}

# The narrow deletes that are allowed, and nothing else. A new call site must be added
# here deliberately, which is the point.
ALLOWED_TS_UNLINK = re.compile(r"fs\.unlinkSync\((target)\)")
ALLOWED_SHELL_RM = re.compile(r'^\s*rm -f -- "\$[A-Za-z_][A-Za-z0-9_]*"\s*$')


def strip_comments(source, name):
    """Judge code, not prose. A comment explaining a rule must not trip the rule."""
    lines = []
    for line in source.splitlines():
        stripped = line.strip()
        if name.endswith(".sh") and stripped.startswith("#"):
            continue
        if name.endswith(".ts") and (stripped.startswith("//") or stripped.startswith("*")
                                     or stripped.startswith("/*")):
            continue
        lines.append(line)
    return "\n".join(lines)


class PublishedFileModeTests(SandboxTestCase):
    """README documents 0600 for the cache; every writer has to actually produce it.

    Both cases drive the production writer end to end. The point is not that a temp file
    happens to be 0600 -- it is that whatever the external tool does to the file, the
    published result is private.
    """

    # The tmux end is covered by the shell suite's `published image is private to the
    # user`, which drives the production main() rather than re-running its steps here.

    def test_the_iterm2_writer_publishes_a_private_file(self):
        home = self.sandbox()
        self.write_config(home)
        images = home / ".config" / "paw" / "images"
        driver = textwrap.dedent(
            """
            import importlib.util, sys, types
            from pathlib import Path
            from unittest import mock
            sys.modules["iterm2"] = types.ModuleType("iterm2")
            spec = importlib.util.spec_from_file_location("paw_mode", sys.argv[1])
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            def run(command, **kwargs):
                # fromhex, not an escaped byte literal: a carriage-return escape inside
                # this driver string would become a real newline and break the dedent.
                Path(command[1]).write_bytes(bytes.fromhex("89504e470d0a1a0a"))
                return types.SimpleNamespace(returncode=0, stdout="")

            patched_run = mock.patch.object(module.subprocess, "run", side_effect=run)
            patched_clock = mock.patch.object(module, "datetime")
            with patched_run:
                with patched_clock as now:
                    now.now.return_value.strftime.return_value = "20260101_000000"
                    saved = module.save_clipboard_image(
                        {"paste_image": {"save_directory": sys.argv[2]}}
                    )
            assert saved, "the writer did not publish"
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", driver, str(ROOT / "paw.py"), str(images)],
            env=sandbox_env(home), capture_output=True, text=True, timeout=300,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((images / "20260101_000000.png").stat().st_mode & 0o777, 0o600)

    @unittest.skipUnless(shutil.which("sips"), "sips is only available on macOS")
    def test_the_iterm2_tiff_fallback_publishes_a_private_file(self):
        """The TIFF branch runs sips, which rebuilds its target with the default mode.

        Reachable whenever the clipboard carries only a TIFF flavour, or pngpaste is not
        installed -- so it cannot be left to inherit whatever sips produces.
        """
        home = self.sandbox()
        self.write_config(home)
        images = home / ".config" / "paw" / "images"
        driver = textwrap.dedent(
            """
            import importlib.util, subprocess, sys, types
            from pathlib import Path
            from unittest import mock
            sys.modules["iterm2"] = types.ModuleType("iterm2")
            spec = importlib.util.spec_from_file_location("paw_tiff", sys.argv[1])
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            real_run = module.subprocess.run

            def run(command, **kwargs):
                if command[0] == "pngpaste":
                    # The clipboard carries no PNG flavour.
                    return types.SimpleNamespace(returncode=1, stdout="")
                if command[0] == "osascript":
                    # Stand in for the clipboard write; sips itself is left real.
                    target = command[2].split('POSIX file "')[1].split('"')[0]
                    Path(target).write_bytes(bytes.fromhex(sys.argv[3]))
                    return types.SimpleNamespace(returncode=0, stdout="ok")
                return real_run(command, **kwargs)

            patched_run = mock.patch.object(module.subprocess, "run", side_effect=run)
            patched_clock = mock.patch.object(module, "datetime")
            with patched_run:
                with patched_clock as now:
                    now.now.return_value.strftime.return_value = "20260101_000000"
                    saved = module.save_clipboard_image(
                        {"paste_image": {"save_directory": sys.argv[2]}}
                    )
            assert saved, "the TIFF fallback did not publish"
            """
        )
        tiff = self.minimal_tiff()
        result = subprocess.run(
            [sys.executable, "-c", driver, str(ROOT / "paw.py"), str(images), tiff.hex()],
            env=sandbox_env(home), capture_output=True, text=True, timeout=300,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        published = images / "20260101_000000.png"
        self.assertTrue(published.is_file())
        self.assertEqual(published.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(images.glob(".paw-tmp-*")), [])

    @staticmethod
    def minimal_tiff():
        """A 1x1 greyscale TIFF, small enough to inline and real enough for sips."""
        import struct

        entries = [
            (256, 3, 1, 1),        # ImageWidth
            (257, 3, 1, 1),        # ImageLength
            (258, 3, 1, 8),        # BitsPerSample
            (259, 3, 1, 1),        # Compression = none
            (262, 3, 1, 1),        # PhotometricInterpretation = black is zero
            (273, 4, 1, 8),        # StripOffsets -> the pixel byte at offset 8
            (277, 3, 1, 1),        # SamplesPerPixel
            (278, 4, 1, 1),        # RowsPerStrip
            (279, 4, 1, 1),        # StripByteCounts
        ]
        header = struct.pack("<2sHI", b"II", 42, 9)
        pixel = b"\x7f"
        directory = struct.pack("<H", len(entries))
        for tag, kind, count, value in entries:
            directory += struct.pack("<HHI", tag, kind, count)
            directory += struct.pack("<H2x", value) if kind == 3 else struct.pack("<I", value)
        directory += struct.pack("<I", 0)
        return header + pixel + directory


class BoundaryStaticTests(unittest.TestCase):
    """The rm contract: quota-driven bulk deletion exists only in paw_cache.py."""

    def sources(self):
        return {name: strip_comments((ROOT / name).read_text(), name) for name in NON_PYTHON_WRITERS}

    def test_no_non_python_writer_can_delete_more_than_one_named_file(self):
        for name, source in self.sources().items():
            with self.subTest(source=name):
                for pattern in FORBIDDEN_BY_SUFFIX[Path(name).suffix]:
                    self.assertNotIn(pattern, source, f"{name} must not use {pattern!r}")
                for line in source.splitlines():
                    if "recursive" in line:
                        # Creating directories is fine; recursing while deleting is not.
                        self.assertIn("mkdirSync", line, f"{name}: {line.strip()!r}")

    def test_every_delete_call_site_is_an_allowlisted_narrow_form(self):
        sources = self.sources()

        unlinks = re.findall(r"fs\.unlinkSync\([^)]*\)", sources["tabby-paw/src/pawCache.ts"])
        self.assertEqual(len(unlinks), 1, f"unexpected unlinkSync call sites: {unlinks}")
        for call in unlinks:
            self.assertRegex(call, ALLOWED_TS_UNLINK, "unlinkSync must delete one named target")
        for name, source in sources.items():
            if name.endswith(".ts") and name != "tabby-paw/src/pawCache.ts":
                self.assertNotIn("unlinkSync", source, f"{name} must not delete")

        shell_rm = [
            line for line in sources["paw-tmux-paste.sh"].splitlines()
            if re.search(r"(^|\s)rm\s", line)
        ]
        self.assertEqual(len(shell_rm), 3, f"unexpected rm call sites: {shell_rm}")
        for line in shell_rm:
            self.assertRegex(line, ALLOWED_SHELL_RM, "rm must target one quoted variable")

    def test_every_delete_target_can_only_have_come_from_an_exclusive_create(self):
        """Ownership, not just spelling.

        A gate that only checks `fs.unlinkSync(target)` cannot see a delete of a path this
        run did not create -- exactly the EEXIST defect round 2 found.

        This does NOT prove ownership in general: that needs data-flow analysis. What it
        pins is narrower and stated honestly -- files can only be created by an exclusive
        `wx` open, writes can only go through the handle that open returned, and the
        delete helper may only be called with one of three named variables, each of which
        must be assigned from `writeOwnedFile()`. A new delete target has to be added to
        the list deliberately, which is the property worth having.
        """
        source = self.sources()["tabby-paw/src/pawCache.ts"]

        # 1. Files are only ever created exclusively, so a successful create proves the
        #    name was not somebody else's.
        opens = re.findall(r"fs\.openSync\([^)]*\)", source)
        self.assertEqual(len(opens), 1, f"unexpected openSync call sites: {opens}")
        self.assertIn("'wx'", opens[0])

        # 2. Nothing writes to a path; writes go to the handle that open returned. The
        #    argument must be a bare identifier, so a template literal cannot slip past.
        writes = re.findall(r"fs\.writeFileSync\(([^,]*),", source)
        self.assertTrue(writes)
        for call in writes:
            self.assertEqual(call.strip(), "handle", "writeFileSync must take the opened handle")

        # 3. The delete helper is only ever called with a name on this list. A function
        #    that forwards an arbitrary argument to it would need a new entry here.
        allowed = {"candidate", "excludeFile", "staged"}
        targets = re.findall(r"removeTransactionFile\(([^,]*),", source)
        self.assertTrue(targets)
        for target in targets:
            with self.subTest(target=target):
                name = target.strip()
                self.assertIn(name, allowed, f"{name} is not an allowlisted delete target")
                if name == "candidate":
                    # The one inside writeOwnedFile, reached only after the wx open.
                    self.assertIn("const candidate = path.join(", source)
                else:
                    self.assertIn(
                        f"const {name} = writeOwnedFile(",
                        source,
                        f"{name} is deleted but is not assigned from writeOwnedFile",
                    )

    def test_no_writer_offers_a_way_to_move_the_cache_root(self):
        for name, source in self.sources().items():
            with self.subTest(source=name):
                for pattern in ("--root", "PAW_CACHE_ROOT", "--cache-dir", "--images-dir"):
                    self.assertNotIn(pattern, source, f"{name} must not override the cache root")

    def test_writers_decide_on_allowed_rather_than_on_a_non_zero_exit_code(self):
        for name, source in self.sources().items():
            with self.subTest(source=name):
                if "check-quota" not in source and "quota_result" not in source:
                    continue
                self.assertIn("allowed", source)
        cache_source = (ROOT / "paw_cache.py").read_text()
        self.assertNotIn("--root", cache_source)
        self.assertNotIn("os.environ", cache_source)


class SharedDefaultTests(unittest.TestCase):
    """The writers short-circuit below their own copy of the limit.

    That shortcut is only sound while their default equals the component's: a writer with
    a larger default would skip the call for a file the component would have refused.
    """

    def test_every_writer_defaults_to_the_components_limit(self):
        expected = DEFAULT_LIMIT

        shell = (ROOT / "paw-tmux-paste.sh").read_text()
        self.assertIn(f"DEFAULT_MAX_CACHE_BYTES={expected}", shell)
        # The shell fallback constant is not the value the parser actually uses: the
        # embedded Python carries its own literal, and that is the fifth copy.
        self.assertIn(f'config.get("max_cache_bytes", {expected})', shell)

        iterm = (ROOT / "paw.py").read_text()
        self.assertIn("DEFAULT_MAX_CACHE_BYTES = 1024 * 1024 * 1024", iterm)
        self.assertEqual(1024 * 1024 * 1024, expected)

        tabby = (ROOT / "tabby-paw" / "src" / "pawCache.ts").read_text()
        self.assertIn(f"DEFAULT_MAX_CACHE_BYTES = {expected}", tabby)

    def test_the_tabby_default_filename_stays_distinct_and_owned(self):
        """A shared default name would let two writers collide on the same second."""
        tabby = (ROOT / "tabby-paw" / "src" / "pawCache.ts").read_text()
        self.assertIn("DEFAULT_FILENAME_FORMAT = 'clipboard_%Y%m%d_%H%M%S'", tabby)
        # ... and paw_cache.py must still recognise it, or Tabby's images become orphans.
        spec = importlib.util.spec_from_file_location("paw_cache_patterns", CACHE_SCRIPT)
        cache = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cache)
        self.assertTrue(
            any(p.fullmatch("clipboard_20260102_030405.png") for p in cache.BUILTIN_PATTERNS)
        )


# The config shapes a hand-edited config.json can realistically take.
CONFIG_FORMS = (
    ("absent", None),
    ("empty-section", '{"paste_image": {}}'),
    ("explicit-default", '{"paste_image": {"max_cache_bytes": 1073741824}}'),
    ("small-limit", '{"paste_image": {"max_cache_bytes": 1000}}'),
    ("limit-of-one", '{"paste_image": {"max_cache_bytes": 1}}'),
    ("limit-as-string", '{"paste_image": {"max_cache_bytes": "1000"}}'),
    ("limit-zero", '{"paste_image": {"max_cache_bytes": 0}}'),
    ("limit-negative", '{"paste_image": {"max_cache_bytes": -1}}'),
    ("limit-true", '{"paste_image": {"max_cache_bytes": true}}'),
    ("cleanup-disabled", '{"paste_image": {"max_cache_bytes": 1000, "cleanup_enabled": false}}'),
    ("cleanup-not-bool", '{"paste_image": {"max_cache_bytes": 1000, "cleanup_enabled": "no"}}'),
    ("custom-directory", '{"paste_image": {"max_cache_bytes": 1000, "save_directory": "~/Documents"}}'),
    ("section-not-object", '{"paste_image": []}'),
    ("broken-json", "{not json}"),
    # Not a curiosity: any config whose values cannot be handed back intact makes the
    # tmux parser emit a partial record, and the writer then has to decide what an
    # incomplete answer means. A lone surrogate is simply the shortest way to produce one.
    ("unencodable-string", '{"paste_image": {"max_cache_bytes": 1000, "filename_format": "\\ud800"}}'),
    ("unencodable-directory", '{"paste_image": {"max_cache_bytes": 1000, "save_directory": "\\udfff"}}'),
)

# Sizes that straddle every limit above. fast keeps the pairs that actually cross a
# boundary; full adds the interior points.
def _component_default_limit():
    spec = importlib.util.spec_from_file_location("paw_cache_default_limit", CACHE_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.DEFAULT_MAX_CACHE_BYTES


# Derived, not hardcoded: the sizes have to keep straddling the default limit even if the
# default changes, or a writer whose copy of it drifted would slip past.
DEFAULT_LIMIT = _component_default_limit()
PROBE_SIZES = (
    (0, 1, 2, 999, 1000, 1001, DEFAULT_LIMIT, DEFAULT_LIMIT + 1) if FULL_TIER
    else (0, 1000, 1001, DEFAULT_LIMIT + 1)
)


class WriterQuotaShortcutTests(SandboxTestCase):
    """The invariant the round-1 shortcut rests on.

    A writer may skip `check-quota` when the size is at or below the limit it read for
    itself. That is only sound while no writer is ever more permissive than the component:
    a writer with a larger effective limit would skip the one call that can produce a
    refusal, turning the sole rejection mechanism into a fail-open path.

    So the oracle is not "the two agree" -- it is the one-directional
    `writer allows => component allows`. Source-string comparison of the defaults cannot
    establish this; only running both parsers over the same config can.
    """

    def component_allows(self, home, size):
        result = run_python(CACHE_SCRIPT, "check-quota", "--size", str(size), "--json", home=home)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["allowed"], result.returncode != 5, "K17 rc/allowed disagreement")
        return payload["allowed"]

    def tmux_allows(self, home, size):
        script = (
            f'PAW_TMUX_PASTE_SOURCE_ONLY=1 source "{TMUX_SCRIPT}"; '
            f'if cache_allows_save {size}; then echo ALLOW; else echo REFUSE; fi'
        )
        result = subprocess.run(
            ["bash", "-c", script], env=sandbox_env(home),
            capture_output=True, text=True, timeout=300,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip().splitlines()[-1] == "ALLOW"

    def iterm_allows(self, home, size):
        driver = textwrap.dedent(
            """
            import importlib.util, sys, types
            from pathlib import Path
            sys.modules["iterm2"] = types.ModuleType("iterm2")
            spec = importlib.util.spec_from_file_location("paw_quota", sys.argv[1])
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            sample = Path(sys.argv[2])
            sample.write_bytes(b"x" * int(sys.argv[3]))
            settings = module.paste_image_settings(module.load_config())
            print("ALLOW" if module.staged_image_is_allowed(str(sample), settings) else "REFUSE")
            """
        )
        sample = home / "probe.bin"
        result = subprocess.run(
            [sys.executable, "-c", driver, str(ROOT / "paw.py"), str(sample), str(size)],
            env=sandbox_env(home), capture_output=True, text=True, timeout=300,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip().splitlines()[-1] == "ALLOW"

    def test_no_writer_is_ever_more_permissive_than_the_component(self):
        for label, document in CONFIG_FORMS:
            for size in PROBE_SIZES:
                with self.subTest(config=label, size=size):
                    home = self.sandbox()
                    (home / "Documents").mkdir(exist_ok=True)
                    self.install_cache_component(home)
                    config_path = home / ".config" / "paw" / "config.json"
                    if document is None:
                        config_path.unlink(missing_ok=True)
                    else:
                        config_path.write_text(document)

                    component = self.component_allows(home, size)
                    for writer, allows in (
                        ("tmux", self.tmux_allows(home, size)),
                        ("iterm2", self.iterm_allows(home, size)),
                    ):
                        if allows and not component:
                            self.fail(
                                f"{writer} allowed {size} bytes under config {label!r} "
                                f"while the component refuses it"
                            )

    def test_a_partial_config_read_clears_the_limit_instead_of_defaulting_it(self):
        """The mechanism behind the `unencodable-*` rows above, stated directly.

        The shortcut is sound only while an unknown limit means "ask". Leaving the 1 GiB
        default in place after a failed read turns "I could not learn the limit" into
        "there is no limit worth asking about", which is the one reading that skips the
        component's only refusal.
        """
        home = self.sandbox()
        (home / ".config" / "paw" / "config.json").write_text(
            '{"paste_image": {"max_cache_bytes": 1000, "filename_format": "\\ud800"}}'
        )
        script = (
            f'PAW_TMUX_PASTE_SOURCE_ONLY=1 source "{TMUX_SCRIPT}"; '
            f'echo "QUOTA_MAX=[$QUOTA_MAX] CONFIG_READ_VALID=[$CONFIG_READ_VALID]"'
        )

        result = subprocess.run(
            ["bash", "-c", script], env=sandbox_env(home),
            capture_output=True, text=True, timeout=300,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("QUOTA_MAX=[]", result.stdout)
        self.assertIn("CONFIG_READ_VALID=[0]", result.stdout)
        log = (home / ".config" / "paw" / "paw.log").read_text()
        self.assertIn("Could not read config safely", log)


class ReadmeContractTests(unittest.TestCase):
    """QA18 -- the user-visible contract, including what auto cleanup changes."""

    def test_readme_documents_the_cache_contract(self):
        readme = (ROOT / "README.md").read_text()
        for fragment in (
            "max_cache_bytes",
            "1073741824",
            "cleanup_enabled",
            "80%",
            "paw cache status",
            "paw cache clean --dry-run",
            "paw_cache.py",
            "paw_cache.lock",
            "0600",
        ):
            self.assertIn(fragment, readme, fragment)
        self.assertIn("会随着自动清理而失效", readme)
        self.assertIn("不是删除你的原始图片", readme)
        # K11 as implemented: the exclude covers the cleanup this writer triggered, and
        # the age floor covers the ones other writers trigger. Round 1 could only promise
        # the first, which is why the wording had been narrowed; K19 is what makes the
        # plain promise true again, so the README states it plainly and says what it costs.
        self.assertIn("刚粘贴的图片不会被删", readme)
        self.assertIn("60 秒", readme)
        self.assertIn("短时间略微超过上限", readme)
        # An oversized paste is silent on the terminal; the user has to be told.
        self.assertIn("终端上不会出现任何内容", readme)
        # The file-mode contract has three facts, and this asserts the facts rather than
        # one sentence carrying them: rewording the paragraph is allowed, dropping a fact
        # is not. (An exact-sentence assertion turned a pure rewrite into a red test.)
        self.assertIn("0600", readme)
        self.assertIn("0644", readme)
        self.assertIn("新写入", readme)
        self.assertRegex(
            readme,
            r"不会自动(改动|修改)[^。\n]{0,20}(已有|存量|历史)",
            "README must say Paw never rewrites the permissions of files it finds",
        )
        # And nothing in the tree may chmod the user's existing files.
        for name in ("paw.py", "paw_cli.py", "paw_cache.py", "paw-tmux-paste.sh", "install.sh"):
            source = (ROOT / name).read_text()
            self.assertNotIn("images/*", source, f"{name} must not touch existing images")
            self.assertNotIn("chmod -R", source, f"{name} must not bulk-chmod")


if __name__ == "__main__":
    unittest.main()
