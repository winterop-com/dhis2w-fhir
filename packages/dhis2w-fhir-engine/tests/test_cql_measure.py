"""Tests for CQL measure evaluation.

Tests the MeasureEvaluator class for evaluating clinical quality measures.
"""

from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

import pytest

from dhis2w_fhir_engine.evaluation.cql import (
    CQLEvaluator,
)
from dhis2w_fhir_engine.evaluation.cql.types import CQLInterval
from dhis2w_fhir_engine.evaluation.types import FHIRDate, FHIRDateTime
from dhis2w_fhir_engine.r4 import (
    InMemoryDataSource,
    MeasureEvaluator,
    MeasureScoring,
    PopulationType,
)
from dhis2w_fhir_engine.r4.measure import (
    EVALUATION_ERROR_EXTENSION_URL,
    MEASURE_POPULATION_SYSTEM,
    EvaluationErrorKind,
    GroupResult,
    MeasureGroup,
    MeasurePopulation,
    MeasureReport,
    PatientGroupResult,
    PatientResult,
    PopulationCount,
    StratifierResult,
    nest_populations,
)
from dhis2w_fhir_engine.r4.resources import DATA_ABSENT_REASON_EXTENSION_URL, Period

# ============================================================================
# Test Data
# ============================================================================


def create_patient(patient_id: str, age: int, gender: str = "male") -> dict:
    """Create a test patient of the given age, whatever day of the year the tests run on."""
    birth_year = datetime.now().year - age
    return {
        "resourceType": "Patient",
        "id": patient_id,
        "gender": gender,
        "birthDate": f"{birth_year}-01-01",
    }


def create_condition(patient_id: str, code: str, system: str = "http://snomed.info/sct") -> dict:
    """Create a condition for a patient."""
    return {
        "resourceType": "Condition",
        "id": f"cond-{patient_id}-{code}",
        "subject": {"reference": f"Patient/{patient_id}"},
        "code": {"coding": [{"system": system, "code": code}]},
    }


def create_observation(patient_id: str, code: str, value: float, unit: str = "mg/dL") -> dict:
    """Create an observation for a patient."""
    return {
        "resourceType": "Observation",
        "id": f"obs-{patient_id}-{code}",
        "status": "final",
        "subject": {"reference": f"Patient/{patient_id}"},
        "code": {"coding": [{"system": "http://loinc.org", "code": code}]},
        "valueQuantity": {"value": value, "unit": unit},
    }


# ============================================================================
# MeasureEvaluator Basic Tests
# ============================================================================


