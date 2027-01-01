"""Tests for the processes a caller's source is evaluated in: the deadline, the queue, and what reaches them."""

from __future__ import annotations

import subprocess
import threading
import time

import pytest

from dhis2w_fhir_engine.facade.evaluation import EvaluationLanguage, EvaluationOutcome
from dhis2w_fhir_engine.facade.evaluation_worker import (
    EvaluationAsk,
    EvaluationWorker,
    EvaluationWorkers,
    evaluate_within_limits,
)
from dhis2w_fhir_engine.facade.refusals import EvaluatorBusyError

#: A pattern that backtracks for far longer than any test waits, holding the interpreter while it does.
ENDLESS = "'" + "a" * 40 + "!'.matches('(a+)+$')"


def test_an_expression_is_answered_as_it_is_in_process() -> None:
    """The process boundary is not visible in an answer."""
    outcome = evaluate_within_limits(
        EvaluationLanguage.FHIRPATH, "name.family", {"resourceType": "Patient", "name": [{"family": "Ada"}]}
    )

    assert outcome.diagnostics == ()
    assert outcome.results[0].values == ("Ada",)


def test_an_evaluation_past_its_deadline_is_stopped_and_the_next_one_answers() -> None:
    """The process is ended, this one keeps running meanwhile, and a new worker takes the next source."""
    answered: list[EvaluationOutcome] = []
    started = time.monotonic()
    thread = threading.Thread(
        target=lambda: answered.append(evaluate_within_limits(EvaluationLanguage.FHIRPATH, ENDLESS, seconds=1.0))
    )
    thread.start()
    turns = 0
    while thread.is_alive():
        time.sleep(0.01)
        turns += 1
    elapsed = time.monotonic() - started

    assert elapsed < 30
    assert turns > 3
    assert "did not finish within 1 seconds" in answered[0].diagnostics[0].message
    assert evaluate_within_limits(EvaluationLanguage.FHIRPATH, "1 + 1").results[0].values == (2,)


def test_more_evaluations_than_may_wait_are_refused() -> None:
    """A queue without an end is a server that answers nobody."""
    workers = EvaluationWorkers(workers=1, waiting=0)
    ask = EvaluationAsk(language=EvaluationLanguage.FHIRPATH, source=ENDLESS)
    running = threading.Thread(target=lambda: workers.evaluate(ask, 1.0))
    running.start()
    time.sleep(0.2)

    with pytest.raises(EvaluatorBusyError):
        workers.evaluate(ask, 1.0)

    running.join()
    workers.close()


def test_no_credential_this_process_holds_reaches_a_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """A source runs beside nothing worth reading."""
    monkeypatch.setenv("DHIS2_PAT", "secret")
    environments: list[dict[str, str]] = []
    original = subprocess.Popen

    def recording(*arguments: object, **options: object) -> object:
        """Start the process, keeping what it was started with."""
        environment = options["env"]
        assert isinstance(environment, dict)
        environments.append(environment)
        return original(*arguments, **options)  # type: ignore[call-overload]

    monkeypatch.setattr(subprocess, "Popen", recording)
    worker = EvaluationWorker()
    worker.close()

    assert environments
    assert "DHIS2_PAT" not in environments[0]
