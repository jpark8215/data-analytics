
"""
End-to-end synthetic patient intake and double-booking-safe FHIR scheduling demo.

Target:
    HAPI FHIR 9.0.0
    FHIR R4

Features:
    - Practitioner, PractitionerRole, Schedule, and Slot setup
    - Availability generated across the entire planning period
    - Synthetic Questionnaire and QuestionnaireResponse
    - Patient and Coverage creation
    - Optional MedicationStatement creation
    - Transaction-based appointment booking
    - Slot version precondition using Bundle.entry.request.ifMatch
    - Concurrent booking test using two different patients
    - Post-booking verification

Environment variables:
    FHIR_BASE_URL       Default: http://localhost:8080/fhir
    FHIR_TOKEN          Optional Bearer token
    CLINIC_TIMEZONE     Default: America/New_York
    REQUEST_TIMEOUT     Default: 30
"""

from __future__ import annotations

import os
import re
import sys
import uuid
import logging

from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import requests


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

FHIR_BASE_URL = os.getenv(
    "FHIR_BASE_URL",
    "http://localhost:8080/fhir"
).rstrip("/")

FHIR_TOKEN = os.getenv("FHIR_TOKEN")

CLINIC_TIMEZONE_NAME = os.getenv(
    "CLINIC_TIMEZONE",
    "America/New_York"
)

REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "30"))

try:
    CLINIC_TZ = ZoneInfo(CLINIC_TIMEZONE_NAME)
except ZoneInfoNotFoundError as exc:
    raise RuntimeError(
        f"Unknown clinic timezone: {CLINIC_TIMEZONE_NAME}"
    ) from exc


IDENTIFIER_SYSTEM = "https://example.org/fhir/identifiers"

QUESTIONNAIRE_URL = (
    "https://example.org/fhir/Questionnaire/patient-intake"
)

PRACTITIONER_ID = "demo-practitioner"
PRACTITIONER_ROLE_ID = "demo-practitioner-role"
SCHEDULE_ID = "demo-schedule"
PAYER_ORGANIZATION_ID = "demo-payer"
QUESTIONNAIRE_ID = "demo-patient-intake"

PLANNING_START = date(2026, 12, 16)
PLANNING_END = date(2026, 12, 23)

CLINIC_START_TIME = time(9, 0)
CLINIC_END_TIME = time(12, 0)
SLOT_DURATION_MINUTES = 30

AVAILABLE_WEEKDAYS = {
    0,  # Monday
    2,  # Wednesday
    4,  # Friday
}

SERVICE_TYPE = {
    "coding": [
        {
            "system": "http://snomed.info/sct",
            "code": "185389009",
            "display": "Follow-up encounter"
        }
    ],
    "text": "Outpatient appointment"
}

SESSION = requests.Session()

SESSION.headers.update({
    "Accept": "application/fhir+json",
    "Content-Type": "application/fhir+json"
})

if FHIR_TOKEN:
    SESSION.headers["Authorization"] = f"Bearer {FHIR_TOKEN}"


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

logger = logging.getLogger("fhir-demo")


# ---------------------------------------------------------------------------
# General HTTP and FHIR helpers
# ---------------------------------------------------------------------------

def fhir_url(resource_path: str) -> str:
    return f"{FHIR_BASE_URL}/{resource_path.lstrip('/')}"


def response_json(response: requests.Response) -> dict:
    """
    Safely parse a FHIR response.

    Some server errors or reverse proxies return HTML or plain text.
    """
    try:
        result = response.json()
        return result if isinstance(result, dict) else {
            "raw_response": result
        }
    except ValueError:
        return {
            "raw_response": response.text[:4000]
        }


def request(
    method: str,
    resource_path: str,
    *,
    json_body: dict | None = None,
    headers: dict | None = None,
    expected_status: set[int] | None = None
) -> requests.Response:
    url = fhir_url(resource_path)

    try:
        response = SESSION.request(
            method=method,
            url=url,
            json=json_body,
            headers=headers,
            timeout=REQUEST_TIMEOUT
        )
    except requests.RequestException as exc:
        raise RuntimeError(
            f"FHIR request failed: {method} {url}: {exc}"
        ) from exc

    if expected_status and response.status_code not in expected_status:
        body = response_json(response)

        raise RuntimeError(
            f"FHIR request failed: {method} {url}\n"
            f"HTTP status: {response.status_code}\n"
            f"Response: {body}"
        )

    return response


def read_resource(resource_type: str, resource_id: str) -> dict:
    response = request(
        "GET",
        f"{resource_type}/{resource_id}",
        expected_status={200}
    )

    return response_json(response)


