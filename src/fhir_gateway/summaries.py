"""Trim FHIR resources down to the fields a model can say out loud.

The patient reference, notes, narrative, and raw resource are left out.
"""

from __future__ import annotations

import re
from typing import Any

_MAX_TEXT = 200

# Readable names for the code systems chart data usually uses. Others keep their URI.
_SYSTEMS = {
    "http://hl7.org/fhir/sid/icd-10-cm": "ICD-10-CM",
    "http://hl7.org/fhir/sid/icd-10": "ICD-10",
    "http://snomed.info/sct": "SNOMED CT",
    "http://loinc.org": "LOINC",
    "http://www.nlm.nih.gov/research/umls/rxnorm": "RxNorm",
    "http://hl7.org/fhir/sid/ndc": "NDC",
    "http://www.ama-assn.org/go/cpt": "CPT",
    "http://www.cms.gov/Medicare/Coding/ICD10": "ICD-10-PCS",
    "http://hl7.org/fhir/sid/cvx": "CVX",
}
_MAX_CODES = 10


def labeled_codes(concept: object) -> list[dict[str, str]]:
    """Every coding in a CodeableConcept as {system, code, display}, without duplicates.

    `system` is a readable name for well-known systems (ICD-10-CM, SNOMED CT, LOINC,
    RxNorm) and the raw URI otherwise; it and `display` are left out when missing.
    """
    if not isinstance(concept, dict):
        return []
    found: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for coding in concept.get("coding") or []:
        if not isinstance(coding, dict):
            continue
        code = coding.get("code")
        if not isinstance(code, str) or not code.strip():
            continue
        system = coding.get("system")
        system = _SYSTEMS.get(system, system) if isinstance(system, str) and system else ""
        if (system, code) in seen:
            continue
        seen.add((system, code))
        entry: dict[str, str] = {}
        if system:
            entry["system"] = system
        entry["code"] = code.strip()
        display = coding.get("display")
        if isinstance(display, str) and display.strip():
            entry["display"] = _clip(display)
        found.append(entry)
        if len(found) == _MAX_CODES:
            break
    return found


def medication_item(
    resource: dict[str, Any],
    *,
    name: str,
    source: str,
    codes: list[dict[str, str]] | None = None,
) -> dict[str, Any] | None:
    """One active medication, with the readable name and its codes already resolved."""
    status = resource.get("status")
    if isinstance(status, str) and status != "active":
        return None
    start = ""
    for key in ("authoredOn", "effectiveDateTime"):
        value = resource.get(key)
        if isinstance(value, str) and value:
            start = value
            break
    if not start:
        period = resource.get("effectivePeriod")
        if isinstance(period, dict) and isinstance(period.get("start"), str):
            start = period["start"]
    prescriber = _party_display(resource.get("requester")) or _party_display(
        resource.get("informationSource")
    )
    return _item(
        resource,
        source=source,
        status="active",
        name=name,
        dosage=_dosage(resource),
        prescriber=prescriber,
        start=start,
        codes=codes or [],
    )


def appointment_item(resource: dict[str, Any]) -> dict[str, Any] | None:
    """One upcoming appointment. Status and start are required."""
    status = resource.get("status")
    if not isinstance(status, str) or status not in {"booked", "pending", "proposed"}:
        return None
    return _appointment(resource, status)


# Never a past visit: a mistake, or a request that was never scheduled.
_NOT_PAST = frozenset({"entered-in-error", "proposed", "pending", "waitlist"})


def past_appointment_item(resource: dict[str, Any]) -> dict[str, Any] | None:
    """One past appointment, with its status: attended, missed, cancelled, or still booked.

    Booked is kept because many EHRs never move a past appointment to fulfilled.
    """
    status = resource.get("status")
    if not isinstance(status, str) or not status or status in _NOT_PAST:
        return None
    return _appointment(resource, status)


