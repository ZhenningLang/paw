#!/usr/bin/env python3
"""Paw's image cache: quota accounting and the only code in the tree that deletes.

Reached two ways -- `paw cache status` / `clean` by hand, and automatically after every
successful image paste from any of the three writers. The automatic path is by far the
more frequent one, so every rule here runs unattended, many times a day.
"""

import fcntl
import errno
import json
import os
import re
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple


DEFAULT_MAX_CACHE_BYTES = 1024 * 1024 * 1024
TARGET_PERCENT = 80
MAX_DELETE_FILE_PERCENT = 50
MAX_DELETE_BYTE_PERCENT = 30
OPEN_RETRY_LIMIT = 8
AUDIT_LOG_FAILURE_EXIT = 6
# K19: nothing this young is ever deleted, by any caller. `--exclude-file` only carries
# the basename of the writer that asked, so it cannot protect an image another writer
# published a moment earlier -- that writer's cleanup would still be free to take it.
# An age floor closes that without any writer having to know about the others, and it can
# only ever narrow what gets deleted.
MIN_DELETE_AGE_SECONDS = 60
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
BUILTIN_PATTERNS = (
    re.compile(r"^\d{8}_\d{6}\.png$"),
    re.compile(r"^clipboard_\d{8}_\d{6}\.png$"),
)
FORMAT_TOKENS = {
    "Y": r"\d{4}",
    "m": r"\d{2}",
    "d": r"\d{2}",
    "H": r"\d{2}",
    "M": r"\d{2}",
    "S": r"\d{2}",
}


@dataclass(frozen=True)
class CacheConfig:
    save_directory: str
    filename_format: str
    max_cache_bytes: int
    cleanup_enabled: bool


@dataclass(frozen=True)
class Entry:
    name: str
    category: str
    reason: str
    allocated_bytes: int
    device: Optional[int] = None
    inode: Optional[int] = None
    recent: bool = False


@dataclass(frozen=True)
class Scan:
    entries: Tuple[Entry, ...]
    warnings: Tuple[str, ...]

    @property
    def owned(self):
        return tuple(entry for entry in self.entries if entry.category == "owned")

    def bytes_for(self, category):
        return sum(entry.allocated_bytes for entry in self.entries if entry.category == category)

    def count_for(self, category):
        return sum(1 for entry in self.entries if entry.category == category)


@dataclass(frozen=True)
class DeletionPlan:
    entries: Tuple[Entry, ...]
    excluded: Tuple[Entry, ...]
    recent: Tuple[Entry, ...]
    released_bytes: int
    remaining_bytes: int
    target_bytes: int
    exit_code: int
    limit_hit: bool


@dataclass
class BoundCacheRoot:
    """The Paw/cache directory fds established by one boundary traversal."""

    cache_directory: str
    paw_fd: Optional[int]
    cache_fd: Optional[int]

    def close(self):
        if self.cache_fd is not None:
            os.close(self.cache_fd)
            self.cache_fd = None
        if self.paw_fd is not None:
            os.close(self.paw_fd)
            self.paw_fd = None


class CacheError(Exception):
    pass


class BoundaryError(CacheError):
    pass


class AuditLog:
    """A Paw-root-bound audit file held through one actual cleanup."""

    def __init__(self, paw_fd, log_fd):
        self.paw_fd = paw_fd
        self.log_fd = log_fd

    def is_current(self):
        try:
            path_stat = os.stat("paw.log", dir_fd=self.paw_fd, follow_symlinks=False)
            log_stat = os.fstat(self.log_fd)
        except OSError as error:
            print(f"paw cache warning: cannot verify audit log: {error}", file=sys.stderr)
            return False
        if (
            not stat.S_ISREG(path_stat.st_mode)
            or (path_stat.st_dev, path_stat.st_ino) != (log_stat.st_dev, log_stat.st_ino)
        ):
            print("paw cache warning: audit log changed while cleaning", file=sys.stderr)
            return False
        return True

    def write(self, message):
        if not self.is_current():
            return False
        payload = (message + "\n").encode("utf-8", "backslashreplace")
        offset = 0
        try:
            while offset < len(payload):
                written = os.write(self.log_fd, payload[offset:])
                if written == 0:
                    print("paw cache warning: cannot write complete audit log record", file=sys.stderr)
                    return False
                offset += written
            os.fsync(self.log_fd)
            return self.is_current()
        except OSError as error:
            print(f"paw cache warning: cannot write log: {error}", file=sys.stderr)
            return False

    def close(self):
        os.close(self.log_fd)