def put_resource_if_missing(
    resource_type: str,
    resource_id: str,
    resource: dict
) -> dict:
    """
    Create a resource using a stable logical ID if it does not exist.

    Existing resources are deliberately not overwritten. In particular,
    existing Slots must not be reset to free during a rerun.
    """
    response = request(
        "GET",
        f"{resource_type}/{resource_id}"
    )

    if response.status_code == 200:
        logger.info(
            "%s/%s already exists; leaving it unchanged.",
            resource_type,
            resource_id
        )
        return response_json(response)

    if response.status_code != 404:
        raise RuntimeError(
            f"Could not check {resource_type}/{resource_id}: "
            f"HTTP {response.status_code}: "
            f"{response_json(response)}"
        )

    resource = dict(resource)
    resource["resourceType"] = resource_type
    resource["id"] = resource_id

    created = request(
        "PUT",
        f"{resource_type}/{resource_id}",
        json_body=resource,
        expected_status={200, 201}
    )

    logger.info(
        "Created %s/%s",
        resource_type,
        resource_id
    )

    return response_json(created)


def conditional_create(
    resource_type: str,
    resource: dict,
    identifier_system: str,
    identifier_value: str
) -> dict:
    """
    Create a resource only if the identifier does not already exist.

    The FHIR If-None-Exist header provides conditional-create behavior.
    """
    resource = dict(resource)
    resource["resourceType"] = resource_type

    condition = (
        f"identifier={identifier_system}|{identifier_value}"
    )

    response = request(
        "POST",
        resource_type,
        json_body=resource,
        headers={"If-None-Exist": condition},
        expected_status={200, 201}
    )

    return response_json(response)


def extract_resource_id(location: str, expected_type: str) -> str:
    """
    Extract a resource ID from either a relative or absolute Location URL.
    """
    path = urlparse(location).path.rstrip("/")
    segments = path.split("/")

    if len(segments) < 2:
        raise ValueError(f"Unexpected FHIR Location header: {location}")

    resource_type = segments[-2]
    resource_id = segments[-1]

    if resource_type != expected_type:
        raise ValueError(
            f"Expected {expected_type}, got {resource_type}: {location}"
        )

    if not resource_id:
        raise ValueError(f"Missing resource ID in Location: {location}")

    return resource_id


def get_created_resource_id(
    resource_type: str,
    identifier_value: str
) -> str:
    """
    Resolve a resource by its unique demo identifier.
    """
    response = request(
        "GET",
        (
            f"{resource_type}"
            f"?identifier={IDENTIFIER_SYSTEM}|{identifier_value}"
            f"&_count=2"
        ),
        expected_status={200}
    )

    bundle = response_json(response)
    entries = bundle.get("entry", [])

    if not entries:
        raise RuntimeError(
            f"Could not find {resource_type} with identifier "
            f"{identifier_value}"
        )

    if len(entries) > 1:
        raise RuntimeError(
            f"Identifier is not unique for {resource_type}: "
            f"{identifier_value}"
        )

    resource = entries[0].get("resource", {})
    resource_id = resource.get("id")

    if not resource_id:
        raise RuntimeError(
            f"Search result has no ID for {resource_type}"
        )

    return resource_id


# ---------------------------------------------------------------------------
# Practitioner, role, payer, and schedule
# ---------------------------------------------------------------------------

def create_practitioner() -> None:
    practitioner = {
        "resourceType": "Practitioner",
        "id": PRACTITIONER_ID,
        "identifier": [
            {
                "system": IDENTIFIER_SYSTEM,
                "value": "DEMO-PRACTITIONER-001"
            }
        ],
        "active": True,
        "name": [
            {
                "family": "Example",
                "given": ["Alex"]
            }
        ]
    }

    put_resource_if_missing(
        "Practitioner",
        PRACTITIONER_ID,
        practitioner
    )


def create_practitioner_role() -> None:
    role = {
        "resourceType": "PractitionerRole",
        "id": PRACTITIONER_ROLE_ID,
        "active": True,
        "practitioner": {
            "reference": f"Practitioner/{PRACTITIONER_ID}"
        },
        "code": [
            {
                "text": "Primary care clinician"
            }
        ],
        "availableTime": [
            {
                "daysOfWeek": [
                    "mon",
                    "wed",
                    "fri"
                ],
                "availableStartTime": "09:00:00",
                "availableEndTime": "12:00:00"
            }
        ]
    }

    put_resource_if_missing(
        "PractitionerRole",
        PRACTITIONER_ROLE_ID,
        role
    )


def create_payer_organization() -> None:
    payer = {
        "resourceType": "Organization",
        "id": PAYER_ORGANIZATION_ID,
        "identifier": [
            {
                "system": IDENTIFIER_SYSTEM,
                "value": "DEMO-PAYER-001"
            }
        ],
        "active": True,
        "name": "Synthetic Demo Health Plan"
    }

    put_resource_if_missing(
        "Organization",
        PAYER_ORGANIZATION_ID,
        payer
    )


