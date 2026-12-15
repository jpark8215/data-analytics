# FHIR Patient Intake and Appointment Booking Demo

Companion runnable Python script for the blog post:
"Build a Patient Intake and Appointment-Booking Flow on FHIR: From Questionnaire to Slot to Appointment, Without Double-Booking"

## Quick Start (Local HAPI FHIR v9.0.0)

Start a local HAPI FHIR JPA Server using Docker:

```bash
docker run -d -p 8080:8080 --name hapi-fhir hapiproject/hapi:v9.0.0-1-tomcat
```

Wait ~30 seconds for `http://localhost:8080/fhir/metadata` to respond, then install `requests` and run the synthetic workflow:

```bash
pip install requests
python fhir_intake_booking_demo.py
```

The script creates a synthetic `Practitioner`, `PractitionerRole`, `Schedule`, and UTC `Slot` resources, searches open slots, submits and extracts a `QuestionnaireResponse` into `Patient`, `Coverage`, and `MedicationStatement`, and runs two concurrent booking requests against the same `Slot` using an atomic transaction `Bundle` with `If-Match` optimistic locking so one request succeeds (`200`) and the second fails cleanly (`412 Precondition Failed`).