class TestMeasureEvaluatorBasic:
    """Basic MeasureEvaluator tests."""

    def test_create_measure_evaluator(self) -> None:
        """Test creating a MeasureEvaluator."""
        evaluator = MeasureEvaluator()
        assert evaluator._evaluator is not None
        assert evaluator._library is None
        assert evaluator._groups == []

    def test_create_with_cql_evaluator(self) -> None:
        """Test creating with existing CQL evaluator."""
        cql = CQLEvaluator()
        evaluator = MeasureEvaluator(cql_evaluator=cql)
        assert evaluator._evaluator is cql

    def test_create_with_data_source(self) -> None:
        """Test creating with data source."""
        ds = InMemoryDataSource()
        evaluator = MeasureEvaluator(data_source=ds)
        assert evaluator._evaluator._data_source is ds

    def test_load_measure(self) -> None:
        """Test loading a measure from CQL source."""
        evaluator = MeasureEvaluator()
        library = evaluator.load_measure("""
            library TestMeasure version '1.0'

            define "Initial Population":
                true

            define "Denominator":
                true

            define "Numerator":
                true
        """)
        assert library is not None
        assert library.name == "TestMeasure"
        assert evaluator._library is library

    def test_detect_populations(self) -> None:
        """Test automatic population detection."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure("""
            library TestMeasure version '1.0'

            define "Initial Population":
                true

            define "Denominator":
                true

            define "Numerator":
                true

            define "Denominator Exclusion":
                false
        """)

        assert len(evaluator._groups) == 1
        group = evaluator._groups[0]
        pop_types = [p.type for p in group.populations]

        assert PopulationType.INITIAL_POPULATION in pop_types
        assert PopulationType.DENOMINATOR in pop_types
        assert PopulationType.NUMERATOR in pop_types
        assert PopulationType.DENOMINATOR_EXCLUSION in pop_types

    def test_detect_stratifiers(self) -> None:
        """Test automatic stratifier detection."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure("""
            library TestMeasure version '1.0'

            define "Initial Population":
                true

            define "Stratifier 1":
                'Group A'

            define "Stratification by Gender":
                'Male'
        """)

        assert len(evaluator._groups) == 1
        assert "Stratifier 1" in evaluator._groups[0].stratifiers
        assert "Stratification by Gender" in evaluator._groups[0].stratifiers

    def test_set_scoring(self) -> None:
        """Test setting measure scoring type."""
        evaluator = MeasureEvaluator()
        evaluator.set_scoring(MeasureScoring.COHORT)
        assert evaluator._scoring == MeasureScoring.COHORT

    def test_add_population(self) -> None:
        """Test manually adding a population."""
        evaluator = MeasureEvaluator()
        evaluator.add_population(
            PopulationType.INITIAL_POPULATION,
            "MyInitialPop",
            group_id="group1",
        )

        assert len(evaluator._groups) == 1
        assert evaluator._groups[0].id == "group1"
        assert len(evaluator._groups[0].populations) == 1
        assert evaluator._groups[0].populations[0].definition == "MyInitialPop"

    def test_add_stratifier(self) -> None:
        """Test manually adding a stratifier."""
        evaluator = MeasureEvaluator()
        evaluator.add_stratifier("AgeGroup", group_id="group1")

        assert len(evaluator._groups) == 1
        assert "AgeGroup" in evaluator._groups[0].stratifiers


# ============================================================================
# Patient Evaluation Tests
# ============================================================================


class TestPatientEvaluation:
    """Tests for single patient evaluation."""

    def test_evaluate_patient_basic(self) -> None:
        """Test basic patient evaluation."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure("""
            library TestMeasure version '1.0'

            define "Initial Population":
                true

            define "Denominator":
                true

            define "Numerator":
                true
        """)

        patient = create_patient("p1", 45)
        result = evaluator.evaluate_patient(patient)

        assert result.patient_id == "p1"
        assert result.populations_for("default")["initial-population"] is True
        assert result.populations_for("default")["denominator"] is True
        assert result.populations_for("default")["numerator"] is True

    def test_evaluate_patient_with_conditions(self) -> None:
        """Test patient evaluation with conditional logic."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure("""
            library TestMeasure version '1.0'

            define "Initial Population":
                AgeInYears() >= 18

            define "Denominator":
                "Initial Population"

            define "Numerator":
                AgeInYears() >= 40
        """)

        # Adult under 40
        patient1 = create_patient("p1", 25)
        result1 = evaluator.evaluate_patient(patient1)
        assert result1.populations_for("default")["initial-population"] is True
        assert result1.populations_for("default")["numerator"] is False

        # Adult 40+
        patient2 = create_patient("p2", 50)
        result2 = evaluator.evaluate_patient(patient2)
        assert result2.populations_for("default")["initial-population"] is True
        assert result2.populations_for("default")["numerator"] is True

        # Minor
        patient3 = create_patient("p3", 15)
        result3 = evaluator.evaluate_patient(patient3)
        assert result3.populations_for("default")["initial-population"] is False

    def test_evaluate_patient_with_exclusions(self) -> None:
        """Test patient evaluation with exclusions."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure("""
            library TestMeasure version '1.0'

            define "Initial Population":
                true

            define "Denominator":
                true

            define "Denominator Exclusion":
                AgeInYears() > 85

            define "Numerator":
                true
        """)

        # Regular patient
        patient1 = create_patient("p1", 50)
        result1 = evaluator.evaluate_patient(patient1)
        assert result1.populations_for("default")["denominator-exclusion"] is False

        # Elderly patient (excluded)
        patient2 = create_patient("p2", 90)
        result2 = evaluator.evaluate_patient(patient2)
        assert result2.populations_for("default")["denominator-exclusion"] is True

    def test_evaluate_patient_with_stratifier(self) -> None:
        """Test patient evaluation with stratifier."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure("""
            library TestMeasure version '1.0'

            define "Initial Population":
                true

            define "Stratifier Age Group":
                if AgeInYears() < 40 then 'Under 40'
                else if AgeInYears() < 65 then '40-64'
                else '65+'
        """)

        patient1 = create_patient("p1", 30)
        result1 = evaluator.evaluate_patient(patient1)
        assert result1.stratifier_values_for("default")["Stratifier Age Group"] == "Under 40"

        patient2 = create_patient("p2", 50)
        result2 = evaluator.evaluate_patient(patient2)
        assert result2.stratifier_values_for("default")["Stratifier Age Group"] == "40-64"

        patient3 = create_patient("p3", 70)
        result3 = evaluator.evaluate_patient(patient3)
        assert result3.stratifier_values_for("default")["Stratifier Age Group"] == "65+"

    def test_evaluate_patient_no_measure_loaded(self) -> None:
        """Test error when no measure is loaded."""
        evaluator = MeasureEvaluator()
        patient = create_patient("p1", 45)

        with pytest.raises(ValueError, match="No measure loaded"):
            evaluator.evaluate_patient(patient)


# ============================================================================
# Population Evaluation Tests
# ============================================================================


class TestPopulationEvaluation:
    """Tests for population evaluation."""

    def test_evaluate_population_basic(self) -> None:
        """Test basic population evaluation."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure("""
            library TestMeasure version '1.0'

            define "Initial Population":
                true

            define "Denominator":
                true

            define "Numerator":
                AgeInYears() >= 40
        """)

        patients = [
            create_patient("p1", 30),
            create_patient("p2", 45),
            create_patient("p3", 55),
            create_patient("p4", 25),
        ]

        report = evaluator.evaluate_population(patients)

        assert report.measure_id == "TestMeasure"
        assert len(report.patient_results) == 4
        assert len(report.groups) == 1

        group = report.groups[0]
        assert group.populations["initial-population"].count == 4
        assert group.populations["denominator"].count == 4
        assert group.populations["numerator"].count == 2  # Only p2 and p3

    def test_evaluate_population_with_exclusions(self) -> None:
        """Test population evaluation with exclusions."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure("""
            library TestMeasure version '1.0'

            define "Initial Population":
                AgeInYears() >= 18

            define "Denominator":
                "Initial Population"

            define "Denominator Exclusion":
                AgeInYears() > 85

            define "Numerator":
                AgeInYears() >= 40 and AgeInYears() <= 85
        """)

        patients = [
            create_patient("p1", 15),  # Minor - not in IP
            create_patient("p2", 30),  # Adult - IP, Denom, not Num
            create_patient("p3", 50),  # Adult - IP, Denom, Num
            create_patient("p4", 90),  # Elderly - IP, Denom, Excl
        ]

        report = evaluator.evaluate_population(patients)
        group = report.groups[0]

        assert group.populations["initial-population"].count == 3  # All adults
        assert group.populations["denominator"].count == 3
        assert group.populations["denominator-exclusion"].count == 1  # p4
        assert group.populations["numerator"].count == 1  # p3

    def test_proportion_score_calculation(self) -> None:
        """Test proportion measure score calculation."""
        evaluator = MeasureEvaluator()
        evaluator.set_scoring(MeasureScoring.PROPORTION)
        evaluator.load_measure("""
            library TestMeasure version '1.0'

            define "Initial Population":
                true

            define "Denominator":
                true

            define "Numerator":
                AgeInYears() >= 50
        """)

        patients = [
            create_patient("p1", 30),
            create_patient("p2", 40),
            create_patient("p3", 50),
            create_patient("p4", 60),
        ]

        report = evaluator.evaluate_population(patients)
        group = report.groups[0]

        # 2 in numerator, 4 in denominator = 0.5
        assert group.measure_score == 0.5

    def test_proportion_score_with_exclusions(self) -> None:
        """Test proportion score with exclusions."""
        evaluator = MeasureEvaluator()
        evaluator.set_scoring(MeasureScoring.PROPORTION)
        evaluator.load_measure("""
            library TestMeasure version '1.0'

            define "Initial Population":
                true

            define "Denominator":
                true

            define "Denominator Exclusion":
                AgeInYears() > 80

            define "Numerator":
                AgeInYears() >= 50 and AgeInYears() <= 80
        """)

        patients = [
            create_patient("p1", 30),  # Denom, not Num
            create_patient("p2", 50),  # Denom, Num
            create_patient("p3", 60),  # Denom, Num
            create_patient("p4", 85),  # Excluded from denom
        ]

        report = evaluator.evaluate_population(patients)
        group = report.groups[0]

        # Denom = 4, Excl = 1, effective denom = 3
        # Num = 2 (p2, p3 - ages 50-80, p4 excluded by numerator criteria)
        # Score = 2 / 3 = 0.6667
        assert group.measure_score == pytest.approx(0.6667, rel=0.01)

    def test_population_stratification(self) -> None:
        """Test population evaluation with stratification."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure("""
            library TestMeasure version '1.0'

            define "Initial Population":
                true

            define "Denominator":
                true

            define "Numerator":
                AgeInYears() >= 50

            define "Stratifier Age Group":
                if AgeInYears() < 50 then 'Under 50'
                else '50+'
        """)

        patients = [
            create_patient("p1", 30),
            create_patient("p2", 40),
            create_patient("p3", 55),
            create_patient("p4", 65),
        ]

        report = evaluator.evaluate_population(patients)
        group = report.groups[0]

        assert "Stratifier Age Group" in group.stratifiers
        strat_results = group.stratifiers["Stratifier Age Group"]

        # Find results by value
        under_50 = next(s for s in strat_results if s.value == "Under 50")
        over_50 = next(s for s in strat_results if s.value == "50+")

        assert under_50.populations["initial-population"].count == 2
        assert under_50.populations["numerator"].count == 0

        assert over_50.populations["initial-population"].count == 2
        assert over_50.populations["numerator"].count == 2

    def test_evaluate_population_no_measure_loaded(self) -> None:
        """Test error when no measure is loaded."""
        evaluator = MeasureEvaluator()
        patients = [create_patient("p1", 45)]

        with pytest.raises(ValueError, match="No measure loaded"):
            evaluator.evaluate_population(patients)


# ============================================================================
# MeasureReport Tests
# ============================================================================


class TestMeasureReport:
    """Tests for MeasureReport class."""

    def test_measure_report_to_fhir_basic(self) -> None:
        """Test converting MeasureReport to FHIR."""
        report = MeasureReport(
            measure_id="TestMeasure",
            period_start=datetime(2024, 1, 1, tzinfo=UTC),
            period_end=datetime(2024, 12, 31, tzinfo=UTC),
        )

        fhir = report.to_fhir()

        assert fhir["resourceType"] == "MeasureReport"
        assert fhir["status"] == "complete"
        assert fhir["type"] == "summary"
        assert fhir["measure"] == "TestMeasure"
        assert "period" in fhir
        assert fhir["period"] == {"start": "2024-01-01T00:00:00+00:00", "end": "2024-12-31T00:00:00+00:00"}

    def test_measure_report_to_fhir_with_populations(self) -> None:
        """Test converting MeasureReport with populations to FHIR."""
        group_result = GroupResult(
            id="group1",
            populations={
                "initial-population": PopulationCount(type=PopulationType.INITIAL_POPULATION, count=100),
                "denominator": PopulationCount(type=PopulationType.DENOMINATOR, count=80),
                "numerator": PopulationCount(type=PopulationType.NUMERATOR, count=60),
            },
            measure_score=0.75,
        )

        report = MeasureReport(
            measure_id="TestMeasure",
            groups=[group_result],
        )

        fhir = report.to_fhir()

        assert "group" in fhir
        assert len(fhir["group"]) == 1

        group = fhir["group"][0]
        assert group["id"] == "group1"
        assert "population" in group
        assert len(group["population"]) == 3
        assert group["measureScore"]["value"] == 0.75

    def test_measure_report_to_fhir_with_stratifiers(self) -> None:
        """Test converting MeasureReport with stratifiers to FHIR."""
        strat_result = StratifierResult(
            value="Male",
            populations={
                "initial-population": PopulationCount(type=PopulationType.INITIAL_POPULATION, count=50),
            },
        )

        group_result = GroupResult(
            id="group1",
            populations={
                "initial-population": PopulationCount(type=PopulationType.INITIAL_POPULATION, count=100),
            },
            stratifiers={"Gender": [strat_result]},
        )

        report = MeasureReport(
            measure_id="TestMeasure",
            groups=[group_result],
        )

        fhir = report.to_fhir()

        group = fhir["group"][0]
        assert "stratifier" in group
        assert len(group["stratifier"]) == 1
        assert group["stratifier"][0]["code"][0]["text"] == "Gender"
        assert len(group["stratifier"][0]["stratum"]) == 1


# ============================================================================
# Data Classes Tests
# ============================================================================


class TestDataClasses:
    """Tests for measure data classes."""

    def test_population_type_values(self) -> None:
        """Test PopulationType enum values."""
        assert PopulationType.INITIAL_POPULATION.value == "initial-population"
        assert PopulationType.NUMERATOR.value == "numerator"
        assert PopulationType.DENOMINATOR.value == "denominator"

    def test_measure_scoring_values(self) -> None:
        """Test MeasureScoring enum values."""
        assert MeasureScoring.PROPORTION.value == "proportion"
        assert MeasureScoring.RATIO.value == "ratio"
        assert MeasureScoring.COHORT.value == "cohort"

    def test_measure_population(self) -> None:
        """Test the MeasurePopulation model."""
        pop = MeasurePopulation(
            type=PopulationType.NUMERATOR,
            definition="MyNumerator",
            description="Test numerator",
        )
        assert pop.type == PopulationType.NUMERATOR
        assert pop.definition == "MyNumerator"
        assert pop.description == "Test numerator"

    def test_measure_group(self) -> None:
        """Test the MeasureGroup model."""
        group = MeasureGroup(
            id="group1",
            populations=[MeasurePopulation(type=PopulationType.INITIAL_POPULATION, definition="IP")],
            stratifiers=["AgeGroup"],
        )
        assert group.id == "group1"
        assert len(group.populations) == 1
        assert len(group.stratifiers) == 1

    def test_patient_result(self) -> None:
        """Test the PatientResult model."""
        result = PatientResult(
            patient_id="p1",
            groups={
                "default": PatientGroupResult(
                    group_id="default",
                    populations={"initial-population": True, "numerator": False},
                    stratifier_values={"AgeGroup": "40-64"},
                )
            },
        )
        assert result.patient_id == "p1"
        assert result.populations_for("default")["initial-population"] is True
        assert result.stratifier_values_for("default")["AgeGroup"] == "40-64"

    def test_population_count(self) -> None:
        """Test the PopulationCount model."""
        count = PopulationCount(
            type=PopulationType.NUMERATOR,
            count=10,
            patients=["p1", "p2", "p3"],
        )
        assert count.type == PopulationType.NUMERATOR
        assert count.count == 10
        assert len(count.patients) == 3


# ============================================================================
# Integration Tests
# ============================================================================


class TestMeasureIntegration:
    """Integration tests with data sources."""

    def test_measure_with_retrieve(self) -> None:
        """Test measure evaluation with retrieve operations."""
        # Create data source with patient and conditions
        ds = InMemoryDataSource()
        patient = create_patient("p1", 50)
        ds.add_resource(patient)
        ds.add_resource(create_condition("p1", "44054006"))  # Diabetes

        evaluator = MeasureEvaluator(data_source=ds)
        evaluator.load_measure("""
            library DiabetesMeasure version '1.0'
            using FHIR version '4.0.1'

            context Patient

            define "Initial Population":
                AgeInYears() >= 18

            define "Denominator":
                "Initial Population"

            define "Numerator":
                exists([Condition])
        """)

        result = evaluator.evaluate_patient(patient, data_source=ds)

        assert result.populations_for("default")["initial-population"] is True
        assert result.populations_for("default")["numerator"] is True

    def test_measure_population_with_data_source(self) -> None:
        """Test population evaluation with data source."""
        ds = InMemoryDataSource()

        # Add patients
        patients = []
        for i in range(5):
            patient = create_patient(f"p{i}", 40 + i * 10)  # Ages 40, 50, 60, 70, 80
            ds.add_resource(patient)
            patients.append(patient)

        # Add conditions for some patients
        ds.add_resource(create_condition("p1", "44054006"))  # p1 has diabetes
        ds.add_resource(create_condition("p2", "44054006"))  # p2 has diabetes
        ds.add_resource(create_condition("p3", "44054006"))  # p3 has diabetes

        evaluator = MeasureEvaluator(data_source=ds)
        evaluator.load_measure("""
            library DiabetesMeasure version '1.0'
            using FHIR version '4.0.1'

            context Patient

            define "Initial Population":
                AgeInYears() >= 18

            define "Denominator":
                "Initial Population"

            define "Numerator":
                exists([Condition])
        """)

        report = evaluator.evaluate_population(patients, data_source=ds)

        assert len(report.patient_results) == 5
        group = report.groups[0]
        assert group.populations["initial-population"].count == 5
        assert group.populations["denominator"].count == 5
        assert group.populations["numerator"].count == 3  # p1, p2, p3 have conditions


class TestGetPopulationSummary:
    """Tests for population summary."""

    def test_get_population_summary(self) -> None:
        """Test getting population summary from report."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure("""
            library TestMeasure version '1.0'

            define "Initial Population":
                true

            define "Denominator":
                true

            define "Numerator":
                AgeInYears() >= 50
        """)

        patients = [
            create_patient("p1", 30),
            create_patient("p2", 50),
            create_patient("p3", 60),
        ]

        report = evaluator.evaluate_population(patients)
        summary = evaluator.get_population_summary(report)

        assert summary["measure"] == "TestMeasure"
        assert summary["total_patients"] == 3
        assert len(summary["groups"]) == 1

        group_summary = summary["groups"][0]
        assert group_summary["populations"]["initial-population"] == 3
        assert group_summary["populations"]["denominator"] == 3
        assert group_summary["populations"]["numerator"] == 2
        assert group_summary["measure_score"] == pytest.approx(0.6667, rel=0.01)


# ============================================================================
# Multi-Group and Error Surface Tests
# ============================================================================


TWO_GROUP_MEASURE = """
    library TwoGroups version '1.0'

    define "Yes":
        true

    define "No":
        false

    define "Yes Stratum":
        'all-yes'

    define "No Stratum":
        'all-no'