def create_schedule() -> None:
    schedule = {
        "resourceType": "Schedule",
        "id": SCHEDULE_ID,
        "active": True,
        "actor": [
            {
                "reference": (
                    f"PractitionerRole/{PRACTITIONER_ROLE_ID}"
                ),
                "display": "Alex Example"
            }
        ],
        "serviceType": [SERVICE_TYPE],
        "planningHorizon": {
            "start": local_datetime(
                PLANNING_START,
                CLINIC_START_TIME
            ),
            "end": local_datetime(
                PLANNING_END,
                CLINIC_END_TIME
            )
        }
    }

    put_resource_if_missing(
        "Schedule",
        SCHEDULE_ID,
        schedule
    )


# ---------------------------------------------------------------------------
# Time-zone and Slot generation
# ---------------------------------------------------------------------------

def local_datetime(
    day: date,
    clock_time: time
) -> str:
    """
    Convert a clinic-local date/time into an ISO-8601 timestamp
    retaining its UTC offset.

    This handles daylight-saving offsets through ZoneInfo.
    """
    local_value = datetime.combine(
        day,
        clock_time
    ).replace(tzinfo=CLINIC_TZ)

    return local_value.isoformat(timespec="seconds")


def generate_slot_resources() -> list[dict]:
    """
    Generate 30-minute Slots across the complete planning period.

    Available days: Monday, Wednesday, Friday.
    Clinic hours: 09:00-12:00.
    """
    resources = []

    current_day = PLANNING_START

    while current_day <= PLANNING_END:

        if current_day.weekday() in AVAILABLE_WEEKDAYS:
            current_time = datetime.combine(
                current_day,
                CLINIC_START_TIME
            )

            end_time = datetime.combine(
                current_day,
                CLINIC_END_TIME
            )

            while (
                current_time + timedelta(
                    minutes=SLOT_DURATION_MINUTES
                )
                <= end_time
            ):
                slot_end = current_time + timedelta(
                    minutes=SLOT_DURATION_MINUTES
                )

                start_local = current_time.replace(
                    tzinfo=CLINIC_TZ
                )

                end_local = slot_end.replace(
                    tzinfo=CLINIC_TZ
                )

                slot_id = (
                    f"demo-slot-{current_day:%Y%m%d}-"
                    f"{current_time:%H%M}"
                )

                slot = {
                    "resourceType": "Slot",
                    "id": slot_id,
                    "identifier": [
                        {
                            "system": IDENTIFIER_SYSTEM,
                            "value": slot_id
                        }
                    ],
                    "serviceType": [SERVICE_TYPE],
                    "schedule": {
                        "reference": f"Schedule/{SCHEDULE_ID}"
                    },
                    "status": "free",
                    "start": start_local.isoformat(
                        timespec="seconds"
                    ),
                    "end": end_local.isoformat(
                        timespec="seconds"
                    )
                }

                resources.append(slot)

                current_time = slot_end

        current_day += timedelta(days=1)

    return resources


def create_slots() -> list[str]:
    """
    Create missing Slots without resetting existing Slot statuses.
    """
    slots = generate_slot_resources()

    for slot in slots:
        put_resource_if_missing(
            "Slot",
            slot["id"],
            slot
        )

    logger.info(
        "Availability generation complete: %d expected Slots.",
        len(slots)
    )

    return [slot["id"] for slot in slots]


# ---------------------------------------------------------------------------
# Questionnaire
# ---------------------------------------------------------------------------

def create_questionnaire() -> None:
    questionnaire = {
        "resourceType": "Questionnaire",
        "id": QUESTIONNAIRE_ID,
        "url": QUESTIONNAIRE_URL,
        "version": "1.0.0",
        "status": "active",
        "title": "Synthetic Patient Intake",
        "item": [
            {
                "linkId": "patient-name",
                "text": "Patient full name",
                "type": "string",
                "required": True
            },
            {
                "linkId": "dob",
                "text": "Date of birth",
                "type": "date",
                "required": True
            },
            {
                "linkId": "payer-name",
                "text": "Insurance payer",
                "type": "string",
                "required": True
            },
            {
                "linkId": "member-id",
                "text": "Insurance member ID",
                "type": "string",
                "required": True
            },
            {
                "linkId": "medications",
                "text": "Current medications",
                "type": "string",
                "required": False
            }
        ]
    }

    put_resource_if_missing(
        "Questionnaire",
        QUESTIONNAIRE_ID,
        questionnaire
    )


# ---------------------------------------------------------------------------
# Synthetic patient intake
# ---------------------------------------------------------------------------

