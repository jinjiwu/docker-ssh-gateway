import asyncio
import fcntl
import os
import socket
import stat
import struct
from contextlib import contextmanager, suppress
from pathlib import Path

from .bridge import wait_fd
from .docker import CHUNK_SIZE


def default_socket_path() -> Path:
    return Path.home() / ".local" / "state" / "docker-ssh-gateway" / "ssh.sock"


def _check_private_directory(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError(f"socket directory must be owned by the current user and private: {path}")


def same_user_peer(sock) -> bool:
    if sock is None or sock.family != socket.AF_UNIX:
        return False
    try:
        _, uid, _ = struct.unpack("=iII", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    except OSError:
        return False
    return uid == os.geteuid()


@contextmanager
def private_listener(path: Path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_private_directory(path.parent)
    lock = path.with_name(path.name + ".lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError(f"unsafe socket lock file: {lock}")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise OSError(f"gateway socket is already in use: {path}") from exc

        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
                raise FileExistsError(f"refusing to replace an existing socket path: {path}")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.5)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise OSError(f"gateway socket is already in use: {path}")

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            try:
                path.chmod(0o600)
                listener.listen()
                yield listener
            finally:
                path.unlink(missing_ok=True)
    finally:
        os.close(fd)


async def relay_stdio(path: Path) -> None:
    """Carry the inner SSH connection over an authenticated host SSH channel."""
    _check_private_directory(path.parent)
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError(f"gateway socket must be owned by the current user and private: {path}")

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.connect(str(path))
        if not same_user_peer(peer):
            raise PermissionError("gateway socket is served by a different host user")
        await relay_stream(peer)


async def relay_stream(peer: socket.socket) -> None:
    """Relay bytes on the host SSH channel to a connected local endpoint."""
    loop = asyncio.get_running_loop()

    async def upload():
        try:
            while True:
                try:
                    chunk = os.read(0, CHUNK_SIZE)
                except BlockingIOError:
                    await wait_fd(0)
                    continue
                if not chunk:
                    return
                await loop.sock_sendall(peer, chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with suppress(OSError):
                peer.shutdown(socket.SHUT_WR)

    with peer:
        peer.setblocking(False)
        modes = {fd: os.get_blocking(fd) for fd in (0, 1)}
        try:
            for fd in modes:
                os.set_blocking(fd, False)
            async with asyncio.TaskGroup() as relay:
                upstream = relay.create_task(upload())
                try:
                    while chunk := await loop.sock_recv(peer, CHUNK_SIZE):
                        remaining = memoryview(chunk)
                        while remaining:
                            try:
                                remaining = remaining[os.write(1, remaining):]
                            except BlockingIOError:
                                await wait_fd(1, writable=True)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    upstream.cancel()
        finally:
            for fd, blocking in modes.items():
                os.set_blocking(fd, blocking)