"""


def build_two_group_evaluator() -> MeasureEvaluator:
    """Build a measure with one group that includes every patient and one that includes none."""
    evaluator = MeasureEvaluator()
    evaluator.load_measure(TWO_GROUP_MEASURE)
    evaluator.add_population(PopulationType.DENOMINATOR, "Yes", group_id="yes")
    evaluator.add_population(PopulationType.NUMERATOR, "Yes", group_id="yes")
    evaluator.add_stratifier("Yes Stratum", group_id="yes")
    evaluator.add_population(PopulationType.DENOMINATOR, "No", group_id="no")
    evaluator.add_population(PopulationType.NUMERATOR, "No", group_id="no")
    evaluator.add_stratifier("No Stratum", group_id="no")
    return evaluator


class TestMultipleGroups:
    """Each measure group carries its own membership, counts, score, and strata."""

    def test_patient_membership_is_kept_per_group(self) -> None:
        """One patient is in the yes group's denominator and out of the no group's."""
        evaluator = build_two_group_evaluator()

        result = evaluator.evaluate_patient(create_patient("p1", 45))

        assert result.populations_for("yes") == {"denominator": True, "numerator": True}
        assert result.populations_for("no") == {"denominator": False, "numerator": False}
        assert result.stratifier_values_for("yes") == {"Yes Stratum": "all-yes"}
        assert result.stratifier_values_for("no") == {"No Stratum": "all-no"}
        assert result.errors == []

    def test_counts_and_scores_are_independent_per_group(self) -> None:
        """Aggregation reads only the group's own membership."""
        evaluator = build_two_group_evaluator()
        patients = [create_patient("p1", 30), create_patient("p2", 60)]

        report = evaluator.evaluate_population(patients)

        yes_group = next(group for group in report.groups if group.id == "yes")
        no_group = next(group for group in report.groups if group.id == "no")

        assert yes_group.populations["denominator"].count == 2
        assert yes_group.populations["denominator"].patients == ["p1", "p2"]
        assert yes_group.populations["numerator"].count == 2
        assert yes_group.measure_score == 1.0

        assert no_group.populations["denominator"].count == 0
        assert no_group.populations["numerator"].count == 0
        assert no_group.measure_score is None

    def test_strata_are_independent_per_group(self) -> None:
        """A stratifier appears only under the group that declares it, with that group's counts."""
        evaluator = build_two_group_evaluator()
        patients = [create_patient("p1", 30), create_patient("p2", 60)]

        report = evaluator.evaluate_population(patients)

        yes_group = next(group for group in report.groups if group.id == "yes")
        no_group = next(group for group in report.groups if group.id == "no")

        assert list(yes_group.stratifiers) == ["Yes Stratum"]
        assert list(no_group.stratifiers) == ["No Stratum"]

        yes_stratum = yes_group.stratifiers["Yes Stratum"][0]
        assert yes_stratum.value == "all-yes"
        assert yes_stratum.populations["denominator"].count == 2

        no_stratum = no_group.stratifiers["No Stratum"][0]
        assert no_stratum.value == "all-no"
        assert no_stratum.populations["denominator"].count == 0

    def test_both_groups_reach_the_fhir_report(self) -> None:
        """`to_fhir()` keeps group identity and each group's own counts."""
        evaluator = build_two_group_evaluator()

        fhir = evaluator.evaluate_population([create_patient("p1", 30)]).to_fhir()

        assert [group["id"] for group in fhir["group"]] == ["yes", "no"]
        yes_counts = {entry["code"]["coding"][0]["code"]: entry["count"] for entry in fhir["group"][0]["population"]}
        no_counts = {entry["code"]["coding"][0]["code"]: entry["count"] for entry in fhir["group"][1]["population"]}
        assert yes_counts == {"denominator": 1, "numerator": 1}
        assert no_counts == {"denominator": 0, "numerator": 0}
        assert fhir["status"] == "complete"