def validate_intake(data: dict) -> dict:
    """
    Validate and normalize synthetic intake answers.
    """
    required_fields = [
        "patient_name",
        "dob",
        "payer_name",
        "member_id"
    ]

    for field in required_fields:
        value = data.get(field)

        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"Missing or invalid required intake field: {field}"
            )

    patient_name = data["patient_name"].strip()
    name_parts = patient_name.split()

    if len(name_parts) < 2:
        raise ValueError(
            "Patient name must contain at least a given and family name."
        )

    try:
        normalized_dob = date.fromisoformat(
            data["dob"].strip()
        )
    except ValueError as exc:
        raise ValueError(
            "DOB must be formatted as YYYY-MM-DD."
        ) from exc

    if normalized_dob > date.today():
        raise ValueError("DOB cannot be in the future.")

    medications = data.get("medications")

    if medications is not None:
        if not isinstance(medications, str):
            raise ValueError("Medications must be a string.")

        medications = medications.strip()

    return {
        "patient_name": patient_name,
        "given": name_parts[:-1],
        "family": name_parts[-1],
        "dob": normalized_dob.isoformat(),
        "payer_name": data["payer_name"].strip(),
        "member_id": data["member_id"].strip(),
        "medications": medications or ""
    }


def create_patient(intake: dict, patient_identifier: str) -> str:
    """
    Create a synthetic Patient using a stable identifier.

    Conditional create makes reruns less likely to create duplicates.
    """
    patient = {
        "resourceType": "Patient",
        "identifier": [
            {
                "system": IDENTIFIER_SYSTEM,
                "value": patient_identifier
            }
        ],
        "active": True,
        "name": [
            {
                "use": "official",
                "family": intake["family"],
                "given": intake["given"]
            }
        ],
        "birthDate": intake["dob"]
    }

    conditional_create(
        "Patient",
        patient,
        IDENTIFIER_SYSTEM,
        patient_identifier
    )

    patient_id = get_created_resource_id(
        "Patient",
        patient_identifier
    )

    logger.info(
        "Patient resolved: Patient/%s",
        patient_id
    )

    return patient_id


def create_questionnaire_response(
    intake: dict,
    patient_id: str,
    response_identifier: str
) -> str:
    """
    Create a completed QuestionnaireResponse linked to:
      - The actual Patient resource
      - The canonical Questionnaire URL
      - An authored timestamp
    """
    authored = datetime.now(
        timezone.utc
    ).isoformat(timespec="seconds")

    medication_answer = (
        intake["medications"]
        if intake["medications"]
        else "None reported"
    )

    questionnaire_response = {
        "resourceType": "QuestionnaireResponse",
        "identifier": {
            "system": IDENTIFIER_SYSTEM,
            "value": response_identifier
        },
        "questionnaire": QUESTIONNAIRE_URL,
        "status": "completed",
        "subject": {
            "reference": f"Patient/{patient_id}"
        },
        "authored": authored,
        "item": [
            {
                "linkId": "patient-name",
                "answer": [
                    {
                        "valueString": intake["patient_name"]
                    }
                ]
            },
            {
                "linkId": "dob",
                "answer": [
                    {
                        "valueDate": intake["dob"]
                    }
                ]
            },
            {
                "linkId": "payer-name",
                "answer": [
                    {
                        "valueString": intake["payer_name"]
                    }
                ]
            },
            {
                "linkId": "member-id",
                "answer": [
                    {
                        "valueString": intake["member_id"]
                    }
                ]
            },
            {
                "linkId": "medications",
                "answer": [
                    {
                        "valueString": medication_answer
                    }
                ]
            }
        ]
    }

    conditional_create(
        "QuestionnaireResponse",
        questionnaire_response,
        IDENTIFIER_SYSTEM,
        response_identifier
    )

    response_id = get_created_resource_id(
        "QuestionnaireResponse",
        response_identifier
    )

    logger.info(
        "QuestionnaireResponse resolved: QuestionnaireResponse/%s",
        response_id
    )

    return response_id


# ---------------------------------------------------------------------------
# Extract intake information into FHIR resources
# ---------------------------------------------------------------------------

def get_questionnaire_answers(
    questionnaire_response: dict
) -> dict:
    """
    Extract answers by linkId.

    Reject duplicate linkIds and malformed answer structures rather than
    silently overwriting values.
    """
    result = {}

    for item in questionnaire_response.get("item", []):
        link_id = item.get("linkId")

        if not link_id:
            raise ValueError(
                "QuestionnaireResponse item is missing linkId."
            )

        if link_id in result:
            raise ValueError(
                f"Duplicate QuestionnaireResponse linkId: {link_id}"
            )

        answers = item.get("answer", [])

        if not answers:
            result[link_id] = None
            continue

        if len(answers) != 1:
            raise ValueError(
                f"Expected one answer for {link_id}, "
                f"received {len(answers)}."
            )

        answer = answers[0]

        value_keys = [
            key for key in answer
            if key.startswith("value")
        ]

        if len(value_keys) != 1:
            raise ValueError(
                f"Invalid answer structure for {link_id}."
            )

        result[link_id] = answer[value_keys[0]]

    return result


