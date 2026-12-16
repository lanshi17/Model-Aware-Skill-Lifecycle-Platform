"""Linux inotify watcher for event-driven skill library automation."""

from __future__ import annotations

import ctypes
import errno
import os
import select
import struct
from pathlib import Path
from types import TracebackType
from typing import Any, Self

from skill_registry.domain.errors import LifecycleError

_IN_MODIFY = 0x00000002
_IN_ATTRIB = 0x00000004
_IN_CLOSE_WRITE = 0x00000008
_IN_MOVED_FROM = 0x00000040
_IN_MOVED_TO = 0x00000080
_IN_CREATE = 0x00000100
_IN_DELETE = 0x00000200
_IN_DELETE_SELF = 0x00000400
_IN_MOVE_SELF = 0x00000800
_IN_IGNORED = 0x00008000
_WATCH_MASK = (
    _IN_MODIFY
    | _IN_ATTRIB
    | _IN_CLOSE_WRITE
    | _IN_MOVED_FROM
    | _IN_MOVED_TO
    | _IN_CREATE
    | _IN_DELETE
    | _IN_DELETE_SELF
    | _IN_MOVE_SELF
)
_IGNORED_DIRECTORIES = frozenset(
    {".git", ".archive", "__pycache__", ".skill-registry-shared"}
)


class WatcherError(LifecycleError):
    """The filesystem watcher could not be initialized or read."""


class InotifyWatcher:
    """Recursively watch a directory tree using Linux inotify."""

    def __init__(self, root: Path | str) -> None:
        self._root = Path(root).expanduser().resolve()
        if not self._root.is_dir():
            raise WatcherError(f"watch root {self._root} does not exist")
        self._libc: Any = ctypes.CDLL(None, use_errno=True)
        self._libc.inotify_init1.argtypes = [ctypes.c_int]
        self._libc.inotify_init1.restype = ctypes.c_int
        self._libc.inotify_add_watch.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint32,
        ]
        self._libc.inotify_add_watch.restype = ctypes.c_int
        self._libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        self._libc.inotify_rm_watch.restype = ctypes.c_int
        self._fd = self._libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self._fd < 0:
            error = ctypes.get_errno()
            raise WatcherError(f"inotify_init1 failed: {os.strerror(error)}")
        self._watches: dict[int, Path] = {}
        try:
            self._add_tree(self._root)
        except Exception:
            os.close(self._fd)
            self._fd = -1
            raise

    @property
    def root(self) -> Path:
        return self._root

    @property
    def watch_count(self) -> int:
        return len(self._watches)

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1
            self._watches.clear()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def _add_watch(self, directory: Path) -> int:
        watch = self._libc.inotify_add_watch(
            self._fd, os.fsencode(directory), _WATCH_MASK
        )
        if watch < 0:
            error = ctypes.get_errno()
            if error in {errno.ENOENT, errno.ENOTDIR}:
                return -1
            raise WatcherError(
                f"cannot watch {directory}: {os.strerror(error)}"
            )
        self._watches[watch] = directory
        return int(watch)

    def _add_tree(self, directory: Path) -> None:
        if self._add_watch(directory) < 0:
            return
        try:
            children = sorted(directory.iterdir(), key=lambda path: path.name)
        except OSError:
            return
        for child in children:
            if (
                child.is_dir()
                and not child.is_symlink()
                and child.name not in _IGNORED_DIRECTORIES
            ):
                self._add_tree(child)

    def _remove_watch(self, watch: int) -> None:
        if watch in self._watches:
            self._libc.inotify_rm_watch(self._fd, watch)
            self._watches.pop(watch, None)

    def wait(self, timeout: float | None = None) -> tuple[Path, ...]:
        """Wait for filesystem changes and return affected paths."""
        if self._fd < 0:
            raise WatcherError("watcher is closed")
        try:
            ready, _, _ = select.select([self._fd], [], [], timeout)
        except (OSError, ValueError) as exc:
            raise WatcherError(f"inotify select failed: {exc}") from exc
        if not ready:
            return ()
        changed: set[Path] = set()
        while True:
            try:
                data = os.read(self._fd, 64 * 1024)
            except BlockingIOError:
                break
            except OSError as exc:
                raise WatcherError(f"inotify read failed: {exc}") from exc
            if not data:
                break
            self._decode_events(data, changed)
        return tuple(sorted(changed))

    def _decode_events(self, data: bytes, changed: set[Path]) -> None:
        offset = 0
        while offset + 16 <= len(data):
            watch, mask, _cookie, length = struct.unpack_from(
                "iIII", data, offset
            )
            offset += 16
            if offset + length > len(data):
                break
            raw_name = data[offset : offset + length].split(b"\0", 1)[0]
            offset += length
            base = self._watches.get(watch)
            if base is None:
                continue
            if mask & _IN_IGNORED:
                self._watches.pop(watch, None)
                if not raw_name:
                    changed.add(base)
                continue
            path = base if not raw_name else base / os.fsdecode(raw_name)
            changed.add(path)
            if mask & (_IN_CREATE | _IN_MOVED_TO) and path.is_dir():
                self._add_tree(path)
            if mask & (_IN_DELETE_SELF | _IN_MOVE_SELF):
                self._remove_watch(watch)