class TestEvaluationErrors:
    """A definition that cannot be evaluated is reported, never counted as nonmembership."""

    def test_unknown_function_is_an_error_and_not_a_zero_score(self) -> None:
        """An undefined CQL function reaches the error list instead of scoring zero."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure("""
            library Broken version '1.0'

            define "Initial Population":
                true

            define "Denominator":
                true

            define "Numerator":
                MissingFunction()
        """)

        report = evaluator.evaluate_population([create_patient("p1", 45)])

        assert report.groups[0].measure_score is None
        assert len(report.errors) == 1
        error = report.errors[0]
        assert error.patient_id == "p1"
        assert error.group_id == "default"
        assert error.definition == "Numerator"
        assert error.kind is EvaluationErrorKind.POPULATION
        assert "MissingFunction" in error.message
        assert report.patient_results[0].errors == report.errors

    def test_missing_terminology_is_an_error(self) -> None:
        """A retrieve naming a value set the library never declares is reported, not counted."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure("""
            library MissingTerminology version '1.0'

            define "Initial Population":
                true

            define "Denominator":
                true

            define "Numerator":
                exists [Condition: "Diabetes Codes"]
        """)

        report = evaluator.evaluate_population([create_patient("p1", 45)])

        assert report.groups[0].measure_score is None
        assert [error.definition for error in report.errors] == ["Numerator"]
        assert "Diabetes Codes" in report.errors[0].message

    def test_failing_stratifier_is_an_error(self) -> None:
        """A stratifier that cannot be evaluated is reported and the group gets no score."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure("""
            library BrokenStratifier version '1.0'

            define "Initial Population":
                true

            define "Denominator":
                true

            define "Numerator":
                true

            define "Stratifier Broken":
                MissingFunction()
        """)

        report = evaluator.evaluate_population([create_patient("p1", 45)])

        assert report.groups[0].measure_score is None
        assert [error.kind for error in report.errors] == [EvaluationErrorKind.STRATIFIER]
        assert report.errors[0].definition == "Stratifier Broken"

    def test_only_the_failing_group_loses_its_score(self) -> None:
        """A broken definition in one group leaves the other group's score intact."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure("""
            library PartlyBroken version '1.0'

            define "Yes":
                true

            define "Broken":
                MissingFunction()
        """)
        evaluator.add_population(PopulationType.DENOMINATOR, "Yes", group_id="healthy")
        evaluator.add_population(PopulationType.NUMERATOR, "Yes", group_id="healthy")
        evaluator.add_population(PopulationType.DENOMINATOR, "Yes", group_id="broken")
        evaluator.add_population(PopulationType.NUMERATOR, "Broken", group_id="broken")

        report = evaluator.evaluate_population([create_patient("p1", 45)])

        healthy = next(group for group in report.groups if group.id == "healthy")
        broken = next(group for group in report.groups if group.id == "broken")
        assert healthy.measure_score == 1.0
        assert broken.measure_score is None
        assert [error.group_id for error in report.errors] == ["broken"]
        assert report.errors_for("healthy") == []

    def test_fhir_report_carries_the_errors(self) -> None:
        """`to_fhir()` emits status error and a contained OperationOutcome naming each failure."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure("""
            library Broken version '1.0'

            define "Initial Population":
                true

            define "Denominator":
                true

            define "Numerator":
                MissingFunction()
        """)

        fhir = evaluator.evaluate_population([create_patient("p1", 45)]).to_fhir()

        assert fhir["status"] == "error"
        outcome = fhir["contained"][0]
        assert outcome["resourceType"] == "OperationOutcome"
        assert outcome["issue"][0]["severity"] == "error"
        assert "Numerator" in outcome["issue"][0]["diagnostics"]
        assert fhir["extension"][0]["url"] == EVALUATION_ERROR_EXTENSION_URL
        assert fhir["extension"][0]["valueReference"]["reference"] == f"#{outcome['id']}"
        assert "measureScore" not in fhir["group"][0]

    def test_a_healthy_measure_stays_complete(self) -> None:
        """A measure whose definitions all evaluate carries no errors and completes."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure("""
            library Healthy version '1.0'

            define "Initial Population":
                true

            define "Denominator":
                true

            define "Numerator":
                true
        """)

        report = evaluator.evaluate_population([create_patient("p1", 45)])
        fhir = report.to_fhir()

        assert report.errors == []
        assert report.groups[0].measure_score == 1.0
        assert fhir["status"] == "complete"
        assert "contained" not in fhir


# ============================================================================
# Population nesting
# ============================================================================

NESTED_MEASURE = """
library NestedPopulations version '1.0'
using FHIR version '4.0.1'
context Patient
define "Initial Population": true
define "Denominator": AgeInYears() >= 18
define "Numerator": Patient.gender = 'female'
define "Stratifier Gender": Patient.gender
"""


def _nested_cohort() -> list[dict[str, Any]]:
    """Two adults and two children, one of each gender."""
    return [
        create_patient("adult-man", 45),
        create_patient("girl", 5, "female"),
        create_patient("adult-woman", 45, "female"),
        create_patient("boy", 5),
    ]


class TestPopulationNesting:
    """A population is counted out of the one it is drawn from, never on its own criteria alone."""

    def test_a_numerator_case_outside_the_denominator_is_not_counted(self) -> None:
        """A child meeting the numerator criteria is in neither half of an adults' measure."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure(NESTED_MEASURE)
        group = evaluator.evaluate_population(_nested_cohort()).groups[0]

        assert group.populations["denominator"].patients == ["adult-man", "adult-woman"]
        assert group.populations["numerator"].patients == ["adult-woman"]
        assert group.measure_score == 0.5

    def test_strata_count_the_same_memberships(self) -> None:
        """The stratum holding the girl counts her in the initial population alone."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure(NESTED_MEASURE)
        group = evaluator.evaluate_population(_nested_cohort()).groups[0]

        female = next(stratum for stratum in group.stratifiers["Stratifier Gender"] if stratum.value == "female")
        assert {code: count.count for code, count in female.populations.items()} == {
            "initial-population": 2,
            "denominator": 1,
            "numerator": 1,
        }

    def test_a_ratio_numerator_is_drawn_from_the_initial_population(self) -> None:
        """A ratio's two halves are independent, so the girl counts in the numerator."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure(NESTED_MEASURE)
        evaluator.set_scoring(MeasureScoring.RATIO)
        group = evaluator.evaluate_population(_nested_cohort()).groups[0]

        assert group.populations["numerator"].patients == ["girl", "adult-woman"]

    @pytest.mark.parametrize(
        ("scoring", "met", "expected"),
        [
            (MeasureScoring.PROPORTION, {"denominator", "numerator"}, set()),
            (MeasureScoring.RATIO, {"numerator"}, set()),
            (
                MeasureScoring.PROPORTION,
                {"initial-population", "denominator", "denominator-exclusion", "numerator", "numerator-exclusion"},
                {"initial-population", "denominator", "denominator-exclusion"},
            ),
            (
                MeasureScoring.RATIO,
                {"initial-population", "denominator", "denominator-exclusion", "numerator"},
                {"initial-population", "denominator", "denominator-exclusion", "numerator"},
            ),
            (
                MeasureScoring.PROPORTION,
                {"initial-population", "denominator", "numerator", "denominator-exception"},
                {"initial-population", "denominator", "numerator"},
            ),
            (
                MeasureScoring.PROPORTION,
                {"initial-population", "denominator", "denominator-exception"},
                {"initial-population", "denominator", "denominator-exception"},
            ),
            (
                MeasureScoring.CONTINUOUS_VARIABLE,
                {"initial-population", "measure-population", "measure-population-exclusion", "measure-observation"},
                {"initial-population", "measure-population", "measure-population-exclusion"},
            ),
            (MeasureScoring.CONTINUOUS_VARIABLE, {"measure-population"}, set()),
        ],
    )
    def test_nesting_by_scoring(self, scoring: MeasureScoring, met: set[str], expected: set[str]) -> None:
        """Each scoring type draws its populations from the ones the Quality Measure IG names."""
        criteria = {population.value: population.value in met for population in PopulationType}
        members = nest_populations(criteria, scoring)
        assert {code for code, member in members.items() if member} == expected

    def test_an_undeclared_population_constrains_nothing(self) -> None:
        """A measure with no denominator still counts its numerator."""
        assert nest_populations({"numerator": True}, MeasureScoring.PROPORTION) == {"numerator": True}