def extract_intake_bundle(
    questionnaire_response: dict,
    patient_id: str,
    coverage_identifier: str,
    medication_identifier: str
) -> dict:
    """
    Convert QuestionnaireResponse answers into a transaction Bundle.

    Patient is already created and is referenced by its actual logical ID.

    Coverage is created conditionally by identifier.

    MedicationStatement is created only when a medication was reported.
    It uses status=unknown because the information is patient-reported
    and has not yet been clinically reconciled.
    """
    answers = get_questionnaire_answers(
        questionnaire_response
    )

    required = [
        "patient-name",
        "dob",
        "payer-name",
        "member-id"
    ]

    for key in required:
        if not answers.get(key):
            raise ValueError(
                f"QuestionnaireResponse is missing required answer: {key}"
            )

    patient_name = str(answers["patient-name"]).strip()
    payer_name = str(answers["payer-name"]).strip()
    member_id = str(answers["member-id"]).strip()
    dob = str(answers["dob"])

    if not patient_name or not payer_name or not member_id:
        raise ValueError("Required intake answer is blank.")

    try:
        date.fromisoformat(dob)
    except ValueError as exc:
        raise ValueError(
            "QuestionnaireResponse DOB is not a valid date."
        ) from exc

    patient_reference = {
        "reference": f"Patient/{patient_id}"
    }

    coverage = {
        "resourceType": "Coverage",
        "identifier": [
            {
                "system": IDENTIFIER_SYSTEM,
                "value": coverage_identifier
            }
        ],
        "status": "active",
        "type": {
            "text": payer_name
        },
        "subscriberId": member_id,
        "beneficiary": patient_reference,
        "payor": [
            {
                "reference": (
                    f"Organization/{PAYER_ORGANIZATION_ID}"
                ),
                "display": payer_name
            }
        ]
    }

    entries = [
        {
            "resource": coverage,
            "request": {
                "method": "POST",
                "url": "Coverage",
                "ifNoneExist": (
                    f"identifier={IDENTIFIER_SYSTEM}|"
                    f"{coverage_identifier}"
                )
            }
        }
    ]

    medication_text = answers.get("medications")

    if medication_text:
        medication_text = str(medication_text).strip()

    no_medication_values = {
        "",
        "none",
        "none reported",
        "no medications",
        "n/a",
        "na"
    }

    if (
        medication_text
        and medication_text.casefold() not in no_medication_values
    ):
        medication_statement = {
            "resourceType": "MedicationStatement",
            "identifier": [
                {
                    "system": IDENTIFIER_SYSTEM,
                    "value": medication_identifier
                }
            ],
            "status": "unknown",
            "medicationCodeableConcept": {
                "text": medication_text
            },
            "subject": patient_reference,
            "dateAsserted": (
                questionnaire_response.get("authored")
                or datetime.now(timezone.utc).isoformat()
            ),
            "informationSource": patient_reference,
            "note": [
                {
                    "text": (
                        "Patient-reported medication from synthetic "
                        "intake. Medication reconciliation is pending."
                    )
                }
            ]
        }

        entries.append({
            "resource": medication_statement,
            "request": {
                "method": "POST",
                "url": "MedicationStatement",
                "ifNoneExist": (
                    f"identifier={IDENTIFIER_SYSTEM}|"
                    f"{medication_identifier}"
                )
            }
        })

    return {
        "resourceType": "Bundle",
        "type": "transaction",
        "entry": entries
    }


def submit_intake_bundle(bundle: dict) -> dict:
    response = request(
        "POST",
        "",
        json_body=bundle,
        expected_status={200}
    )

    result = response_json(response)

    if result.get("resourceType") != "Bundle":
        raise RuntimeError(
            f"Expected transaction response Bundle: {result}"
        )

    if result.get("type") != "transaction-response":
        raise RuntimeError(
            f"Unexpected transaction response type: "
            f"{result.get('type')}"
        )

    for entry in result.get("entry", []):
        status = entry.get("response", {}).get("status", "")

        if not status.startswith(("200", "201")):
            raise RuntimeError(
                f"An intake transaction entry failed: {entry}"
            )

    return result


# ---------------------------------------------------------------------------
# Slot search and pagination
# ---------------------------------------------------------------------------

