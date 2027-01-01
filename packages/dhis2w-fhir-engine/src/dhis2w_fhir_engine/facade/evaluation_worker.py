"""Evaluating a caller's source in a process of its own, which a deadline can end.

A source is a person's typing, and a short one can ask for more work than a server has: a pattern that
backtracks without end, a `repeat` that never settles, a cross join of everything with everything. Python
offers no way to stop a thread, and a pattern match holds the interpreter for as long as it runs, so the
serving process runs none of them itself. `evaluate_within_limits` hands the source to a worker process,
waits `EVALUATION_SECONDS`, and ends the process where the answer has not come.

The workers are kept between evaluations, because starting one costs more than most evaluations do. Each
runs this module as a program: one JSON ask per line in, one JSON answer per line out, until its input
closes. None of the serving process's environment reaches it beyond what Python needs to start.
"""

from __future__ import annotations

import atexit
import os
import subprocess
import sys
import threading
from typing import Any

from pydantic import BaseModel, ConfigDict

from dhis2w_fhir_engine.facade.evaluation import (
    DiagnosticKind,
    EvaluationDiagnostic,
    EvaluationLanguage,
    EvaluationOutcome,
    evaluate_source,
)
from dhis2w_fhir_engine.facade.refusals import EvaluatorBusyError

#: How long one evaluation may run before its process is ended.
EVALUATION_SECONDS = 10.0

#: How long a worker may take to start, which is the time Python needs to load the evaluator.
WORKER_START_SECONDS = 60.0

#: How many evaluations run at once, and how many more may wait for a turn before one is refused.
EVALUATION_WORKERS = 2
EVALUATIONS_WAITING = 8

#: The largest answer a worker hands back. A source can build a far larger value than it is long.
ANSWER_CHARACTERS = 10_000_000

#: The most memory a worker may hold, where the platform enforces one. Linux does; macOS does not.
WORKER_MEMORY_BYTES = 2 * 1024 * 1024 * 1024

#: What a worker writes once the evaluator is loaded and it can take a source.
_READY = "ready"

#: The environment a worker starts with: what Python needs, and no credential this process holds.
_INHERITED_VARIABLES = ("HOME", "LANG", "LC_ALL", "PATH", "PYTHONPATH", "SYSTEMROOT", "TEMP", "TMPDIR", "VIRTUAL_ENV")


class EvaluationAsk(BaseModel):
    """One evaluation as it crosses to a worker."""

    model_config = ConfigDict(frozen=True)

    language: EvaluationLanguage
    source: str
    subject: dict[str, Any] | None = None
    expression_name: str | None = None


class EvaluationWorker:
    """One process evaluating one source at a time."""

    def __init__(self) -> None:
        """Start the process, and wait until it has loaded the evaluator."""
        self._process = subprocess.Popen(  # noqa: S603 - this interpreter, running this module
            [sys.executable, "-m", __name__],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={name: os.environ[name] for name in _INHERITED_VARIABLES if name in os.environ},
            text=True,
            encoding="utf-8",
        )
        if self._answer(None, WORKER_START_SECONDS) != _READY:
            self.close()
            raise EvaluatorBusyError("the evaluator did not start")

    def evaluate(self, ask: EvaluationAsk, seconds: float) -> EvaluationOutcome | None:
        """Answer one ask, or None where the process was ended at the deadline or ended itself."""
        answer = self._answer(ask.model_dump_json(), seconds)
        return None if answer == "" else EvaluationOutcome.model_validate_json(answer)

    @property
    def is_running(self) -> bool:
        """Whether the process can take another source."""
        return self._process.poll() is None

    def close(self) -> None:
        """End the process and release its pipes."""
        self._process.kill()
        self._process.wait()
        for pipe in (self._process.stdin, self._process.stdout):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    continue

    def _answer(self, line: str | None, seconds: float) -> str:
        """Write one line and read one back, or an empty string once the deadline has ended the process."""
        if self._process.stdin is None or self._process.stdout is None:
            return ""
        deadline = threading.Timer(seconds, self._process.kill)
        deadline.daemon = True
        deadline.start()
        try:
            if line is not None:
                self._process.stdin.write(line + "\n")
                self._process.stdin.flush()
            answer = self._process.stdout.readline()
            return answer.rstrip("\n") if answer.endswith("\n") else ""
        except OSError:
            return ""
        finally:
            deadline.cancel()


