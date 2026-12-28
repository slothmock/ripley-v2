"""Private, local-only IPC shared by the device service and console."""

import os
import stat
from pathlib import Path

REQUEST_LIMIT = 32_768
RESPONSE_LIMIT = 2_097_152


def default_socket():
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime) / "ripley" / "device.sock"


class SocketLease:
    """Serialize service startup and safely reclaim stale UNIX sockets."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = None

    def __enter__(self):
        import fcntl

        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.path.parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise PermissionError("Socket directory must be private and owned by this user")
        lock_path = self.path.with_name(self.path.name + ".lock")
        self.lock = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("Ripley device service is already running") from None
            self.remove_socket()
        except BaseException:
            os.close(self.lock)
            self.lock = None
            raise
        return self

    def remove_socket(self):
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(info.st_mode):
            raise RuntimeError("Refusing to remove a non-socket IPC path")
        self.path.unlink()

    def __exit__(self, *exc):
        try:
            self.remove_socket()
        finally:
            os.close(self.lock)
            self.lock = None
