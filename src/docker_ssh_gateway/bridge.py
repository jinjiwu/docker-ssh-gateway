import asyncio
import errno
import fcntl
import os
import signal
import struct
import termios
import tty

from .docker import CHUNK_SIZE, stop_child


async def _copy(read, write) -> None:
    while chunk := await read(CHUNK_SIZE):
        await write(chunk)


async def _write(writer, chunk: bytes) -> None:
    writer.write(chunk)
    await writer.drain()


async def _pipe_input(source, destination) -> None:
    try:
        await _copy(source.read, lambda chunk: _write(destination, chunk))
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        destination.close()


async def pipe_session(session, args: list[str]) -> int:
    child = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, limit=CHUNK_SIZE, start_new_session=True,
    )
    try:
        async with asyncio.TaskGroup() as relay:
            upstream = relay.create_task(_pipe_input(session.stdin, child.stdin))
            async with asyncio.TaskGroup() as output:
                output.create_task(_copy(child.stdout.read, lambda chunk: _write(session.stdout, chunk)))
                output.create_task(_copy(child.stderr.read, lambda chunk: _write(session.stderr, chunk)))
            status = await child.wait()
            upstream.cancel()
        return status
    finally:
        await stop_child(child)


class PseudoTerminal:
    def __init__(self, master: int):
        self.master = master
        self.child = None

    def resize(self, width: int, height: int, pixel_width: int, pixel_height: int) -> None:
        sizes = (height or 24, width or 80, pixel_width, pixel_height)
        packed = struct.pack("HHHH", *(min(size, 65535) for size in sizes))
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, packed)
        if self.child is not None and self.child.returncode is None:
            try:
                self.child.send_signal(signal.SIGWINCH)
            except ProcessLookupError:
                pass

    async def _when_ready(self, writable: bool = False) -> None:
        loop = asyncio.get_running_loop()
        ready = loop.create_future()
        register = loop.add_writer if writable else loop.add_reader
        unregister = loop.remove_writer if writable else loop.remove_reader

        def mark_ready():
            if not ready.done():
                ready.set_result(None)

        register(self.master, mark_ready)
        try:
            await ready
        finally:
            unregister(self.master)

    async def read(self, size: int) -> bytes:
        while True:
            try:
                return os.read(self.master, size)
            except BlockingIOError:
                await self._when_ready()
            except OSError as exc:
                if exc.errno == errno.EIO:
                    return b""
                raise

    async def write(self, data: bytes) -> None:
        remaining = memoryview(data)
        while remaining:
            try:
                remaining = remaining[os.write(self.master, remaining):]
            except BlockingIOError:
                await self._when_ready(writable=True)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    return
                raise


async def pty_session(session, args: list[str]) -> int:
    master, slave = os.openpty()
    terminal = PseudoTerminal(master)
    session.terminal = terminal
    child = None
    try:
        os.set_blocking(master, False)
        tty.setraw(slave)
        terminal.resize(*session.term_size)
        child = await asyncio.create_subprocess_exec(
            *args, stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
        )
        terminal.child = child
        os.close(slave)
        slave = None
        async with asyncio.TaskGroup() as relay:
            upstream = relay.create_task(_copy(session.stdin.read, terminal.write))
            await _copy(terminal.read, lambda chunk: _write(session.stdout, chunk))
            status = await child.wait()
            upstream.cancel()
        return status
    finally:
        session.terminal = None
        if slave is not None:
            os.close(slave)
        os.close(master)
        if child is not None:
            await stop_child(child)
