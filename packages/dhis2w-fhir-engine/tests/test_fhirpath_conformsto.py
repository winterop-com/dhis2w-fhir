"""Tests for FHIRPath conformsTo function with no profiles loaded."""

import pytest

from dhis2w_fhir_engine.evaluation.context import EvaluationContext
from dhis2w_fhir_engine.evaluation.exceptions import FHIRPathError
from dhis2w_fhir_engine.evaluation.fhirpath.functions.fhir import fn_conforms_to


class TestConformsTo:
    """Test conformsTo function."""

    def test_a_profile_that_is_not_loaded_is_an_error(self) -> None:
        """What `meta.profile` claims is no evidence, and a profile nobody loaded cannot be judged."""
        profile = "http://hl7.org/fhir/us/core/StructureDefinition/us-core-patient"
        patient = {"resourceType": "Patient", "id": "123", "meta": {"profile": [profile]}}
        ctx = EvaluationContext(resource=patient)

        for canonical in (profile, f"{profile}|4.0.0", "http://trash"):
            with pytest.raises(FHIRPathError, match="Cannot resolve profile"):
                fn_conforms_to(ctx, [patient], canonical)

    def test_a_type_name_under_another_base_is_not_the_base_profile(self) -> None:
        """Only the binding's own canonicals are answered by type."""
        with pytest.raises(FHIRPathError, match="Cannot resolve profile"):
            fn_conforms_to(EvaluationContext(), [{"resourceType": "Patient"}], "http://example.org/fhir/Patient")

    def test_resource_without_profile(self) -> None:
        """Test resource without meta.profile checks base type."""
        patient = {
            "resourceType": "Patient",
            "id": "123",
        }
        ctx = EvaluationContext(resource=patient)

        # Should match base Patient profile
        result = fn_conforms_to(ctx, [patient], "http://hl7.org/fhir/StructureDefinition/Patient")
        assert result == [True]

    def test_resource_wrong_type(self) -> None:
        """Test resource doesn't conform to different type's profile."""
        patient = {
            "resourceType": "Patient",
            "id": "123",
        }
        ctx = EvaluationContext(resource=patient)

        # Patient shouldn't conform to Observation profile
        result = fn_conforms_to(ctx, [patient], "http://hl7.org/fhir/StructureDefinition/Observation")
        assert result == [False]

    def test_multiple_resources(self) -> None:
        """Test conformsTo answers for each resource."""
        resources = [{"resourceType": "Patient", "id": "1"}, {"resourceType": "Observation", "id": "2"}]
        result = fn_conforms_to(EvaluationContext(), resources, "http://hl7.org/fhir/StructureDefinition/Patient|4.0.1")
        assert result == [True, False]

    def test_non_dict_returns_false(self) -> None:
        """Test non-dict input returns false."""
        ctx = EvaluationContext()

        result = fn_conforms_to(ctx, ["not a resource", 123, None], "http://hl7.org/fhir/StructureDefinition/Patient")
        assert result == [False, False, False]

    def test_empty_collection(self) -> None:
        """Test empty collection returns empty result."""
        ctx = EvaluationContext()

        result = fn_conforms_to(ctx, [], "http://hl7.org/fhir/StructureDefinition/Patient")
        assert result == []

    def test_resource_without_resource_type(self) -> None:
        """Test dict without resourceType returns false."""
        data = {"id": "123", "name": "Test"}
        ctx = EvaluationContext()

        result = fn_conforms_to(ctx, [data], "http://hl7.org/fhir/StructureDefinition/Patient")
        assert result == [False]

    def test_common_base_profiles(self) -> None:
        """Test conformance to common base profiles."""
        resources = [
            {"resourceType": "Observation", "id": "1"},
            {"resourceType": "Condition", "id": "2"},
            {"resourceType": "Procedure", "id": "3"},
            {"resourceType": "Encounter", "id": "4"},
            {"resourceType": "MedicationRequest", "id": "5"},
        ]
        ctx = EvaluationContext()

        for resource in resources:
            resource_type = resource["resourceType"]
            profile = f"http://hl7.org/fhir/StructureDefinition/{resource_type}"
            result = fn_conforms_to(ctx, [resource], profile)
            assert result == [True], f"{resource_type} should conform to its base profile"