def _appointment(resource: dict[str, Any], status: str) -> dict[str, Any] | None:
    start = resource.get("start")
    end = resource.get("end")
    if not isinstance(start, str) or not start:
        return None
    return _item(
        resource,
        status=status,
        start=start,
        end=_str(end),
        service=_appointment_service(resource),
        location=_participant_display(resource, "Location"),
        practitioner=_participant_display(resource, "Practitioner"),
    )


_EXCLUDED_CLINICAL = frozenset({"resolved", "inactive"})
_EXCLUDED_VERIFICATION = frozenset({"entered-in-error", "refuted"})
_ABNORMAL = frozenset({"H", "L", "A", "HH", "LL", "AA", "HU", "LU", "POS", "DET"})
_MAX_PANEL_MEMBERS = 12


def allergy_item(resource: dict[str, Any]) -> dict[str, Any] | None:
    """One allergy that is still worth telling the patient about."""
    if _codes(resource.get("clinicalStatus")) & _EXCLUDED_CLINICAL:
        return None
    if _codes(resource.get("verificationStatus")) & _EXCLUDED_VERIFICATION:
        return None
    reactions = _reactions(resource)
    onset = ""
    for key in ("onsetDateTime", "recordedDate"):
        value = resource.get(key)
        if isinstance(value, str) and value:
            onset = value
            break
    criticality = resource.get("criticality")
    body = _item(
        resource,
        substance=code_text(resource.get("code")),
        criticality=_str(criticality),
        onset=onset,
        codes=labeled_codes(resource.get("code")),
    )
    body["reactions"] = reactions
    return body


def condition_item(resource: dict[str, Any], *, problem_list_only: bool) -> dict[str, Any] | None:
    """One active condition. Problem-list entries are preferred when requested."""
    codes = _codes(resource.get("clinicalStatus"))
    if codes and "active" not in codes:
        return None
    # A missing category is kept: the server may have filtered without echoing it.
    if problem_list_only and not _category_ok(resource, "problem-list-item"):
        return None
    recorded = resource.get("recordedDate")
    return _item(
        resource,
        name=code_text(resource.get("code")),
        codes=labeled_codes(resource.get("code")),
        onset=_onset(resource),
        recorded=_str(recorded),
    )


def care_plan_item(resource: dict[str, Any]) -> dict[str, Any] | None:
    """One active care plan: title, period, the conditions it addresses, and its activities."""
    if resource.get("status") != "active":
        return None
    categories = resource.get("category")
    categories = _list(categories)
    title = resource.get("title")
    description = resource.get("description")
    period = resource.get("period")
    period = period if isinstance(period, dict) else {}
    start = period.get("start")
    end = period.get("end")
    activities: list[dict[str, str]] = []
    entries = resource.get("activity")
    for entry in _list(entries):
        activity = _care_plan_activity(entry)
        if activity and activity not in activities:
            activities.append(activity)
    return _item(
        resource,
        title=_clip(title) if isinstance(title, str) and title.strip() else _first_text(categories),
        description=_clip(description) if isinstance(description, str) else "",
        start=_str(start),
        end=_str(end),
        addresses=_displays(resource.get("addresses")),
        activities=activities[:_MAX_LISTED],
        codes=labeled_codes(categories[0]) if categories else [],
    )


def _care_plan_activity(entry: object) -> dict[str, str]:
    if not isinstance(entry, dict):
        return {}
    detail = entry.get("detail")
    detail = detail if isinstance(detail, dict) else {}
    description = detail.get("description")
    name = (
        code_text(detail.get("code"))
        or (_clip(description) if isinstance(description, str) and description.strip() else "")
        or _party_display(entry.get("reference"))
    )
    status = detail.get("status")
    fields = {"name": name, "status": _str(status)}
    return {key: value for key, value in fields.items() if value} if name else {}


_EXCLUDED_REPORT = frozenset({"cancelled", "entered-in-error"})


