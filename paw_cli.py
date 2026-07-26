#!/usr/bin/env python3
"""
Paw CLI - Terminal Text Enhancement Manager
Usage: paw [status|diagnose|daemon start|stop|restart|cache status|cache clean --dry-run]
"""

import json
import os
import sys
import shutil
import signal
import socket
import platform
import subprocess
import plistlib
import stat
import tempfile
import time
from pathlib import Path

VERSION = "0.1.0"
HOME = Path.home()
CONFIG_DIR = HOME / ".config" / "paw"
VENV_DIR = CONFIG_DIR / "venv"
VENV_PYTHON = VENV_DIR / "bin" / "python3"
SEGMENTER_PATH = CONFIG_DIR / "paw_segmenter.py"
ZSH_WIDGET_PATH = CONFIG_DIR / "paw.zsh"
PID_FILE = CONFIG_DIR / "paw.pid"
SOCK_FILE = CONFIG_DIR / "paw.sock"
ZSHRC = HOME / ".zshrc"
ITERM2_PLIST = HOME / "Library" / "Preferences" / "com.googlecode.iterm2.plist"
ITERM2_SCRIPTS = HOME / "Library" / "Application Support" / "iTerm2" / "Scripts"
ITERM2_AUTOLAUNCH = ITERM2_SCRIPTS / "AutoLaunch"
TABBY_PLUGINS = HOME / "Library" / "Application Support" / "tabby" / "plugins"
TABBY_PAW_PLUGIN = TABBY_PLUGINS / "node_modules" / "tabby-paw"
TMUX_CONF = HOME / ".tmux.conf"
TMUX_PASTE_SCRIPT = CONFIG_DIR / "paw-tmux-paste.sh"
CACHE_SCRIPT_PATH = CONFIG_DIR / "paw_cache.py"
# Source repo (where this script lives)
REPO_DIR = Path(__file__).resolve().parent

# ── Terminal colors ─────────────────────────────────────────────────

GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
DIM = "\033[2m"
BOLD = "\033[1m"
RESET = "\033[0m"

def ok(s): return f"{GREEN}✓{RESET} {s}"
def fail(s): return f"{RED}✗{RESET} {s}"
def warn(s): return f"{YELLOW}!{RESET} {s}"
def dim(s): return f"{DIM}{s}{RESET}"
def bold(s): return f"{BOLD}{s}{RESET}"

# ── Environment detection ──────────────────────────────────────────

def detect_env():
    env = {}
    env["os"] = f"{platform.system()} {platform.mac_ver()[0] or platform.release()}"
    env["shell"] = os.environ.get("SHELL", "unknown")
    shell_name = Path(env["shell"]).name
    env["shell_name"] = shell_name
    if shell_name == "zsh":
        r = subprocess.run(["zsh", "--version"], capture_output=True, text=True, timeout=5)
        env["shell_version"] = r.stdout.strip().split("\n")[0] if r.returncode == 0 else "?"
    else:
        env["shell_version"] = shell_name
    env["python"] = f"{platform.python_version()} ({sys.executable})"
    env["terminal"] = os.environ.get("TERM_PROGRAM", "unknown")
    env["terminal_version"] = os.environ.get("TERM_PROGRAM_VERSION", "")
    env["has_iterm2"] = Path("/Applications/iTerm.app").is_dir()
    env["has_tabby"] = Path("/Applications/Tabby.app").is_dir()
    env["has_tmux"] = shutil.which("tmux") is not None
    env["has_nc"] = shutil.which("nc") is not None
    env["has_pngpaste"] = shutil.which("pngpaste") is not None
    return env

# ── Feature status checks ──────────────────────────────────────────

class Feature:
    def __init__(self, key, name, check_fn, enable_fn, disable_fn, requires_terminal=None):
        self.key = key
        self.name = name
        self._check = check_fn
        self._enable = enable_fn
        self._disable = disable_fn
        self.requires_terminal = requires_terminal

    def check(self):
        """Returns (enabled: bool, detail: str)"""
        return self._check()

    def enable(self):
        return self._enable()

    def disable(self):
        return self._disable()

    def available(self, env):
        if self.requires_terminal and not env.get(f"has_{self.requires_terminal}"):
            return False
        if self.key in ("word_jump", "word_delete") and env.get("shell_name") != "zsh":
            return False
        return True


# ── Check functions ─────────────────────────────────────────────────

def _daemon_pid():
    if PID_FILE.exists():
        try:
            pid = int(PID_FILE.read_text().strip())
            os.kill(pid, 0)
            return pid
        except (ProcessLookupError, ValueError, PermissionError):
            pass
    return None

def _daemon_responsive():
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2)
        s.connect(str(SOCK_FILE))
        s.sendall(b"hello\t0\tnext_word\n")
        r = s.recv(1024).decode().strip()
        s.close()
        return r.isdigit()
    except Exception:
        return False

