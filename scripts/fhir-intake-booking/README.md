# FHIR Patient Intake and Appointment Booking Demo

Companion runnable Python script for the blog post: **"Build a Patient Intake and Appointment-Booking Flow on FHIR: From Questionnaire to Slot to Appointment, Without Double-Booking"**

This demo implements a synthetic patient intake and appointment-booking workflow using FHIR R4 and HAPI FHIR JPA Server 9.0.0.

## Quick Start (Local HAPI FHIR 9.0.0)

### 1. Start HAPI FHIR

Run the HAPI FHIR Docker image:

```bash
docker run -d \
  --name hapi-fhir \
  -p 8080:8080 \
  hapiproject/hapi:v9.0.0-1-tomcat
```

Wait until the FHIR metadata endpoint responds:

```text
http://localhost:8080/fhir/metadata
```

You can check readiness with:

```bash
curl http://localhost:8080/fhir/metadata
```


You can check readiness with:

```bash
curl http://localhost:8080/fhir/metadata
```

### 2. Install the dependency

```bash
pip install requests
```

### 3. Run the demo

```bash
python fhir_intake_booking_demo.py
```

By default, the script connects to `http://localhost:8080/fhir`. To use a different FHIR server endpoint, set the `FHIR_BASE_URL` environment variable.

**Linux/macOS:**

```bash
export FHIR_BASE_URL="http://localhost:8080/fhir"
```

**Windows PowerShell:**

```powershell
$env:FHIR_BASE_URL = "http://localhost:8080/fhir"
```

## What the Script Demonstrates

The script performs the following workflow:

1. **Provider and scheduling setup:** Creates synthetic `Practitioner`, `PractitionerRole`, `Organization`, and `Schedule` resources.
2. **Availability generation:** Creates 30-minute `Slot` resources across the configured planning period, using the clinic's configured time zone.
3. **Slot discovery:** Searches for available Slots associated with the Schedule and handles paginated search results.
4. **Patient intake:** Creates a `Questionnaire` and a synthetic `QuestionnaireResponse` linked to the corresponding Patient.
5. **FHIR resource extraction:** Creates a `Patient` and `Coverage`. It creates a `MedicationStatement` only when a medication is reported. Patient-reported medication information is marked as unverified pending reconciliation.
6. **Concurrent appointment booking:** Runs two booking attempts, using different synthetic patients, against the same Slot version.
7. **Booking verification:** Checks the persisted Slot and Appointment resources to verify that only one Appointment was created for the contested Slot.

## Double-Booking Prevention

The booking workflow uses a FHIR transaction Bundle containing:

- A version-aware `PUT` request that changes the Slot status from `free` to `busy`.
- An `If-Match` version precondition on the Slot update.
- A `POST` request that creates the Appointment.

Both concurrent requests use the same initial Slot version. The expected outcome is one successful transaction and one rejected transaction, because the Slot version has changed.

The script accepts either HTTP `409 Conflict` or HTTP `412 Precondition Failed` as the losing request's conflict response. The exact status depends on the server's transaction and version-conflict handling. The script verifies the persisted Slot and Appointment state rather than relying only on HTTP status codes.

## Important Notes

- All patient and insurance information is synthetic test data.
- The script uses stable resource IDs and identifiers to reduce duplicate creation when rerun.
- Existing Slots are not automatically reset to `free`. Use a fresh Slot, or deliberately reset test data, before repeating the concurrency test.
- The default clinic time zone is `America/New_York`. Set `CLINIC_TIMEZONE` to change it.
- This is an educational integration demo, not a production-ready clinical scheduling application.
- Run the concurrency test against the exact HAPI FHIR version and database configuration you intend to use before relying on its behavior.

## Disclaimer

This demonstration does not provide clinical decision support, verify insurance eligibility, reconcile medications, or replace a production appointment-management workflow.