class EvaluationWorkers:
    """The workers one serving process evaluates through, started when they are first needed."""

    def __init__(self, *, workers: int = EVALUATION_WORKERS, waiting: int = EVALUATIONS_WAITING) -> None:
        """Hold no process yet."""
        self._turns = threading.BoundedSemaphore(workers)
        self._places = threading.BoundedSemaphore(workers + waiting)
        self._lock = threading.Lock()
        self._idle: list[EvaluationWorker] = []

    def evaluate(self, ask: EvaluationAsk, seconds: float) -> EvaluationOutcome:
        """Evaluate one ask within its deadline, refusing it where too many are already waiting."""
        if not self._places.acquire(blocking=False):
            raise EvaluatorBusyError("too many evaluations are already waiting")
        try:
            with self._turns:
                return self._evaluate(ask, seconds)
        finally:
            self._places.release()

    def close(self) -> None:
        """End every idle worker."""
        with self._lock:
            idle, self._idle = self._idle, []
        for worker in idle:
            worker.close()

    def _evaluate(self, ask: EvaluationAsk, seconds: float) -> EvaluationOutcome:
        """Run one ask on an idle worker or a new one, keeping the worker where it is still running."""
        worker = self._take()
        outcome: EvaluationOutcome | None = None
        try:
            outcome = worker.evaluate(ask, seconds)
        finally:
            if outcome is not None and worker.is_running:
                with self._lock:
                    self._idle.append(worker)
            else:
                worker.close()
        return outcome if outcome is not None else _stopped(ask.language, seconds)

    def _take(self) -> EvaluationWorker:
        """One worker that is running: an idle one, or a new one."""
        while True:
            with self._lock:
                worker = self._idle.pop() if self._idle else None
            if worker is None:
                return EvaluationWorker()
            if worker.is_running:
                return worker
            worker.close()


_workers = EvaluationWorkers()
atexit.register(_workers.close)


def evaluate_within_limits(
    language: EvaluationLanguage,
    source: str,
    subject: dict[str, Any] | None = None,
    expression_name: str | None = None,
    *,
    seconds: float = EVALUATION_SECONDS,
) -> EvaluationOutcome:
    """Answer what `evaluate_source` answers, or a diagnostic saying the evaluation was stopped.

    This blocks for as long as the evaluation runs, so an async caller runs it off the event loop.
    """
    ask = EvaluationAsk(language=language, source=source, subject=subject, expression_name=expression_name)
    return _workers.evaluate(ask, seconds)


def _stopped(language: EvaluationLanguage, seconds: float) -> EvaluationOutcome:
    """The answer to an evaluation that used up its time or its memory."""
    return _refused(language, f"the evaluation was stopped: it did not finish within {seconds:g} seconds")


def _refused(language: EvaluationLanguage, message: str) -> EvaluationOutcome:
    """One outcome carrying one evaluation diagnostic and no result."""
    return EvaluationOutcome(
        language=language, diagnostics=(EvaluationDiagnostic(kind=DiagnosticKind.EVALUATION, message=message),)
    )


def _limit_memory() -> None:
    """Hold this process to `WORKER_MEMORY_BYTES`, so a value that grows without end fails in here alone."""
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (WORKER_MEMORY_BYTES, WORKER_MEMORY_BYTES))
    except (ImportError, OSError, ValueError):
        return


def serve_evaluations() -> None:
    """Answer asks from standard input until it closes, which is what this module does as a program."""
    _limit_memory()
    print(_READY, flush=True)
    for line in sys.stdin:
        ask = EvaluationAsk.model_validate_json(line)
        answer = evaluate_source(ask.language, ask.source, ask.subject, ask.expression_name).model_dump_json()
        if len(answer) > ANSWER_CHARACTERS:
            answer = _refused(ask.language, "the evaluation answered more than this server sends").model_dump_json()
        print(answer, flush=True)


if __name__ == "__main__":
    serve_evaluations()