def search_all_pages(
    resource_type: str,
    params: dict
) -> list[dict]:
    """
    Retrieve all pages of a FHIR search Bundle using its next link.
    """
    response = request(
        "GET",
        resource_type,
        expected_status={200}
    )

    # Initial request with query parameters.
    url = fhir_url(resource_type)

    try:
        response = SESSION.get(
            url,
            params=params,
            timeout=REQUEST_TIMEOUT
        )
    except requests.RequestException as exc:
        raise RuntimeError(
            f"FHIR search failed: {exc}"
        ) from exc

    if response.status_code != 200:
        raise RuntimeError(
            f"FHIR search failed: HTTP {response.status_code}: "
            f"{response_json(response)}"
        )

    resources = []

    while True:
        bundle = response_json(response)

        if bundle.get("resourceType") != "Bundle":
            raise RuntimeError(
                "FHIR search did not return a Bundle."
            )

        for entry in bundle.get("entry", []):
            resource = entry.get("resource")

            if resource:
                resources.append(resource)

        next_url = None

        for link in bundle.get("link", []):
            if link.get("relation") == "next":
                next_url = link.get("url")
                break

        if not next_url:
            break

        try:
            response = SESSION.get(
                next_url,
                timeout=REQUEST_TIMEOUT
            )
        except requests.RequestException as exc:
            raise RuntimeError(
                f"FHIR pagination request failed: {exc}"
            ) from exc

        if response.status_code != 200:
            raise RuntimeError(
                f"FHIR pagination failed: HTTP "
                f"{response.status_code}: {response_json(response)}"
            )

    return resources


def search_free_slots() -> list[dict]:
    start_boundary = datetime.combine(
        PLANNING_START,
        time.min
    ).replace(tzinfo=CLINIC_TZ)

    end_boundary = datetime.combine(
        PLANNING_END + timedelta(days=1),
        time.min
    ).replace(tzinfo=CLINIC_TZ)

    params = {
        "schedule": f"Schedule/{SCHEDULE_ID}",
        "status": "free",
        "start": [
            f"ge{start_boundary.isoformat()}",
            f"lt{end_boundary.isoformat()}"
        ],
        "_sort": "start",
        "_count": "100"
    }

    slots = search_all_pages(
        "Slot",
        params
    )

    slots = [
        slot for slot in slots
        if slot.get("status") == "free"
    ]

    logger.info(
        "Found %d free Slots in the planning period.",
        len(slots)
    )

    return slots


# ---------------------------------------------------------------------------
# Safe booking
# ---------------------------------------------------------------------------

def build_appointment(
    slot: dict,
    patient_id: str,
    appointment_identifier: str
) -> dict:
    return {
        "resourceType": "Appointment",
        "identifier": [
            {
                "system": IDENTIFIER_SYSTEM,
                "value": appointment_identifier
            }
        ],
        "status": "booked",
        "serviceType": [SERVICE_TYPE],
        "start": slot["start"],
        "end": slot["end"],
        "slot": [
            {
                "reference": f"Slot/{slot['id']}"
            }
        ],
        "participant": [
            {
                "actor": {
                    "reference": f"Patient/{patient_id}"
                },
                "status": "accepted"
            },
            {
                "actor": {
                    "reference": (
                        f"Practitioner/{PRACTITIONER_ID}"
                    )
                },
                "status": "accepted"
            }
        ]
    }


def book_slot_safely(
    slot_snapshot: dict,
    patient_id: str,
    appointment_identifier: str,
    start_barrier: Barrier | None = None
) -> tuple[int, dict]:
    """
    Attempt to book a Slot using an optimistic concurrency precondition.

    The supplied slot_snapshot must contain the same version used by
    the competing booking attempt. This is intentional in the concurrency
    test: both requests compete against the same Slot version.

    The transaction updates the Slot to busy and creates the Appointment.
    If the version has changed, the server should reject the transaction.
    """
    slot_id = slot_snapshot.get("id")
    version_id = (
        slot_snapshot.get("meta", {}).get("versionId")
    )

    if not slot_id or not version_id:
        return 0, {
            "error": "Slot ID or meta.versionId is missing."
        }

    if slot_snapshot.get("status") != "free":
        return 0, {
            "error": "Slot is not free.",
            "slot_status": slot_snapshot.get("status")
        }

    if start_barrier is not None:
        try:
            start_barrier.wait(timeout=15)
        except Exception as exc:
            return 0, {
                "error": f"Concurrency barrier failed: {exc}"
            }

    busy_slot = dict(slot_snapshot)
    busy_slot["status"] = "busy"

    appointment = build_appointment(
        slot_snapshot,
        patient_id,
        appointment_identifier
    )

    transaction_bundle = {
        "resourceType": "Bundle",
        "type": "transaction",
        "entry": [
            {
                "resource": busy_slot,
                "request": {
                    "method": "PUT",
                    "url": f"Slot/{slot_id}",
                    "ifMatch": f'W/"{version_id}"'
                }
            },
            {
                "resource": appointment,
                "request": {
                    "method": "POST",
                    "url": "Appointment"
                }
            }
        ]
    }

    try:
        response = SESSION.post(
            fhir_url(""),
            json=transaction_bundle,
            timeout=REQUEST_TIMEOUT
        )

    except requests.RequestException as exc:
        return 0, {
            "error": str(exc)
        }

    result = response_json(response)

    return response.status_code, result