def runtime_paths():
    """Resolve HOME-dependent paths at call time, never at import time."""
    paw_root = Path.home() / ".config" / "paw"
    return paw_root, paw_root / "images", paw_root / "config.json"


def default_config():
    _, images, _ = runtime_paths()
    return CacheConfig(
        save_directory=os.fspath(images),
        filename_format="%Y%m%d_%H%M%S",
        max_cache_bytes=DEFAULT_MAX_CACHE_BYTES,
        cleanup_enabled=True,
    )


def load_config():
    config = default_config()
    _, _, config_path = runtime_paths()
    if not config_path.exists():
        return config

    try:
        with config_path.open(encoding="utf-8") as config_file:
            document = json.load(config_file)
    except (OSError, json.JSONDecodeError) as error:
        raise CacheError(f"invalid config: {error}") from error

    if not isinstance(document, dict):
        raise CacheError("invalid config: top-level value must be an object")
    paste_image = document.get("paste_image", {})
    if not isinstance(paste_image, dict):
        raise CacheError("invalid config: paste_image must be an object")

    save_directory = paste_image.get("save_directory", config.save_directory)
    filename_format = paste_image.get("filename_format", config.filename_format)
    max_cache_bytes = paste_image.get("max_cache_bytes", config.max_cache_bytes)
    cleanup_enabled = paste_image.get("cleanup_enabled", config.cleanup_enabled)
    if not isinstance(save_directory, str):
        raise CacheError("invalid config: save_directory must be a string")
    if not isinstance(filename_format, str):
        raise CacheError("invalid config: filename_format must be a string")
    if isinstance(max_cache_bytes, bool) or not isinstance(max_cache_bytes, int) or max_cache_bytes <= 0:
        raise CacheError("invalid config: max_cache_bytes must be a positive integer")
    if not isinstance(cleanup_enabled, bool):
        raise CacheError("invalid config: cleanup_enabled must be a boolean")
    return CacheConfig(save_directory, filename_format, max_cache_bytes, cleanup_enabled)


def allocated_bytes(file_stat):
    return file_stat.st_blocks * 512


def configured_directory(config):
    return os.path.abspath(os.path.expanduser(config.save_directory))


def expected_cache_directory():
    _, images, _ = runtime_paths()
    return os.fspath(images)


def validate_configured_directory(config, cache_fd=None):
    configured = os.path.normpath(configured_directory(config))
    expected = os.path.normpath(expected_cache_directory())
    try:
        same_directory = os.path.realpath(configured) == os.path.realpath(expected)
    except (OSError, ValueError) as error:
        raise BoundaryError(f"cannot resolve cache root safely: {error}") from error
    # The configured root itself cannot be a symlink. A same-directory alias is only
    # used for this K3 comparison; all actual operations use the fd-bound expected path.
    if os.path.islink(configured) or not same_directory:
        raise BoundaryError("save_directory is not Paw's configured cache root; cleanup is disabled")
    if cache_fd is not None:
        try:
            configured_stat = os.lstat(configured)
        except OSError as error:
            raise BoundaryError(f"cannot inspect configured cache root safely: {error}") from error
        bound_stat = os.fstat(cache_fd)
        if (
            not stat.S_ISDIR(configured_stat.st_mode)
            or (configured_stat.st_dev, configured_stat.st_ino) != (bound_stat.st_dev, bound_stat.st_ino)
        ):
            raise BoundaryError("configured cache root changed while binding; cleanup is disabled")
    return expected


def open_with_create_retry(name, flags, mode, directory_fd):
    """Retry macOS's transient ENOENT when concurrent processes create one entry."""
    for attempt in range(OPEN_RETRY_LIMIT):
        try:
            return os.open(name, flags, mode, dir_fd=directory_fd)
        except OSError as error:
            if error.errno != errno.ENOENT or not flags & os.O_CREAT or attempt + 1 == OPEN_RETRY_LIMIT:
                raise
            time.sleep(0.001 * (attempt + 1))


