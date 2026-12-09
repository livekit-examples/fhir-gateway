"""Every chart read labels its codes with their system: ICD-10, SNOMED CT, LOINC, RxNorm."""

from __future__ import annotations

from typing import Any

from fhir_gateway.summaries import (
    allergy_item,
    condition_item,
    lab_reading,
    labeled_codes,
    medication_item,
)

ICD10CM = "http://hl7.org/fhir/sid/icd-10-cm"
SNOMED = "http://snomed.info/sct"
LOINC = "http://loinc.org"
RXNORM = "http://www.nlm.nih.gov/research/umls/rxnorm"


def _concept(*codings: dict[str, Any], text: str | None = None) -> dict[str, Any]:
    concept: dict[str, Any] = {"coding": list(codings)}
    if text is not None:
        concept["text"] = text
    return concept


def test_labeled_codes_name_known_systems_and_keep_the_rest() -> None:
    concept = _concept(
        {"system": ICD10CM, "code": "I10", "display": "Essential (primary) hypertension"},
        {"system": SNOMED, "code": "59621000", "display": "Essential hypertension"},
        {"system": "urn:oid:2.16.840.1.113883.6.96", "code": "X1"},
        {"code": "local-7"},
        {"system": SNOMED, "code": "59621000"},  # duplicate
        {"system": SNOMED},  # no code
    )
    assert labeled_codes(concept) == [
        {"system": "ICD-10-CM", "code": "I10", "display": "Essential (primary) hypertension"},
        {"system": "SNOMED CT", "code": "59621000", "display": "Essential hypertension"},
        {"system": "urn:oid:2.16.840.1.113883.6.96", "code": "X1"},
        {"code": "local-7"},
    ]
    assert labeled_codes(None) == []
    assert labeled_codes({"text": "free text only"}) == []


def test_conditions_carry_every_code_with_its_system() -> None:
    item = condition_item(
        {
            "resourceType": "Condition",
            "id": "c1",
            "clinicalStatus": _concept({"code": "active"}),
            "code": _concept(
                {"system": SNOMED, "code": "59621000", "display": "Essential hypertension"},
                {"system": ICD10CM, "code": "I10"},
                text="Hypertension",
            ),
        },
        problem_list_only=False,
    )
    assert item is not None
    assert item["name"] == "Hypertension"
    assert "code" not in item  # replaced by codes
    assert item["codes"] == [
        {"system": "SNOMED CT", "code": "59621000", "display": "Essential hypertension"},
        {"system": "ICD-10-CM", "code": "I10"},
    ]


def test_labs_allergies_and_medications_carry_codes() -> None:
    lab = lab_reading(
        {
            "resourceType": "Observation",
            "code": _concept({"system": LOINC, "code": "2345-7", "display": "Glucose"}),
            "valueQuantity": {"value": 90, "unit": "mg/dL"},
        }
    )
    assert lab["codes"] == [{"system": "LOINC", "code": "2345-7", "display": "Glucose"}]

    allergy = allergy_item(
        {
            "resourceType": "AllergyIntolerance",
            "code": _concept({"system": RXNORM, "code": "7980", "display": "Penicillin G"}),
        }
    )
    assert allergy is not None
    assert allergy["codes"] == [{"system": "RxNorm", "code": "7980", "display": "Penicillin G"}]

    medication = medication_item(
        {"resourceType": "MedicationRequest", "status": "active"},
        name="lisinopril 10 MG",
        source="MedicationRequest",
        codes=labeled_codes(_concept({"system": RXNORM, "code": "314076"})),
    )
    assert medication is not None
    assert medication["codes"] == [{"system": "RxNorm", "code": "314076"}]


def test_items_without_codings_have_no_codes_field() -> None:
    item = condition_item(
        {"resourceType": "Condition", "code": {"text": "Back pain"}}, problem_list_only=False
    )
    assert item is not None
    assert "codes" not in item


def test_procedure_medication_and_vaccine_systems_are_named() -> None:
    concept = _concept(
        {"system": "http://www.ama-assn.org/go/cpt", "code": "93458"},
        {"system": "http://www.cms.gov/Medicare/Coding/ICD10", "code": "02703ZZ"},
        {"system": "http://hl7.org/fhir/sid/ndc", "code": "0071-0222-23"},
        {"system": "http://hl7.org/fhir/sid/cvx", "code": "208"},
    )
    assert [code["system"] for code in labeled_codes(concept)] == [
        "CPT",
        "ICD-10-PCS",
        "NDC",
        "CVX",
    ]
