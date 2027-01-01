"""Tests that a capture's identifier names its event, and that "already exists" counts only for the same submission."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest
from dhis2w_client.errors import Dhis2ApiError
from dhis2w_client.generated.v43.tracker import (
    TrackerAttribute,
    TrackerDataValue,
    TrackerEnrollment,
    TrackerEvent,
    TrackerTrackedEntity,
)
from dhis2w_fhir_engine.facade.conversion import capture_identifier_label, receipt_event_uid, response_event_uid
from dhis2w_fhir_engine.facade.conversion.schemas import ConversionResult, ConversionTargetKind
from dhis2w_fhir_engine.facade.forward import event_already_holds, payload_already_held
from dhis2w_fhir_engine.r4.resources import QuestionnaireResponse

_FORM = "http://example.org/fhir/Questionnaire/anc-visit"


def _response(response_id: str, *, value: str | None = None, form: str = _FORM) -> QuestionnaireResponse:
    """One response, named by an identifier where `value` is given."""
    body: dict[str, Any] = {"resourceType": "QuestionnaireResponse", "id": response_id, "status": "completed"}
    body["questionnaire"] = form
    if value is not None:
        body["identifier"] = {"system": "urn:example:clinic-app", "value": value}
    return QuestionnaireResponse.model_validate(body)


def test_one_identifier_names_one_event_whatever_receipt_carries_it() -> None:
    """Two receipts of one submission name the same event, so DHIS2 keeps one."""
    first = response_event_uid(_response("a" * 32, value="visit-0001"))
    second = response_event_uid(_response("b" * 32, value="visit-0001"))
    assert first == second
    assert first is not None and len(first) == 11


def test_another_identifier_or_another_form_names_another_event() -> None:
    """A new submission, or one form's numbering meeting another's, is a new event."""
    base = response_event_uid(_response("a" * 32, value="visit-0001"))
    assert response_event_uid(_response("a" * 32, value="visit-0002")) != base
    assert response_event_uid(_response("a" * 32, value="visit-0001", form=_FORM + "-other")) != base


def test_a_form_version_does_not_change_the_event() -> None:
    """The same submission sent against a newer version of its form is still the same visit."""
    plain = response_event_uid(_response("a" * 32, value="visit-0001"))
    assert response_event_uid(_response("a" * 32, value="visit-0001", form=_FORM + "|0.2.0")) == plain


def test_the_seed_a_draft_was_drawn_from_names_no_submission() -> None:
    """The capture screen submits every form on a drawn skeleton, so its seed identifier is no submission's name."""
    body: dict[str, Any] = {"resourceType": "QuestionnaireResponse", "id": "d" * 32, "status": "completed"}
    body["questionnaire"] = _FORM
    body["identifier"] = {"system": "http://example.org/fhir/demo/id/generate-seed", "value": "42"}
    response = QuestionnaireResponse.model_validate(body)
    assert capture_identifier_label(response) is None
    assert response_event_uid(response) == receipt_event_uid("d" * 32)


def test_without_an_identifier_the_receipt_names_the_event() -> None:
    """A response the client did not name is named by the receipt this server minted for it."""
    response = _response("c" * 32)
    assert capture_identifier_label(response) is None
    assert response_event_uid(response) == receipt_event_uid("c" * 32)


