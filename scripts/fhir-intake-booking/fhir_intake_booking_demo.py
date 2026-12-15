"""End-to-end synthetic patient intake and double-booking-safe FHIR scheduling demo for HAPI FHIR v9.0.0."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import json
import requests

FHIR_BASE = "http://localhost:8080/fhir"
HEADERS = {"Content-Type": "application/fhir+json", "Accept": "application/fhir+json"}
CLINIC_TZ = ZoneInfo("America/New_York")


def post_resource(resource: dict) -> dict:
    resp = requests.post(f"{FHIR_BASE}/{resource['resourceType']}", headers=HEADERS, json=resource, timeout=15)
    resp.raise_for_status()
    return resp.json()


def setup_availability() -> tuple[str, str, list[str]]:
    practitioner = post_resource({
        "resourceType": "Practitioner",
        "name": [{"family": "Patel", "given": ["Maya"]}],
        "active": True,
    })
    role = post_resource({
        "resourceType": "PractitionerRole",
        "active": True,
        "practitioner": {"reference": f"Practitioner/{practitioner['id']}"},
        "specialty": [{"coding": [{"system": "http://snomed.info/sct", "code": "419772000", "display": "Family practice"}]}],
        "availableTime": [{"daysOfWeek": ["mon", "wed", "fri"], "availableStartTime": "09:00:00", "availableEndTime": "12:00:00"}],
    })
    schedule = post_resource({
        "resourceType": "Schedule",
        "active": True,
        "serviceType": [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/service-type", "code": "124", "display": "General Practice"}]}],
        "actor": [{"reference": f"PractitionerRole/{role['id']}"}],
        "planningHorizon": {"start": "2026-12-16T00:00:00Z", "end": "2026-12-23T23:59:59Z"},
    })

    # Generate 30-minute UTC slots from a Timing-like recurring pattern (09:00-10:30 local clinic time)
    local_day = datetime(2026, 12, 16, 9, 0, tzinfo=CLINIC_TZ)
    slot_ids = []
    for i in range(3):
        start_utc = (local_day + timedelta(minutes=30 * i)).astimezone(timezone.utc)
        end_utc = start_utc + timedelta(minutes=30)
        slot = post_resource({
            "resourceType": "Slot",
            "schedule": {"reference": f"Schedule/{schedule['id']}"},
            "status": "free",
            "start": start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        slot_ids.append(slot["id"])
    return role["id"], schedule["id"], slot_ids


def search_open_slots(schedule_id: str, start_iso: str) -> list[dict]:
    resp = requests.get(
        f"{FHIR_BASE}/Slot",
        params={"schedule": f"Schedule/{schedule_id}", "status": "free", "start": f"ge{start_iso}"},
        headers={"Accept": "application/fhir+json"},
        timeout=15,
    )
    resp.raise_for_status()
    return [entry["resource"] for entry in resp.json().get("entry", [])]


def extract_intake_bundle(qr: dict) -> dict:
    """Deterministic Python extraction mirroring SDC QuestionnaireResponse -> discrete FHIR resources."""
    if qr.get("status") != "completed":
        raise ValueError("Refusing extraction: QuestionnaireResponse status must be 'completed'.")

    answers = {item["linkId"]: item["answer"][0] for item in qr.get("item", []) if item.get("answer")}
    full_name = answers["patient-name"]["valueString"].split()
    med_text = answers.get("medications", {}).get("valueString", "None reported")

    patient_uuid = "urn:uuid:11111111-1111-4111-8111-111111111111"
    return {
        "resourceType": "Bundle",
        "type": "transaction",
        "entry": [
            {
                "fullUrl": patient_uuid,
                "resource": {
                    "resourceType": "Patient",
                    "name": [{"family": full_name[-1], "given": full_name[:-1] or [full_name[0]]}],
                    "birthDate": answers["dob"]["valueDate"],
                },
                "request": {"method": "POST", "url": "Patient"},
            },
            {
                "resource": {
                    "resourceType": "Coverage",
                    "status": "active",
                    "beneficiary": {"reference": patient_uuid},
                    "subscriberId": answers["member-id"]["valueString"],
                    "payor": [{"display": answers["payer-name"]["valueString"]}],
                },
                "request": {"method": "POST", "url": "Coverage"},
            },
            {
                "resource": {
                    "resourceType": "MedicationStatement",
                    "status": "active",
                    "medicationCodeableConcept": {"text": med_text},
                    "subject": {"reference": patient_uuid},
                },
                "request": {"method": "POST", "url": "MedicationStatement"},
            },
        ],
    }


def book_slot_safely(slot_resource: dict, patient_id: str, practitioner_role_id: str) -> tuple[int, dict]:
    version_id = slot_resource["meta"]["versionId"]
    updated_slot = {**slot_resource, "status": "busy"}
    tx_bundle = {
        "resourceType": "Bundle",
        "type": "transaction",
        "entry": [
            {
                "resource": updated_slot,
                "request": {"method": "PUT", "url": f"Slot/{slot_resource['id']}", "ifMatch": f'W/"{version_id}"'},
            },
            {
                "resource": {
                    "resourceType": "Appointment",
                    "status": "booked",
                    "start": slot_resource["start"],
                    "end": slot_resource["end"],
                    "slot": [{"reference": f"Slot/{slot_resource['id']}"}],
                    "participant": [
                        {"actor": {"reference": f"Patient/{patient_id}"}, "status": "accepted"},
                        {"actor": {"reference": f"PractitionerRole/{practitioner_role_id}"}, "status": "accepted"},
                    ],
                },
                "request": {"method": "POST", "url": "Appointment"},
            },
        ],
    }
    resp = requests.post(FHIR_BASE, headers=HEADERS, json=tx_bundle, timeout=15)
    return resp.status_code, resp.json()


def main() -> None:
    role_id, schedule_id, _ = setup_availability()
    open_slots = search_open_slots(schedule_id, "2026-12-16T00:00:00Z")
    target_slot = open_slots[0]

    qr = post_resource({
        "resourceType": "QuestionnaireResponse",
        "status": "completed",
        "item": [
            {"linkId": "patient-name", "answer": [{"valueString": "Jordan Rivera"}]},
            {"linkId": "dob", "answer": [{"valueDate": "1989-04-12"}]},
            {"linkId": "payer-name", "answer": [{"valueString": "Synthetic Health Plan"}]},
            {"linkId": "member-id", "answer": [{"valueString": "SHP-90421"}]},
            {"linkId": "medications", "answer": [{"valueString": "Lisinopril 10mg daily"}]},
        ],
    })
    extracted = requests.post(FHIR_BASE, headers=HEADERS, json=extract_intake_bundle(qr), timeout=15)
    extracted.raise_for_status()
    patient_id = extracted.json()["entry"][0]["response"]["location"].split("/")[1]

    # Simulate two concurrent patients attempting to book the exact same slot
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(book_slot_safely, target_slot, patient_id, role_id)
        f2 = pool.submit(book_slot_safely, target_slot, patient_id, role_id)
        results = [f1.result(), f2.result()]

    print("Concurrent booking results:", json.dumps([{"status": r[0]} for r in results]))


if __name__ == "__main__":
    main()