# ---------------------------------------------------------------------------
# Booking verification
# ---------------------------------------------------------------------------

def get_appointments_for_slot(slot_id: str) -> list[dict]:
    """
    Search Appointments and filter by the exact Slot reference.

    Pagination is handled so the verification does not depend on the
    server returning every matching Appointment on one page.
    """
    appointments = search_all_pages(
        "Appointment",
        {
            "slot": f"Slot/{slot_id}",
            "_count": "100"
        }
    )

    return [
        appointment
        for appointment in appointments
        if any(
            slot_ref.get("reference") == f"Slot/{slot_id}"
            for slot_ref in appointment.get("slot", [])
        )
    ]


def verify_booking(
    slot_id: str,
    expected_patient_id: str | None = None
) -> dict:
    slot = read_resource(
        "Slot",
        slot_id
    )

    appointments = get_appointments_for_slot(
        slot_id
    )

    if slot.get("status") != "busy":
        raise AssertionError(
            f"Expected Slot/{slot_id} to be busy; "
            f"actual status: {slot.get('status')}"
        )

    if len(appointments) != 1:
        raise AssertionError(
            f"Expected exactly one Appointment for Slot/{slot_id}; "
            f"found {len(appointments)}."
        )

    appointment = appointments[0]

    if appointment.get("status") != "booked":
        raise AssertionError(
            f"Expected Appointment status booked; "
            f"actual status: {appointment.get('status')}"
        )

    patient_references = {
        participant.get("actor", {}).get("reference")
        for participant in appointment.get("participant", [])
    }

    if expected_patient_id:
        expected_reference = f"Patient/{expected_patient_id}"

        if expected_reference not in patient_references:
            raise AssertionError(
                f"Winning Appointment does not reference "
                f"{expected_reference}."
            )

    return {
        "slot": slot,
        "appointment": appointment,
        "appointment_count": len(appointments)
    }


# ---------------------------------------------------------------------------
# End-to-end demo
# ---------------------------------------------------------------------------

def create_synthetic_intake(
    patient_identifier: str,
    response_identifier: str,
    coverage_identifier: str,
    medication_identifier: str,
    patient_name: str,
    dob: str,
    member_id: str,
    medications: str
) -> tuple[str, str]:
    """
    Create a synthetic Patient, QuestionnaireResponse, and intake data.
    """
    intake = validate_intake({
        "patient_name": patient_name,
        "dob": dob,
        "payer_name": "Synthetic Demo Health Plan",
        "member_id": member_id,
        "medications": medications
    })

    patient_id = create_patient(
        intake,
        patient_identifier
    )

    questionnaire_response_id = create_questionnaire_response(
        intake,
        patient_id,
        response_identifier
    )

    questionnaire_response = read_resource(
        "QuestionnaireResponse",
        questionnaire_response_id
    )

    intake_bundle = extract_intake_bundle(
        questionnaire_response,
        patient_id,
        coverage_identifier,
        medication_identifier
    )

    submit_intake_bundle(intake_bundle)

    return patient_id, questionnaire_response_id