class _Reader:
    """A connection whose one read answers with a stored event, or fails."""

    def __init__(self, held: dict[str, Any] | None) -> None:
        self.held = held

    async def post_raw(self, path: str, body: Any = None, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Never called by the comparison."""
        raise AssertionError(path)

    async def get_raw(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Answer the read with the stored event, or as DHIS2 answers an event it does not hold."""
        if self.held is None:
            raise Dhis2ApiError(404, "not found", {})
        return self.held


def _event(value: str) -> TrackerEvent:
    """The event a capture posts."""
    return TrackerEvent(
        event="AbCdEfGhIjK",
        programStage="PsAncVisit1",
        orgUnit="DiszpKrYNg8",
        occurredAt=datetime(2026, 10, 31, 4, 0),
        dataValues=[TrackerDataValue(dataElement="DeWeight001", value=value)],
    )


def _held(value: str) -> dict[str, Any]:
    """The same event as DHIS2's read answers it."""
    return {
        "event": "AbCdEfGhIjK",
        "programStage": "PsAncVisit1",
        "orgUnit": "DiszpKrYNg8",
        "occurredAt": "2026-10-31T00:00:00.000",
        "dataValues": [{"dataElement": "DeWeight001", "value": value}],
    }


async def test_the_same_answers_as_dhis2_spells_them_are_the_same_submission() -> None:
    """DHIS2 may write a number or a date in its own form, and that is not a different capture."""
    assert await event_already_holds(_Reader(_held("62.0")), _event("62"))


async def test_other_answers_are_another_submission() -> None:
    """A reused identifier with different answers must not read as delivered."""
    assert not await event_already_holds(_Reader(_held("70")), _event("62"))


async def test_an_event_that_cannot_be_read_back_is_not_counted() -> None:
    """Nothing compared is nothing confirmed."""
    assert not await event_already_holds(_Reader(None), _event("62"))


async def test_a_stage_dhis2_fills_in_for_an_event_program_is_not_a_difference() -> None:
    """An event program's payload names no stage, and DHIS2 stores its one stage."""
    sent = _event("62").model_copy(update={"programStage": None})
    assert await event_already_holds(_Reader(_held("62")), sent)


async def test_the_same_answers_for_another_person_are_another_submission() -> None:
    """Two visits of one day with the same answers differ only in whose they are."""
    held = {**_held("62"), "enrollment": "EnPatient02", "trackedEntity": "TePatient02"}
    sent = _event("62").model_copy(update={"enrollment": "EnPatient01"})
    assert not await event_already_holds(_Reader(held), sent)
    assert await event_already_holds(_Reader(held), sent.model_copy(update={"enrollment": "EnPatient02"}))


class _Instance(_Reader):
    """A connection that answers each read from the objects it holds, by uid."""

    def __init__(self, objects: dict[str, dict[str, Any]], *, status: int = 404) -> None:
        super().__init__(None)
        self.objects = objects
        self.status = status
        self.reads: list[tuple[str, dict[str, Any]]] = []

    async def get_raw(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Answer with the object the path names, or with the status this instance fails under."""
        self.reads.append((path, params or {}))
        held = self.objects.get(path.rsplit("/", 1)[-1])
        if held is None:
            raise Dhis2ApiError(self.status, "no such object", {})
        return held


_PERSON = {
    "trackedEntity": "TePerson001",
    "trackedEntityType": "TetPerson01",
    "orgUnit": "DiszpKrYNg8",
    "attributes": [{"attribute": "TeaName0001", "value": "Ana"}, {"attribute": "TeaParity01", "value": "2"}],
}
_ENROLLMENT = {
    "enrollment": "EnPerson001",
    "trackedEntity": "TePerson001",
    "program": "PrAnc000001",
    "orgUnit": "DiszpKrYNg8",
    "enrolledAt": "2026-10-31T00:00:00.000",
    "attributes": [{"attribute": "TeaParity01", "value": "2"}],
}


def _registration() -> ConversionResult:
    """A registration creating one person and their enrollment."""
    return ConversionResult(
        target_kind=ConversionTargetKind.TRACKER,
        tracked_entity=TrackerTrackedEntity(
            trackedEntity="TePerson001",
            trackedEntityType="TetPerson01",
            orgUnit="DiszpKrYNg8",
            attributes=[TrackerAttribute(attribute="TeaName0001", value="Ana")],
            enrollments=[
                TrackerEnrollment(
                    enrollment="EnPerson001",
                    program="PrAnc000001",
                    orgUnit="DiszpKrYNg8",
                    enrolledAt=datetime(2026, 10, 31),
                    attributes=[TrackerAttribute(attribute="TeaParity01", value="2")],
                )
            ],
        ),
    )


async def test_a_registration_dhis2_holds_whole_has_landed() -> None:
    """The person and the enrollment are both there and both what was sent."""
    instance = _Instance({"TePerson001": _PERSON, "EnPerson001": _ENROLLMENT})
    assert await payload_already_held(instance, _registration())
    assert instance.reads[0][1]["program"] == "PrAnc000001"


async def test_a_registration_whose_enrollment_is_missing_has_not_landed() -> None:
    """DHIS2 answers a person it holds with "already exists" and creates nothing, the enrollment included."""
    assert not await payload_already_held(_Instance({"TePerson001": _PERSON}), _registration())


@pytest.mark.parametrize(
    ("uid", "changed"),
    [
        ("TePerson001", {"attributes": [{"attribute": "TeaName0001", "value": "Bea"}]}),
        ("TePerson001", {"orgUnit": "ImspTQPwCqd"}),
        ("EnPerson001", {"trackedEntity": "TePerson002"}),
        ("EnPerson001", {"program": "PrOther0001"}),
        ("EnPerson001", {"enrolledAt": "2026-11-01T00:00:00.000"}),
        ("EnPerson001", {"attributes": []}),
    ],
)
async def test_a_registration_dhis2_holds_differently_has_not_landed(uid: str, changed: dict[str, Any]) -> None:
    """A uid somebody else's record holds is not this capture arriving."""
    objects = {"TePerson001": _PERSON, "EnPerson001": _ENROLLMENT}
    objects[uid] = {**objects[uid], **changed}
    assert not await payload_already_held(_Instance(objects), _registration())


async def test_an_enrollment_of_a_person_dhis2_already_held_is_compared_on_its_own() -> None:
    """A linked registration creates the enrollment alone, so the enrollment alone is read back."""
    nested = _registration().tracked_entity
    assert nested is not None and nested.enrollments
    result = ConversionResult(
        target_kind=ConversionTargetKind.TRACKER_ENROLLMENT,
        enrollment=nested.enrollments[0].model_copy(update={"trackedEntity": "TePerson001"}),
    )
    instance = _Instance({"EnPerson001": _ENROLLMENT})
    assert await payload_already_held(instance, result)
    assert [path for path, _ in instance.reads] == ["/api/tracker/enrollments/EnPerson001"]


async def test_an_instance_that_fails_to_answer_has_not_said_the_capture_is_another() -> None:
    """A 503 is no answer about the object, so the drain stops and the receipt keeps its place."""
    with pytest.raises(Dhis2ApiError):
        await payload_already_held(_Instance({}, status=503), _registration())