def diagnostic_report_item(resource: dict[str, Any]) -> dict[str, Any] | None:
    """One report: name, category, date, who did it, the conclusion, and its results' names.

    Attachments (presentedForm) are listed, not read: get_report_document reads one.
    Result values come from get_labs.
    """
    status = resource.get("status")
    if status in _EXCLUDED_REPORT:
        return None
    categories = resource.get("category")
    conclusion = resource.get("conclusion")
    conclusion_codes = resource.get("conclusionCode")
    return _item(
        resource,
        name=code_text(resource.get("code")),
        codes=labeled_codes(resource.get("code")),
        category=", ".join(_texts(_list(categories))),
        status=_str(status),
        date=effective(resource),
        performer=", ".join(_displays(resource.get("performer"))),
        interpreter=", ".join(_displays(resource.get("resultsInterpreter"))),
        conclusion=_clip(conclusion)
        if isinstance(conclusion, str) and conclusion.strip()
        else ", ".join(_texts(_list(conclusion_codes))),
        results=_displays(resource.get("result"))[:_MAX_LISTED],
        attachments=report_attachments(resource),
    )


def report_attachments(resource: dict[str, Any]) -> list[dict[str, Any]]:
    """Metadata of each presentedForm attachment, by position, for get_report_document."""
    forms = resource.get("presentedForm")
    found: list[dict[str, Any]] = []
    for index, form in enumerate(_list(forms)):
        if not isinstance(form, dict):
            continue
        content_type, title, size = form.get("contentType"), form.get("title"), form.get("size")
        fields = {
            "index": index,
            "content_type": _str(content_type),
            "title": _clip(title) if isinstance(title, str) and title.strip() else "",
            "size": size if isinstance(size, int) and not isinstance(size, bool) else 0,
        }
        found.append({k: v for k, v in fields.items() if v or k == "index"})
    return found


def names_patient(resource: dict[str, Any], patient_id: str) -> bool:
    """True when the resource's subject or patient is the token's patient."""
    return any(
        _same_patient(_reference(resource.get(key)), patient_id)
        for key in ("subject", "patient")
        if _reference(resource.get(key))
    )


def immunization_item(resource: dict[str, Any]) -> dict[str, Any] | None:
    """One completed immunization: vaccine, date, and dose number when recorded."""
    if resource.get("status") != "completed":
        return None
    date = resource.get("occurrenceDateTime") or resource.get("occurrenceString")
    dose = ""
    for protocol in resource.get("protocolApplied") or []:
        if not isinstance(protocol, dict):
            continue
        number = protocol.get("doseNumberPositiveInt") or protocol.get("doseNumberString")
        if isinstance(number, (int, str)) and str(number).strip():
            dose = str(number).strip()
            break
    return _item(
        resource,
        name=code_text(resource.get("vaccineCode")),
        codes=labeled_codes(resource.get("vaccineCode")),
        date=_str(date),
        dose=dose,
    )


# Not a visit that happened: not yet (planned), called off, or a mistake.
_NOT_ENCOUNTER = frozenset({"planned", "cancelled", "entered-in-error"})


def encounter_item(resource: dict[str, Any]) -> dict[str, Any] | None:
    """One visit or stay: type, class, status, period, reasons, diagnoses, who and where.

    Diagnoses and people are named from their references, not read.
    """
    status = resource.get("status")
    if not isinstance(status, str) or not status or status in _NOT_ENCOUNTER:
        return None
    period = resource.get("period")
    period = period if isinstance(period, dict) else {}
    start, end = period.get("start"), period.get("end")
    types = resource.get("type")
    types = _list(types)
    reasons = resource.get("reasonCode")
    diagnoses = resource.get("diagnosis")
    participants = resource.get("participant")
    locations = resource.get("location")
    return _item(
        resource,
        type=", ".join(_texts(types)),
        codes=labeled_codes(types[0]) if types else [],
        encounter_class=_coding_text(resource.get("class")),
        status=status,
        start=_str(start),
        end=_str(end),
        reasons=[
            *_texts(_list(reasons)),
            *_displays(resource.get("reasonReference")),
        ],
        diagnoses=_displays(
            [entry.get("condition") for entry in diagnoses if isinstance(entry, dict)]
            if isinstance(diagnoses, list)
            else []
        ),
        practitioners=_displays(
            [entry.get("individual") for entry in participants if isinstance(entry, dict)]
            if isinstance(participants, list)
            else []
        ),
        locations=_displays(
            [entry.get("location") for entry in locations if isinstance(entry, dict)]
            if isinstance(locations, list)
            else []
        ),
        organization=_party_display(resource.get("serviceProvider")),
    )


