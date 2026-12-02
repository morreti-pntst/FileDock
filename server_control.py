"""Coordinate FileDock processes through files in the user's temporary directory."""

from contextlib import contextmanager
import errno
from hashlib import sha256
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
from secrets import token_hex
from tempfile import gettempdir
from time import monotonic, sleep


class ServerControl:
    def __init__(self):
        user = sha256(os.fsencode(os.path.normcase(Path.home()))).hexdigest()[:16]
        self.directory = Path(gettempdir()) / f"filedock-{user}"
        self.directory.mkdir(mode=0o700, exist_ok=True)
        self.state = self.directory / "active.json"

    @contextmanager
    def claim(self):
        with (self.directory / "instance.lock").open("a+b") as lock:
            try:
                if os.name == "nt":
                    import msvcrt

                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                if error.errno not in {errno.EACCES, errno.EAGAIN}:
                    raise
                yield False
            else:
                yield True

    def current(self):
        try:
            info = json.loads(self.state.read_text(encoding="utf-8"))
            host = IPv4Address(info["host"])
            port = info["port"]
            token = info["token"]
            if type(port) is int and 0 < port <= 65535 and re.fullmatch(r"[0-9a-f]{32}", token):
                return f"http://{host}:{port}/", token
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return None

    def clear(self):
        info = self.current()
        self.state.unlink(missing_ok=True)
        if info is not None:
            self.stop_marker(info[1]).unlink(missing_ok=True)

    def publish(self, host, port):
        token = token_hex(16)
        pending = self.directory / "active.json.tmp"
        try:
            pending.write_text(json.dumps({"host": host, "port": port, "token": token}), encoding="utf-8")
            pending.replace(self.state)
        finally:
            pending.unlink(missing_ok=True)
        return self.stop_marker(token)

    def stop_marker(self, token):
        return self.directory / f"stop-{token}"

    def stop(self):
        deadline = monotonic() + 25
        requested = None
        while monotonic() < deadline:
            with self.claim() as acquired:
                if acquired:
                    self.clear()
                    return
            info = self.current()
            if info is not None:
                token = info[1]
                if requested is not None and token != requested:
                    return
                if requested is None:
                    self.stop_marker(token).touch()
                    requested = token
            sleep(0.1)
        raise TimeoutError("FileDock did not finish shutting down.")