def run_concurrent_booking_test() -> None:
    logger.info("Starting concurrent booking test.")

    # Use a known free Slot from the generated availability.
    free_slots = search_free_slots()

    if not free_slots:
        raise RuntimeError(
            "No free Slots are available for the concurrency test."
        )

    # Choose the first free Slot.
    selected_slot = free_slots[0]

    slot_id = selected_slot.get("id")

    if not slot_id:
        raise RuntimeError(
            "Selected Slot has no logical ID."
        )

    # Retrieve a fresh Slot version before either booking attempt.
    slot_snapshot = read_resource(
        "Slot",
        slot_id
    )

    if slot_snapshot.get("status") != "free":
        raise RuntimeError(
            f"Selected Slot is no longer free: {slot_id}"
        )

    version_id = slot_snapshot.get(
        "meta", {}
    ).get("versionId")

    if not version_id:
        raise RuntimeError(
            f"Slot/{slot_id} has no meta.versionId. "
            "Cannot perform a version-aware booking."
        )

    logger.info(
        "Both booking attempts will use Slot/%s version %s.",
        slot_id,
        version_id
    )

    # Two distinct patients compete for the same Slot.
    patient_1, _ = create_synthetic_intake(
        patient_identifier="TEST-PATIENT-001",
        response_identifier="TEST-QR-001",
        coverage_identifier="TEST-COVERAGE-001",
        medication_identifier="TEST-MEDICATION-001",
        patient_name="Taylor Synthetic",
        dob="1988-04-12",
        member_id="SYNTH-MEMBER-001",
        medications="None reported"
    )

    patient_2, _ = create_synthetic_intake(
        patient_identifier="TEST-PATIENT-002",
        response_identifier="TEST-QR-002",
        coverage_identifier="TEST-COVERAGE-002",
        medication_identifier="TEST-MEDICATION-002",
        patient_name="Jordan Synthetic",
        dob="1992-09-23",
        member_id="SYNTH-MEMBER-002",
        medications="Synthetic medication example"
    )

    # Both threads wait until they are ready, then attempt to book
    # against the same Slot version.
    barrier = Barrier(2)

    booking_attempts = [
        {
            "patient_id": patient_1,
            "appointment_identifier": "TEST-APPOINTMENT-001"
        },
        {
            "patient_id": patient_2,
            "appointment_identifier": "TEST-APPOINTMENT-002"
        }
    ]

    results = []

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(
                book_slot_safely,
                slot_snapshot,
                attempt["patient_id"],
                attempt["appointment_identifier"],
                barrier
            )
            for attempt in booking_attempts
        ]

        for future in futures:
            results.append(future.result())

    for index, (status_code, result) in enumerate(results, start=1):
        logger.info(
            "Booking attempt %d: HTTP %s",
            index,
            status_code
        )

        logger.info(
            "Booking attempt %d response: %s",
            index,
            result
        )

    # A successful FHIR transaction commonly returns HTTP 200.
    # Depending on HAPI's version-conflict handling, a competing
    # version-aware update may return HTTP 409 or HTTP 412.
    successes = [
        item for item in results
        if item[0] in {200, 201}
        and item[1].get("type") == "transaction-response"
    ]

    conflicts = [
        item for item in results
        if item[0] in {409, 412}
    ]

    if len(successes) != 1:
        raise AssertionError(
            f"Expected exactly one successful transaction; "
            f"found {len(successes)}."
        )

    if len(conflicts) != 1:
        raise AssertionError(
            f"Expected exactly one version conflict (409 or 412); "
            f"found {len(conflicts)}."
        )

    # Determine which patient was booked by checking the persisted
    # Appointment, rather than relying on thread completion order.
    verification = verify_booking(slot_id)

    appointment = verification["appointment"]

    booked_patient_references = [
        participant.get("actor", {}).get("reference")
        for participant in appointment.get("participant", [])
        if participant.get("actor", {}).get("reference", "").startswith(
            "Patient/"
        )
    ]

    if len(booked_patient_references) != 1:
        raise AssertionError(
            "Expected exactly one Patient participant in the Appointment."
        )

    booked_patient_reference = booked_patient_references[0]

    expected_patient_references = {
        f"Patient/{patient_1}",
        f"Patient/{patient_2}"
    }

    if booked_patient_reference not in expected_patient_references:
        raise AssertionError(
            "Persisted Appointment references an unexpected Patient: "
            f"{booked_patient_reference}"
        )

    logger.info("Concurrency test passed.")
    logger.info("Slot: %s", slot_id)
    logger.info("Slot status: %s", verification["slot"]["status"])
    logger.info(
        "Appointment: %s",
        appointment.get("id")
    )
    logger.info(
        "Winning Patient: %s",
        booked_patient_reference
    )
    logger.info(
        "Appointments for Slot: %d",
        verification["appointment_count"]
    )
    logger.info(
        "Exactly one transaction succeeded and one conflicted."
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def check_server() -> None:
    """
    Confirm that the FHIR endpoint is reachable and advertises R4.
    """
    response = request(
        "GET",
        "metadata",
        expected_status={200}
    )

    capability = response_json(response)

    fhir_version = capability.get("fhirVersion")

    logger.info(
        "FHIR server reports version: %s",
        fhir_version
    )

    if fhir_version and not str(fhir_version).startswith("4."):
        raise RuntimeError(
            f"This demo expects FHIR R4; server reports {fhir_version}."
        )


def main() -> int:
    try:
        logger.info("FHIR endpoint: %s", FHIR_BASE_URL)
        logger.info("Clinic timezone: %s", CLINIC_TIMEZONE_NAME)

        check_server()

        logger.info("Creating foundational FHIR resources.")

        create_practitioner()
        create_practitioner_role()
        create_payer_organization()
        create_schedule()
        create_questionnaire()

        logger.info("Generating appointment availability.")

        create_slots()

        logger.info("Running concurrent booking test.")

        run_concurrent_booking_test()

        logger.info(
            "End-to-end synthetic intake and scheduling demo completed."
        )

        return 0

    except Exception:
        logger.exception("FHIR demo failed.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