def _coding_text(value: object) -> str:
    """A single Coding's display, else its code (R4 Encounter.class)."""
    if not isinstance(value, dict):
        return ""
    for key in ("display", "code"):
        text = value.get(key)
        if isinstance(text, str) and text.strip():
            return _clip(text)
    return ""


_KEPT_PROCEDURE = frozenset({"completed", "in-progress"})


def procedure_item(resource: dict[str, Any]) -> dict[str, Any] | None:
    """One completed or in-progress procedure: name, date, reasons, performers, body site."""
    status = resource.get("status")
    if status not in _KEPT_PROCEDURE:
        return None
    date = resource.get("performedDateTime") or resource.get("performedString")
    period = resource.get("performedPeriod")
    if not date and isinstance(period, dict):
        date = period.get("start")
    reasons = resource.get("reasonCode")
    performers = resource.get("performer")
    sites = resource.get("bodySite")
    return _item(
        resource,
        name=code_text(resource.get("code")),
        codes=labeled_codes(resource.get("code")),
        status=status,
        date=_str(date),
        reasons=[
            *_texts(_list(reasons)),
            *_displays(resource.get("reasonReference")),
        ],
        performers=_displays(
            [entry.get("actor") for entry in performers if isinstance(entry, dict)]
            if isinstance(performers, list)
            else []
        ),
        body_site=", ".join(_texts(_list(sites))),
    )


def _displays(values: object) -> list[str]:
    """The distinct displays of a list of references, in order."""
    found: list[str] = []
    for value in _list(values):
        display = _party_display(value)
        if display and display not in found:
            found.append(display)
    return found


def _first_text(concepts: list[Any]) -> str:
    texts = _texts(concepts)
    return texts[0] if texts else ""


_MAX_LISTED = 20


def lab_reading(resource: dict[str, Any]) -> dict[str, Any]:
    """One lab result, including a reference range and an abnormal flag when known."""
    value, unit = _quantity(resource)
    return _item(
        resource,
        name=code_text(resource.get("code")),
        codes=labeled_codes(resource.get("code")),
        value=value or _plain_value(resource),
        unit=unit,
        reference_range=_reference_range(resource),
        interpretation=_first_text(_list(resource.get("interpretation"))),
        abnormal=_is_abnormal(resource),
        date=effective(resource),
    )


def group_labs(
    resources: tuple[dict[str, Any], ...] | list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], bool]:
    """Group panel members that are already in this page. Never reads hasMember.

    At most 12 members are kept per panel. Further members set `members_truncated`
    and the returned flag.
    """
    by_id: dict[str, dict[str, Any]] = {}
    for resource in resources:
        identifier = resource.get("id")
        if isinstance(identifier, str) and identifier:
            by_id[identifier] = resource
    member_ids: set[str] = set()
    panel_ids: set[str] = set()
    panels: list[dict[str, Any]] = []
    capped = False
    for resource in resources:
        members = resource.get("hasMember")
        if not isinstance(members, list) or not members:
            continue
        identifier = resource.get("id")
        if isinstance(identifier, str):
            panel_ids.add(identifier)
        grouped: list[dict[str, Any]] = []
        if len(members) > _MAX_PANEL_MEMBERS:
            capped = True
        for ref in members[:_MAX_PANEL_MEMBERS]:
            grouped.append(_panel_member(ref, by_id, member_ids))
        panel = lab_reading(resource)
        panel["members"] = [item for item in grouped if item]
        if len(members) > _MAX_PANEL_MEMBERS:
            panel["members_truncated"] = True
        panels.append(panel)
    standalone: list[dict[str, Any]] = []
    for resource in resources:
        identifier = resource.get("id")
        if isinstance(identifier, str) and identifier in member_ids | panel_ids:
            continue
        if isinstance(resource.get("hasMember"), list) and resource.get("hasMember"):
            continue
        standalone.append(lab_reading(resource))
    return panels + standalone, capped


