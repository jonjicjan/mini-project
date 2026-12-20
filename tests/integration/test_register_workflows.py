import io
import uuid
from datetime import date, time
from decimal import Decimal
from zipfile import ZipFile

import pytest
from django.http import Http404
from django.urls import reverse
from django.utils import timezone

from assessments.calculations import calculate_score, default_rule, validate_rule
from assessments.services import save_marks, save_rule
from attendance.calculations import summarise_statuses
from attendance.services import attendance_summary, save_attendance
from core.dates import parse_date
from core.errors import DomainError
from exports.models import ExportRecord
from exports.snapshot import build_export_snapshot, create_export
from registers.entries import apply_paste
from registers.paste import preview_paste
from scheduling.models import ScheduleConflict
from scheduling.services import (
    apply_rebuild,
    preview_rebuild,
    resolve_conflict,
    save_holiday,
    save_session,
    save_slot,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(timezone, "localdate", lambda *args, **kwargs: date(2026, 10, 4))


def operation(register):
    register.refresh_from_db()
    return {"expected_revision": register.revision, "request_id": uuid.uuid4()}


def add_student(faculty, register, usn="001", **values):
    apply_paste(
        faculty,
        register.pk,
        table="students",
        rows=[{"usn": usn, "name": "Sample Student", "eligible_from": "2026-08-01", **values}],
        **operation(register),
    )
    return register.students.get(usn=usn)


def add_session(faculty, register, day=date(2026, 10, 1), **values):
    result = save_session(
        faculty,
        register.pk,
        values={
            "scheduled_date": day,
            "period": "1",
            "start_time": time(9),
            "end_time": time(10),
            "kind": "lesson",
            **values,
        },
        **operation(register),
    )
    return register.sessions.get(pk=result["data"]["session_id"])


def test_paste_dates_csv_unicode_and_atomicity(faculty, register):
    assert parse_date("29/02/2024") == date(2024, 2, 29)
    for invalid in ["01/02/26", "29/02/2025", "2026-13-01"]:
        with pytest.raises(ValueError):
            parse_date(invalid)
    preview = preview_paste(
        '001,"Student, One"\n002,विद्यार्थी',
        table="students",
        delimiter="comma",
        mapping={"usn": 0, "name": 1},
    )
    assert not preview["errors"] and preview["rows"][0]["usn"] == "001"
    apply_paste(faculty, register.pk, table="students", rows=preview["rows"], **operation(register))
    first = register.students.get(usn="001")
    apply_paste(
        faculty,
        register.pk,
        table="students",
        rows=[{"usn": "002", "name": "Updated"}, {"usn": "001", "name": "Corrected"}],
        **operation(register),
    )
    first.refresh_from_db()
    assert first.name == "Corrected" and first.serial_number == 1
    op = operation(register)
    with pytest.raises(DomainError):
        apply_paste(
            faculty,
            register.pk,
            table="students",
            rows=[{"usn": "003", "name": "Good"}, {"usn": "004", "name": ""}],
            **op,
        )
    assert register.students.count() == 2
    register.refresh_from_db()
    assert register.revision == op["expected_revision"]
    assert preview_paste("001\tA\n001\tB", table="students")["errors"]


def test_timetable_paste_apply_and_conflict(faculty, register):
    text = (
        "weekday\tperiod\tstart_time\tend_time\teffective_from\teffective_to\n"
        "Monday\t1\t09:00\t10:00\t2026-08-01\t2026-12-31\n"
        "Monday\t2\t10:00\t11:00\t2026-08-01\t2026-12-31\n"
        "Tuesday\t3\t11:15\t12:15\t2026-08-01\t2026-12-31\n"
    )
    preview = preview_paste(text, table="timetable", delimiter="tab")
    assert not preview["errors"]
    assert len(preview["rows"]) == 3

    apply_paste(faculty, register.pk, table="timetable", rows=preview["rows"], **operation(register))
    register.refresh_from_db()
    assert register.timetable_entries.count() == 3

    slot1 = register.timetable_entries.get(weekday=0, period="1")
    assert slot1.start_time.strftime("%H:%M") == "09:00"
    assert slot1.end_time.strftime("%H:%M") == "10:00"

    # Attempting to apply an overlapping slot raises DomainError and rolls back atomically
    op = operation(register)
    with pytest.raises(DomainError, match="overlaps"):
        apply_paste(
            faculty,
            register.pk,
            table="timetable",
            rows=[{"weekday": "Monday", "period": "Conflict", "start_time": "09:30", "end_time": "10:30"}],
            **op,
        )
    assert register.timetable_entries.count() == 3
    register.refresh_from_db()
    assert register.revision == op["expected_revision"]


def test_manual_attendance_late_joiner_corrections_and_ownership(faculty, other_faculty, register):
    student = add_student(faculty, register)
    late = add_student(faculty, register, "002", eligible_from="2026-10-02")
    session = add_session(faculty, register)
    assert attendance_summary(register.pk, student.pk, through=date(2026, 10, 4))["eligible"] == 0
    op = operation(register)
    response = save_attendance(
        faculty,
        register.pk,
        session_id=session.pk,
        cells=[{"enrollment_id": str(student.pk), "status": "absent"}],
        complete=True,
        **op,
    )
    assert (
        save_attendance(
            faculty,
            register.pk,
            session_id=session.pk,
            cells=[{"enrollment_id": str(student.pk), "status": "absent"}],
            complete=True,
            **op,
        )
        == response
    )
    summary = attendance_summary(register.pk, student.pk, through=date(2026, 10, 4))
    assert summary["sequence"][str(session.pk)] == "A" and summary["eligible"] == 1
    assert attendance_summary(register.pk, late.pk, through=date(2026, 10, 4))["eligible"] == 0
    with pytest.raises(Http404):
        save_attendance(
            other_faculty,
            register.pk,
            session_id=session.pk,
            cells=[],
            complete=True,
            **operation(register),
        )
    future = add_session(faculty, register, date(2026, 10, 5))
    with pytest.raises(DomainError):
        save_attendance(
            faculty,
            register.pk,
            session_id=future.pk,
            cells=[],
            complete=True,
            **operation(register),
        )
    assert summarise_statuses(["present", "present", "absent", "present", "absent"])[
        "sequence"
    ] == ["1", "2", "A", "3", "A"]
    with pytest.raises(DomainError):
        apply_paste(
            faculty,
            register.pk,
            table="students",
            rows=[{"usn": "001", "name": "A", "eligible_from": "2026-10-03"}],
            **operation(register),
        )


def test_schedule_preview_stable_ids_holiday_reconciliation(faculty, register):
    add_student(faculty, register)
    apply_paste(
        faculty,
        register.pk,
        table="lessons",
        rows=[{"original_number": i, "topic": f"Topic {i}"} for i in range(1, 4)],
        **operation(register),
    )
    save_slot(
        faculty,
        register.pk,
        values={
            "weekday": 0,
            "period": "1",
            "start_time": time(9),
            "end_time": time(10),
            "effective_from": date(2026, 8, 1),
        },
        **operation(register),
    )
    register.refresh_from_db()
    preview = preview_rebuild(register, effective_from=date(2026, 10, 4))
    assert [m["date"] for m in preview["moves"]] == ["2026-10-05", "2026-10-12", "2026-10-19"]
    apply_rebuild(faculty, register.pk, preview=preview, **operation(register))
    ids = set(register.sessions.values_list("pk", flat=True))
    register.refresh_from_db()
    preview = preview_rebuild(register, effective_from=date(2026, 10, 4))
    apply_rebuild(faculty, register.pk, preview=preview, **operation(register))
    assert set(register.sessions.values_list("pk", flat=True)) == ids
    historical = add_session(faculty, register)
    save_attendance(
        faculty,
        register.pk,
        session_id=historical.pk,
        cells=[],
        complete=True,
        **operation(register),
    )
    save_holiday(
        faculty,
        register.pk,
        values={
            "start_date": date(2026, 10, 1),
            "end_date": date(2026, 10, 1),
            "reason": "Retrospective closure",
        },
        **operation(register),
    )
    item = ScheduleConflict.objects.get(session=historical)
    assert historical.attendance.count() == 1
    resolve_conflict(
        faculty,
        register.pk,
        conflict_id=item.pk,
        action="cancel",
        reason="No class held",
        **operation(register),
    )
    historical.refresh_from_db()
    assert historical.status == "cancelled" and historical.attendance.count() == 1


def test_test_replacement_and_saved_marks(faculty, register):
    student = add_student(faculty, register)
    lesson = add_session(faculty, register)
    test = add_session(
        faculty, register, kind="test", test_number=1, replacement=lesson.pk, end_time=time(11)
    )
    lesson.refresh_from_db()
    assert lesson.status == "cancelled"
    save_attendance(
        faculty, register.pk, session_id=test.pk, cells=[], complete=True, **operation(register)
    )
    summary = attendance_summary(register.pk, student.pk, through=date(2026, 10, 4))
    assert summary["eligible"] == 1 and summary["percentage"] == 100
    rule = default_rule()
    save_rule(faculty, register.pk, definition=rule, **operation(register))
    values = {key: "22.5" if key.startswith("A") else "20" for key in rule["assessments"]}
    save_marks(faculty, register.pk, rows=[{"usn": "001", **values}], **operation(register))
    marks = {m.assessment_key: {"value": m.value, "status": m.status} for m in student.marks.all()}
    assert calculate_score(rule, marks)["rounded"] == Decimal("43")
    save_marks(
        faculty,
        register.pk,
        rows=[{"usn": "001", "A1": "", "A2": "AB", "A3": "CLEAR"}],
        **operation(register),
    )
    assert student.marks.get(assessment_key="A1").value == Decimal("22.5")
    assert student.marks.get(assessment_key="A2").status == "absent"
    assert student.marks.get(assessment_key="A3").status == "missing"
    rule["assessments"]["A1"] = "10"
    with pytest.raises(DomainError):
        save_rule(faculty, register.pk, definition=rule, **operation(register))
    rule = default_rule()
    rule["components"][0]["weight_percent"] = "39.99"
    assert validate_rule(rule)


def test_actual_word_snapshot_is_private_and_immutable(faculty, other_faculty, register, client):
    student = add_student(faculty, register)
    session = add_session(faculty, register)
    save_attendance(
        faculty, register.pk, session_id=session.pk, cells=[], complete=True, **operation(register)
    )
    save_rule(faculty, register.pk, definition=default_rule(), **operation(register))
    save_marks(
        faculty, register.pk, rows=[{"usn": "001", "A1": "20", "T1": "22"}], **operation(register)
    )
    snapshot = build_export_snapshot(faculty, register.pk, through=date(2026, 10, 4), draft=True)
    assert snapshot["attendance"][str(student.pk)]["cells"][str(session.pk)] == "1"
    assert snapshot["assessments"]["students"][str(student.pk)]["display"][0] == "20"
    assert (
        snapshot["assessments"]["students"][str(student.pk)]["raw_marks"]["T1"]["status"]
        == "missing"
    )
    op = operation(register)
    result = create_export(faculty, register.pk, through=date(2026, 10, 4), draft=True, **op)
    assert (
        create_export(faculty, register.pk, through=date(2026, 10, 4), draft=True, **op) == result
    )
    record = ExportRecord.objects.get(pk=result["data"]["export_id"])
    initial = bytes(record.document)
    assert b"Sample Student" in ZipFile(io.BytesIO(initial)).read("word/document.xml")
    save_marks(faculty, register.pk, rows=[{"usn": "001", "A1": "19"}], **operation(register))
    client.force_login(faculty)
    response = client.get(reverse("export-download", args=[record.pk]))
    assert response.status_code == 200 and response.content == initial
    client.force_login(other_faculty)
    assert client.get(reverse("export-download", args=[record.pk])).status_code == 404


@pytest.mark.parametrize(
    "tab",
    [
        "students",
        "lessons",
        "timetable",
        "sessions",
        "holidays",
        "attendance",
        "rules",
        "marks",
        "exports",
        "preview",
    ],
)
def test_all_workspace_pages_are_private_and_render(client, faculty, other_faculty, register, tab):
    client.force_login(faculty)
    response = client.get(reverse("register-workspace", args=[register.pk, tab]))
    assert response.status_code == 200
    client.force_login(other_faculty)
    assert client.get(reverse("register-workspace", args=[register.pk, tab])).status_code == 404


def test_export_preview_redirects_and_is_private(client, faculty, other_faculty, register):
    client.force_login(faculty)
    record = ExportRecord.objects.create(
        register=register,
        owner=faculty,
        source_revision=register.revision,
        snapshot=build_export_snapshot(faculty, register.pk, through=date(2026, 10, 4), draft=True),
        checksum="dummy",
        document=b"docx-data",
    )
    response = client.get(reverse("export-preview", args=[record.pk]))
    assert response.status_code == 302
    assert f"export={record.pk}" in response.url
    client.force_login(other_faculty)
    assert client.get(reverse("export-preview", args=[record.pk])).status_code == 404


def test_paste_preview_does_not_write_and_apply_works(client, faculty, register):
    client.force_login(faculty)
    url = reverse("register-workspace", args=[register.pk, "students"])
    op = operation(register)
    response = client.post(
        url,
        {
            "action": "preview",
            "text": "001\tStudent One\n002\tStudent Two",
            "columns": "usn,name",
            "delimiter": "tab",
            **op,
        },
    )
    assert response.status_code == 200 and register.students.count() == 0
    preview_token = response.context["preview_token"]
    response = client.post(url, {"action": "apply_paste", "preview_token": preview_token})
    assert response.status_code == 302 and register.students.count() == 2


def test_invalid_mark_batch_rolls_back(faculty, register):
    student = add_student(faculty, register)
    save_rule(faculty, register.pk, definition=default_rule(), **operation(register))
    with pytest.raises(DomainError):
        save_marks(
            faculty,
            register.pk,
            rows=[{"usn": "001", "A1": "20", "T1": "999"}],
            **operation(register),
        )
    assert not student.marks.exists()


def test_historical_import_requires_time_confirmation(faculty, register):
    add_student(faculty, register)
    apply_paste(
        faculty,
        register.pk,
        table="lessons",
        rows=[
            {
                "original_number": 1,
                "topic": "Historical topic",
                "original_date": "2026-09-01",
                "reported_execution_date": "2026-09-02",
            }
        ],
        **operation(register),
    )
    session = register.sessions.get()
    assert (
        session.status == "conducted"
        and not session.time_confirmed
        and not session.attendance.exists()
    )
    with pytest.raises(DomainError, match="Confirm"):
        save_attendance(
            faculty,
            register.pk,
            session_id=session.pk,
            cells=[],
            complete=True,
            **operation(register),
        )
    save_session(
        faculty,
        register.pk,
        values={
            "id": str(session.pk),
            "start_time": time(11),
            "end_time": time(12),
            "exception_reason": "Confirmed against original register",
        },
        **operation(register),
    )
    save_attendance(
        faculty, register.pk, session_id=session.pk, cells=[], complete=True, **operation(register)
    )
    assert session.attendance.count() == 1
    with pytest.raises(DomainError, match="future"):
        apply_paste(
            faculty,
            register.pk,
            table="lessons",
            rows=[
                {
                    "original_number": 2,
                    "topic": "Future execution",
                    "reported_execution_date": "2026-11-02",
                }
            ],
            **operation(register),
        )


def test_stale_schedule_preview_is_rejected(faculty, register):
    register.refresh_from_db()
    preview = preview_rebuild(register, effective_from=date(2026, 10, 4))
    add_student(faculty, register)
    with pytest.raises(DomainError, match="changed"):
        apply_rebuild(faculty, register.pk, preview=preview, **operation(register))


def test_delete_student_removes_records_and_renumbers(client, faculty, register):
    client.force_login(faculty)
    s1 = add_student(faculty, register, usn="1KS21CS001", name="First Student")
    s2 = add_student(faculty, register, usn="1KS21CS002", name="Second Student")
    register.refresh_from_db()
    assert register.students.count() == 2

    response = client.post(
        reverse("register-workspace", kwargs={"register_id": register.pk, "tab": "students"}),
        {
            "action": "delete_student",
            "student_id": str(s1.pk),
            "expected_revision": register.revision,
            "request_id": str(uuid.uuid4()),
        },
    )
    assert response.status_code == 302
    register.refresh_from_db()
    assert register.students.count() == 1
    remaining = register.students.first()
    assert remaining.pk == s2.pk
    assert remaining.serial_number == 1


def test_invalid_or_deleted_edit_id_does_not_404(client, faculty, register):
    client.force_login(faculty)
    # 1. Non-existent UUID
    response = client.get(
        reverse("register-workspace", args=[register.pk, "students"]) + f"?edit={uuid.uuid4()}"
    )
    assert response.status_code == 302
    assert response.url == reverse("register-workspace", args=[register.pk, "students"])

    # 2. Malformed ID string
    response = client.get(
        reverse("register-workspace", args=[register.pk, "students"]) + "?edit=not-a-valid-uuid"
    )
    assert response.status_code == 302
    assert response.url == reverse("register-workspace", args=[register.pk, "students"])


def test_delete_already_deleted_student_does_not_404(client, faculty, register):
    client.force_login(faculty)
    fake_id = uuid.uuid4()
    response = client.post(
        reverse("register-workspace", args=[register.pk, "students"]),
        {
            "action": "delete_student",
            "student_id": str(fake_id),
            "expected_revision": register.revision,
            "request_id": str(uuid.uuid4()),
        },
    )
    assert response.status_code == 302
    assert response.url == reverse("register-workspace", args=[register.pk, "students"])


def test_parse_timetable_upload_ocr_text_and_apply_slots(client, faculty, register):
    client.force_login(faculty)
    ocr_raw = """
    DAY / TIME    09:00-10:00    10:00-11:00    11:15-12:15
    MONDAY        21CS51         MATH           PHYSICS
    WEDNESDAY     CHEMISTRY      21CS51         ENGLISH
    FRIDAY        CIVIL          MECHANICAL     21CS51
    """
    url_parse = reverse("timetable-upload-ocr", args=[register.pk])
    resp_parse = client.post(
        url_parse,
        {"raw_text": ocr_raw, "subject_filter": "21CS51"},
    )
    assert resp_parse.status_code == 200
    data = resp_parse.json()
    assert data["status"] == "ok"
    assert data["total"] == 3
    assert len(data["slots"]) == 3
    assert data["slots"][0]["weekday"] == "Monday"
    assert data["slots"][0]["period"] == "1"
    assert data["slots"][0]["start_time"] == "09:00"
    assert data["slots"][0]["end_time"] == "10:00"

    # Now apply the extracted slots
    url_apply = reverse("timetable-apply-slots", args=[register.pk])
    import json
    resp_apply = client.post(
        url_apply,
        data=json.dumps({"slots": data["slots"]}),
        content_type="application/json",
    )
    assert resp_apply.status_code == 200
    res = resp_apply.json()
    assert res["status"] == "ok"
    assert res["count"] == 3

    # Verify slots exist in database for this register
    assert register.timetable_entries.count() == 3
    mon = register.timetable_entries.get(weekday=0)
    assert mon.period == "1"
    assert mon.start_time == time(9, 0)
    assert mon.end_time == time(10, 0)


def test_parse_timetable_upload_master_image_and_sync_details(client, faculty, register):
    from pathlib import Path
    img_path = Path(
        r"C:\Users\Jamal Khan\.gemini\antigravity\brain\4a63b49a-bd63-42e5-8dcd-e7a8d22631ff\.user_uploaded\media_1794761005759_3acb7d71.jpg"
    )
    if not img_path.is_file():
        return

    client.force_login(faculty)
    url_parse = reverse("timetable-upload-ocr", args=[register.pk])

    # Upload with register subject code (e.g. BCS501)
    with img_path.open("rb") as f:
        resp = client.post(
            url_parse,
            {"file": f, "subject_filter": "BCS501"},
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["filter_matched"] is True
    assert len(data["slots"]) == 4
    assert len(data["detected_subjects"]) >= 5

    # Apply slots with update_register_details=True
    url_apply = reverse("timetable-apply-slots", args=[register.pk])
    import json
    resp_apply = client.post(
        url_apply,
        data=json.dumps({
            "slots": data["slots"],
            "update_register_details": True,
            "subject_code": "BCS501",
            "subject_name": "SOFTWARE ENGINEERING & PROJECT MANAGEMENT",
            "faculty_name": "Ms. CHAITRA Y R",
        }),
        content_type="application/json",
    )
    assert resp_apply.status_code == 200
    register.refresh_from_db()
    assert register.subject_code == "BCS501"
    assert register.subject_name == "SOFTWARE ENGINEERING & PROJECT MANAGEMENT"
    assert register.faculty_name == "Ms. CHAITRA Y R"
    assert register.timetable_entries.count() == 4


def test_delete_timetable_slot_and_clear_all(client, faculty, register):
    client.force_login(faculty)
    from datetime import time
    from scheduling.services import save_slot

    # Create two slots
    save_slot(
        faculty,
        register.pk,
        values={
            "weekday": 0,
            "period": "1",
            "start_time": time(9, 0),
            "end_time": time(10, 0),
            "effective_from": register.term_start,
            "effective_to": register.term_end,
        },
        expected_revision=register.revision,
        request_id=uuid.uuid4(),
    )
    register.refresh_from_db()
    save_slot(
        faculty,
        register.pk,
        values={
            "weekday": 1,
            "period": "2",
            "start_time": time(10, 0),
            "end_time": time(11, 0),
            "effective_from": register.term_start,
            "effective_to": register.term_end,
        },
        expected_revision=register.revision,
        request_id=uuid.uuid4(),
    )
    register.refresh_from_db()
    assert register.timetable_entries.count() == 2

    # Delete first slot using delete_entry
    first_slot = register.timetable_entries.order_by("weekday").first()
    resp = client.post(
        reverse("register-workspace", args=[register.pk, "timetable"]),
        {
            "action": "delete_entry",
            "entry_id": str(first_slot.pk),
            "expected_revision": register.revision,
            "request_id": str(uuid.uuid4()),
        },
    )
    assert resp.status_code == 302
    register.refresh_from_db()
    assert register.timetable_entries.count() == 1

    # Clear all slots using clear_timetable
    resp_clear = client.post(
        reverse("register-workspace", args=[register.pk, "timetable"]),
        {
            "action": "clear_timetable",
            "expected_revision": register.revision,
            "request_id": str(uuid.uuid4()),
        },
    )
    assert resp_clear.status_code == 302
    register.refresh_from_db()
    assert register.timetable_entries.count() == 0


def test_any_day_attendance_launcher_and_direct_matrix_toggle(client, faculty, register):
    import json

    client.force_login(faculty)
    # Enroll 1 student
    apply_paste(
        faculty,
        register.pk,
        table="students",
        rows=[{"usn": "1KS24AI001", "name": "Aarav", "eligible_from": date(2026, 9, 1)}],
        expected_revision=register.revision,
        request_id=uuid.uuid4(),
    )
    student = register.students.get(usn="1KS24AI001")
    register.refresh_from_db()

    # Open/create session for any day directly from Attendance tab
    resp = client.post(
        reverse("register-workspace", args=[register.pk, "attendance"]),
        {
            "action": "open_or_create_session",
            "scheduled_date": "2026-09-10",
            "period": "2",
            "start_time": "09:25",
            "end_time": "10:20",
            "expected_revision": register.revision,
            "request_id": str(uuid.uuid4()),
        },
    )
    assert resp.status_code == 302
    session = register.sessions.get(scheduled_date=date(2026, 9, 10), period="2")
    register.refresh_from_db()

    # Complete class (marks Aarav present)
    save_attendance(
        faculty,
        register.pk,
        session_id=session.pk,
        cells=[],
        complete=True,
        expected_revision=register.revision,
        request_id=uuid.uuid4(),
    )

    # Toggle cell directly via matrix endpoint (Present -> Absent)
    toggle_url = reverse("attendance-toggle-cell", args=[register.pk])
    resp_toggle = client.post(
        toggle_url,
        data=json.dumps(
            {"session_id": str(session.pk), "enrollment_id": str(student.pk), "status": "toggle"}
        ),
        content_type="application/json",
    )
    assert resp_toggle.status_code == 200
    payload = resp_toggle.json()
    assert payload["status"] == "ok"
    assert payload["new_status"] == "absent"
    assert payload["sequence"][str(session.pk)] == "A"
    assert payload["attended"] == 0
    assert payload["percentage"] == 0.0

    # Toggle again (Absent -> Unmarked)
    resp_toggle2 = client.post(
        toggle_url,
        data=json.dumps(
            {"session_id": str(session.pk), "enrollment_id": str(student.pk), "status": "toggle"}
        ),
        content_type="application/json",
    )
    assert resp_toggle2.status_code == 200
    payload2 = resp_toggle2.json()
    assert payload2["new_status"] == "unmarked"
    assert payload2["sequence"][str(session.pk)] == ""
    assert payload2["attended"] == 0

    # Toggle third time (Unmarked -> Present)
    resp_toggle3 = client.post(
        toggle_url,
        data=json.dumps(
            {"session_id": str(session.pk), "enrollment_id": str(student.pk), "status": "toggle"}
        ),
        content_type="application/json",
    )
    assert resp_toggle3.status_code == 200
    payload3 = resp_toggle3.json()
    assert payload3["new_status"] == "present"
    assert payload3["sequence"][str(session.pk)] == "1"
    assert payload3["attended"] == 1
    assert payload3["percentage"] == 100.0


def test_print_preview_inline_edit_and_save_export(client, faculty, register):
    import json

    client.force_login(faculty)
    apply_paste(
        faculty,
        register.pk,
        table="students",
        rows=[{"usn": "1KS24AI002", "name": "Old Name", "eligible_from": date(2026, 9, 1)}],
        expected_revision=register.revision,
        request_id=uuid.uuid4(),
    )
    register.refresh_from_db()
    apply_paste(
        faculty,
        register.pk,
        table="lessons",
        rows=[{"original_number": 1, "topic": "Old Topic"}],
        expected_revision=register.revision,
        request_id=uuid.uuid4(),
    )
    student = register.students.get(usn="1KS24AI002")
    lesson = register.lessons.get(original_number=1)

    url = reverse("preview-save-edits", args=[register.pk])
    resp = client.post(
        url,
        data=json.dumps({
            "register": {"subject_name": "Updated Subject"},
            "lessons": [{"id": str(lesson.pk), "topic": "Updated Topic", "remarks": "Done"}],
            "students": [{"id": str(student.pk), "usn": "1KS24AI002", "name": "New Name"}],
            "export_word": True,
        }),
        content_type="application/json",
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["download_url"] is not None

    register.refresh_from_db()
    student.refresh_from_db()
    lesson.refresh_from_db()
    assert register.subject_name == "Updated Subject"
    assert student.name == "New Name"
    assert lesson.topic == "Updated Topic"
    assert lesson.remarks == "Done"


def test_academic_risk_page_routes_permissions_filters_and_real_data(client, faculty, other_faculty, register):
    # Unauthenticated access is redirected to login
    global_url = reverse("academic-risk")
    work_url = reverse("register-workspace", args=[register.pk, "academic-risk"])
    assert client.get(global_url).status_code == 302
    assert client.get(work_url).status_code == 302

    # Other faculty cannot access another faculty's /work/academic-risk/
    client.force_login(other_faculty)
    assert client.get(work_url).status_code == 404
    # Other faculty's global dashboard does not leak register's students
    resp_other = client.get(global_url)
    assert resp_other.status_code == 200

    # Enroll two students and record attendance + marks for faculty's register
    client.force_login(faculty)
    apply_paste(
        faculty,
        register.pk,
        table="students",
        rows=[
            {"usn": "1KS24AI010", "name": "High Risk Student", "eligible_from": date(2026, 9, 1)},
            {"usn": "1KS24AI011", "name": "Low Risk Student", "eligible_from": date(2026, 9, 1)},
        ],
        expected_revision=register.revision,
        request_id=uuid.uuid4(),
    )
    s_high = register.students.get(usn="1KS24AI010")
    s_low = register.students.get(usn="1KS24AI011")
    register.refresh_from_db()

    # Before any attendance/marks, both show Insufficient Data
    resp_insuff = client.get(global_url)
    assert resp_insuff.status_code == 200
    assert "Insufficient Data" in resp_insuff.content.decode()

    # Add a conducted class where High Risk Student is absent (0%) and Low Risk Student is present (100%)
    sess = add_session(faculty, register, scheduled_date=date(2026, 9, 10))
    register.refresh_from_db()
    save_attendance(
        faculty,
        register.pk,
        session_id=sess.pk,
        cells=[
            {"enrollment_id": str(s_high.pk), "status": "absent"},
            {"enrollment_id": str(s_low.pk), "status": "present"},
        ],
        complete=True,
        expected_revision=register.revision,
        request_id=uuid.uuid4(),
    )
    register.refresh_from_db()
    save_rule(
        faculty,
        register.pk,
        definition=default_rule(),
        expected_revision=register.revision,
        request_id=uuid.uuid4(),
    )
    register.refresh_from_db()
    save_marks(
        faculty,
        register.pk,
        rows=[
            {"usn": "1KS24AI010", "A1": "5", "A2": "5", "A3": "5", "T1": "5"},
            {"usn": "1KS24AI011", "A1": "23", "A2": "24", "A3": "23", "T1": "24"},
        ],
        expected_revision=register.revision,
        request_id=uuid.uuid4(),
    )

    # Global route renders both students with correct risk classification
    resp_global = client.get(global_url)
    assert resp_global.status_code == 200
    body = resp_global.content.decode()
    assert "High Risk Student" in body
    assert "Low Risk Student" in body

    # Filter by risk=High shows only High Risk Student (1KS24AI010)
    resp_filtered = client.get(global_url + "?risk=High")
    assert resp_filtered.status_code == 200
    fbody = resp_filtered.content.decode()
    assert "1KS24AI010" in fbody
    assert "1KS24AI011" not in fbody

    # /work/academic-risk/ route renders cleanly for the register owner
    resp_work = client.get(work_url)
    assert resp_work.status_code == 200
    assert "High Risk Student" in resp_work.content.decode()


def test_holiday_image_and_text_upload_and_batch_apply(client, faculty, register):
    import json
    from pathlib import Path

    client.force_login(faculty)
    parse_url = reverse("holiday-upload-ocr", args=[register.pk])
    apply_url = reverse("holiday-apply-batch", args=[register.pk])

    # 1. Text upload parsing
    resp_txt = client.post(
        parse_url,
        {"raw_text": "2026-09-14 Ganesha Chaturthi\n2026-10-02 Gandhi Jayanti"},
    )
    assert resp_txt.status_code == 200
    data_txt = resp_txt.json()
    assert data_txt["status"] == "ok"
    assert len(data_txt["holidays"]) == 2

    # 2. Image upload parsing (Calendar of Events)
    img_path = Path(
        r"C:\Users\Jamal Khan\.gemini\antigravity\brain\4a63b49a-bd63-42e5-8dcd-e7a8d22631ff\.user_uploaded\media_1796501028235_f6dee3d9.jpg"
    )
    if img_path.is_file():
        with img_path.open("rb") as f:
            resp_img = client.post(parse_url, {"file": f})
        assert resp_img.status_code == 200
        img_data = resp_img.json()
        assert img_data["status"] == "ok"
        assert img_data["total"] >= 8
        dates = {h["start_date"] for h in img_data["holidays"]}
        assert "2026-09-14" in dates
        assert "2026-10-02" in dates
        assert "2026-12-25" in dates

    # 3. Apply batch holidays to register
    resp_apply = client.post(
        apply_url,
        data=json.dumps({
            "holidays": data_txt["holidays"],
            "replace_existing": True,
        }),
        content_type="application/json",
    )
    assert resp_apply.status_code == 200
    assert resp_apply.json()["count"] == 2
    assert register.holidays.count() == 2


def test_sunday_and_holiday_attendance_blocked(client, faculty, register):
    import json

    client.force_login(faculty)
    apply_paste(
        faculty,
        register.pk,
        table="students",
        rows=[{"usn": "1KS24AI020", "name": "Test Student", "eligible_from": date(2026, 9, 1)}],
        expected_revision=register.revision,
        request_id=uuid.uuid4(),
    )
    student = register.students.get(usn="1KS24AI020")
    register.refresh_from_db()

    # Declare 2026-09-14 (Monday) as a holiday
    save_holiday(
        faculty,
        register.pk,
        values={"start_date": date(2026, 9, 14), "end_date": date(2026, 9, 14), "reason": "Ganesha Chaturthi"},
        expected_revision=register.revision,
        request_id=uuid.uuid4(),
    )
    register.refresh_from_db()

    # 1. open_or_create_session rejects Sunday (2026-09-13)
    resp_sun = client.post(
        reverse("register-workspace", args=[register.pk, "attendance"]),
        {
            "action": "open_or_create_session",
            "scheduled_date": "2026-09-13",
            "period": "1",
            "start_time": "08:30",
            "end_time": "09:25",
            "expected_revision": register.revision,
            "request_id": str(uuid.uuid4()),
        },
    )
    assert resp_sun.status_code == 422
    assert "Sunday" in resp_sun.content.decode()

    # 2. open_or_create_session rejects declared Holiday (2026-09-14)
    resp_hol = client.post(
        reverse("register-workspace", args=[register.pk, "attendance"]),
        {
            "action": "open_or_create_session",
            "scheduled_date": "2026-09-14",
            "period": "1",
            "start_time": "08:30",
            "end_time": "09:25",
            "expected_revision": register.revision,
            "request_id": str(uuid.uuid4()),
        },
    )
    assert resp_hol.status_code == 422
    assert "holiday" in resp_hol.content.decode().lower()

    # 3. Even if a session existed prior to declaring a holiday, save_attendance & matrix toggle reject it
    sess = add_session(faculty, register, scheduled_date=date(2026, 9, 15))
    register.refresh_from_db()
    save_holiday(
        faculty,
        register.pk,
        values={"start_date": date(2026, 9, 15), "end_date": date(2026, 9, 15), "reason": "Bandh"},
        expected_revision=register.revision,
        request_id=uuid.uuid4(),
    )
    register.refresh_from_db()

    with pytest.raises(DomainError, match="holiday"):
        save_attendance(
            faculty,
            register.pk,
            session_id=sess.pk,
            cells=[{"enrollment_id": str(student.pk), "status": "present"}],
            complete=True,
            expected_revision=register.revision,
            request_id=uuid.uuid4(),
        )

    toggle_url = reverse("attendance-toggle-cell", args=[register.pk])
    resp_tog = client.post(
        toggle_url,
        data=json.dumps({"session_id": str(sess.pk), "enrollment_id": str(student.pk), "status": "toggle"}),
        content_type="application/json",
    )
    assert resp_tog.status_code == 422
    assert "holiday" in resp_tog.json()["message"].lower()


def test_dynamic_marking_system_creation_and_preview(client, faculty):
    from assessments.calculations import build_dynamic_rule
    from exports.preview import prepare_booklet_preview
    from registers.models import Register

    client.force_login(faculty)
    resp = client.post(
        reverse("register-create"),
        data={
            "subject_name": "Dynamic CIE Course",
            "subject_code": "BCS599",
            "academic_year": "2026-27",
            "faculty_name": "Dr. Test",
            "branch": "AIML",
            "semester": "5",
            "section": "B",
            "term_start": "2026-09-01",
            "term_end": "2026-12-30",
            "test_count": "2",
            "each_test_marks": "30",
            "test_weight": "60",
            "test_method": "mean_normalised",
            "test_best_n": "2",
            "assignment_count": "2",
            "each_assignment_marks": "15",
            "assignment_weight": "20",
            "assignment_method": "mean_normalised",
            "assignment_best_n": "2",
            "activity_count": "1",
            "each_activity_marks": "10",
            "activity_weight": "10",
            "other_label": "Quiz",
            "other_marks": "10",
            "other_weight": "10",
            "final_maximum": "50",
            "rounding": "whole_half_up",
            "expected_revision": str(faculty.revision),
            "request_id": str(uuid.uuid4()),
        },
    )
    assert resp.status_code == 302
    reg = Register.objects.get(subject_code="BCS599")
    assert hasattr(reg, "marking_rule")
    rule = reg.marking_rule.definition
    assert rule["dynamic_config"]["test_count"] == 2
    assert rule["dynamic_config"]["other_label"] == "Quiz"

    add_student(faculty, reg, usn="1KS24AI099", name="Preview Student")
    reg.refresh_from_db()
    save_marks(
        faculty,
        reg.pk,
        rows=[{"usn": "1KS24AI099", "A1": "15", "A2": "15", "C1": "10", "O1": "10", "T1": "30", "T2": "30"}],
        expected_revision=reg.revision,
        request_id=uuid.uuid4(),
    )
    snapshot = build_export_snapshot(faculty, reg.pk, through=date(2026, 10, 4), draft=True)
    preview = prepare_booklet_preview(snapshot)
    assess_page = next(p for p in preview["pages"] if p.get("kind") == "assessment")
    titles = [g["title"] for g in assess_page["dynamic_groups"]]
    assert any("QUIZ" in t for t in titles)
    assert any("ACTIVITY" in t for t in titles)
    assert "III TEST" not in titles


def test_random_attendance_85_to_95_and_test_cumulative(faculty, register):
    from attendance.services import attendance_summaries, mark_random_attendance
    from scheduling.services import save_session

    s1 = add_student(faculty, register, usn="1KS24AI101", name="Student One")
    s2 = add_student(faculty, register, usn="1KS24AI102", name="Student Two")
    days = [
        date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 3), date(2026, 9, 4),
        date(2026, 9, 7), date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10),
        date(2026, 9, 11), date(2026, 9, 12), date(2026, 9, 14), date(2026, 9, 15),
        date(2026, 9, 16), date(2026, 9, 17), date(2026, 9, 18), date(2026, 9, 19),
        date(2026, 9, 21), date(2026, 9, 22), date(2026, 9, 23), date(2026, 9, 24),
    ]
    for idx, day in enumerate(days, 1):
        if idx in (5, 12, 19):
            register.refresh_from_db()
            save_session(
                faculty,
                register.pk,
                values={
                    "kind": "test",
                    "test_number": {5: 1, 12: 2, 19: 3}[idx],
                    "scheduled_date": day,
                    "period": "1",
                    "start_time": "09:00",
                    "end_time": "10:00",
                    "status": "planned",
                },
                **operation(register),
            )
        else:
            add_session(faculty, register, day=day, period=str((idx % 4) + 1))

    register.refresh_from_db()
    mark_random_attendance(
        faculty,
        register.pk,
        through=date(2026, 9, 24),
        min_pct=85.0,
        max_pct=95.0,
        expected_revision=register.revision,
        request_id=uuid.uuid4(),
    )
    for checkpoint in (date(2026, 9, 7), date(2026, 9, 15), date(2026, 9, 23), date(2026, 9, 24)):
        summaries = attendance_summaries(register.pk, through=checkpoint)
        for st in (s1, s2):
            pct = float(summaries[str(st.pk)]["percentage"])
            assert pct >= 85.0
    final_summaries = attendance_summaries(register.pk, through=date(2026, 9, 24))
    for st in (s1, s2):
        pct = float(final_summaries[str(st.pk)]["percentage"])
        assert 85.0 <= pct <= 95.0








