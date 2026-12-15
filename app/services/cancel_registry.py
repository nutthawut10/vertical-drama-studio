"""Cooperative + forceful cancellation of render jobs.

- ``begin(job_id)`` / ``end(job_id)`` bracket a running job in the worker thread.
- ``request_cancel(job_id)`` sets the job's event and kills every registered subprocess tree.
- ``run(args)`` runs a subprocess (ffmpeg) registered under the current job so it can be killed.
"""
from __future__ import annotations

import contextvars
import os
import signal
import subprocess
import sys
import threading

_IS_WINDOWS = sys.platform.startswith("win")

_lock = threading.Lock()
_events: dict[int, threading.Event] = {}
_procs: dict[int, set[subprocess.Popen]] = {}
_current_job: contextvars.ContextVar[int | None] = contextvars.ContextVar("drama_current_job", default=None)


class JobCancelled(BaseException):
    """Raised inside the worker when the user cancelled the running job.

    Derives from BaseException so broad ``except Exception`` blocks in helpers never swallow it.
    """


def begin(job_id: int) -> threading.Event:
    with _lock:
        event = _events.setdefault(job_id, threading.Event())
        _procs.setdefault(job_id, set())
    _current_job.set(job_id)
    return event


def end(job_id: int) -> None:
    with _lock:
        _events.pop(job_id, None)
        _procs.pop(job_id, None)
    if _current_job.get() == job_id:
        _current_job.set(None)


def attach_thread(job_id: int) -> contextvars.Token:
    """Bind a worker thread (e.g. ThreadPoolExecutor) to an active job so subprocesses are killable."""
    return _current_job.set(job_id)


def detach_thread(token: contextvars.Token) -> None:
    try:
        _current_job.reset(token)
    except Exception:
        _current_job.set(None)


def current_job_id() -> int | None:
    return _current_job.get()


def is_cancelled(job_id: int | None = None) -> bool:
    job_id = job_id if job_id is not None else _current_job.get()
    if job_id is None:
        return False
    with _lock:
        event = _events.get(job_id)
    return bool(event and event.is_set())


def check(job_id: int | None = None) -> None:
    if is_cancelled(job_id):
        raise JobCancelled("ยกเลิกโดยผู้ใช้")


def active_jobs() -> list[int]:
    with _lock:
        return list(_events.keys())


def _kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if _IS_WINDOWS:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
            )
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except ProcessLookupError:
                return
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


def request_cancel(job_id: int) -> bool:
    """Flag the job as cancelled and kill its subprocesses. Returns True if the job was running here."""
    with _lock:
        event = _events.get(job_id)
        procs = list(_procs.get(job_id, ()))
    if event is None:
        return False
    event.set()
    for proc in procs:
        _kill_tree(proc)
    return True


def run(args: list[str], *, timeout: float | None = None) -> subprocess.CompletedProcess:
    """subprocess.run(check=True, capture_output=True, text=True) that is killable by request_cancel."""
    job_id = _current_job.get()
    check(job_id)
    kwargs: dict = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
    if _IS_WINDOWS:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(args, **kwargs)
    if job_id is not None:
        with _lock:
            _procs.setdefault(job_id, set()).add(proc)
    try:
        # Re-check in case cancel arrived between check() and registration.
        if job_id is not None and is_cancelled(job_id):
            _kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            proc.communicate()
            raise
    finally:
        if job_id is not None:
            with _lock:
                _procs.get(job_id, set()).discard(proc)
    if job_id is not None and is_cancelled(job_id):
        raise JobCancelled("ยกเลิกโดยผู้ใช้")
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, args, output=out, stderr=err)
    return subprocess.CompletedProcess(args, proc.returncode, out, err)