def _zshrc_has_paw():
    if ZSHRC.exists():
        return "paw.zsh" in ZSHRC.read_text()
    return False

def _jieba_importable():
    if not VENV_PYTHON.exists():
        return False
    r = subprocess.run(
        [str(VENV_PYTHON), "-c", "import jieba"],
        capture_output=True, timeout=10,
    )
    return r.returncode == 0

def check_word_jump():
    if not _zshrc_has_paw():
        return False, "not in .zshrc"
    if not ZSH_WIDGET_PATH.exists():
        return False, "paw.zsh missing"
    pid = _daemon_pid()
    if pid:
        return True, f"daemon running (pid {pid})"
    return True, dim("daemon not running")

def check_word_delete():
    # Shares infrastructure with word_jump
    if not _zshrc_has_paw():
        return False, "not in .zshrc"
    if not ZSH_WIDGET_PATH.exists():
        return False, "paw.zsh missing"
    return True, ""

def check_image_paste():
    plugin_exists = (ITERM2_SCRIPTS / "paw.py").exists()
    autolaunch = (ITERM2_AUTOLAUNCH / "paw.py").exists() or (ITERM2_AUTOLAUNCH / "paw.py").is_symlink()
    api_enabled = _iterm2_api_enabled()
    if not api_enabled:
        if plugin_exists:
            return True, warn("Python API not enabled")
        return False, "Python API not enabled"
    if not plugin_exists:
        return False, "plugin not installed"
    if not autolaunch:
        return True, warn("AutoLaunch not configured")
    # Check if process running
    r = subprocess.run(["pgrep", "-f", "paw.py.*iterm2"], capture_output=True, text=True)
    if r.returncode == 0:
        return True, "running"
    return True, dim("not running (restart iTerm2)")

def check_cmd_z():
    try:
        with open(ITERM2_PLIST, "rb") as f:
            data = plistlib.load(f)
        bookmarks = data.get("New Bookmarks", [])
        total = len(bookmarks)
        mapped = sum(1 for b in bookmarks if "0x7a-0x100000-0x6" in b.get("Keyboard Map", {}))
        if mapped == total:
            return True, f"{mapped}/{total} profiles"
        if mapped > 0:
            return True, warn(f"{mapped}/{total} profiles")
        return False, f"0/{total} profiles"
    except Exception:
        return False, "cannot read plist"

def _iterm2_api_enabled():
    r = subprocess.run(
        ["defaults", "read", "com.googlecode.iterm2", "EnableAPIServer"],
        capture_output=True, text=True,
    )
    return r.stdout.strip() == "1"


def _prune_paw_backups(logical_path):
    prefix = f"{logical_path.name}.paw-backup-"
    backups = []
    try:
        entries = logical_path.parent.iterdir()
    except FileNotFoundError:
        return
    for entry in entries:
        if not entry.name.startswith(prefix):
            continue
        try:
            if stat.S_ISREG(entry.lstat().st_mode):
                backups.append(entry)
        except FileNotFoundError:
            continue
    for backup in sorted(backups, key=lambda item: item.name)[:-3]:
        try:
            backup.unlink()
        except FileNotFoundError:
            continue


def _create_paw_backup(logical_path, content, mode=None):
    timestamp = time.time_ns()
    while True:
        backup = logical_path.parent / f"{logical_path.name}.paw-backup-{timestamp}"
        try:
            with open(backup, "xb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            if mode is not None:
                os.chmod(backup, stat.S_IMODE(mode))
            return backup
        except FileExistsError:
            timestamp += 1


def _backup_and_atomic_replace(logical_path, content, validator=None):
    """Replace the symlink target atomically after preserving a logical-path backup."""
    logical_path = Path(logical_path)
    real_target = Path(os.path.realpath(logical_path))
    original_stat = None
    original_content = None
    if real_target.exists():
        original_stat = real_target.stat()
        original_content = real_target.read_bytes()
        _create_paw_backup(logical_path, original_content, original_stat.st_mode)

    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=f".{logical_path.name}.paw-", dir=real_target.parent, delete=False
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())

        if original_stat is not None:
            os.chmod(temp_path, stat.S_IMODE(original_stat.st_mode))
            os.chown(temp_path, original_stat.st_uid, original_stat.st_gid)
        if validator is not None:
            validator(temp_path)

        os.replace(temp_path, real_target)
        temp_path = None
        if validator is not None:
            validator(real_target)
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass
        _prune_paw_backups(logical_path)


def _replace_text_config(logical_path, content):
    _backup_and_atomic_replace(logical_path, content.encode())


def _replace_plist_config(data, expected_profiles):
    def validate(path):
        with open(path, "rb") as handle:
            parsed = plistlib.load(handle)
        if len(parsed.get("New Bookmarks", [])) != expected_profiles:
            raise ValueError("plist profile count changed")

    _backup_and_atomic_replace(
        ITERM2_PLIST,
        plistlib.dumps(data, fmt=plistlib.FMT_BINARY),
        validator=validate,
    )