def open_paw_directory():
    """Start at trusted HOME, then bind Paw's descendants with openat and O_NOFOLLOW."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        # HOME is the process's explicit trust anchor and the only test redirection channel.
        # Resolve it once before the fd-bound traversal so macOS's /var -> /private/var
        # implementation alias cannot be mistaken for a Paw-directory symlink.
        home_fd = os.open(os.path.realpath(os.fspath(Path.home())), flags)
    except OSError as error:
        raise BoundaryError(f"cannot open HOME safely: {error}") from error
    try:
        config_fd = os.open(".config", flags, dir_fd=home_fd)
        try:
            return os.open("paw", flags, dir_fd=config_fd)
        finally:
            os.close(config_fd)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise BoundaryError(f"cache root contains a symlink or cannot be opened safely: {error}") from error
    finally:
        os.close(home_fd)


def bind_cache_root(config):
    """Validate K3 and return the exact fds later scanning and unlinking must use."""
    cache_directory = expected_cache_directory()
    paw_fd = open_paw_directory()
    if paw_fd is None:
        validate_configured_directory(config)
        return BoundCacheRoot(cache_directory, None, None)
    cache_fd = None
    try:
        cache_fd = os.open(
            "images",
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=paw_fd,
        )
        validate_configured_directory(config, cache_fd)
        return BoundCacheRoot(cache_directory, paw_fd, cache_fd)
    except FileNotFoundError:
        try:
            validate_configured_directory(config)
        except BoundaryError:
            os.close(paw_fd)
            raise
        return BoundCacheRoot(cache_directory, paw_fd, None)
    except BoundaryError:
        if cache_fd is not None:
            os.close(cache_fd)
        os.close(paw_fd)
        raise
    except OSError as error:
        if cache_fd is not None:
            os.close(cache_fd)
        os.close(paw_fd)
        raise BoundaryError(f"cache root is a symlink or cannot be opened safely: {error}") from error


def validate_boundary(config):
    return bind_cache_root(config)


def derive_patterns(filename_format):
    """Build an exact filename whitelist and reject unsupported strftime syntax."""
    pieces = []
    index = 0
    while index < len(filename_format):
        character = filename_format[index]
        if character != "%":
            pieces.append(re.escape(character))
            index += 1
            continue
        if index + 1 >= len(filename_format):
            return BUILTIN_PATTERNS, "unsupported filename_format; using built-in cache patterns"
        token = filename_format[index + 1]
        replacement = FORMAT_TOKENS.get(token)
        if replacement is None:
            return BUILTIN_PATTERNS, "unsupported filename_format; using built-in cache patterns"
        pieces.append(replacement)
        index += 2
    return BUILTIN_PATTERNS + (re.compile("^" + "".join(pieces) + r"\.png$"),), None


def entry_for_non_regular(name, file_stat):
    if stat.S_ISLNK(file_stat.st_mode):
        reason = "symlink"
    elif stat.S_ISDIR(file_stat.st_mode):
        reason = "directory"
    else:
        reason = "not-a-regular-file"
    return Entry(name, "skipped", reason, allocated_bytes(file_stat))


def is_recent(file_stat, now):
    """K19: too young to delete, whichever writer is asking.

    mtime, and deliberately not ctime: a protective gate is allowed to trust a timestamp
    the user could forge, because forging it can only ever save a file. (K7 refuses mtime
    for deletion *order* for the mirror-image reason -- there a forged value changes what
    goes.) A file stamped in the future -- what a clock that has just been rolled back
    produces -- gives a negative age and counts as recent, which is the case K11 was
    written for.
    """
    return now - file_stat.st_mtime < MIN_DELETE_AGE_SECONDS


def scan_directory(directory_fd, filename_format):
    patterns, warning = derive_patterns(filename_format)
    warnings = (warning,) if warning else ()
    now = time.time()
    entries = []
    for name in sorted(os.listdir(directory_fd)):
        try:
            name_stat = os.lstat(name, dir_fd=directory_fd)
        except OSError as error:
            entries.append(Entry(name, "skipped", f"lstat-failed:{error.errno}", 0))
            continue
        if not stat.S_ISREG(name_stat.st_mode):
            entries.append(entry_for_non_regular(name, name_stat))
            continue
        if not any(pattern.fullmatch(name) for pattern in patterns):
            entries.append(Entry(name, "unowned", "filename-not-allowlisted", allocated_bytes(name_stat)))
            continue
        try:
            file_fd = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW,
                dir_fd=directory_fd,
            )
        except OSError as error:
            entries.append(Entry(name, "skipped", f"open-failed:{error.errno}", allocated_bytes(name_stat)))
            continue
        try:
            file_stat = os.fstat(file_fd)
            byte_count = allocated_bytes(file_stat)
            if not stat.S_ISREG(file_stat.st_mode):
                entries.append(Entry(name, "skipped", "not-a-regular-file", byte_count))
            elif file_stat.st_nlink != 1:
                entries.append(Entry(name, "skipped", "hardlink", byte_count))
            elif os.read(file_fd, len(PNG_MAGIC)) != PNG_MAGIC:
                entries.append(Entry(name, "unowned", "invalid-png-signature", byte_count))
            else:
                entries.append(
                    Entry(
                        name,
                        "owned",
                        "owned",
                        byte_count,
                        file_stat.st_dev,
                        file_stat.st_ino,
                        is_recent(file_stat, now),
                    )
                )
        except OSError as error:
            entries.append(Entry(name, "skipped", f"read-failed:{error.errno}", allocated_bytes(name_stat)))
        finally:
            os.close(file_fd)
    return Scan(tuple(entries), warnings)


def build_plan(owned, max_cache_bytes, excluded_names=frozenset()):
    initial_bytes = sum(entry.allocated_bytes for entry in owned)
    target_bytes = max_cache_bytes * TARGET_PERCENT // 100
    if initial_bytes <= max_cache_bytes:
        return DeletionPlan((), (), (), 0, initial_bytes, target_bytes, 0, False)

    excluded = tuple(sorted((entry for entry in owned if entry.name in excluded_names), key=lambda entry: entry.name))
    unasked = [entry for entry in owned if entry.name not in excluded_names]
    # K19 runs after the caller's own exclude: a file can be both, and reporting it as
    # "excluded" is the more specific answer.
    recent = tuple(sorted((entry for entry in unasked if entry.recent), key=lambda entry: entry.name))
    candidates = sorted((entry for entry in unasked if not entry.recent), key=lambda entry: entry.name)
    # Recent and excluded files still occupy the cache, so they stay in initial_bytes and
    # in the caps' denominator. Protecting them can leave the target out of reach, which
    # is reported as a limit hit rather than chased by deleting something protected.
    file_cap = len(owned) * MAX_DELETE_FILE_PERCENT // 100
    byte_cap = max_cache_bytes * MAX_DELETE_BYTE_PERCENT // 100
    selected = []
    released_bytes = 0
    for entry in candidates:
        if len(selected) + 1 > file_cap or released_bytes + entry.allocated_bytes > byte_cap:
            return DeletionPlan(
                tuple(selected),
                excluded,
                recent,
                released_bytes,
                initial_bytes - released_bytes,
                target_bytes,
                4,
                True,
            )
        selected.append(entry)
        released_bytes += entry.allocated_bytes
        if initial_bytes - released_bytes <= target_bytes:
            return DeletionPlan(
                tuple(selected),
                excluded,
                recent,
                released_bytes,
                initial_bytes - released_bytes,
                target_bytes,
                0,
                False,
            )
    return DeletionPlan(
        tuple(selected),
        excluded,
        recent,
        released_bytes,
        initial_bytes - released_bytes,
        target_bytes,
        4,
        True,
    )


def parse_exclude_file(exclude_file):
    if exclude_file is None:
        return frozenset()
    try:
        with open(exclude_file, "rb") as source:
            values = source.read().split(b"\0")
    except OSError as error:
        raise CacheError(f"cannot read exclude file: {error}") from error
    names = set()
    for value in values:
        if not value:
            continue
        name = os.fsdecode(value)
        if "/" in name:
            raise CacheError("exclude file contains a path separator")
        names.add(name)
    return frozenset(names)


def open_audit_log(paw_fd):
    try:
        log_fd = open_with_create_retry(
            "paw.log",
            os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            paw_fd,
        )
    except OSError as error:
        print(f"paw cache warning: cannot write log: {error}", file=sys.stderr)
        return None
    audit_log = AuditLog(paw_fd, log_fd)
    if audit_log.is_current():
        return audit_log
    audit_log.close()
    return None


def append_log(message, paw_fd=None):
    owns_paw_fd = paw_fd is None
    if paw_fd is None:
        try:
            paw_fd = open_paw_directory()
        except BoundaryError as error:
            print(f"paw cache warning: cannot write log: {error}", file=sys.stderr)
            return False
    if paw_fd is None:
        print("paw cache warning: cannot write log because Paw root is absent", file=sys.stderr)
        return False
    audit_log = open_audit_log(paw_fd)
    if audit_log is None:
        if owns_paw_fd:
            os.close(paw_fd)
        return False
    try:
        return audit_log.write(message)
    finally:
        audit_log.close()
        if owns_paw_fd:
            os.close(paw_fd)


def display_name(name):
    return json.dumps(name, ensure_ascii=True)


def scan_cache(config, cache_fd):
    if cache_fd is None:
        return Scan((), ())
    try:
        return scan_directory(cache_fd, config.filename_format)
    except Exception:
        raise


def status_payload(config, boundary_ok, disabled_reason, cache_directory, scan):
    owned_bytes = scan.bytes_for("owned")
    unowned_bytes = scan.bytes_for("unowned")
    skipped_bytes = scan.bytes_for("skipped")
    return {
        "cleanup_enabled": config.cleanup_enabled and boundary_ok and disabled_reason is None,
        "boundary_ok": boundary_ok,
        "disabled_reason": disabled_reason,
        "cache_directory": cache_directory,
        "max_cache_bytes": config.max_cache_bytes,
        "target_bytes": config.max_cache_bytes * TARGET_PERCENT // 100,
        "owned_bytes": owned_bytes,
        "unowned_bytes": unowned_bytes,
        "skipped_bytes": skipped_bytes,
        "total_bytes": owned_bytes + unowned_bytes + skipped_bytes,
        "owned_files": scan.count_for("owned"),
        "unowned_files": scan.count_for("unowned"),
        "skipped_entries": scan.count_for("skipped"),
        "over_limit": owned_bytes > config.max_cache_bytes,
    }


def print_status(payload, as_json):
    if as_json:
        print(json.dumps(payload, sort_keys=True))
        return
    state = "enabled" if payload["cleanup_enabled"] else "disabled"
    print(f"cache directory: {payload['cache_directory']}")
    print(f"cleanup: {state}")
    if payload["disabled_reason"]:
        print(f"reason: {payload['disabled_reason']}")
    print(f"owned_bytes: {payload['owned_bytes']} ({payload['owned_files']} files)")
    print(f"unowned_bytes: {payload['unowned_bytes']} ({payload['unowned_files']} files)")
    print(f"skipped_bytes: {payload['skipped_bytes']} ({payload['skipped_entries']} entries)")
    print(f"total_bytes: {payload['total_bytes']}")
    print(f"max_cache_bytes: {payload['max_cache_bytes']}")
    print(f"target_bytes: {payload['target_bytes']}")
    print(f"over_limit: {str(payload['over_limit']).lower()}")


def command_status(as_json):
    config = default_config()
    exit_code = 0
    try:
        config = load_config()
        bound_root = bind_cache_root(config)
        try:
            scan = scan_cache(config, bound_root.cache_fd)
        finally:
            bound_root.close()
        for warning in scan.warnings:
            print(f"paw cache warning: {warning}", file=sys.stderr)
        payload = status_payload(
            config,
            True,
            None if config.cleanup_enabled else "disabled by config",
            bound_root.cache_directory,
            scan,
        )
    except CacheError as error:
        cache_directory = configured_directory(config)
        payload = status_payload(config, False, str(error), cache_directory, Scan((), ()))
        print(f"paw cache warning: {error}", file=sys.stderr)
        exit_code = 2 if isinstance(error, BoundaryError) else 1
    print_status(payload, as_json)
    return exit_code


def acquire_lock(paw_fd):
    try:
        lock_fd = open_with_create_retry(
            "paw_cache.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
            paw_fd,
        )
    except OSError as error:
        raise CacheError(f"cannot open cache lock: {error}") from error
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock_fd)
        return None
    return lock_fd


def print_plan(scan, plan):
    for entry in scan.entries:
        if entry.category != "owned":
            print(f"SKIP {display_name(entry.name)} {entry.reason}")
    for entry in plan.excluded:
        print(f"SKIP {display_name(entry.name)} excluded")
    for entry in plan.recent:
        print(f"SKIP {display_name(entry.name)} too-recent")
    for entry in plan.entries:
        print(f"DELETE {display_name(entry.name)} {entry.allocated_bytes}")
    if plan.limit_hit:
        accounted = {entry.name for entry in plan.entries}
        accounted |= {entry.name for entry in plan.excluded}
        accounted |= {entry.name for entry in plan.recent}
        for entry in scan.owned:
            if entry.name not in accounted:
                print(f"SKIP {display_name(entry.name)} deletion-limit")
    print(
        "plan: "
        f"release={plan.released_bytes} remaining={plan.remaining_bytes} "
        f"target={plan.target_bytes} limit_hit={str(plan.limit_hit).lower()}"
    )


def command_clean(dry_run, exclude_file):
    try:
        excluded_names = parse_exclude_file(exclude_file)
        config = load_config()
        if not config.cleanup_enabled:
            print("cleanup disabled by config")
            return 0
        bound_root = bind_cache_root(config)
        if bound_root.paw_fd is None:
            print("cache directory is absent; nothing to clean")
            return 0
    except CacheError as error:
        append_log(f"paw cache rejected clean request: {error}")
        print(f"paw cache warning: {error}", file=sys.stderr)
        return 2 if isinstance(error, BoundaryError) else 1

    try:
        lock_fd = acquire_lock(bound_root.paw_fd)
    except CacheError as error:
        bound_root.close()
        print(f"paw cache warning: {error}", file=sys.stderr)
        return 1
    if lock_fd is None:
        bound_root.close()
        print("paw cache: another cleanup is already running", file=sys.stderr)
        return 3

    audit_log = None
    try:
        # Do not re-resolve the root by pathname after binding it. A concurrent directory
        # replacement must not redirect this cleanup to a different real directory.
        if bound_root.cache_fd is None:
            print("cache directory is absent; nothing to clean")
            return 0
        scan = scan_cache(config, bound_root.cache_fd)
        for warning in scan.warnings:
            print(f"paw cache warning: {warning}", file=sys.stderr)
        plan = build_plan(scan.owned, config.max_cache_bytes, excluded_names)
        print_plan(scan, plan)
        if dry_run:
            return plan.exit_code

        if plan.entries:
            audit_log = open_audit_log(bound_root.paw_fd)
            if audit_log is None or not audit_log.write(
                "paw cache cleanup plan: " + ", ".join(display_name(entry.name) for entry in plan.entries),
            ):
                print("paw cache error: audit log is unavailable; refusing to delete", file=sys.stderr)
                return AUDIT_LOG_FAILURE_EXIT
        released_bytes = 0
        identity_changed = False
        for entry in plan.entries:
            try:
                current = os.lstat(entry.name, dir_fd=bound_root.cache_fd)
            except OSError as error:
                if not audit_log.write(f"paw cache skipped {display_name(entry.name)}: lstat failed errno={error.errno}"):
                    print("paw cache error: audit log is unavailable; stopping cleanup", file=sys.stderr)
                    return AUDIT_LOG_FAILURE_EXIT
                identity_changed = True
                continue
            if (
                (current.st_dev, current.st_ino) != (entry.device, entry.inode)
                or not stat.S_ISREG(current.st_mode)
                or current.st_nlink != 1
            ):
                if not audit_log.write(f"paw cache skipped {display_name(entry.name)}: identity-changed"):
                    print("paw cache error: audit log is unavailable; stopping cleanup", file=sys.stderr)
                    return AUDIT_LOG_FAILURE_EXIT
                print(f"SKIP {display_name(entry.name)} identity-changed")
                identity_changed = True
                continue
            try:
                # POSIX has no unlink-by-fd. This final identity check narrows, but cannot erase,
                # the tiny candidate replacement window before this fd-relative unlink.
                if not audit_log.is_current():
                    print("paw cache error: audit log is unavailable; refusing to delete", file=sys.stderr)
                    return AUDIT_LOG_FAILURE_EXIT
                os.unlink(entry.name, dir_fd=bound_root.cache_fd)
            except OSError as error:
                audit_log.write(f"paw cache unlink failed {display_name(entry.name)}: errno={error.errno}")
                print(f"paw cache error: unlink failed for {display_name(entry.name)}", file=sys.stderr)
                return 1
            released_bytes += entry.allocated_bytes
            if not audit_log.write(f"paw cache deleted {display_name(entry.name)} bytes={entry.allocated_bytes}"):
                print("paw cache error: audit log is unavailable; stopping cleanup", file=sys.stderr)
                return AUDIT_LOG_FAILURE_EXIT
            print(f"DELETED {display_name(entry.name)} {entry.allocated_bytes}")
        remaining_bytes = scan.bytes_for("owned") - released_bytes
        if identity_changed and remaining_bytes > plan.target_bytes:
            print(f"remaining owned cache bytes above target: {remaining_bytes}", file=sys.stderr)
            return 4
        if plan.exit_code == 4:
            print(f"remaining owned cache bytes above target: {remaining_bytes}", file=sys.stderr)
        return plan.exit_code
    except CacheError as error:
        print(f"paw cache warning: {error}", file=sys.stderr)
        return 2 if isinstance(error, BoundaryError) else 1
    finally:
        if audit_log is not None:
            audit_log.close()
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
        bound_root.close()


def quota_payload(allowed, enforced, size, maximum, reason_code, reason):
    return {
        "allowed": allowed,
        "enforced": enforced,
        "size": size,
        "max": maximum,
        "reason_code": reason_code,
        "reason": reason,
    }


def quota_result(config, size):
    """Answer one question for writers: may this file be saved? (K17)

    `allowed` is the whole contract. It always agrees with the exit code — only 5
    refuses — so a caller consumes the field directly and never reads "non-zero" as
    "rejected". `enforced` says whether a quota applied at all, and `reason_code`
    separates a legitimate custom directory from a broken config.
    """
    if not config.cleanup_enabled:
        # Cleanup off means Paw will never reclaim space, so enforcing a quota here
        # would leave the user with neither cleanup nor the ability to save.
        return 0, quota_payload(
            True,
            False,
            size,
            config.max_cache_bytes,
            "cleanup-disabled",
            "cleanup is disabled by config; the cache quota is not enforced",
        )
    bound_root = None
    try:
        bound_root = validate_boundary(config)
    except BoundaryError as error:
        # A custom save_directory is a legitimate configuration. Paw simply stops
        # managing that directory; it must not stop the user from pasting into it.
        return 2, quota_payload(
            True,
            False,
            size,
            config.max_cache_bytes,
            "boundary-not-cache-root",
            f"{error}; the cache quota is not enforced",
        )
    finally:
        if bound_root is not None:
            bound_root.close()
    if size > config.max_cache_bytes:
        return 5, quota_payload(
            False,
            True,
            size,
            config.max_cache_bytes,
            "single-file-over-quota",
            "this single file is larger than the whole cache limit",
        )
    return 0, quota_payload(
        True,
        True,
        size,
        config.max_cache_bytes,
        "within-cache-limit",
        "size is within the cache limit",
    )


def command_check_quota(size, as_json):
    try:
        config = load_config()
        exit_code, result = quota_result(config, size)
    except CacheError as error:
        # A malformed config is a user error, not a reason to block a paste. Report it
        # under its own reason_code so `paw status` can surface it prominently.
        exit_code = 2
        result = quota_payload(
            True,
            False,
            size,
            default_config().max_cache_bytes,
            "invalid-config",
            str(error),
        )
    if as_json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(f"{result['reason_code']}: {result['reason']}")
    return exit_code


def usage_error(message):
    print(f"paw_cache.py: {message}", file=sys.stderr)
    return 1


def parse_size(value):
    if not value or not value.isascii() or not value.isdecimal():
        raise ValueError
    return int(value)


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments:
        return usage_error("usage: status [--json] | clean [--dry-run] [--exclude-file PATH] | check-quota --size BYTES [--json]")
    command, *options = arguments
    if command == "status":
        if options == []:
            return command_status(False)
        if options == ["--json"]:
            return command_status(True)
        return usage_error("usage: status [--json]")
    if command == "clean":
        dry_run = False
        exclude_file = None
        index = 0
        while index < len(options):
            option = options[index]
            if option == "--dry-run" and not dry_run:
                dry_run = True
                index += 1
            elif option == "--exclude-file" and exclude_file is None and index + 1 < len(options):
                exclude_file = options[index + 1]
                index += 2
            else:
                return usage_error("usage: clean [--dry-run] [--exclude-file PATH]")
        return command_clean(dry_run, exclude_file)
    if command == "check-quota":
        as_json = False
        size_text = None
        index = 0
        while index < len(options):
            option = options[index]
            if option == "--json" and not as_json:
                as_json = True
                index += 1
            elif option == "--size" and size_text is None and index + 1 < len(options):
                size_text = options[index + 1]
                index += 2
            else:
                return usage_error("usage: check-quota --size BYTES [--json]")
        try:
            size = parse_size(size_text)
        except (TypeError, ValueError):
            return usage_error("--size must be a non-negative decimal integer")
        return command_check_quota(size, as_json)
    return usage_error("unknown command")


if __name__ == "__main__":
    raise SystemExit(main())