def patient_item(resource: dict[str, Any]) -> dict[str, Any]:
    """Who is signed in: name, birth date, administrative sex, MRN, home address, phone.

    No resource id, other identifiers, email, or contacts.
    """
    birth_date = resource.get("birthDate")
    sex = resource.get("gender")
    fields = {
        "name": _patient_name(resource.get("name")),
        "birth_date": _str(birth_date),
        "sex": _str(sex),
        "mrn": _mrn(resource.get("identifier")),
        "address": _address(resource.get("address")),
        "phone": _pick_phone(resource.get("telecom"), _PHONE_USE_ORDER),
    }
    return {key: value for key, value in fields.items() if value}


def party_reference(value: object) -> tuple[str, str, str]:
    """(kind, id, display) of a Practitioner, PractitionerRole, or Organization reference.

    kind and id are empty unless the reference is relative (Kind/id); absolute and
    contained references keep only their display.
    """
    if not isinstance(value, dict):
        return "", "", ""
    display = _party_display(value)
    reference = _reference(value).strip()
    ident = relative_id(reference, "Practitioner", "PractitionerRole", "Organization")
    if ident is None:
        return "", "", display
    return reference.partition("/")[0], ident, display


def party_name(resource: dict[str, Any]) -> str:
    """A Practitioner's name (a HumanName list) or an Organization's name (a string)."""
    name = resource.get("name")
    if isinstance(name, str):
        return _clip(name) if name.strip() else ""
    return _patient_name(name)


def care_team_active(resource: dict[str, Any]) -> bool:
    """Active, or no status at all. Proposed, suspended, and inactive teams are skipped."""
    status = resource.get("status")
    return status is None or status == "active"


def care_team_name(resource: dict[str, Any]) -> str:
    """The team's name, else its first category's text."""
    name = resource.get("name")
    if isinstance(name, str) and name.strip():
        return _clip(name)
    return _first_text(_list(resource.get("category")))


def care_team_members(resource: dict[str, Any]) -> list[tuple[dict[str, Any], str]]:
    """The team's Practitioner and PractitionerRole members, each with its role text."""
    members: list[tuple[dict[str, Any], str]] = []
    for participant in _list(resource.get("participant")):
        if not isinstance(participant, dict):
            continue
        member = participant.get("member")
        if not isinstance(member, dict):
            continue
        if party_reference(member)[0] not in {"Practitioner", "PractitionerRole"}:
            continue
        members.append((member, _first_text(_list(participant.get("role")))))
    return members


def practitioner_item(resource: dict[str, Any], roles: list[dict[str, Any]]) -> dict[str, Any]:
    """A practitioner: name, qualifications, work phone, and each role's specialties and place."""
    qualifications = resource.get("qualification")
    fields = {
        "name": _patient_name(resource.get("name")),
        "qualifications": _texts(
            entry.get("code") for entry in _list(qualifications) if isinstance(entry, dict)
        ),
        "phone": _pick_phone(resource.get("telecom"), _WORK_PHONE_ORDER),
        "roles": [item for item in (_practitioner_role(role) for role in roles) if item],
    }
    return {key: value for key, value in fields.items() if value}


def _practitioner_role(resource: dict[str, Any]) -> dict[str, Any]:
    codes = resource.get("code")
    specialties = resource.get("specialty")
    locations = resource.get("location")
    places = [_party_display(entry) for entry in locations] if isinstance(locations, list) else []
    fields = {
        "role": ", ".join(_texts(_list(codes))),
        "specialties": _texts(_list(specialties)),
        "organization": _party_display(resource.get("organization")),
        "locations": [place for place in places if place],
        "phone": _pick_phone(resource.get("telecom"), _WORK_PHONE_ORDER),
    }
    return {key: value for key, value in fields.items() if value}


