"""Shared bounded subprocess runner for controlled provider adapters."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import subprocess
import threading
from time import monotonic
from typing import BinaryIO, Protocol


class ProcessLimits(Protocol):
    timeout_ms: int
    max_input_bytes: int
    max_output_bytes: int
    poll_interval_ms: int


@dataclass(frozen=True, slots=True)
class ProcessOutcome:
    status: str
    reason_code: str
    exit_code: int | None
    duration_ms: int
    input_bytes: int
    stdout_bytes: int
    stderr_bytes: int
    stdout: bytes = field(repr=False)
    stderr: bytes = field(repr=False)
    timed_out: bool = False
    cancelled: bool = False
    output_limited: bool = False
    simulated: bool = False


def run_bounded_process(
    command: tuple[str, ...],
    input_data: bytes,
    *,
    cwd: Path,
    environment: dict[str, str],
    limits: ProcessLimits,
    cancel_event: threading.Event,
    success_reason: str,
) -> ProcessOutcome:
    """Run one explicit command without a shell and bound all byte streams."""

    if not command or not Path(command[0]).is_absolute():
        raise ValueError("process executable must use an absolute path")
    if len(input_data) > limits.max_input_bytes:
        raise ValueError("process input exceeds the configured limit")
    started = monotonic()
    try:
        process = subprocess.Popen(
            list(command),
            shell=False,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=environment,
        )
    except OSError:
        return ProcessOutcome(
            status="failed",
            reason_code="process_spawn_failed",
            exit_code=None,
            duration_ms=_elapsed_ms(started),
            input_bytes=len(input_data),
            stdout_bytes=0,
            stderr_bytes=0,
            stdout=b"",
            stderr=b"",
        )

    stdout_buffer = bytearray()
    stderr_buffer = bytearray()
    observed = {"stdout": 0, "stderr": 0}
    lock = threading.Lock()
    output_limit = threading.Event()
    readers = (
        threading.Thread(
            target=_read_bounded,
            args=(
                process.stdout,
                stdout_buffer,
                "stdout",
                observed,
                lock,
                output_limit,
                limits.max_output_bytes,
            ),
            daemon=True,
        ),
        threading.Thread(
            target=_read_bounded,
            args=(
                process.stderr,
                stderr_buffer,
                "stderr",
                observed,
                lock,
                output_limit,
                limits.max_output_bytes,
            ),
            daemon=True,
        ),
    )
    writer = threading.Thread(
        target=_write_input,
        args=(process.stdin, input_data),
        daemon=True,
    )
    for reader in readers:
        reader.start()
    writer.start()

    terminal_reason: str | None = None
    try:
        while process.poll() is None:
            if cancel_event.is_set():
                terminal_reason = "cancelled"
                process.kill()
                break
            if output_limit.is_set():
                terminal_reason = "output_limit_exceeded"
                process.kill()
                break
            if _elapsed_ms(started) >= limits.timeout_ms:
                terminal_reason = "execution_timeout"
                process.kill()
                break
            cancel_event.wait(limits.poll_interval_ms / 1000)
    except KeyboardInterrupt:
        terminal_reason = "cancelled"
        process.kill()
    finally:
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        writer.join(timeout=1)
        for reader in readers:
            reader.join(timeout=1)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None and not stream.closed:
                stream.close()

    if output_limit.is_set():
        terminal_reason = "output_limit_exceeded"
    exit_code = process.returncode
    if terminal_reason == "cancelled":
        status = "cancelled"
    elif terminal_reason == "execution_timeout":
        status = "timed-out"
    elif terminal_reason == "output_limit_exceeded":
        status = "failed"
    elif exit_code == 0:
        status = "succeeded"
        terminal_reason = success_reason
    else:
        status = "failed"
        terminal_reason = "process_nonzero_exit"
    return ProcessOutcome(
        status=status,
        reason_code=terminal_reason,
        exit_code=exit_code,
        duration_ms=_elapsed_ms(started),
        input_bytes=len(input_data),
        stdout_bytes=observed["stdout"],
        stderr_bytes=observed["stderr"],
        stdout=bytes(stdout_buffer),
        stderr=bytes(stderr_buffer),
        timed_out=status == "timed-out",
        cancelled=status == "cancelled",
        output_limited=terminal_reason == "output_limit_exceeded",
    )


def _read_bounded(
    stream: BinaryIO | None,
    buffer: bytearray,
    name: str,
    observed: dict[str, int],
    lock: threading.Lock,
    limit_event: threading.Event,
    maximum: int,
) -> None:
    if stream is None:
        return
    while not limit_event.is_set():
        chunk = stream.read(8192)
        if not chunk:
            break
        with lock:
            observed[name] += len(chunk)
            captured_total = len(buffer)
            other_total = sum(observed.values()) - observed[name]
            remaining = max(0, maximum - other_total - captured_total)
            if remaining:
                buffer.extend(chunk[:remaining])
            if sum(observed.values()) > maximum:
                limit_event.set()
                break


def _write_input(stream: BinaryIO | None, input_data: bytes) -> None:
    if stream is None:
        return
    try:
        stream.write(input_data)
        stream.flush()
    except (BrokenPipeError, OSError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _elapsed_ms(started: float) -> int:
    return max(0, int((monotonic() - started) * 1000))