# ============================================================================
# Reporting period and parameters
# ============================================================================


def _period_measure(parameter: str = "") -> str:
    """A measure library whose one population needs no data, declaring whatever parameter is given."""
    return f"""
library Periodic version '1.0'
using FHIR version '4.0.1'
{parameter}
context Patient
define "Initial Population": true
"""


class TestReportingPeriod:
    """R4 requires `MeasureReport.period`, inclusive at both ends and with an offset on any time of day."""

    def _report(self, source: str, **arguments: Any) -> MeasureReport:
        """Evaluate one patient, and state an evaluation moment whose offset is known."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure(source)
        report = evaluator.evaluate_population([create_patient("p1", 30)], **arguments)
        return report.model_copy(update={"evaluated_at": datetime(2025, 2, 1, 9, tzinfo=timezone(timedelta(hours=1)))})

    def test_an_open_ended_datetime_interval_ends_inside_its_bound(self) -> None:
        """`[2024, 2025)` covers up to the last millisecond of 2024, in the offset of the evaluation."""
        report = self._report(
            _period_measure(
                'parameter "Measurement Period" Interval<DateTime>\n'
                "    default Interval[@2024-01-01T00:00:00.0, @2025-01-01T00:00:00.0)"
            )
        )
        assert report.to_fhir()["period"] == {
            "start": "2024-01-01T00:00:00+01:00",
            "end": "2024-12-31T23:59:59.999+01:00",
        }

    def test_a_date_interval_stays_at_date_precision(self) -> None:
        """An `Interval<Date>` states days, and a half-open one ends on the day before."""
        closed = 'parameter "Measurement Period" Interval<Date> default Interval[@2024-01-01, @2024-06-30]'
        half_open = 'parameter "Measurement Period" Interval<Date> default Interval[@2024-01-01, @2024-07-01)'
        expected = {"start": "2024-01-01", "end": "2024-06-30"}
        assert self._report(_period_measure(closed)).to_fhir()["period"] == expected
        assert self._report(_period_measure(half_open)).to_fhir()["period"] == expected

    @pytest.mark.parametrize(
        ("low", "high", "expected"),
        [
            (FHIRDate(year=2024), FHIRDate(year=2025), {"start": "2024", "end": "2024"}),
            (FHIRDate(year=2024, month=1), FHIRDate(year=2025, month=1), {"start": "2024-01", "end": "2024-12"}),
            (date(2024, 3, 1), date(2024, 4, 1), {"start": "2024-03-01", "end": "2024-03-31"}),
            (
                FHIRDateTime(year=2024, month=1, day=1, hour=0, tz_offset="Z"),
                datetime(2024, 1, 2, tzinfo=UTC),
                {"start": "2024-01-01T00:00:00+00:00", "end": "2024-01-01T23:59:59.999+00:00"},
            ),
        ],
    )
    def test_a_supplied_measurement_period_is_the_one_reported(
        self, low: object, high: object, expected: dict[str, str]
    ) -> None:
        """The value a caller evaluates with replaces the library's default in the report too."""
        report = self._report(
            _period_measure('parameter "Measurement Period" Interval<Date> default Interval[@2020-01-01, @2020-12-31]'),
            parameters={"Measurement Period": CQLInterval(low=low, high=high, high_closed=False)},
        )
        assert report.to_fhir()["period"] == expected

    def test_a_stated_period_wins_over_the_library(self) -> None:
        """`period` names what the report covers whether or not the library has a parameter for it."""
        stated = Period(start="2024-01-01", end="2024-03-31T23:59:59Z")
        library = _period_measure(
            'parameter "Measurement Period" Interval<Date> default Interval[@2020-01-01, @2020-12-31]'
        )
        for source in (_period_measure(), library):
            assert self._report(source, period=stated).to_fhir()["period"] == {
                "start": "2024-01-01",
                "end": "2024-03-31T23:59:59+00:00",
            }

    def test_a_malformed_period_is_refused(self) -> None:
        """A bound that is no FHIR dateTime fails where it is given rather than in the report."""
        with pytest.raises(ValueError, match="Not a FHIR dateTime: 'last year'"):
            self._report(_period_measure(), period=Period(start="last year"))

    def test_a_report_nobody_gave_a_period_says_so(self) -> None:
        """The required element is present and states that its value is unknown."""
        assert self._report(_period_measure()).to_fhir()["period"] == {
            "extension": [{"url": DATA_ABSENT_REASON_EXTENSION_URL, "valueCode": "unknown"}]
        }

    def test_the_report_date_carries_an_offset(self) -> None:
        """A dateTime with a time of day always states its offset, a naive one taking the machine's."""
        assert self._report(_period_measure()).to_fhir()["date"] == "2025-02-01T09:00:00+01:00"
        naive = MeasureReport(measure_id="Naive", evaluated_at=datetime(2025, 2, 1, 9)).to_fhir()["date"]
        assert datetime.fromisoformat(naive).tzinfo is not None
        assert MeasureReport(measure_id="Default").evaluated_at.tzinfo is not None

    def test_every_population_code_names_its_code_system(self) -> None:
        """A group's populations and a stratum's are both coded in the R4 measure-population system."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure(NESTED_MEASURE)
        group = evaluator.evaluate_population(_nested_cohort()).to_fhir()["group"][0]
        strata = [stratum for stratifier in group["stratifier"] for stratum in stratifier["stratum"]]
        populations = [*group["population"], *(entry for stratum in strata for entry in stratum["population"])]
        assert len(populations) > 3
        assert {entry["code"]["coding"][0]["system"] for entry in populations} == {MEASURE_POPULATION_SYSTEM}


class TestMeasureParameters:
    """A measure is evaluated with the parameter values the caller gives, and the defaults otherwise."""

    LIBRARY = """