def _texts(concepts: Any) -> list[str]:
    """The distinct, non-empty texts of some codeable concepts, in order."""
    found: list[str] = []
    for concept in concepts:
        text = code_text(concept)
        if text and text not in found:
            found.append(text)
    return found


_MRN_TYPE = "MR"
_ADDRESS_USE_ORDER = {"home": 0}
_PHONE_USE_ORDER = {"mobile": 0, "home": 1}
_WORK_PHONE_ORDER = {"work": 0}


def _current(value: object) -> list[dict[str, Any]]:
    """The dict entries of a FHIR list that aren't marked old."""
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, dict) and entry.get("use") != "old"]


def _mrn(value: object) -> str:
    """The medical record number: the identifier typed MR (HL7 v2-0203)."""
    for identifier in _list(value):
        if not isinstance(identifier, dict):
            continue
        codings = (identifier.get("type") or {}).get("coding") or []
        if any(isinstance(c, dict) and c.get("code") == _MRN_TYPE for c in codings):
            mrn = identifier.get("value")
            if isinstance(mrn, str) and mrn.strip():
                return mrn.strip()
    return ""


def _address(value: object) -> str:
    """One line: the home address (else the first current one), as text or its parts."""
    addresses = _current(value)
    addresses.sort(key=lambda entry: _ADDRESS_USE_ORDER.get(str(entry.get("use")), 1))
    for address in addresses:
        text = address.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()
        lines = address.get("line")
        parts = [line for line in lines if isinstance(line, str)] if isinstance(lines, list) else []
        region = " ".join(
            part
            for part in (address.get("state"), address.get("postalCode"))
            if isinstance(part, str) and part.strip()
        )
        city = address.get("city")
        parts += [_str(city), region]
        joined = ", ".join(part.strip() for part in parts if part.strip())
        if joined:
            return joined
    return ""


def _pick_phone(value: object, order: dict[str, int]) -> str:
    """The current phone whose `use` comes first in `order`, else any current phone."""
    phones = [entry for entry in _current(value) if entry.get("system") == "phone"]
    phones.sort(key=lambda entry: order.get(str(entry.get("use")), len(order)))
    for phone in phones:
        number = phone.get("value")
        if isinstance(number, str) and number.strip():
            return number.strip()
    return ""


_NAME_USE_ORDER = {"official": 0, "usual": 1}


def _patient_name(value: object) -> str:
    """The official name (else usual, else any current one), as text or given and family."""
    names = _current(value)
    names.sort(key=lambda name: _NAME_USE_ORDER.get(str(name.get("use")), 2))
    for name in names:
        text = name.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()
        given = name.get("given")
        parts = [part for part in given if isinstance(part, str)] if isinstance(given, list) else []
        family = name.get("family")
        if isinstance(family, str):
            parts.append(family)
        joined = " ".join(part.strip() for part in parts if part.strip())
        if joined:
            return joined
    return ""


def names_other_patient(resource: dict[str, Any], patient_id: str) -> bool:
    """True when the resource explicitly names a patient other than the token's."""
    for key in ("subject", "patient"):
        reference = _reference(resource.get(key))
        if reference and not _same_patient(reference, patient_id):
            return True
    return False


def belongs_to_patient(resource: dict[str, Any], patient_id: str) -> bool:
    """True when the resource's subject names the token's patient."""
    reference = _reference(resource.get("subject"))
    return bool(reference) and _same_patient(reference, patient_id)