# ── Enable functions ────────────────────────────────────────────────

def _ensure_venv():
    if not VENV_DIR.exists():
        print("  Creating Python venv...")
        subprocess.run([sys.executable, "-m", "venv", str(VENV_DIR)], check=True)
    if not _jieba_importable():
        print("  Installing jieba...")
        subprocess.run(
            [str(VENV_DIR / "bin" / "pip"), "install", "jieba", "-q"],
            capture_output=True, check=True,
        )
    print(f"  {ok('venv + jieba ready')}")

def _copy_segmenter():
    src = REPO_DIR / "paw_segmenter.py"
    if src.exists():
        shutil.copy2(src, SEGMENTER_PATH)
    elif not SEGMENTER_PATH.exists():
        print(f"  {fail('paw_segmenter.py not found in ' + str(REPO_DIR))}")
        return False
    return True

def _copy_cache_component():
    """Install paw_cache.py alongside the writers.

    Every paste path calls it after a successful save, so any feature that writes images
    has to ship it -- installing only one of them leaves the cache unmanaged.
    """
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    src = REPO_DIR / "paw_cache.py"
    if not src.exists():
        # An already-installed copy is not good enough: it can be an older component than
        # the writers about to be installed, and the two share a contract.
        print(f"  {fail('paw_cache.py not found in ' + str(REPO_DIR))}")
        return False
    shutil.copy2(src, CACHE_SCRIPT_PATH)
    os.chmod(CACHE_SCRIPT_PATH, 0o755)
    return True

def _copy_zsh_widget():
    src = REPO_DIR / "paw.zsh"
    if src.exists():
        shutil.copy2(src, ZSH_WIDGET_PATH)
    elif not ZSH_WIDGET_PATH.exists():
        print(f"  {fail('paw.zsh not found in ' + str(REPO_DIR))}")
        return False
    return True

def _add_to_zshrc():
    if _zshrc_has_paw():
        return
    current = ZSHRC.read_text() if ZSHRC.exists() else ""
    _replace_text_config(
        ZSHRC,
        current + f'\n# Paw - Terminal Text Enhancement\nsource "{ZSH_WIDGET_PATH}"\n',
    )
    print(f"  {ok('added to ~/.zshrc')}")

def _remove_from_zshrc():
    if not ZSHRC.exists():
        return
    lines = ZSHRC.read_text().splitlines(keepends=True)
    new = []
    skip_next = False
    for line in lines:
        if "Paw - Terminal Text Enhancement" in line:
            skip_next = True
            continue
        if skip_next and "paw.zsh" in line:
            skip_next = False
            continue
        skip_next = False
        new.append(line)
    updated = "".join(new)
    if updated != "".join(lines):
        _replace_text_config(ZSHRC, updated)
        print(f"  {ok('removed from ~/.zshrc')}")