library Parameterised version '1.0'
using FHIR version '4.0.1'
parameter Limit Integer default 100
context Patient
define "Initial Population": true
define "Denominator": true
define "Numerator": Limit < 50
define "Stratifier Limit": Limit
"""

    def test_evaluate_patient_takes_parameters(self) -> None:
        """The value given reaches the populations and the stratifiers of one evaluation, and no later one."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure(self.LIBRARY)
        patient = create_patient("p1", 30)

        given = evaluator.evaluate_patient(patient, parameters={"Limit": 10})
        assert given.populations_for("default")["numerator"] is True
        assert given.stratifier_values_for("default") == {"Stratifier Limit": 10}
        assert evaluator.evaluate_patient(patient).populations_for("default")["numerator"] is False

    def test_evaluate_population_passes_parameters_to_every_patient(self) -> None:
        """Every person in the cohort is evaluated with the same values."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure(self.LIBRARY)
        cohort = [create_patient("p1", 30), create_patient("p2", 40)]

        assert evaluator.evaluate_population(cohort).groups[0].measure_score == 0.0
        assert evaluator.evaluate_population(cohort, parameters={"Limit": 10}).groups[0].measure_score == 1.0


class TestStrataAndSources:
    """A stratifier may answer a structure, and a data source given for one evaluation serves that one."""

    def test_a_structured_stratifier_groups_equal_values(self) -> None:
        """Two people with the same marital status share a stratum, whatever order its keys are in."""
        evaluator = MeasureEvaluator()
        evaluator.load_measure(
            """
