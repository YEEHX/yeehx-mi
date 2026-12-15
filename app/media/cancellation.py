"""Request-owned cancellation for preview decoders; background exports are unaffected."""
from __future__ import annotations

import os
import signal
import subprocess
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar

_EVENT = ContextVar("preview_cancel_event", default=None)


class PreviewCancelled(RuntimeError):
    pass


@contextmanager
def scope(event):
    token = _EVENT.set(event)
    try:
        checkpoint()
        yield
    finally:
        _EVENT.reset(token)


def checkpoint():
    event = _EVENT.get()
    if event is not None and event.is_set():
        raise PreviewCancelled("预览已关闭")


def run(command, *, timeout=None, capture_output=False, **kwargs):
    """subprocess.run-compatible subset used by our read-only decoders."""
    if _EVENT.get() is None:
        return subprocess.run(command, timeout=timeout, capture_output=capture_output, **kwargs)
    checkpoint()
    if capture_output:
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if os.name != "nt":
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(command, **kwargs)
    deadline = time.monotonic() + timeout if timeout is not None else None
    try:
        while True:
            checkpoint()
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(command, timeout)
            try:
                stdout, stderr = proc.communicate(timeout=0.08)
                checkpoint()
                return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                continue
    finally:
        if proc.poll() is None:
            with suppress(ProcessLookupError):
                if os.name != "nt":
                    os.killpg(proc.pid, signal.SIGTERM)
                else:
                    proc.terminate()
            try:
                proc.communicate(timeout=0.5)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    if os.name != "nt":
                        os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                proc.communicate()