def _item(resource: dict[str, Any], **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {}
    identifier = resource.get("id")
    if isinstance(identifier, str) and identifier:
        body["id"] = identifier
    for key, value in fields.items():
        if value:
            body[key] = value
    return body


def _same_patient(reference: str, patient_id: str) -> bool:
    marker = f"Patient/{patient_id}"
    return reference == patient_id or reference == marker or reference.endswith("/" + marker)


def _reference(value: object) -> str:
    if isinstance(value, dict):
        reference = value.get("reference")
        if isinstance(reference, str):
            return reference
    return ""


_ID = r"[A-Za-z0-9\-.]{1,64}"
_RESOURCE_ID = re.compile(_ID)


def is_resource_id(value: str) -> bool:
    """A FHIR resource id, and not `.` or `..`, which would change the request path."""
    return _RESOURCE_ID.fullmatch(value) is not None and value not in {".", ".."}


def relative_id(reference: str, *types: str) -> str | None:
    """The id in a relative `Type/{id}` or `Type/{id}/_history/{vid}` reference to one of
    `types`. None for anything else, including absolute and contained references."""
    match = re.fullmatch(rf"(?:{'|'.join(types)})/({_ID})(?:/_history/{_ID})?", reference)
    if match is None or match.group(1) in {".", ".."}:
        return None
    return match.group(1)


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _category_ok(resource: dict[str, Any], expected: str) -> bool:
    categories = resource.get("category")
    if not isinstance(categories, list) or not categories:
        return True
    return any(expected in _codes(category) for category in categories)


def _codes(value: object) -> set[str]:
    if not isinstance(value, dict):
        return set()
    found: set[str] = set()
    for coding in value.get("coding") or []:
        if isinstance(coding, dict) and isinstance(coding.get("code"), str):
            found.add(coding["code"])
    return found


def code_text(concept: object) -> str:
    if not isinstance(concept, dict):
        return ""
    text = concept.get("text")
    if isinstance(text, str) and text.strip():
        return _clip(text)
    for coding in concept.get("coding") or []:
        if not isinstance(coding, dict):
            continue
        display = coding.get("display") or coding.get("code")
        if isinstance(display, str) and display.strip():
            return _clip(display)
    return ""


def _onset(resource: dict[str, Any]) -> str:
    for key in ("onsetDateTime", "onsetString"):
        value = resource.get(key)
        if isinstance(value, str) and value.strip():
            return _clip(value)
    period = resource.get("onsetPeriod")
    if isinstance(period, dict) and isinstance(period.get("start"), str):
        return _clip(period["start"])
    return ""


def medication_display(resource: dict[str, Any]) -> str:
    """The display text on a medicationReference, the last-resort medication name."""
    reference = resource.get("medicationReference")
    if isinstance(reference, dict) and isinstance(reference.get("display"), str):
        return _clip(reference["display"])
    return ""


def _dosage(resource: dict[str, Any]) -> str:
    for key in ("dosageInstruction", "dosage"):
        instructions = resource.get(key)
        if not isinstance(instructions, list):
            continue
        for dosage in instructions:
            if isinstance(dosage, dict) and isinstance(dosage.get("text"), str):
                return _clip(dosage["text"])
    return ""


def _quantity(resource: dict[str, Any]) -> tuple[str, str]:
    quantity = resource.get("valueQuantity")
    if isinstance(quantity, dict) and isinstance(quantity.get("value"), int | float):
        unit = quantity.get("unit") or quantity.get("code") or ""
        unit_text = _str(unit)
        return _number(quantity["value"]), unit_text
    text = resource.get("valueString")
    if isinstance(text, str) and text.strip():
        return _clip(text), ""
    coded = code_text(resource.get("valueCodeableConcept"))
    return coded, ""


def _number(value: float | int) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def effective(resource: dict[str, Any]) -> str:
    for key in ("effectiveDateTime", "effectiveInstant", "issued"):
        value = resource.get(key)
        if isinstance(value, str) and value:
            return value
    period = resource.get("effectivePeriod")
    if isinstance(period, dict) and isinstance(period.get("start"), str):
        return str(period["start"])
    return ""


def _party_display(value: object) -> str:
    if isinstance(value, dict) and isinstance(value.get("display"), str):
        return _clip(value["display"])
    return ""


def _participant_display(resource: dict[str, Any], kind: str) -> str:
    names: list[str] = []
    participants = resource.get("participant")
    if not isinstance(participants, list):
        return ""
    marker = f"{kind}/"
    for participant in participants:
        if not isinstance(participant, dict):
            continue
        actor = participant.get("actor")
        if not isinstance(actor, dict):
            continue
        reference = actor.get("reference")
        if not isinstance(reference, str) or marker not in reference:
            continue
        display = actor.get("display")
        if isinstance(display, str) and display.strip():
            names.append(_clip(display))
    return ", ".join(names)


def _appointment_service(resource: dict[str, Any]) -> str:
    parts: list[str] = []
    kind = code_text(resource.get("appointmentType"))
    if kind:
        parts.append(kind)
    services = resource.get("serviceType")
    if isinstance(services, list):
        for service in services:
            text = code_text(service)
            if text:
                parts.append(text)
    return "; ".join(parts)


def _reactions(resource: dict[str, Any]) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    reactions = resource.get("reaction")
    if not isinstance(reactions, list):
        return found
    for reaction in reactions:
        if not isinstance(reaction, dict):
            continue
        names: list[str] = []
        manifestations = reaction.get("manifestation")
        if isinstance(manifestations, list):
            for manifestation in manifestations:
                text = code_text(manifestation)
                if text:
                    names.append(text)
        item: dict[str, str] = {}
        if names:
            item["manifestation"] = ", ".join(names)
        severity = reaction.get("severity")
        if isinstance(severity, str) and severity:
            item["severity"] = severity
        if item:
            found.append(item)
    return found


def _reference_range(resource: dict[str, Any]) -> str:
    ranges = resource.get("referenceRange")
    if not isinstance(ranges, list) or not ranges or not isinstance(ranges[0], dict):
        return ""
    first = ranges[0]
    text = first.get("text")
    if isinstance(text, str) and text.strip():
        return _clip(text)
    low, low_unit = _bound(first.get("low"))
    high, high_unit = _bound(first.get("high"))
    if low and high and low_unit == high_unit:
        span = f"{low}-{high}"
        return f"{span} {low_unit}".strip()
    if low and high:
        return f"{_with_unit(low, low_unit)}-{_with_unit(high, high_unit)}"
    return _with_unit(low, low_unit) or _with_unit(high, high_unit)


def _bound(value: object) -> tuple[str, str]:
    if not isinstance(value, dict) or not isinstance(value.get("value"), int | float):
        return "", ""
    unit = value.get("unit") or value.get("code") or ""
    return _number(value["value"]), _str(unit)


def _with_unit(number: str, unit: str) -> str:
    if not number:
        return ""
    return f"{number} {unit}".strip()


def _plain_value(resource: dict[str, Any]) -> str:
    integer = resource.get("valueInteger")
    if isinstance(integer, int) and not isinstance(integer, bool):
        return str(integer)
    flag = resource.get("valueBoolean")
    if isinstance(flag, bool):
        return "true" if flag else "false"
    return ""


def _is_abnormal(resource: dict[str, Any]) -> bool:
    interpretations = resource.get("interpretation")
    if not isinstance(interpretations, list):
        return False
    for item in interpretations:
        if _codes(item) & _ABNORMAL:
            return True
    return False


def _panel_member(
    ref: object,
    by_id: dict[str, dict[str, Any]],
    member_ids: set[str],
) -> dict[str, Any]:
    if not isinstance(ref, dict):
        return {}
    reference = ref.get("reference")
    member_id = ""
    if isinstance(reference, str) and "Observation/" in reference:
        member_id = reference.split("Observation/", 1)[1].split("/", 1)[0]
    if member_id and member_id in by_id:
        member_ids.add(member_id)
        return lab_reading(by_id[member_id])
    display = ref.get("display")
    if isinstance(display, str) and display.strip():
        return {"name": _clip(display)}
    return {}


def _clip(value: str) -> str:
    text = " ".join(value.split())
    if len(text) <= _MAX_TEXT:
        return text
    return text[: _MAX_TEXT - 1] + "…"