def daemon_start():
    pid = _daemon_pid()
    if pid:
        print(f"  {ok(f'daemon already running (pid {pid})')}")
        return
    _cleanup_stale_daemon()
    subprocess.Popen(
        [str(VENV_PYTHON), str(SEGMENTER_PATH)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    import time; time.sleep(1)
    pid = _daemon_pid()
    if pid:
        print(f"  {ok(f'daemon started (pid {pid})')}")
    else:
        print(f"  {fail('daemon failed to start')}")

def daemon_stop():
    pid = _daemon_pid()
    if pid:
        os.kill(pid, signal.SIGTERM)
        print(f"  {ok(f'daemon stopped (was pid {pid})')}")
    else:
        print(f"  {dim('daemon not running')}")
    _cleanup_stale_daemon()

def daemon_restart():
    daemon_stop()
    import time; time.sleep(0.5)
    daemon_start()

def _cleanup_stale_daemon():
    for f in (PID_FILE, SOCK_FILE):
        try: f.unlink()
        except FileNotFoundError: pass

def enable_word_seg():
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    _ensure_venv()
    _copy_segmenter()
    _copy_zsh_widget()
    _add_to_zshrc()
    daemon_start()
    print(f"  {ok('word segmentation enabled')}")
    print(f"  {dim('run: source ~/.zshrc  (or open new terminal)')}")

def disable_word_seg():
    daemon_stop()
    _remove_from_zshrc()
    print(f"  {ok('word segmentation disabled')}")

def enable_image_paste():
    # Without the cache component the writer would install fine and then silently never
    # enforce the quota, so a failure here has to stop the whole enable.
    if not _copy_cache_component():
        print(f"  {fail('image paste not enabled: cache component is missing')}")
        return
    if not _iterm2_api_enabled():
        print(f"\n  {warn('iTerm2 Python API must be enabled first:')}")
        print(f"  Settings (Cmd+,) → General → Magic → Enable Python API\n")
        print(f"  Waiting for Python API to be enabled... (Ctrl+C to skip)")
        import time
        try:
            while not _iterm2_api_enabled():
                time.sleep(2)
            print(f"  {ok('Python API detected!')}")
        except KeyboardInterrupt:
            print(f"\n  {dim('skipped')}")

    ITERM2_SCRIPTS.mkdir(parents=True, exist_ok=True)
    ITERM2_AUTOLAUNCH.mkdir(parents=True, exist_ok=True)

    src = REPO_DIR / "paw.py"
    dest = ITERM2_SCRIPTS / "paw.py"
    if src.exists():
        shutil.copy2(src, dest)
    elif not dest.exists():
        print(f"  {fail('paw.py not found')}")
        return

    link = ITERM2_AUTOLAUNCH / "paw.py"
    link.unlink(missing_ok=True)
    link.symlink_to(dest)

    (CONFIG_DIR / "images").mkdir(parents=True, exist_ok=True)
    print(f"  {ok('image paste plugin installed')}")
    print(f"  {dim('restart iTerm2 to activate')}")

def disable_image_paste():
    (ITERM2_AUTOLAUNCH / "paw.py").unlink(missing_ok=True)
    (ITERM2_SCRIPTS / "paw.py").unlink(missing_ok=True)
    print(f"  {ok('image paste plugin removed')}")

def enable_cmd_z():
    try:
        with open(ITERM2_PLIST, "rb") as f:
            data = plistlib.load(f)
    except Exception as e:
        print(f"  {fail(f'cannot read plist: {e}')}")
        return

    KEY = "0x7a-0x100000-0x6"
    MAPPING = {"Action": 11, "Text": "0x1f", "Version": 2, "Apply Mode": 0, "Escaping": 2}
    changed = False
    added_profiles = []
    expected_profiles = len(data.get("New Bookmarks", []))

    for b in data.get("New Bookmarks", []):
        km = b.setdefault("Keyboard Map", {})
        if KEY not in km:
            km[KEY] = MAPPING
            changed = True
            added_profiles.append(b.get("Name", "?"))
        else:
            name = b.get("Name", "?")
            print("  " + dim('already mapped in "' + name + '"'))

    if changed:
        _replace_plist_config(data, expected_profiles)
        for name in added_profiles:
            print("  " + ok('added to profile "' + name + '"'))

def disable_cmd_z():
    try:
        with open(ITERM2_PLIST, "rb") as f:
            data = plistlib.load(f)
    except Exception as e:
        print(f"  {fail('cannot read plist: ' + str(e))}")
        return

    KEY = "0x7a-0x100000-0x6"
    changed = False
    removed_profiles = []
    expected_profiles = len(data.get("New Bookmarks", []))
    for b in data.get("New Bookmarks", []):
        km = b.get("Keyboard Map", {})
        if KEY in km:
            del km[KEY]
            changed = True
            removed_profiles.append(b.get("Name", "?"))

    if changed:
        _replace_plist_config(data, expected_profiles)
        for name in removed_profiles:
            print("  " + ok('removed from profile "' + name + '"'))

# ── Tabby plugin ────────────────────────────────────────────────────

def _tabby_plugin_installed():
    return (TABBY_PAW_PLUGIN / "dist" / "index.js").exists()

def check_tabby_paw():
    if not _tabby_plugin_installed():
        return False, "plugin not installed"
    return True, str(TABBY_PAW_PLUGIN)

def _build_tabby_plugin():
    """Build tabby-paw plugin from source."""
    src_dir = REPO_DIR / "tabby-paw"
    if not src_dir.exists():
        # If running from ~/.config/paw, try the original repo
        print(f"  {fail('tabby-paw source not found in ' + str(src_dir))}")
        return False
    npm = shutil.which("npm")
    if not npm:
        print(f"  {fail('npm not found (required to build tabby-paw)')}")
        return False
    print("  Installing dependencies...")
    r = subprocess.run([npm, "install"], cwd=str(src_dir), capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        print(f"  {fail('npm install failed: ' + r.stderr[:200])}")
        return False
    print("  Building...")
    r = subprocess.run([npm, "run", "build"], cwd=str(src_dir), capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        print(f"  {fail('build failed: ' + r.stderr[:200])}")
        return False
    return True

def enable_tabby_paw():
    if not _copy_cache_component():
        print(f"  {fail('tabby-paw not enabled: cache component is missing')}")
        return
    (CONFIG_DIR / "images").mkdir(parents=True, exist_ok=True)
    src_dir = REPO_DIR / "tabby-paw"
    dist_index = src_dir / "dist" / "index.js"
    if not dist_index.exists():
        if not _build_tabby_plugin():
            return
    TABBY_PAW_PLUGIN.mkdir(parents=True, exist_ok=True)
    (TABBY_PAW_PLUGIN / "dist").mkdir(exist_ok=True)
    shutil.copy2(src_dir / "package.json", TABBY_PAW_PLUGIN / "package.json")
    shutil.copy2(dist_index, TABBY_PAW_PLUGIN / "dist" / "index.js")
    map_file = src_dir / "dist" / "index.js.map"
    if map_file.exists():
        shutil.copy2(map_file, TABBY_PAW_PLUGIN / "dist" / "index.js.map")
    print(f"  {ok('tabby-paw plugin installed')}")
    print(f"  {dim('restart Tabby to activate')}")

def disable_tabby_paw():
    if TABBY_PAW_PLUGIN.exists():
        shutil.rmtree(TABBY_PAW_PLUGIN)
        print(f"  {ok('tabby-paw plugin removed')}")
        print(f"  {dim('restart Tabby to take effect')}")
    else:
        print(f"  {dim('plugin not installed')}")

# ── tmux paste ──────────────────────────────────────────────────────

TMUX_BINDING_LINE = 'bind-key -n C-v run-shell "~/.config/paw/paw-tmux-paste.sh"'
TMUX_BINDING_MARKER = "paw-tmux-paste"

def _tmux_conf_has_paw():
    if TMUX_CONF.exists():
        return TMUX_BINDING_MARKER in TMUX_CONF.read_text()
    return False

def check_tmux_paw():
    if not TMUX_PASTE_SCRIPT.exists():
        return False, "script not installed"
    if not _tmux_conf_has_paw():
        return True, warn("not in .tmux.conf")
    return True, "Ctrl+V"

def enable_tmux_paw():
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    (CONFIG_DIR / "images").mkdir(parents=True, exist_ok=True)
    if not _copy_cache_component():
        print(f"  {fail('tmux paste not enabled: cache component is missing')}")
        return

    src = REPO_DIR / "paw-tmux-paste.sh"
    if src.exists():
        shutil.copy2(src, TMUX_PASTE_SCRIPT)
        os.chmod(TMUX_PASTE_SCRIPT, 0o755)
    elif not TMUX_PASTE_SCRIPT.exists():
        print(f"  {fail('paw-tmux-paste.sh not found in ' + str(REPO_DIR))}")
        return

    if not _tmux_conf_has_paw():
        current = TMUX_CONF.read_text() if TMUX_CONF.exists() else ""
        _replace_text_config(
            TMUX_CONF,
            current + f'\n# Paw - clipboard image paste\n{TMUX_BINDING_LINE}\n',
        )
        print(f"  {ok('added to ~/.tmux.conf')}")
    else:
        print(f"  {dim('already in ~/.tmux.conf')}")

    print(f"  {ok('tmux paste script installed')}")
    print(f"  {dim('usage: Ctrl+V to paste (image path or text)')}")
    print(f"  {dim('run: tmux source ~/.tmux.conf  (or restart tmux)')}")

def disable_tmux_paw():
    if TMUX_PASTE_SCRIPT.exists():
        TMUX_PASTE_SCRIPT.unlink()
    if TMUX_CONF.exists() and _tmux_conf_has_paw():
        lines = TMUX_CONF.read_text().splitlines(keepends=True)
        new = []
        skip_next = False
        for line in lines:
            if "Paw - clipboard image paste" in line:
                skip_next = True
                continue
            if skip_next and TMUX_BINDING_MARKER in line:
                skip_next = False
                continue
            skip_next = False
            new.append(line)
        updated = "".join(new)
        if updated != "".join(lines):
            _replace_text_config(TMUX_CONF, updated)
            print(f"  {ok('removed from ~/.tmux.conf')}")
    print(f"  {ok('tmux paste script removed')}")

# ── Diagnose ────────────────────────────────────────────────────────

def diagnose(env):
    print(f"\n  {bold('Diagnosing...')}\n")
    fixed = 0

    # Word segmentation
    if env["shell_name"] == "zsh":
        print(f"  {bold('Word Segmentation')}")
        checks = [
            ("paw.zsh exists", ZSH_WIDGET_PATH.exists(), lambda: _copy_zsh_widget()),
            ("paw.zsh in ~/.zshrc", _zshrc_has_paw(), lambda: _add_to_zshrc()),
            ("paw_segmenter.py exists", SEGMENTER_PATH.exists(), lambda: _copy_segmenter()),
            ("venv exists", VENV_DIR.exists(), lambda: _ensure_venv()),
            ("jieba importable", _jieba_importable(), lambda: _ensure_venv()),
        ]
        for label, passed, fix_fn in checks:
            if passed:
                print(f"  {ok(label)}")
            else:
                print(f"  {fail(label)}")
                if _prompt(f"Fix: {label}?"):
                    fix_fn()
                    fixed += 1

        pid = _daemon_pid()
        if pid:
            if _daemon_responsive():
                print(f"  {ok(f'daemon running and responsive (pid {pid})')}")
            else:
                print(f"  {warn(f'daemon running (pid {pid}) but not responsive')}")
                if _prompt("Fix: restart daemon?"):
                    daemon_restart()
                    fixed += 1
        else:
            print(f"  {fail('daemon not running')}")
            if _prompt("Fix: start daemon?"):
                _cleanup_stale_daemon()
                daemon_start()
                fixed += 1

        # Functional test
        if _daemon_responsive():
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(2)
                s.connect(str(SOCK_FILE))
                s.sendall("你好世界\t0\tnext_word\n".encode())
                r = s.recv(1024).decode().strip()
                s.close()
                if r == "2":
                    print(f"  {ok('segmentation test passed (jieba mode)')}")
                elif r == "1":
                    print(f"  {warn('segmentation test: fallback mode (jieba not loaded in daemon)')}")
                    if _prompt("Fix: restart daemon?"):
                        daemon_restart()
                        fixed += 1
                else:
                    print(f"  {fail(f'segmentation test unexpected: {r}')}")
            except Exception as e:
                print(f"  {fail(f'segmentation test error: {e}')}")
        print()

    # Image paste
    if env.get("has_iterm2"):
        print(f"  {bold('Image Paste (iTerm2)')}")
        api = _iterm2_api_enabled()
        print(f"  {ok('Python API enabled') if api else fail('Python API not enabled')}")
        if not api:
            print(f"    Settings (Cmd+,) → General → Magic → Enable Python API")

        plugin = (ITERM2_SCRIPTS / "paw.py").exists()
        print(f"  {ok('paw.py installed') if plugin else fail('paw.py not installed')}")
        if not plugin and _prompt("Fix: install plugin?"):
            enable_image_paste()
            fixed += 1

        link = ITERM2_AUTOLAUNCH / "paw.py"
        link_ok = link.exists() or link.is_symlink()
        if link_ok and link.is_symlink() and not link.resolve().exists():
            print(f"  {fail('AutoLaunch symlink broken')}")
            if _prompt("Fix: recreate symlink?"):
                link.unlink(missing_ok=True)
                link.symlink_to(ITERM2_SCRIPTS / "paw.py")
                print(f"  {ok('symlink recreated')}")
                fixed += 1
        elif link_ok:
            print(f"  {ok('AutoLaunch configured')}")
        else:
            print(f"  {fail('AutoLaunch not configured')}")
            if _prompt("Fix: configure AutoLaunch?"):
                ITERM2_AUTOLAUNCH.mkdir(parents=True, exist_ok=True)
                link.symlink_to(ITERM2_SCRIPTS / "paw.py")
                print(f"  {ok('symlink created')}")
                fixed += 1
        print()

    # Cmd+Z
    if env.get("has_iterm2"):
        print(f"  {bold('Cmd+Z Mapping')}")
        try:
            with open(ITERM2_PLIST, "rb") as f:
                data = plistlib.load(f)
            KEY = "0x7a-0x100000-0x6"
            unmapped = []
            for b in data.get("New Bookmarks", []):
                name = b.get("Name", "?")
                if KEY in b.get("Keyboard Map", {}):
                    print("  " + ok(f'profile "{name}": mapped'))
                else:
                    print("  " + fail(f'profile "{name}": not mapped'))
                    unmapped.append(name)
            if unmapped and _prompt("Fix: add mapping to unmapped profiles?"):
                enable_cmd_z()
                fixed += 1
        except Exception as e:
            print(f"  {fail(f'cannot check: {e}')}")
        print()

    # Tabby plugin
    if env.get("has_tabby"):
        print(f"  {bold('Tabby Plugin (tabby-paw)')}")
        installed = _tabby_plugin_installed()
        print(f"  {ok('plugin installed') if installed else fail('plugin not installed')}")
        if not installed and _prompt("Fix: install tabby-paw plugin?"):
            enable_tabby_paw()
            fixed += 1
        print()

    # tmux paste
    if env.get("has_tmux"):
        print(f"  {bold('tmux Image Paste')}")
        script_ok = TMUX_PASTE_SCRIPT.exists()
        print(f"  {ok('script installed') if script_ok else fail('script not installed')}")
        if not script_ok and _prompt("Fix: install tmux paste script?"):
            enable_tmux_paw()
            fixed += 1
        elif script_ok:
            conf_ok = _tmux_conf_has_paw()
            print(f"  {ok('tmux.conf binding') if conf_ok else fail('not in .tmux.conf')}")
            if not conf_ok and _prompt("Fix: add binding to .tmux.conf?"):
                if not _tmux_conf_has_paw():
                    current = TMUX_CONF.read_text() if TMUX_CONF.exists() else ""
                    _replace_text_config(
                        TMUX_CONF,
                        current + f'\n# Paw - clipboard image paste\n{TMUX_BINDING_LINE}\n',
                    )
                print(f"  {ok('added to ~/.tmux.conf')}")
                fixed += 1
        pngpaste_ok = shutil.which("pngpaste") is not None
        print(f"  {ok('pngpaste') if pngpaste_ok else fail('pngpaste not found (brew install pngpaste)')}")
        print()

    if fixed:
        print(f"  {ok(f'{fixed} issue(s) fixed.')}")
    else:
        print(f"  {ok('All checks passed.')}")

def _prompt(msg):
    try:
        r = input(f"    → {msg} [Y/n] ").strip().lower()
        return r in ("", "y", "yes")
    except (EOFError, KeyboardInterrupt):
        print()
        return False

# ── Display ─────────────────────────────────────────────────────────

def print_header(env):
    print(f"\n  {bold(f'Paw v{VERSION}')}\n")

    print(f"  {bold('Environment')}")
    print(f"  {'─' * 48}")
    items = [
        ("OS", env["os"]),
        ("Shell", env["shell_version"]),
        ("Python", env["python"]),
        ("Terminal", f"{env['terminal']} {env['terminal_version']}".strip()),
    ]
    for label, value in items:
        print(f"  {label:<12}{value}")

    tools = []
    tools.append(ok("nc") if env["has_nc"] else fail("nc (required for word segmentation)"))
    if env["has_pngpaste"]:
        tools.append(ok("pngpaste"))
    else:
        tools.append(dim("pngpaste (optional, brew install pngpaste)"))
    print(f"  {'Tools':<12}{tools[0]}")
    for t in tools[1:]:
        print(f"  {'':<12}{t}")
    print()

def _human_bytes(value):
    if not isinstance(value, int) or value < 0:
        return "?"
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024

# Exactly what print_cache() reads, with the type each field must have. A hand-kept list
# drifts, so a test walks print_cache()'s source and fails if it reads a field absent here.
# `bool` is checked before `int` on purpose: in Python `isinstance(True, int)` is True, so
# a payload with `owned_bytes: true` would otherwise print as "1 B".
CACHE_STATUS_SCHEMA = {
    "owned_bytes": int,
    "total_bytes": int,
    "owned_files": int,
    "unowned_files": int,
    "skipped_entries": int,
    "max_cache_bytes": int,
    "target_bytes": int,
    "cache_directory": str,
    "cleanup_enabled": bool,
    "over_limit": bool,
    "disabled_reason": (str, type(None)),
}

def _has_type(value, expected):
    if expected is int and isinstance(value, bool):
        return False
    return isinstance(value, expected)

def _cache_status():
    """Read the cache component's own numbers. Returns (payload, exit_code, error).

    `paw status` must never recompute usage itself: two answers that disagree are worse
    than one. The exit code separates a legitimate custom directory (2) from a config the
    user needs to fix (1).
    """
    script = REPO_DIR / "paw_cache.py"
    if not script.is_file():
        return None, None, "cache component is not installed"
    try:
        r = subprocess.run(
            [sys.executable, str(script), "status", "--json"],
            capture_output=True, text=True, timeout=120,
        )
    except Exception as e:
        return None, None, f"cannot run the cache component: {e}"
    try:
        payload = json.loads(r.stdout)
    except ValueError:
        return None, r.returncode, f"cache status output was unreadable (exit {r.returncode})"
    if not isinstance(payload, dict):
        return None, r.returncode, f"cache status payload was unexpected (exit {r.returncode})"
    # Validate every field this function's caller will read. Probing one key and then
    # indexing the rest turns a version mismatch into a traceback from a read-only command.
    missing = [name for name in CACHE_STATUS_SCHEMA if name not in payload]
    if missing:
        return None, r.returncode, (
            f"cache status payload is missing {', '.join(sorted(missing))} (exit {r.returncode})"
        )
    wrong = [
        name for name, expected in CACHE_STATUS_SCHEMA.items()
        if not _has_type(payload[name], expected)
    ]
    if wrong:
        return None, r.returncode, (
            f"cache status payload has wrong-typed {', '.join(sorted(wrong))} (exit {r.returncode})"
        )
    return payload, r.returncode, None

def print_cache():
    print(f"  {bold('Image cache')}")
    print(f"  {'─' * 56}")
    payload, exit_code, error = _cache_status()
    if error:
        print(f"  {fail(error)}")
        print()
        return
    print(f"  {'Directory':<12}{payload['cache_directory']}")
    print(
        f"  {'Usage':<12}{_human_bytes(payload['owned_bytes'])} managed"
        f" / {_human_bytes(payload['total_bytes'])} total"
        f" ({payload['owned_files']} of"
        f" {payload['owned_files'] + payload['unowned_files'] + payload['skipped_entries']} entries)"
    )
    print(
        f"  {'Limit':<12}{_human_bytes(payload['max_cache_bytes'])}"
        f" (cleanup target {_human_bytes(payload['target_bytes'])})"
    )
    reason = payload.get("disabled_reason")
    if payload.get("cleanup_enabled"):
        state = ok("enabled")
    elif exit_code == 1:
        # A config the user has to fix, not a deliberate choice: say so loudly.
        state = fail(f"disabled — fix your config: {reason}")
    elif reason:
        state = warn(f"disabled — {reason}")
    else:
        state = warn("disabled")
    print(f"  {'Cleanup':<12}{state}")
    if payload.get("over_limit"):
        print(f"  {'':<12}{warn('over the limit; the next paste will trigger a cleanup')}")
    print()

def print_features(features, env):
    print(f"  {bold('Features')}")
    print(f"  {'─' * 56}")
    print(f"  {'#':<4}{'Feature':<28}{'Status':<12}{'Detail'}")
    print(f"  {'─' * 56}")

    visible = []
    for i, feat in enumerate(features, 1):
        if not feat.available(env):
            continue
        enabled, detail = feat.check()
        status = f"{GREEN}enabled{RESET}" if enabled else f"{RED}disabled{RESET}"
        print(f"  {i:<4}{feat.name:<28}{status:<21}{detail}")
        visible.append((i, feat))
    print()
    return visible

def interactive(features, env):
    while True:
        # Clear and redraw
        print_header(env)
        visible = print_features(features, env)

        try:
            cmd = input(f"  [{bold('n')}] toggle  [{bold('d')}] diagnose  [{bold('q')}] quit: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if cmd == "q":
            break
        elif cmd == "d":
            diagnose(env)
            input(f"\n  Press Enter to continue...")
        elif cmd.isdigit():
            n = int(cmd)
            match = [(i, f) for i, f in visible if i == n]
            if not match:
                print(f"  {fail('invalid number')}")
                continue
            _, feat = match[0]
            enabled, _ = feat.check()
            print()
            if enabled:
                print(f"  Disabling {bold(feat.name)}...")
                feat.disable()
            else:
                print(f"  Enabling {bold(feat.name)}...")
                feat.enable()
            input(f"\n  Press Enter to continue...")

# ── Main ────────────────────────────────────────────────────────────

def build_features():
    return [
        Feature(
            "word_jump", "Chinese word jump",
            check_word_jump, enable_word_seg, disable_word_seg,
        ),
        Feature(
            "word_delete", "Chinese word delete",
            check_word_delete, enable_word_seg, disable_word_seg,
        ),
        Feature(
            "image_paste", "Clipboard image paste",
            check_image_paste, enable_image_paste, disable_image_paste,
            requires_terminal="iterm2",
        ),
        Feature(
            "cmd_z", "Cmd+Z undo (iTerm2)",
            check_cmd_z, enable_cmd_z, disable_cmd_z,
            requires_terminal="iterm2",
        ),
        Feature(
            "tabby_paw", "Tabby plugin",
            check_tabby_paw, enable_tabby_paw, disable_tabby_paw,
            requires_terminal="tabby",
        ),
        Feature(
            "tmux_paste", "tmux image paste",
            check_tmux_paw, enable_tmux_paw, disable_tmux_paw,
            requires_terminal="tmux",
        ),
    ]

def main():
    args = sys.argv[1:]
    if args and args[0] == "cache":
        if len(args) < 2 or args[1] not in {"status", "clean"}:
            print("Usage: paw cache status [--json] | paw cache clean --dry-run", file=sys.stderr)
            return 1
        cache_script = REPO_DIR / "paw_cache.py"
        if not cache_script.is_file():
            print("Paw cache component is not installed", file=sys.stderr)
            return 1
        result = subprocess.run([sys.executable, str(cache_script), *args[1:]])
        return result.returncode

    env = detect_env()
    features = build_features()

    if not args:
        interactive(features, env)
    elif args[0] == "status":
        print_header(env)
        print_features(features, env)
        print_cache()
    elif args[0] == "diagnose":
        print_header(env)
        diagnose(env)
    elif args[0] == "daemon":
        if len(args) < 2:
            print("Usage: paw daemon [start|stop|restart|status]")
            return
        sub = args[1]
        if sub == "start":
            daemon_start()
        elif sub == "stop":
            daemon_stop()
        elif sub == "restart":
            daemon_restart()
        elif sub == "status":
            pid = _daemon_pid()
            if pid:
                resp = "responsive" if _daemon_responsive() else "not responsive"
                print(f"  {ok(f'running (pid {pid}, {resp})')}")
            else:
                print(f"  {fail('not running')}")
        else:
            print(f"Unknown daemon command: {sub}")
    else:
        print(f"Usage: paw [status|diagnose|daemon start|stop|restart|cache status|cache clean --dry-run]")

if __name__ == "__main__":
    raise SystemExit(main() or 0)
