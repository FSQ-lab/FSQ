# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import _thread
import os
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from typing import TextIO


_CANCEL_GRACE_SECONDS = 8.0


@contextmanager
def isolated_guest_user_config(user_root: Path) -> Iterator[None]:
    """Keep setup- or user-created guest credentials out of the invocation and restore them afterward."""
    user_root.mkdir(parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix=".fsq-wsb-config-", dir=user_root))
    owned_names = ("config.yaml", "auth")
    moved: list[tuple[Path, Path]] = []
    active = False
    try:
        for name in owned_names:
            path = user_root / name
            if path.exists() or path.is_symlink():
                saved = backup / name
                path.replace(saved)
                moved.append((saved, path))
        active = True
        yield
    finally:
        if active:
            for name in owned_names:
                path = user_root / name
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
        for saved, path in moved:
            saved.replace(path)
        backup.rmdir()


def watch_guest_cancellation(cancel_file: Path) -> None:
    """Interrupt the guest CLI's main thread before the job's bounded kill deadline."""

    def watch() -> None:
        while not cancel_file.is_file():
            time.sleep(0.1)
        _thread.interrupt_main()

    threading.Thread(target=watch, daemon=True).start()


def run_guest_command(
    command: Sequence[str],
    *,
    cwd: str,
    stdout: TextIO,
    stderr: TextIO,
    cancel_file: Path,
) -> int:
    """Contain this invocation's Windows processes before any child code can execute."""
    import msvcrt

    import win32api
    import win32con
    import win32event
    import win32job
    import win32process

    job = win32job.CreateJobObject(None, "")
    process = thread = None
    try:
        limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
        startup = win32process.STARTUPINFO()
        startup.dwFlags = win32con.STARTF_USESTDHANDLES
        with open(os.devnull, "rb") as stdin:
            handles = [msvcrt.get_osfhandle(stream.fileno()) for stream in (stdin, stdout, stderr)]
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            startup.hStdInput, startup.hStdOutput, startup.hStdError = handles
            process, thread, _, _ = win32process.CreateProcess(
                command[0],
                subprocess.list2cmdline(command),
                None,
                None,
                True,
                win32con.CREATE_SUSPENDED,
                None,
                cwd,
                startup,
            )
        try:
            win32job.AssignProcessToJobObject(job, process)
        except BaseException:
            win32api.TerminateProcess(process, 5)
            raise
        win32process.ResumeThread(thread)
        exit_code = 130
        cancel_deadline: float | None = None
        while win32event.WaitForSingleObject(process, 200) != win32event.WAIT_OBJECT_0:
            if cancel_deadline is None and cancel_file.is_file():
                cancel_deadline = time.monotonic() + _CANCEL_GRACE_SECONDS
            if cancel_deadline is not None and time.monotonic() >= cancel_deadline:
                break
        else:
            exit_code = win32process.GetExitCodeProcess(process)
        win32job.TerminateJobObject(job, 130)
        deadline = time.monotonic() + 10
        while win32job.QueryInformationJobObject(job, win32job.JobObjectBasicAccountingInformation)["ActiveProcesses"]:
            if time.monotonic() >= deadline:
                raise TimeoutError("The Windows Sandbox invocation process tree did not exit.")
            time.sleep(0.05)
        return exit_code
    finally:
        job.Close()
        if thread is not None:
            thread.Close()
        if process is not None:
            process.Close()
