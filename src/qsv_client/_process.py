"""Spawn qsv and reap it, including any children it started, on timeout or cancellation.

qsv commands can start their own children (``validate`` runs pyshacl, ``viz`` a webdriver,
``describegpt`` may shell out). Killing only the qsv pid would orphan them, so each run's
process tree is tracked and stopped as a whole: first politely, then forcibly after a grace
period.

- POSIX: each run gets its own session (process group). SIGTERM, then SIGKILL, to the group.
  A descendant that leaves the group (e.g. by calling ``setsid``) survives the kill and may
  keep the output pipes open; after a timeout, output is collected for at most ``kill_grace``
  seconds and anything that descendant still holds is dropped.
- Windows: qsv is created suspended, put in its own Job Object, then resumed, so every
  process it starts is in the job and cannot leave it. ``CTRL_BREAK_EVENT`` to its process
  group, then ``TerminateJobObject``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Coroutine, Mapping, Sequence
from dataclasses import dataclass
from typing import IO, Any, TypedDict, TypeVar

IS_WINDOWS = sys.platform == "win32"


class _SpawnKwargs(TypedDict, total=False):
    creationflags: int
    start_new_session: bool


_T = TypeVar("_T")


@dataclass(frozen=True)
class RawResult:
    exit_code: int
    stdout: bytes
    stderr: bytes
    timed_out: bool


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL

    class _THREADENTRY32(ctypes.Structure):
        _fields_ = (
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        )

    _kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Thread32First.argtypes = (wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32))
    _kernel32.Thread32First.restype = wintypes.BOOL
    _kernel32.Thread32Next.argtypes = (wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32))
    _kernel32.Thread32Next.restype = wintypes.BOOL
    _kernel32.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.OpenThread.restype = wintypes.HANDLE
    _kernel32.ResumeThread.argtypes = (wintypes.HANDLE,)
    _kernel32.ResumeThread.restype = wintypes.DWORD

    _CREATE_SUSPENDED = 0x00000004
    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SET_QUOTA = 0x0100
    _TH32CS_SNAPTHREAD = 0x00000004
    _THREAD_SUSPEND_RESUME = 0x0002
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _RESUME_FAILED = 0xFFFFFFFF

    def _spawn_kwargs() -> _SpawnKwargs:
        # its own console process group, so CTRL_BREAK_EVENT reaches qsv and its children
        # only; suspended, so it can start nothing before it is in its Job Object
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | _CREATE_SUSPENDED}

    def _resume(pid: int) -> bool:
        """Resume the threads of a process created with CREATE_SUSPENDED.

        Popen closes the main thread's handle, so find it through a Toolhelp snapshot.
        """
        snapshot = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
        if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
            return False
        resumed = False
        try:
            entry = _THREADENTRY32()
            entry.dwSize = ctypes.sizeof(entry)
            more = _kernel32.Thread32First(snapshot, ctypes.byref(entry))
            while more:
                if entry.th32OwnerProcessID == pid:
                    thread = _kernel32.OpenThread(_THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                    if thread:
                        try:
                            if _kernel32.ResumeThread(thread) != _RESUME_FAILED:
                                resumed = True
                        finally:
                            _kernel32.CloseHandle(thread)
                more = _kernel32.Thread32Next(snapshot, ctypes.byref(entry))
        finally:
            _kernel32.CloseHandle(snapshot)
        return resumed

    def _create_job(pid: int) -> int | None:
        """A Job Object holding ``pid`` (and, from now on, everything it starts), or None."""
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        handle = _kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        try:
            if handle and _kernel32.AssignProcessToJobObject(job, handle):
                return int(job)
        finally:
            if handle:
                _kernel32.CloseHandle(handle)
        _kernel32.CloseHandle(job)
        return None

    class _ProcessTree:
        def __init__(self, pid: int) -> None:
            """Put the (suspended) process in a new Job Object, then let it run."""
            self.pid = pid
            self._job: int | None = None
            try:
                self._job = _create_job(pid)
                if not _resume(pid):
                    raise OSError(f"could not start qsv (pid {pid}): resuming its thread failed")
            except BaseException:
                # failed or interrupted (Ctrl-C): never leave it suspended, or running untracked
                self.kill()
                self.close()
                raise

        def interrupt(self) -> None:
            # without a console (pythonw) the break can't be sent, and some Pythons report
            # that as SystemError rather than OSError; either way, the kill follows
            with contextlib.suppress(OSError, SystemError):
                os.kill(self.pid, signal.CTRL_BREAK_EVENT)

        def kill(self) -> None:
            if self._job is not None and _kernel32.TerminateJobObject(self._job, 1):
                return
            # no job (creation failed): the leader is all we can reach. os.kill on Windows
            # is TerminateProcess for anything but the console events.
            with contextlib.suppress(OSError):
                os.kill(self.pid, signal.SIGTERM)

        def close(self) -> None:
            if self._job is not None:
                _kernel32.CloseHandle(self._job)
                self._job = None

else:

    def _spawn_kwargs() -> _SpawnKwargs:
        return {"start_new_session": True}

    def _signal_group(pid: int, sig: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, sig)

    class _ProcessTree:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def interrupt(self) -> None:
            _signal_group(self.pid, signal.SIGTERM)

        def kill(self) -> None:
            # the whole group, even if the leader already exited: its children may not have
            _signal_group(self.pid, signal.SIGKILL)

        def close(self) -> None:
            pass


def _terminate_sync(proc: subprocess.Popen[bytes], tree: _ProcessTree, grace: float) -> None:
    try:
        tree.interrupt()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=grace)
    finally:
        # even when a second Ctrl-C interrupts the grace wait; then reap the leader, which the
        # forced kill ends at once, so it is not left behind as a zombie
        tree.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=grace)


def _feed_stdin_in_thread(proc: subprocess.Popen[bytes], data: bytes) -> threading.Thread:
    """Write ``data`` to the child's stdin from a thread, then close it.

    Before Python 3.13, ``communicate()`` on Windows writes stdin synchronously before it
    checks its timeout, so a child that stops reading would block it forever. Detaching stdin
    leaves ``communicate()`` only the reads, which do honor the timeout; killing the tree
    breaks the pipe and ends this thread.
    """
    pipe = proc.stdin

    def feed() -> None:
        assert pipe is not None
        try:
            with contextlib.suppress(OSError):
                pipe.write(data)
        finally:
            with contextlib.suppress(OSError):
                pipe.close()

    thread = threading.Thread(target=feed, name="qsv-stdin", daemon=True)
    thread.start()
    # only now: if start() failed, the caller still owns stdin and closes it
    proc.stdin = None
    return thread


def run_sync(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: str | None,
    stdin: bytes | None,
    stdout_file: IO[bytes] | None,
    timeout: float | None,
    kill_grace: float,
) -> RawResult:
    proc = subprocess.Popen(
        list(argv),
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=stdout_file if stdout_file is not None else subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(env),
        cwd=cwd,
        **_spawn_kwargs(),
    )
    try:
        tree = _ProcessTree(proc.pid)
    except BaseException:
        # failed or interrupted (Ctrl-C) before there is a tree to tear down: _ProcessTree
        # killed what it could; make sure of the leader, reap it and close its pipes
        with contextlib.suppress(OSError):
            proc.kill()
        proc.communicate()
        raise
    feeder = None
    timed_out = False
    try:
        if IS_WINDOWS and stdin is not None:
            feeder, stdin = _feed_stdin_in_thread(proc, stdin), None
        out, err = proc.communicate(input=stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _terminate_sync(proc, tree, kill_grace)
        try:
            out, err = proc.communicate(timeout=kill_grace)
        except subprocess.TimeoutExpired:
            # a descendant that left the group still holds the pipes: drop its output
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()
            proc.wait()
            out, err = b"", b""
    except BaseException:
        # KeyboardInterrupt etc.: never leave a qsv process tree running behind us
        _terminate_sync(proc, tree, kill_grace)
        proc.wait()
        raise
    finally:
        tree.close()
        if feeder is not None:
            feeder.join(kill_grace)
        # communicate() closes them when it finishes; an exception escaping first would not
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None and not pipe.closed:
                with contextlib.suppress(OSError):
                    pipe.close()
    return RawResult(
        exit_code=proc.returncode,
        stdout=out or b"",
        stderr=err or b"",
        timed_out=timed_out,
    )


async def _terminate_async(
    proc: asyncio.subprocess.Process, tree: _ProcessTree, grace: float
) -> None:
    # proc.wait() also waits for the output pipes to close, which a descendant that left the
    # group can hold open indefinitely, so every wait here is bounded
    tree.interrupt()
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(proc.wait(), grace)
    tree.kill()
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(proc.wait(), grace)


async def _release_async(proc: asyncio.subprocess.Process) -> None:
    """Close our ends of the pipes, then reap the (already killed) leader.

    Without the close, pipes held by an escaped descendant would keep their fds open and
    ``wait()`` pending until it exits. asyncio has no public API for this.
    """
    _close_pipes(proc)
    await proc.wait()


def _close_pipes(proc: asyncio.subprocess.Process) -> None:
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        transport.close()


def _kill_now(proc: asyncio.subprocess.Process, tree: _ProcessTree) -> None:
    """Teardown was itself cancelled (e.g. by ``asyncio.run()`` shutting down): skip the
    remaining grace and do the parts that matter synchronously."""
    tree.kill()
    _close_pipes(proc)


async def _reap_async(proc: asyncio.subprocess.Process, tree: _ProcessTree, grace: float) -> None:
    try:
        await _terminate_async(proc, tree, grace)
        await _release_async(proc)
    except asyncio.CancelledError:
        _kill_now(proc, tree)
        raise


async def _timeout_cleanup(
    proc: asyncio.subprocess.Process,
    tree: _ProcessTree,
    grace: float,
    io_task: asyncio.Future[tuple[bytes, bytes]],
) -> tuple[bytes, bytes]:
    """Kill and release a timed-out run; return its output if the pipes close within ``grace``.

    ``io_task`` is the run's ``communicate()``, still running: cancelling it would discard
    what it has already read, so it is left to finish once the kill closes the pipes.
    """
    try:
        await _terminate_async(proc, tree, grace)
        out, err = b"", b""
        done, _ = await asyncio.wait({io_task}, timeout=grace)
        if done:
            with contextlib.suppress(Exception):
                out, err = io_task.result()
        else:
            # a descendant that left the group still holds the pipes: drop its output, as
            # run_sync does
            io_task.cancel()
        await _release_async(proc)
    except asyncio.CancelledError:
        io_task.cancel()
        _kill_now(proc, tree)
        raise
    return out, err


async def _finish_despite_cancel(coro: Coroutine[Any, Any, _T]) -> _T:
    """Run ``coro`` to completion even if we are cancelled meanwhile, then re-raise the cancel.

    ``asyncio.shield`` alone would propagate the cancellation at once, leaving the cleanup in
    a background task that an ``asyncio.run()`` returning right after would cancel, skipping
    the forced kill.
    """
    task = asyncio.ensure_future(coro)
    cancel: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as exc:
            cancel = exc
    if cancel is not None:
        raise cancel
    return task.result()


async def run_async(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: str | None,
    stdin: bytes | None,
    stdout_file: IO[bytes] | None,
    timeout: float | None,
    kill_grace: float,
) -> RawResult:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=stdout_file if stdout_file is not None else asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=dict(env),
        cwd=cwd,
        **_spawn_kwargs(),
    )
    try:
        tree = _ProcessTree(proc.pid)
    except BaseException:
        # failed or interrupted before there is a tree to tear down (see run_sync)
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.communicate()
        raise
    # not wait_for: a timeout must not cancel communicate(), which would lose what it has read
    io_task = asyncio.ensure_future(proc.communicate(input=stdin))
    timed_out = False
    try:
        done, _ = await asyncio.wait({io_task}, timeout=timeout)
        if done:
            out, err = io_task.result()
        else:
            timed_out = True
            # a cancellation arriving mid-cleanup must not skip the forced kill or the release
            out, err = await _finish_despite_cancel(
                _timeout_cleanup(proc, tree, kill_grace, io_task)
            )
    except BaseException:
        # task cancelled (or the loop is shutting down): reap the tree, then propagate
        io_task.cancel()
        await _finish_despite_cancel(_reap_async(proc, tree, kill_grace))
        raise
    finally:
        tree.close()
    assert proc.returncode is not None
    return RawResult(
        exit_code=proc.returncode,
        stdout=out or b"",
        stderr=err or b"",
        timed_out=timed_out,
    )