library Strata version '1.0'
using FHIR version '4.0.1'
context Patient
define "Initial Population": true
define "Stratifier Marital": Patient.maritalStatus
define "Stratifier Names": Patient.name
"""
        )
        married, single = {"text": "Married", "id": "m"}, {"text": "Single", "id": "s"}
        cohort = [
            {**create_patient("p1", 30), "maritalStatus": married, "name": [{"family": "A"}]},
            {**create_patient("p2", 30), "maritalStatus": dict(reversed(married.items())), "name": [{"family": "A"}]},
            {**create_patient("p3", 30), "maritalStatus": single, "name": [{"family": "B"}]},
        ]
        strata = evaluator.evaluate_population(cohort).groups[0].stratifiers
        for name in ("Stratifier Marital", "Stratifier Names"):
            assert [stratum.populations["initial-population"].count for stratum in strata[name]] == [2, 1]

    def test_a_data_source_serves_the_evaluation_it_was_given_for(self) -> None:
        """The next evaluation reads the evaluator's own source again."""
        full = InMemoryDataSource()
        full.add_resource(create_condition("p1", "44054006"))
        evaluator = MeasureEvaluator(data_source=InMemoryDataSource())
        evaluator.load_measure(
            """
library Sources version '1.0'
using FHIR version '4.0.1'
context Patient
define "Initial Population": exists [Condition]
"""
        )
        patient = create_patient("p1", 30)
        answers = [
            evaluator.evaluate_patient(patient, data_source=source).populations_for("default")["initial-population"]
            for source in (None, full, None)
        ]
        assert answers == [False, True, False]
