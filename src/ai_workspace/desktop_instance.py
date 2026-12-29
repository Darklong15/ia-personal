"""Local discovery and startup coordination for the desktop chat server."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import errno
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import socket
import stat
from tempfile import NamedTemporaryFile
from threading import Timer
from time import monotonic, sleep
from collections.abc import Iterator

from .local_paths import canonical_unredirected_path


LOOPBACK_HOSTS = ("127.0.0.1", "::1")
INSTANCE_PATH = "/api/instance"
INSTANCE_SERVICE = "ia-personal"
MAX_RECORD_BYTES = 512


def loopback_url(host: str, port: int) -> str:
    authority = "[::1]" if host == "::1" else host
    return f"http://{authority}" + (f":{port}" if port != 80 else "")


@dataclass(frozen=True)
class DesktopInstance:
    host: str
    port: int
    instance_id: str

    def __post_init__(self) -> None:
        if (self.host not in LOOPBACK_HOSTS or type(self.port) is not int
                or not 1 <= self.port <= 65535 or not isinstance(self.instance_id, str)
                or not re.fullmatch(r"[0-9a-f]{32}", self.instance_id)):
            raise ValueError("invalid desktop instance")

    @property
    def url(self) -> str:
        return loopback_url(self.host, self.port)

    def is_running(self) -> bool:
        # Direct loopback only. The timer bounds the total response time, even
        # when an unrelated service sends a slow or incomplete response.
        connection = HTTPConnection(self.host, self.port, timeout=1)
        timer = None
        try:
            connection.connect()
            upstream = connection.sock

            def interrupt() -> None:
                try:
                    upstream.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            timer = Timer(1, interrupt)
            timer.daemon = True
            timer.start()
            connection.request("GET", INSTANCE_PATH)
            with connection.getresponse() as response:
                if response.status != 200:
                    return False
                raw = response.read(MAX_RECORD_BYTES + 1)
                return len(raw) <= MAX_RECORD_BYTES and json.loads(raw) == {
                    "service": INSTANCE_SERVICE, "instance_id": self.instance_id,
                }
        except (OSError, HTTPException, ValueError, RecursionError):
            return False
        finally:
            if timer is not None:
                timer.cancel()
            connection.close()


def _regular_file(path: Path) -> os.stat_result:
    info = canonical_unredirected_path(path).lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("unsafe desktop instance file")
    return info


def _open_file(path: Path, flags: int) -> int:
    descriptor = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
    try:
        if not os.path.samestat(_regular_file(path), os.fstat(descriptor)):
            raise ValueError("desktop instance file changed")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


class DesktopRegistry:
    """Serialize discovery, publication and removal across local processes."""

    def __init__(self, directory: Path) -> None:
        self.directory = canonical_unredirected_path(directory, allow_missing=True)
        self.path = self.directory / "desktop-instance.json"

    @contextmanager
    def locked(self) -> Iterator[None]:
        self.directory.mkdir(exist_ok=True)
        lock_path = self.directory / "desktop-instance.lock"
        try:
            _regular_file(lock_path)
        except FileNotFoundError:
            pass
        # Keep the lock file in place across runs. The OS releases the lock
        # when the descriptor closes, including after an unexpected exit.
        with os.fdopen(_open_file(lock_path, os.O_RDWR | os.O_CREAT), "r+b") as lock:
            if os.name == "nt":
                import msvcrt

                def acquire():
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                def acquire():
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            deadline = monotonic() + 30
            while True:
                try:
                    acquire()
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN) or monotonic() >= deadline:
                        raise
                    sleep(.05)
            yield

    def _read(self) -> DesktopInstance | None:
        try:
            _regular_file(self.path)
            with os.fdopen(_open_file(self.path, os.O_RDONLY), "rb") as stream:
                raw = stream.read(MAX_RECORD_BYTES + 1)
        except FileNotFoundError:
            return None
        try:
            return DesktopInstance(**json.loads(raw)) if len(raw) <= MAX_RECORD_BYTES else None
        except (TypeError, ValueError, RecursionError):
            return None

    def find_active(self) -> DesktopInstance | None:
        instance = self._read()
        if instance is not None and instance.is_running():
            return instance
        self.path.unlink(missing_ok=True)
        return None

    def publish(self, instance: DesktopInstance) -> None:
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(asdict(instance), stream)
            temporary.replace(self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def remove(self, instance: DesktopInstance) -> None:
        with self.locked():
            if self._read() == instance:
                self.path.unlink()
