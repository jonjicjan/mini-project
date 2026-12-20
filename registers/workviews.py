from datetime import date
import functools
import json
import logging
import uuid

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from assessments.calculations import ALL_KEYS, KEYS, active_assessment_keys, calculate_score, default_rule
from assessments.services import save_marks, save_rule
from attendance.models import AttendanceEntry
from attendance.services import attendance_summaries, eligible, mark_random_attendance, save_attendance
from core.dates import parse_date
from core.errors import DomainError
from core.forms import MutationForm
from django.urls import reverse
from exports.models import ExportRecord
from exports.preview import prepare_booklet_preview
from exports.snapshot import build_export_snapshot, create_export
from registers.entries import apply_paste, mutate_register, save_rows
from registers.models import Enrollment, LessonPlanRow
from registers.paste import FIELDS, preview_paste
from registers.services import owned_register
from scheduling.ocr_utils import ServerOcrUnavailableError
from scheduling.timetable_parser import (
    extract_largest_image_from_docx,
    extract_text_from_docx,
    extract_text_from_pdf,
    parse_timetable_from_docx,
    parse_timetable_from_image,
    parse_timetable_from_ocr_payload,
    parse_timetable_text,
)
from scheduling.models import Holiday, ScheduleConflict, Session, TimetableEntry
from scheduling.services import (
    apply_rebuild,
    preview_rebuild,
    resolve_conflict,
    save_holiday,
    save_session,
    save_slot,
)

from .workforms import (
    HolidayForm,
    LessonForm,
    MarksForm,
    PasteForm,
    RulesForm,
    SessionForm,
    SlotForm,
    StudentForm,
    ThroughForm,
)

TABS = [
    ("students", "Students"),
    ("lessons", "Lessons"),
    ("timetable", "Timetable"),
    ("sessions", "Classes & tests"),
    ("holidays", "Holidays"),
    ("attendance", "Attendance"),
    ("rules", "Assessment rules"),
    ("marks", "Marks"),
    ("exports", "Word exports"),
    ("preview", "Print preview"),
    ("academic-risk", "Academic risk"),
]
EDITORS = {
    "students": (StudentForm, Enrollment),
    "lessons": (LessonForm, LessonPlanRow),
    "timetable": (SlotForm, TimetableEntry),
    "sessions": (SessionForm, Session),
    "holidays": (HolidayForm, Holiday),
}


def token(register, actor, data):
    return signing.dumps(
        {"register": str(register.pk), "actor": actor.pk, "data": data},
        salt="entry-preview",
        compress=True,
    )


def untoken(value, register, actor):
    try:
        content = signing.loads(value, salt="entry-preview", max_age=1800)
        if content["register"] != str(register.pk) or content["actor"] != actor.pk:
            raise ValueError
        return content["data"]
    except (signing.BadSignature, ValueError, KeyError):
        raise DomainError(
            "This preview expired or does not belong to this register. Preview again."
        ) from None


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def workspace(request, register_id, tab):
    register = owned_register(request.user, register_id)
    if tab not in dict(TABS):
        raise Http404

    action = request.POST.get("action", "save")
    operation = MutationForm(request.POST or None, revision=register.revision)
    context = {
        "register": register,
        "tab": tab,
        "tabs": TABS,
        "title": dict(TABS)[tab],
        "operation": operation,
        "today": timezone.localdate(),
        "keys": KEYS,
    }
    form = None
    if tab in EDITORS:
        form_class, model = EDITORS[tab]
        edit_id = request.GET.get("edit")
        instance = None
        if edit_id:
            try:
                instance = model.objects.filter(register=register, pk=edit_id).first()
            except (ValueError, ValidationError):
                instance = None
            if not instance:
                messages.warning(request, "The requested record was not found or was already removed.")
                return redirect("register-workspace", register_id=register.pk, tab=tab)
        initial = {
            "eligible_from": register.term_start,
            "serial_number": register.students.count() + 1,
            "original_number": register.lessons.count() + 1,
            "effective_from": register.term_start,
            "scheduled_date": timezone.localdate(),
            "start_time": "09:00",
            "end_time": "10:00",
        }
        form = form_class(
            request.POST if request.method == "POST" and action == "save" else None,
            instance=instance,
            register=register,
            revision=register.revision,
            initial=initial,
        )
    elif tab == "rules":
        definition = register.marking_rule.definition if hasattr(register, "marking_rule") else None
        form = RulesForm(request.POST or None, definition=definition, revision=register.revision)
    elif tab == "marks":
        marks_initial = {}
        edit_id = request.GET.get("edit")
        if edit_id:
            edit_student = register.students.filter(pk=edit_id).prefetch_related("marks").first()
            if edit_student:
                marks_initial["usn"] = edit_student.usn
                for m in edit_student.marks.all():
                    if m.status == "absent":
                        marks_initial[m.assessment_key] = "AB"
                    elif m.status == "scored" and m.value is not None:
                        v_str = format(m.value.normalize(), "f")
                        marks_initial[m.assessment_key] = v_str.rstrip("0").rstrip(".") if "." in v_str else v_str
        form = MarksForm(
            request.POST if request.method == "POST" and action == "save" else None,
            register=register,
            revision=register.revision,
            initial=marks_initial,
        )
    elif tab == "exports":
        form = ThroughForm(
            request.POST or None,
            revision=register.revision,
            initial={"through": timezone.localdate()},
        )
    paste = None
    if tab in FIELDS:
        paste = PasteForm(
            request.POST if request.method == "POST" and action == "preview" else None,
            revision=register.revision,
            initial={"columns": ",".join(FIELDS[tab])},
        )
    status = 200
    if request.method == "POST":
        try:
            if register.archived_at:
                raise DomainError("Restore this register before editing it.")
            if action == "preview" and paste and paste.is_valid():
                columns = [c.strip() for c in paste.cleaned_data["columns"].split(",")]
                if len(columns) != len(set(columns)):
                    raise DomainError("Each mapped field must appear once.")
                preview = preview_paste(
                    paste.cleaned_data["text"],
                    table=tab,
                    delimiter=paste.cleaned_data["delimiter"],
                    mapping={key: i for i, key in enumerate(columns)},
                )
                context["preview"] = preview
                if not preview["errors"] and preview["rows"]:
                    context["preview_token"] = token(
                        register,
                        request.user,
                        {
                            "table": tab,
                            "rows": preview["rows"],
                            "expected_revision": paste.cleaned_data["expected_revision"],
                            "request_id": str(paste.cleaned_data["request_id"]),
                        },
                    )
            elif action == "apply_paste":
                data = untoken(request.POST.get("preview_token"), register, request.user)
                if data.pop("table") != tab:
                    raise DomainError("Preview table does not match.")
                service = (
                    save_marks
                    if tab == "marks"
                    else lambda *a, **kw: apply_paste(*a, table=tab, **kw)
                )
                service(request.user, register.pk, **data)
                messages.success(
                    request, "All rows applied. Existing rows not in the paste were kept."
                )
                return redirect("register-workspace", register_id=register.pk, tab=tab)
            elif action == "quick_add_test" and tab == "sessions" and operation.is_valid():
                from datetime import time as dt_time

                test_num = int(request.POST.get("test_number", 1))
                sched_date = parse_date(request.POST.get("scheduled_date"))
                period_val = (request.POST.get("period") or "1").strip()
                st_val = dt_time.fromisoformat(request.POST.get("start_time", "09:00"))
                et_val = dt_time.fromisoformat(request.POST.get("end_time", "10:00"))
                save_session(
                    request.user,
                    register.pk,
                    values={
                        "kind": "test",
                        "test_number": test_num,
                        "scheduled_date": sched_date,
                        "period": period_val,
                        "start_time": st_val,
                        "end_time": et_val,
                        "status": "planned",
                    },
                    **operation.operation(),
                )
                messages.success(request, f"Internal Test {test_num} added for {sched_date}.")
                return redirect("register-workspace", register_id=register.pk, tab="sessions")
            elif action == "schedule_preview" and operation.is_valid():
                preview = preview_rebuild(
                    register, effective_from=date.fromisoformat(request.POST["effective_from"])
                )
                context["schedule_preview"] = preview
                context["schedule_token"] = token(
                    register,
                    request.user,
                    {
                        "preview": preview,
                        "expected_revision": operation.cleaned_data["expected_revision"],
                        "request_id": str(operation.cleaned_data["request_id"]),
                    },
                )
            elif action == "schedule_apply":
                data = untoken(request.POST.get("schedule_token"), register, request.user)
                apply_rebuild(request.user, register.pk, **data)
                messages.success(request, "Schedule applied. No attendance was assumed.")
                return redirect("register-workspace", register_id=register.pk, tab="sessions")
            elif action == "resolve" and operation.is_valid():
                resolve_conflict(
                    request.user,
                    register.pk,
                    conflict_id=request.POST.get("conflict_id"),
                    action=request.POST.get("resolution"),
                    reason=request.POST.get("reason", ""),
                    **operation.operation(),
                )
                messages.success(request, "Conflict resolved; recorded attendance was retained.")
                return redirect("register-workspace", register_id=register.pk, tab="holidays")
            elif action == "open_or_create_session" and tab == "attendance" and operation.is_valid():
                from datetime import time as dt_time

                target_date = parse_date(request.POST.get("scheduled_date"))
                if target_date.weekday() == 6:
                    raise DomainError("Attendance cannot be marked on a Sunday.")
                holiday = register.holidays.filter(
                    start_date__lte=target_date, end_date__gte=target_date
                ).first()
                if holiday:
                    raise DomainError(
                        f"Attendance cannot be marked on a declared holiday ({holiday.reason})."
                    )
                period_val = (request.POST.get("period") or "1").strip()
                st_val = dt_time.fromisoformat(request.POST.get("start_time", "09:00"))
                et_val = dt_time.fromisoformat(request.POST.get("end_time", "10:00"))
                exc_reason = (request.POST.get("exception_reason") or "").strip()

                existing_session = next(
                    (
                        s
                        for s in register.sessions.exclude(status="cancelled")
                        if s.date == target_date
                        and (s.period == period_val or (s.start_time == st_val and s.end_time == et_val))
                    ),
                    None,
                )
                if existing_session:
                    messages.info(request, f"Opened existing session for {target_date} (Period {existing_session.period}).")
                    return redirect(request.path + "?session=" + str(existing_session.pk))

                result = save_session(
                    request.user,
                    register.pk,
                    values={
                        "kind": "extra",
                        "scheduled_date": target_date,
                        "period": period_val,
                        "start_time": st_val,
                        "end_time": et_val,
                        "status": "planned",
                        "exception_reason": exc_reason,
                    },
                    **operation.operation(),
                )
                new_id = result["data"]["session_id"]
                messages.success(request, f"Session ready for {target_date} (Period {period_val}). Mark attendance below.")
                return redirect(request.path + "?session=" + str(new_id))
            elif tab == "attendance" and operation.is_valid():
                if action == "random_attendance":
                    res = mark_random_attendance(
                        request.user,
                        register.pk,
                        min_pct=85.0,
                        max_pct=95.0,
                        **operation.operation(),
                    )
                    info = res.get("data", {})
                    messages.success(
                        request,
                        f"Random attendance (85%–95%) marked for {info.get('students', 0)} student(s) across {info.get('sessions', 0)} eligible session(s).",
                    )
                    return redirect(request.path + ("?session=" + request.POST["session_id"] if request.POST.get("session_id") else ""))
                cells = [
                    {"enrollment_id": key[5:], "status": value}
                    for key, value in request.POST.items()
                    if key.startswith("cell_")
                ]
                save_attendance(
                    request.user,
                    register.pk,
                    session_id=request.POST.get("session_id"),
                    cells=cells,
                    complete=action == "complete",
                    **operation.operation(),
                )
                messages.success(
                    request,
                    "Attendance saved."
                    if action != "complete"
                    else "Class completed. Eligible unmarked students are now explicitly present.",
                )
                return redirect(request.path + "?session=" + request.POST["session_id"])
            elif action in ("delete_student", "delete_entry") and tab in EDITORS:
                entry_id = request.POST.get("student_id") or request.POST.get("entry_id") or request.GET.get("edit")
                if not entry_id:
                    raise DomainError("No entry selected for deletion.")
                _, model = EDITORS[tab]
                try:
                    instance = model.objects.filter(register=register, pk=entry_id).first()
                except (ValueError, ValidationError):
                    instance = None
                if not instance:
                    messages.warning(request, "This record was not found or has already been deleted.")
                    return redirect("register-workspace", register_id=register.pk, tab=tab)

                from django.db import transaction

                with transaction.atomic():
                    if tab == "students":
                        student_usn = instance.usn
                        student_name = instance.name
                        instance.attendance.all().delete()
                        instance.marks.all().delete()
                        instance.delete()
                        for idx, remaining in enumerate(
                            register.students.order_by("serial_number", "id"), start=1
                        ):
                            if remaining.serial_number != idx:
                                remaining.serial_number = idx
                                remaining.save(update_fields=["serial_number"])
                        msg = f"Student {student_usn} ({student_name}) has been deleted."
                    elif tab == "lessons":
                        instance.sessions.filter(attendance__isnull=True).delete()
                        if instance.sessions.filter(attendance__isnull=False).exists():
                            raise DomainError("Cannot delete a lesson that has recorded attendance.")
                        instance.delete()
                        for idx, remaining in enumerate(
                            register.lessons.order_by("original_number", "id"), start=1
                        ):
                            if remaining.original_number != idx:
                                remaining.original_number = idx
                                remaining.save(update_fields=["original_number"])
                        msg = "Lesson deleted successfully."
                    elif tab == "sessions":
                        instance.attendance.all().delete()
                        instance.delete()
                        msg = "Class/test session deleted successfully."
                    elif tab == "timetable":
                        instance.delete()
                        msg = "Timetable slot deleted successfully."
                    else:
                        instance.delete()
                        msg = "Entry deleted successfully."

                    register.revision += 1
                    register.save(update_fields=["revision", "updated_at"])

                messages.success(request, msg)
                return redirect("register-workspace", register_id=register.pk, tab=tab)
            elif action == "clear_timetable" and tab == "timetable":
                from django.db import transaction

                with transaction.atomic():
                    deleted_count, _ = register.timetable_entries.all().delete()
                    register.revision += 1
                    register.save(update_fields=["revision", "updated_at"])

                messages.success(request, f"All {deleted_count} timetable slots have been deleted.")
                return redirect("register-workspace", register_id=register.pk, tab="timetable")
            elif action == "save" and form and form.is_valid():
                op = form.operation()
                if tab in ("students", "lessons"):
                    apply_paste(request.user, register.pk, table=tab, rows=[form.values()], **op)
                elif tab in ("timetable", "sessions", "holidays"):
                    service = {
                        "timetable": save_slot,
                        "sessions": save_session,
                        "holidays": save_holiday,
                    }[tab]
                    service(request.user, register.pk, values=form.values(), **op)
                elif tab == "rules":
                    save_rule(request.user, register.pk, definition=form.definition(), **op)
                elif tab == "marks":
                    save_marks(
                        request.user,
                        register.pk,
                        rows=[{key: form.cleaned_data[key] for key in ["usn", *(k for k in ALL_KEYS if k in form.cleaned_data)]}],
                        **op,
                    )
                elif tab == "exports":
                    if form.cleaned_data["through"] > timezone.localdate():
                        raise DomainError("Export cutoff cannot be in the future.")
                    create_export(
                        request.user,
                        register.pk,
                        through=form.cleaned_data["through"],
                        draft=form.cleaned_data["draft"],
                        **op,
                    )
                messages.success(request, "Saved successfully.")
                return redirect("register-workspace", register_id=register.pk, tab=tab)
            else:
                status = 422
        except (DomainError, ValueError, KeyError, ValidationError, Http404) as error:
            if isinstance(error, Http404):
                context["error"] = "The requested record was not found or has been removed."
            elif isinstance(error, ValidationError):
                context["error"] = "Check the entered values."
                if hasattr(error, "message_dict"):
                    context["error_details"] = error.message_dict
            else:
                context["error"] = str(error)
            status = error.status if isinstance(error, DomainError) else 422
            if isinstance(error, DomainError):
                context["error_details"] = error.body.get("field_errors", {})
        except Exception:
            logger.exception("Unexpected workspace POST error")
            context["error"] = "Could not complete this action. Please check your entries and try again."
            status = 500
    context.update(form=form, paste_form=paste)
    if tab == "students":
        context["headings"] = ["Order", "USN", "Name", "Eligible from", "Eligible to"]
        context["rows"] = [
            (str(s.pk), [s.serial_number, s.usn, s.name, s.eligible_from, s.eligible_to or "—"])
            for s in register.students.all()
        ]
    elif tab == "lessons":
        context["headings"] = ["No.", "Topic", "Original date", "Period", "Execution", "Remarks"]
        context["rows"] = [
            (
                str(lesson.pk),
                [
                    lesson.original_number,
                    lesson.topic,
                    lesson.original_date or "—",
                    lesson.original_period,
                    lesson.reported_execution_date or "—",
                    lesson.remarks,
                ],
            )
            for lesson in register.lessons.all()
        ]
    elif tab == "timetable":
        context["headings"] = ["Day", "Period", "From", "Until", "Effective", "Ends"]
        context["rows"] = [
            (
                str(e.pk),
                [
                    e.get_weekday_display(),
                    e.period,
                    e.start_time,
                    e.end_time,
                    e.effective_from,
                    e.effective_to or "Term end",
                ],
            )
            for e in register.timetable_entries.all()
        ]
    elif tab == "sessions":
        context["headings"] = ["Date", "Period", "From", "Until", "Type", "State", "Topic"]
        context["rows"] = [
            (
                str(s.pk),
                [
                    s.date,
                    s.period,
                    s.start_time,
                    s.end_time,
                    f"Test {s.test_number}" if s.kind == "test" else s.get_kind_display(),
                    s.status,
                    s.lesson.topic if s.lesson else "—",
                ],
            )
            for s in register.sessions.select_related("lesson")
        ]
        context["lesson_count"] = register.lessons.count()
        context["timetable_count"] = register.timetable_entries.count()
        context["existing_test_numbers"] = set(
            register.sessions.filter(kind="test").exclude(status="cancelled").values_list("test_number", flat=True)
        )
        seen_presets = set()
        presets = []
        for te in register.timetable_entries.order_by("start_time", "period"):
            key = (te.period, te.start_time.strftime("%H:%M"), te.end_time.strftime("%H:%M"))
            if key not in seen_presets:
                seen_presets.add(key)
                presets.append({"period": key[0], "start": key[1], "end": key[2]})
        context["timetable_presets"] = presets
    elif tab == "holidays":
        context["headings"] = ["From", "Until", "Reason"]
        context["rows"] = [
            (str(h.pk), [h.start_date, h.end_date, h.reason]) for h in register.holidays.all()
        ]
        context["conflicts"] = ScheduleConflict.objects.filter(
            session__register=register, resolved_at__isnull=True
        ).select_related("session", "holiday")
    elif tab == "attendance":
        sessions = sorted(
            register.sessions.exclude(status="cancelled"),
            key=lambda s: (s.date, s.start_time, str(s.pk)),
        )
        summaries = attendance_summaries(register.pk, through=timezone.localdate())
        context["grid_sessions"] = sessions
        planned_entries = {
            (e.enrollment_id, e.session_id): e.status
            for e in AttendanceEntry.objects.filter(
                session__register=register, session__status="planned"
            )
        } if sessions else {}
        holidays_list = list(register.holidays.all())
        holiday_map = {}
        for h in holidays_list:
            cur_d = h.start_date
            from datetime import timedelta as _td
            while cur_d <= h.end_date:
                holiday_map[cur_d.isoformat()] = h.reason
                cur_d += _td(days=1)
        context["holiday_dates_json"] = json.dumps(holiday_map)

        def _is_blocked_day(d):
            return d.weekday() == 6 or d.isoformat() in holiday_map

        grid_rows = []
        for student in register.students.all():
            row_cells = []
            st_summary = summaries[str(student.pk)]
            for s in sessions:
                if s.status == "conducted":
                    val = st_summary["sequence"].get(str(s.pk), "")
                else:
                    if not eligible(student, s.date):
                        val = "—"
                    else:
                        st_status = planned_entries.get((student.pk, s.pk), "unmarked")
                        val = "P" if st_status == "present" else ("A" if st_status == "absent" else "")
                row_cells.append((s, val, _is_blocked_day(s.date)))
            grid_rows.append((student, row_cells, st_summary))
        context["grid_rows"] = grid_rows
        context["sessions"] = sessions
        tt_slots = []
        for te in register.timetable_entries.order_by("weekday", "start_time", "period"):
            tt_slots.append(
                {
                    "weekday": te.weekday,
                    "day_name": te.get_weekday_display(),
                    "period": te.period,
                    "start": te.start_time.strftime("%H:%M"),
                    "end": te.end_time.strftime("%H:%M"),
                }
            )
        context["attendance_tt_slots"] = tt_slots
        selected_id = request.GET.get("session") or request.POST.get("session_id")
        selected = (
            next((s for s in sessions if str(s.pk) == selected_id), None)
            if selected_id
            else (sessions[-1] if sessions else None)
        )
        context["selected"] = selected
        context["selected_is_blocked"] = _is_blocked_day(selected.date) if selected else False
        context["selected_block_reason"] = (
            "Sunday"
            if (selected and selected.date.weekday() == 6)
            else (holiday_map.get(selected.date.isoformat(), "") if selected else "")
        )
        context["attendance_rows"] = []
        if selected:
            existing = {e.enrollment_id: e.status for e in selected.attendance.all()}
            for student in register.students.all():
                mark = (
                    existing.get(student.pk, "unmarked")
                    if eligible(student, selected.date)
                    else "not_applicable"
                )
                context["attendance_rows"].append(
                    (
                        student,
                        mark,
                        summaries[str(student.pk)],
                    )
                )
    elif tab == "marks":
        rule = register.marking_rule.definition if hasattr(register, "marking_rule") else default_rule()
        active_keys = active_assessment_keys(rule)
        context["headings"] = ["USN", "Name", *active_keys, "Result"]
        context["rows"] = []
        for student in register.students.prefetch_related("marks"):
            marks = {
                m.assessment_key: {"value": m.value, "status": m.status}
                for m in student.marks.all()
            }
            values = [
                "AB"
                if marks.get(k, {}).get("status") == "absent"
                else marks.get(k, {}).get("value", "—")
                for k in active_keys
            ]
            score = (
                calculate_score(rule, marks)
                if hasattr(register, "marking_rule")
                else None
            )
            context["rows"].append(
                (
                    str(student.pk),
                    [
                        student.usn,
                        student.name,
                        *values,
                        score["rounded"] if score and score["status"] == "complete" else "Pending",
                    ],
                )
            )
    elif tab == "exports":
        context["exports"] = register.exports.all().defer("document")
    elif tab == "preview":
        export_records = register.exports.all().defer("document")
        context["exports"] = export_records
        selected_export_id = request.GET.get("export")
        selected_export = None
        if selected_export_id:
            selected_export = export_records.filter(pk=selected_export_id).first()

        through_str = request.GET.get("through")
        through = None
        if through_str:
            try:
                through = parse_date(through_str)
            except Exception:
                through = None

        active_download_url = None
        if selected_export:
            snapshot = selected_export.snapshot
            context["selected_export_id"] = str(selected_export.pk)
            active_download_url = reverse("export-download", args=[selected_export.pk])
            context["preview_through"] = selected_export.snapshot.get("export_date")
        else:
            latest = export_records.first()
            if not through and not request.GET.get("live") and latest and latest.source_revision >= register.revision:
                selected_export = latest
                snapshot = latest.snapshot
                context["selected_export_id"] = str(latest.pk)
                active_download_url = reverse("export-download", args=[latest.pk])
                context["preview_through"] = latest.snapshot.get("export_date")
            else:
                if not through:
                    through = min(max(timezone.localdate(), register.term_start), register.term_end)
                snapshot = build_export_snapshot(request.user, register.pk, through=through, draft=True)
                context["selected_export_id"] = ""
                context["preview_through"] = through
                if latest and latest.source_revision >= register.revision:
                    active_download_url = reverse("export-download", args=[latest.pk])

        context["active_download_url"] = active_download_url
        context["preview_data"] = prepare_booklet_preview(snapshot)
    elif tab == "academic-risk":
        from .risk_analytics import build_academic_risk_report

        risk_cat = request.GET.get("risk", "").strip()
        q = request.GET.get("q", "").strip()
        report = build_academic_risk_report(
            request.user,
            register_id=str(register.pk),
            risk_category=risk_cat,
            query=q,
        )
        context["risk_report"] = report
        context["risk_records_json"] = json.dumps(report["records"])
        context["selected_risk"] = risk_cat
        context["search_query"] = q
        context["is_workspace_tab"] = True
    return render(request, "registers/workspace.html", context, status=status)


@login_required
@never_cache
@require_http_methods(["GET"])
def academic_risk_dashboard(request):
    """Global Student Academic Risk Prediction dashboard across faculty-owned registers."""
    from .risk_analytics import build_academic_risk_report

    dept = request.GET.get("department", "").strip()
    sem = request.GET.get("semester", "").strip()
    sec = request.GET.get("section", "").strip()
    subj = request.GET.get("subject", "").strip()
    risk_cat = request.GET.get("risk", "").strip()
    q = request.GET.get("q", "").strip()

    report = build_academic_risk_report(
        request.user,
        department=dept,
        semester=sem,
        section=sec,
        subject=subj,
        risk_category=risk_cat,
        query=q,
    )
    return render(
        request,
        "registers/academic_risk.html",
        {
            "risk_report": report,
            "risk_records_json": json.dumps(report["records"]),
            "selected_department": dept,
            "selected_semester": sem,
            "selected_section": sec,
            "selected_subject": subj,
            "selected_risk": risk_cat,
            "search_query": q,
            "is_workspace_tab": False,
        },
    )


@login_required
@never_cache
@require_http_methods(["GET"])
def download_export(request, export_id):
    record = get_object_or_404(ExportRecord, pk=export_id, owner=request.user)
    try:
        downloads_dir = settings.BASE_DIR / "downloads"
        downloads_dir.mkdir(exist_ok=True)
        (downloads_dir / f"register-{record.pk}.docx").write_bytes(bytes(record.document))
    except Exception:
        pass
    response = HttpResponse(
        bytes(record.document),
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    response["Content-Disposition"] = f'attachment; filename="register-{record.pk}.docx"'
    return response


@login_required
@never_cache
@require_http_methods(["GET"])
def export_preview(request, export_id):
    record = get_object_or_404(ExportRecord, pk=export_id, owner=request.user)
    return redirect(
        f"{reverse('register-workspace', args=[record.register.pk, 'preview'])}?export={record.pk}"
    )


logger = logging.getLogger(__name__)


def api_login_required(view_func):
    """Ensure user is authenticated for API requests and always return clean JSON on unexpected errors."""
    @functools.wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse(
                {
                    "status": "error",
                    "code": "unauthenticated",
                    "message": "Your session has expired. Please log in again to continue.",
                    "login_url": reverse("login"),
                },
                status=401,
            )
        try:
            return view_func(request, *args, **kwargs)
        except Http404:
            return JsonResponse(
                {"status": "error", "message": "The requested register or record was not found."},
                status=404,
            )
        except DomainError as exc:
            return JsonResponse(
                {"status": "error", "message": str(exc)},
                status=exc.status,
            )
        except Exception:
            logger.exception("Unhandled API error in %s", view_func.__name__)
            return JsonResponse(
                {"status": "error", "message": "An unexpected error occurred while saving. Please try again."},
                status=500,
            )
    return _wrapped_view


@api_login_required
@never_cache
@require_http_methods(["POST"])
def parse_timetable_upload(request, register_id):
    """Process an uploaded timetable file (PDF, text) or image OCR.
    
    Parses day of week, periods, time windows, and detects subjects & faculty from timetable sheets.
    """
    try:
        register = owned_register(request.user, register_id)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=404)

    subject_filter = request.POST.get("subject_filter", "").strip() or register.subject_code or ""
    raw_text = request.POST.get("raw_text", "").strip()
    uploaded_file = request.FILES.get("file")

    ocr_text = request.POST.get("ocr_text", "").strip()
    ocr_words_raw = request.POST.get("ocr_words", "").strip()
    if ocr_text or ocr_words_raw:
        try:
            words_data = json.loads(ocr_words_raw) if ocr_words_raw else []
        except Exception:
            words_data = []
        try:
            img_width = float(request.POST.get("img_width") or 1000.0)
            img_height = float(request.POST.get("img_height") or 800.0)
        except (TypeError, ValueError):
            img_width, img_height = 1000.0, 800.0
        parsed = parse_timetable_from_ocr_payload(
            words_data,
            ocr_text,
            img_width=img_width,
            img_height=img_height,
            subject_filter=subject_filter,
            term_start=register.term_start,
            term_end=register.term_end,
        )
        return JsonResponse(
            {
                "status": "ok",
                "slots": parsed.get("slots", []),
                "all_slots": parsed.get("all_slots", []),
                "detected_subjects": parsed.get("detected_subjects", []),
                "total": parsed.get("total_extracted", len(parsed.get("slots", []))),
                "filter_matched": parsed.get("filter_matched", True),
                "raw_text": parsed.get("raw_text", "")[:3000],
                "subject_filter": subject_filter,
            }
        )

    if uploaded_file:
        filename = uploaded_file.name.lower()
        if filename.endswith(".pdf"):
            try:
                extracted = extract_text_from_pdf(uploaded_file)
                raw_text = f"{raw_text}\n{extracted}".strip() if raw_text else extracted
            except Exception as e:
                logger.exception("PDF timetable extraction failed")
                return JsonResponse({"status": "error", "message": f"Could not read PDF: {e}"}, status=400)
        elif any(filename.endswith(ext) for ext in [".png", ".jpg", ".jpeg", ".webp", ".bmp"]):
            try:
                parsed = parse_timetable_from_image(
                    uploaded_file,
                    subject_filter=subject_filter,
                    term_start=register.term_start,
                    term_end=register.term_end,
                )
                return JsonResponse(
                    {
                        "status": "ok",
                        "slots": parsed.get("slots", []),
                        "all_slots": parsed.get("all_slots", []),
                        "detected_subjects": parsed.get("detected_subjects", []),
                        "total": parsed.get("total_extracted", len(parsed.get("slots", []))),
                        "filter_matched": parsed.get("filter_matched", True),
                        "raw_text": parsed.get("raw_text", "")[:3000],
                        "subject_filter": subject_filter,
                    }
                )
            except ServerOcrUnavailableError:
                return JsonResponse({"status": "needs_client_ocr"})
            except Exception as e:
                logger.exception("Image timetable OCR failed")
                return JsonResponse(
                    {"status": "error", "message": f"Image recognition failed: {e}"},
                    status=400,
                )
        elif filename.endswith(".docx"):
            try:
                parsed = parse_timetable_from_docx(
                    uploaded_file,
                    subject_filter=subject_filter,
                    term_start=register.term_start,
                    term_end=register.term_end,
                )
                return JsonResponse(
                    {
                        "status": "ok",
                        "slots": parsed.get("slots", []),
                        "all_slots": parsed.get("all_slots", []),
                        "detected_subjects": parsed.get("detected_subjects", []),
                        "total": parsed.get("total_extracted", len(parsed.get("slots", []))),
                        "filter_matched": parsed.get("filter_matched", True),
                        "raw_text": parsed.get("raw_text", "")[:3000],
                        "subject_filter": subject_filter,
                    }
                )
            except ServerOcrUnavailableError:
                return JsonResponse(
                    {
                        "status": "error",
                        "message": "This Word file contains only an embedded image. Please save/upload the image directly or export the Word file as PDF.",
                    },
                    status=400,
                )
            except Exception as e:
                logger.exception("Word timetable extraction failed")
                return JsonResponse({"status": "error", "message": f"Could not read Word document: {e}"}, status=400)
        elif filename.endswith(".doc"):
            return JsonResponse(
                {
                    "status": "error",
                    "message": "Legacy .doc format is not supported. Please save the file as .docx or .pdf and upload again.",
                },
                status=400,
            )
        elif any(filename.endswith(ext) for ext in [".txt", ".csv", ".tsv"]):
            try:
                extracted = uploaded_file.read().decode("utf-8", errors="ignore")
                raw_text = f"{raw_text}\n{extracted}".strip() if raw_text else extracted
            except Exception as e:
                return JsonResponse({"status": "error", "message": f"Could not read text file: {e}"}, status=400)

    if not raw_text:
        return JsonResponse(
            {
                "status": "error",
                "message": "No text detected in the document. Please ensure a clear timetable image or document is uploaded.",
            },
            status=400,
        )

    parsed = parse_timetable_text(
        raw_text,
        subject_filter=subject_filter,
        term_start=register.term_start,
        term_end=register.term_end,
    )

    return JsonResponse(
        {
            "status": "ok",
            "slots": parsed.get("slots", []),
            "all_slots": parsed.get("slots", []),
            "detected_subjects": [],
            "total": parsed.get("total_extracted", len(parsed.get("slots", []))),
            "filter_matched": True,
            "raw_text": raw_text[:3000],
            "subject_filter": subject_filter,
        }
    )


@api_login_required
@never_cache
@require_http_methods(["POST"])
def apply_timetable_slots(request, register_id):
    """Save user-reviewed timetable slots into the register atomically."""
    try:
        register = owned_register(request.user, register_id)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=404)

    if register.archived_at:
        return JsonResponse({"status": "error", "message": "Restore this register before changing its records."}, status=400)

    try:
        data = json.loads(request.body)
        slots = data.get("slots", [])
        replace_existing = bool(data.get("replace_existing", True))
        update_register_details = bool(data.get("update_register_details"))
        subj_code = (data.get("subject_code") or "").strip()
        subj_name = (data.get("subject_name") or "").strip()
        fac_name = (data.get("faculty_name") or "").strip()
    except Exception:
        slots = []
        replace_existing = True
        update_register_details = False
        subj_code, subj_name, fac_name = "", "", ""

    if not slots or not isinstance(slots, list):
        return JsonResponse({"status": "error", "message": "No valid slots provided to save."}, status=400)

    default_from = register.term_start.isoformat() if register.term_start else None
    default_to = register.term_end.isoformat() if register.term_end else None

    sanitized_slots = []
    for s in slots:
        sanitized_slots.append({
            "weekday": s.get("weekday"),
            "period": str(s.get("period", "1")).strip(),
            "start_time": s.get("start_time"),
            "end_time": s.get("end_time"),
            "effective_from": s.get("effective_from") or default_from,
            "effective_to": s.get("effective_to") or default_to,
        })

    def apply_changes(r):
        if replace_existing:
            r.timetable_entries.all().delete()
        save_rows(r, "timetable", sanitized_slots)
        if update_register_details and subj_code:
            r.subject_code = subj_code
            if subj_name:
                r.subject_name = subj_name
            if fac_name:
                r.faculty_name = fac_name
            r.save(update_fields=["subject_code", "subject_name", "faculty_name", "updated_at"])

    try:
        mutate_register(
            request.user,
            register.pk,
            action="apply_extracted_timetable",
            values={"table": "timetable", "rows": sanitized_slots},
            change=apply_changes,
            expected_revision=register.revision,
            request_id=uuid.uuid4(),
        )
        msg = f"Successfully saved {len(sanitized_slots)} timetable slots from uploaded document!"
        if update_register_details and subj_code:
            msg += f" Register subject updated to {subj_code}."
        messages.success(request, msg)
        return JsonResponse({
            "status": "ok",
            "count": len(sanitized_slots),
            "redirect": reverse("register-workspace", args=[register.pk, "timetable"]),
        })
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=400)


@api_login_required
@never_cache
@require_http_methods(["POST"])
def toggle_attendance_cell(request, register_id):
    """Toggle or set a single student's attendance cell directly from the register matrix."""
    try:
        register = owned_register(request.user, register_id)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=404)

    if register.archived_at:
        return JsonResponse({"status": "error", "message": "Restore this register before editing attendance."}, status=400)

    try:
        body = json.loads(request.body)
        session_id = str(body.get("session_id") or "")
        enrollment_id = str(body.get("enrollment_id") or "")
        requested_status = body.get("status", "toggle")
    except Exception:
        return JsonResponse({"status": "error", "message": "Invalid JSON payload."}, status=400)

    from attendance.models import AttendanceEntry

    session = Session.objects.filter(register=register, pk=session_id).first()
    student = Enrollment.objects.filter(register=register, pk=enrollment_id).first()
    if not session or not student:
        return JsonResponse({"status": "error", "message": "Session or student not found."}, status=404)

    if not eligible(student, session.date):
        return JsonResponse({"status": "error", "message": "Student is not eligible on this date."}, status=400)

    existing = AttendanceEntry.objects.filter(enrollment=student, session=session).first()
    current_status = existing.status if existing else "unmarked"
    if requested_status == "toggle":
        # 3-state cycle: unmarked -> present -> absent -> unmarked
        cycle = {"unmarked": "present", "present": "absent", "absent": "unmarked"}
        new_status = cycle.get(current_status, "present")
    else:
        new_status = requested_status

    try:
        res = save_attendance(
            request.user,
            register.pk,
            session_id=session.pk,
            cells=[{"enrollment_id": str(student.pk), "status": new_status}],
            complete=False,
            expected_revision=register.revision,
            request_id=uuid.uuid4(),
        )
        summaries = attendance_summaries(register.pk, through=timezone.localdate())
        st_summary = summaries.get(str(student.pk), {})
        seq = dict(st_summary.get("sequence", {}))
        if session.status != "conducted":
            seq[str(session.pk)] = "P" if new_status == "present" else ("A" if new_status == "absent" else "")
        return JsonResponse(
            {
                "status": "ok",
                "new_status": new_status,
                "sequence": seq,
                "attended": st_summary.get("attended", 0),
                "eligible": st_summary.get("eligible", 0),
                "percentage": float(st_summary["percentage"]) if st_summary.get("percentage") is not None else None,
                "revision": res.get("revision"),
            }
        )
    except DomainError as error:
        return JsonResponse({"status": "error", "message": str(error)}, status=error.status)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=400)


@api_login_required
@never_cache
@require_http_methods(["POST"])
def parse_holiday_upload(request, register_id):
    """Extract holiday dates and reasons from an uploaded Calendar of Events image, PDF, or text."""
    try:
        register = owned_register(request.user, register_id)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=404)

    from scheduling.holiday_parser import (
        parse_holidays_from_docx,
        parse_holidays_from_image,
        parse_holidays_from_ocr_payload,
        parse_holidays_text,
    )

    raw_text = request.POST.get("raw_text", "").strip()
    uploaded_file = request.FILES.get("file")

    ocr_text = request.POST.get("ocr_text", "").strip()
    ocr_words_raw = request.POST.get("ocr_words", "").strip()
    if ocr_text or ocr_words_raw:
        try:
            words_data = json.loads(ocr_words_raw) if ocr_words_raw else []
        except Exception:
            words_data = []
        try:
            img_width = float(request.POST.get("img_width") or 1000.0)
            img_height = float(request.POST.get("img_height") or 800.0)
        except (TypeError, ValueError):
            img_width, img_height = 1000.0, 800.0
        parsed = parse_holidays_from_ocr_payload(
            words_data,
            ocr_text,
            img_width=img_width,
            img_height=img_height,
            term_start=register.term_start,
            term_end=register.term_end,
        )
        return JsonResponse(
            {
                "status": "ok",
                "holidays": parsed.get("holidays", []),
                "total": parsed.get("total", 0),
                "raw_text": parsed.get("raw_text", "")[:2500],
            }
        )

    if uploaded_file:
        filename = uploaded_file.name.lower()
        if filename.endswith(".pdf"):
            try:
                extracted = extract_text_from_pdf(uploaded_file)
                raw_text = f"{raw_text}\n{extracted}".strip() if raw_text else extracted
            except Exception as e:
                return JsonResponse({"status": "error", "message": f"Could not read PDF: {e}"}, status=400)
        elif any(filename.endswith(ext) for ext in [".png", ".jpg", ".jpeg", ".webp", ".bmp"]):
            try:
                parsed = parse_holidays_from_image(
                    uploaded_file, term_start=register.term_start, term_end=register.term_end
                )
                return JsonResponse(
                    {
                        "status": "ok",
                        "holidays": parsed.get("holidays", []),
                        "total": parsed.get("total", 0),
                        "raw_text": parsed.get("raw_text", "")[:2500],
                    }
                )
            except ServerOcrUnavailableError:
                return JsonResponse({"status": "needs_client_ocr"})
            except Exception as e:
                return JsonResponse({"status": "error", "message": f"Image recognition failed: {e}"}, status=400)
        elif filename.endswith(".docx"):
            try:
                parsed = parse_holidays_from_docx(
                    uploaded_file, term_start=register.term_start, term_end=register.term_end
                )
                return JsonResponse(
                    {
                        "status": "ok",
                        "holidays": parsed.get("holidays", []),
                        "total": parsed.get("total", 0),
                        "raw_text": parsed.get("raw_text", "")[:2500],
                    }
                )
            except ServerOcrUnavailableError:
                return JsonResponse(
                    {
                        "status": "error",
                        "message": "This Word file contains only an embedded image. Please upload the image directly or export as PDF.",
                    },
                    status=400,
                )
            except Exception as e:
                return JsonResponse({"status": "error", "message": f"Could not read Word document: {e}"}, status=400)
        elif filename.endswith(".doc"):
            return JsonResponse(
                {
                    "status": "error",
                    "message": "Legacy .doc format is not supported. Please save the file as .docx or .pdf and upload again.",
                },
                status=400,
            )
        elif any(filename.endswith(ext) for ext in [".txt", ".csv", ".tsv"]):
            extracted = uploaded_file.read().decode("utf-8", errors="ignore")
            raw_text = f"{raw_text}\n{extracted}".strip() if raw_text else extracted

    if not raw_text:
        return JsonResponse({"status": "error", "message": "Upload a holiday image/PDF or paste holiday text."}, status=400)

    parsed = parse_holidays_text(raw_text, term_start=register.term_start, term_end=register.term_end)
    return JsonResponse(
        {
            "status": "ok",
            "holidays": parsed.get("holidays", []),
            "total": parsed.get("total", 0),
            "raw_text": raw_text[:2500],
        }
    )


@api_login_required
@never_cache
@require_http_methods(["POST"])
def apply_holidays_batch(request, register_id):
    """Save reviewed holidays from the Holiday Reader into the register atomically."""
    try:
        register = owned_register(request.user, register_id)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=404)

    if register.archived_at:
        return JsonResponse({"status": "error", "message": "Restore this register before editing holidays."}, status=400)

    try:
        body = json.loads(request.body)
        items = body.get("holidays", [])
        replace_existing = bool(body.get("replace_existing", False))
    except Exception:
        return JsonResponse({"status": "error", "message": "Invalid JSON payload."}, status=400)

    if not items or not isinstance(items, list):
        return JsonResponse({"status": "error", "message": "No holidays provided to save."}, status=400)

    saved_count = 0
    try:
        if replace_existing:
            from django.db import transaction

            with transaction.atomic():
                ScheduleConflict.objects.filter(session__register=register).delete()
                register.holidays.all().delete()
                register.revision += 1
                register.save(update_fields=["revision", "updated_at"])

        for item in items:
            sd = parse_date(item.get("start_date"))
            ed = parse_date(item.get("end_date") or item.get("start_date"))
            reason = (item.get("reason") or "Holiday").strip()
            if not sd or not ed or ed < sd:
                continue
            register.refresh_from_db()
            save_holiday(
                request.user,
                register.pk,
                values={"start_date": sd, "end_date": ed, "reason": reason},
                expected_revision=register.revision,
                request_id=uuid.uuid4(),
            )
            saved_count += 1

        messages.success(request, f"Saved {saved_count} holiday(s) to this register.")
        return JsonResponse(
            {
                "status": "ok",
                "count": saved_count,
                "redirect": reverse("register-workspace", args=[register.pk, "holidays"]),
            }
        )
    except DomainError as error:
        return JsonResponse({"status": "error", "message": str(error)}, status=error.status)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=400)


@api_login_required
@never_cache
@require_http_methods(["POST"])
def save_preview_edits(request, register_id):
    """Save inline edits made directly in Print Preview and optionally generate a fresh Word export."""
    try:
        register = owned_register(request.user, register_id)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=404)

    if register.archived_at:
        return JsonResponse({"status": "error", "message": "Restore this register before editing it."}, status=400)

    try:
        body = json.loads(request.body)
        reg_updates = body.get("register", {})
        lesson_updates = body.get("lessons", [])
        student_updates = body.get("students", [])
        att_updates = body.get("attendance", [])
        mark_updates = body.get("marks", [])
        export_word = bool(body.get("export_word", False))
        through_str = body.get("through")
    except Exception:
        return JsonResponse({"status": "error", "message": "Invalid JSON payload."}, status=400)

    def _parse_preview_date(val):
        val = (val or "").strip()
        if not val:
            return None
        from datetime import datetime
        for fmt in ("%d/%m/%y", "%d/%m/%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(val, fmt).date()
            except ValueError:
                continue
        return parse_date(val)

    def apply_preview_changes(r):
        editable_reg = {"academic_year", "branch", "semester", "section", "subject_code", "subject_name", "faculty_name"}
        changed_reg_fields = []
        for field, val in (reg_updates or {}).items():
            if field in editable_reg and isinstance(val, str):
                clean_val = val.strip()
                if clean_val and getattr(r, field) != clean_val:
                    setattr(r, field, clean_val)
                    changed_reg_fields.append(field)
        if changed_reg_fields:
            r.full_clean()
            r.save(update_fields=[*changed_reg_fields, "updated_at"])

        for item in (lesson_updates or []):
            lid = item.get("id")
            lesson = r.lessons.filter(pk=lid).first() if lid else None
            if not lesson and item.get("number") and (item.get("topic") or "").strip():
                lesson = LessonPlanRow(register=r, original_number=int(item["number"]), topic=item["topic"].strip())
            if not lesson:
                continue
            if "topic" in item:
                lesson.topic = (item["topic"] or "").strip()
            if "remarks" in item:
                lesson.remarks = (item["remarks"] or "").strip()
            if "planned_date" in item:
                lesson.original_date = _parse_preview_date(item["planned_date"])
            if "execution_date" in item:
                lesson.reported_execution_date = _parse_preview_date(item["execution_date"])
            lesson.revision += 1
            lesson.save()

        for item in (student_updates or []):
            sid = item.get("id")
            student = r.students.filter(pk=sid).first() if sid else None
            if not student and (item.get("usn") or "").strip() and (item.get("name") or "").strip():
                next_serial = (r.students.order_by("-serial_number").values_list("serial_number", flat=True).first() or 0) + 1
                student = Enrollment(
                    register=r,
                    usn=item["usn"].strip().upper(),
                    name=item["name"].strip(),
                    serial_number=next_serial,
                    eligible_from=r.term_start,
                )
            if not student:
                continue
            if "usn" in item and (item["usn"] or "").strip():
                student.usn = item["usn"].strip().upper()
            if "name" in item and (item["name"] or "").strip():
                student.name = item["name"].strip()
            student.revision += 1
            student.save()

    try:
        mutate_register(
            request.user,
            register.pk,
            action="save_preview_edits",
            values={
                "register": reg_updates,
                "lessons": len(lesson_updates),
                "students": len(student_updates),
                "attendance": len(att_updates),
                "marks": len(mark_updates),
            },
            change=apply_preview_changes,
            expected_revision=register.revision,
            request_id=uuid.uuid4(),
        )

        # Apply attendance cell edits via save_attendance
        if att_updates:
            by_sess = {}
            for item in att_updates:
                sid = str(item.get("session_id") or "")
                eid = str(item.get("enrollment_id") or "")
                st = item.get("status")
                if sid and eid and st in ("present", "absent", "unmarked"):
                    by_sess.setdefault(sid, []).append({"enrollment_id": eid, "status": st})
            for sid, cells in by_sess.items():
                register.refresh_from_db()
                save_attendance(
                    request.user,
                    register.pk,
                    session_id=sid,
                    cells=cells,
                    complete=False,
                    expected_revision=register.revision,
                    request_id=uuid.uuid4(),
                )
                sess_obj = register.sessions.filter(pk=sid, status="planned").first()
                if sess_obj and sess_obj.date <= timezone.localdate() and any(c["status"] in ("present", "absent") for c in cells):
                    sess_obj.status = "conducted"
                    sess_obj.actual_date = sess_obj.actual_date or sess_obj.scheduled_date
                    sess_obj.fixed = True
                    sess_obj.revision += 1
                    sess_obj.save(update_fields=["status", "actual_date", "fixed", "revision"])

        # Apply assessment mark edits via save_marks
        if mark_updates:
            register.refresh_from_db()
            save_marks(
                request.user,
                register.pk,
                rows=mark_updates,
                expected_revision=register.revision,
                request_id=uuid.uuid4(),
            )

        register.refresh_from_db()
        download_url = None
        if export_word:
            through_date = parse_date(through_str) if through_str else min(max(timezone.localdate(), register.term_start), register.term_end)
            exp_res = create_export(
                request.user,
                register.pk,
                through=through_date,
                draft=True,
                expected_revision=register.revision,
                request_id=uuid.uuid4(),
            )
            export_id = exp_res["data"]["export_id"]
            download_url = reverse("export-download", args=[export_id])
            messages.success(request, "Preview edits saved and Word booklet (.docx) generated!")
        else:
            messages.success(request, "Preview edits saved to database and reflected across the register.")
        redirect_url = reverse("register-workspace", args=[register.pk, "preview"]) + "?live=1"
        return JsonResponse({"status": "ok", "download_url": download_url, "redirect_url": redirect_url, "revision": register.revision})
    except DomainError as error:
        return JsonResponse({"status": "error", "message": str(error)}, status=error.status)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=400)


@api_login_required
@never_cache
@require_http_methods(["POST"])
def parse_holiday_upload(request, register_id):
    """Extract holiday dates and reasons from an uploaded Calendar of Events image, PDF, or text."""
    try:
        register = owned_register(request.user, register_id)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=404)

    from scheduling.holiday_parser import (
        parse_holidays_from_docx,
        parse_holidays_from_image,
        parse_holidays_from_ocr_payload,
        parse_holidays_text,
    )

    raw_text = request.POST.get("raw_text", "").strip()
    uploaded_file = request.FILES.get("file")

    ocr_text = request.POST.get("ocr_text", "").strip()
    ocr_words_raw = request.POST.get("ocr_words", "").strip()
    if ocr_text or ocr_words_raw:
        try:
            words_data = json.loads(ocr_words_raw) if ocr_words_raw else []
        except Exception:
            words_data = []
        try:
            img_width = float(request.POST.get("img_width") or 1000.0)
            img_height = float(request.POST.get("img_height") or 800.0)
        except (TypeError, ValueError):
            img_width, img_height = 1000.0, 800.0
        parsed = parse_holidays_from_ocr_payload(
            words_data,
            ocr_text,
            img_width=img_width,
            img_height=img_height,
            term_start=register.term_start,
            term_end=register.term_end,
        )
        return JsonResponse(
            {
                "status": "ok",
                "holidays": parsed.get("holidays", []),
                "total": parsed.get("total", 0),
                "raw_text": parsed.get("raw_text", "")[:2500],
            }
        )

    if uploaded_file:
        filename = uploaded_file.name.lower()
        if filename.endswith(".pdf"):
            try:
                extracted = extract_text_from_pdf(uploaded_file)
                raw_text = f"{raw_text}\n{extracted}".strip() if raw_text else extracted
            except Exception as e:
                return JsonResponse({"status": "error", "message": f"Could not read PDF: {e}"}, status=400)
        elif any(filename.endswith(ext) for ext in [".png", ".jpg", ".jpeg", ".webp", ".bmp"]):
            try:
                parsed = parse_holidays_from_image(
                    uploaded_file, term_start=register.term_start, term_end=register.term_end
                )
                return JsonResponse(
                    {
                        "status": "ok",
                        "holidays": parsed.get("holidays", []),
                        "total": parsed.get("total", 0),
                        "raw_text": parsed.get("raw_text", "")[:2500],
                    }
                )
            except ServerOcrUnavailableError:
                return JsonResponse({"status": "needs_client_ocr"})
            except Exception as e:
                return JsonResponse({"status": "error", "message": f"Image recognition failed: {e}"}, status=400)
        elif filename.endswith(".docx"):
            try:
                parsed = parse_holidays_from_docx(
                    uploaded_file, term_start=register.term_start, term_end=register.term_end
                )
                return JsonResponse(
                    {
                        "status": "ok",
                        "holidays": parsed.get("holidays", []),
                        "total": parsed.get("total", 0),
                        "raw_text": parsed.get("raw_text", "")[:2500],
                    }
                )
            except ServerOcrUnavailableError:
                return JsonResponse(
                    {
                        "status": "error",
                        "message": "This Word file contains only an embedded image. Please upload the image directly or export as PDF.",
                    },
                    status=400,
                )
            except Exception as e:
                return JsonResponse({"status": "error", "message": f"Could not read Word document: {e}"}, status=400)
        elif filename.endswith(".doc"):
            return JsonResponse(
                {
                    "status": "error",
                    "message": "Legacy .doc format is not supported. Please save the file as .docx or .pdf and upload again.",
                },
                status=400,
            )
        elif any(filename.endswith(ext) for ext in [".txt", ".csv", ".tsv"]):
            extracted = uploaded_file.read().decode("utf-8", errors="ignore")
            raw_text = f"{raw_text}\n{extracted}".strip() if raw_text else extracted

    if not raw_text:
        return JsonResponse({"status": "error", "message": "Upload a holiday image/PDF or paste holiday text."}, status=400)

    parsed = parse_holidays_text(raw_text, term_start=register.term_start, term_end=register.term_end)
    return JsonResponse(
        {
            "status": "ok",
            "holidays": parsed.get("holidays", []),
            "total": parsed.get("total", 0),
            "raw_text": raw_text[:2500],
        }
    )


@api_login_required
@never_cache
@require_http_methods(["POST"])
def apply_holidays_batch(request, register_id):
    """Save reviewed holidays from the Holiday Reader into the register atomically."""
    try:
        register = owned_register(request.user, register_id)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=404)

    if register.archived_at:
        return JsonResponse({"status": "error", "message": "Restore this register before editing holidays."}, status=400)

    try:
        body = json.loads(request.body)
        items = body.get("holidays", [])
        replace_existing = bool(body.get("replace_existing", False))
    except Exception:
        return JsonResponse({"status": "error", "message": "Invalid JSON payload."}, status=400)

    if not items or not isinstance(items, list):
        return JsonResponse({"status": "error", "message": "No holidays provided to save."}, status=400)

    saved_count = 0
    try:
        if replace_existing:
            from django.db import transaction

            with transaction.atomic():
                ScheduleConflict.objects.filter(session__register=register).delete()
                register.holidays.all().delete()
                register.revision += 1
                register.save(update_fields=["revision", "updated_at"])

        for item in items:
            sd = parse_date(item.get("start_date"))
            ed = parse_date(item.get("end_date") or item.get("start_date"))
            reason = (item.get("reason") or "Holiday").strip()
            if not sd or not ed or ed < sd:
                continue
            register.refresh_from_db()
            save_holiday(
                request.user,
                register.pk,
                values={"start_date": sd, "end_date": ed, "reason": reason},
                expected_revision=register.revision,
                request_id=uuid.uuid4(),
            )
            saved_count += 1

        messages.success(request, f"Saved {saved_count} holiday(s) to this register.")
        return JsonResponse(
            {
                "status": "ok",
                "count": saved_count,
                "redirect": reverse("register-workspace", args=[register.pk, "holidays"]),
            }
        )
    except DomainError as error:
        return JsonResponse({"status": "error", "message": str(error)}, status=error.status)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=400)


@api_login_required
@never_cache
@require_http_methods(["POST"])
def save_attendance_matrix(request, register_id):
    """Save batch attendance edits made directly in the Attendance Register Sheet."""
    try:
        register = owned_register(request.user, register_id)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=404)

    if register.archived_at:
        return JsonResponse({"status": "error", "message": "Restore this register before editing attendance."}, status=400)

    try:
        body = json.loads(request.body)
        changes = body.get("changes", [])
    except Exception:
        return JsonResponse({"status": "error", "message": "Invalid JSON payload."}, status=400)

    if not isinstance(changes, list):
        changes = []

    by_session = {}
    for item in changes:
        sid = str(item.get("session_id") or "")
        eid = str(item.get("enrollment_id") or "")
        st = item.get("status")
        if sid and eid and st in ("present", "absent", "unmarked"):
            by_session.setdefault(sid, []).append({"enrollment_id": eid, "status": st})

    saved_count = 0
    try:
        for sid, cells in by_session.items():
            register.refresh_from_db()
            save_attendance(
                request.user,
                register.pk,
                session_id=sid,
                cells=cells,
                complete=False,
                expected_revision=register.revision,
                request_id=uuid.uuid4(),
            )
            saved_count += len(cells)

        # Promote any planned session with recorded marks (or edited in this batch) to conducted
        # so the Register Sheet displays sequential running counts (1, 2, 3, 4...) instead of P.
        # Unmarked cells remain unmarked.
        today = timezone.localdate()
        planned_to_conduct = (
            register.sessions.filter(status="planned", scheduled_date__lte=today)
            .filter(attendance__status__in=["present", "absent"])
            .distinct()
        )
        promoted_count = 0
        for sess in planned_to_conduct:
            if sess.date <= today:
                sess.status = "conducted"
                sess.actual_date = sess.actual_date or sess.scheduled_date
                sess.fixed = True
                sess.revision += 1
                sess.save(update_fields=["status", "actual_date", "fixed", "revision"])
                promoted_count += 1

        register.refresh_from_db()
        if saved_count or promoted_count:
            messages.success(
                request,
                f"Saved {saved_count} attendance change(s) and updated running counts.",
            )
        return JsonResponse({"status": "ok", "saved": saved_count, "promoted": promoted_count, "revision": register.revision})
    except DomainError as error:
        return JsonResponse({"status": "error", "message": str(error)}, status=error.status)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=400)


@api_login_required
@never_cache
@require_http_methods(["POST"])
def parse_holiday_upload(request, register_id):
    """Extract holiday dates and reasons from an uploaded Calendar of Events image, PDF, or text."""
    try:
        register = owned_register(request.user, register_id)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=404)

    from scheduling.holiday_parser import (
        parse_holidays_from_docx,
        parse_holidays_from_image,
        parse_holidays_from_ocr_payload,
        parse_holidays_text,
    )

    raw_text = request.POST.get("raw_text", "").strip()
    uploaded_file = request.FILES.get("file")

    ocr_text = request.POST.get("ocr_text", "").strip()
    ocr_words_raw = request.POST.get("ocr_words", "").strip()
    if ocr_text or ocr_words_raw:
        try:
            words_data = json.loads(ocr_words_raw) if ocr_words_raw else []
        except Exception:
            words_data = []
        try:
            img_width = float(request.POST.get("img_width") or 1000.0)
            img_height = float(request.POST.get("img_height") or 800.0)
        except (TypeError, ValueError):
            img_width, img_height = 1000.0, 800.0
        parsed = parse_holidays_from_ocr_payload(
            words_data,
            ocr_text,
            img_width=img_width,
            img_height=img_height,
            term_start=register.term_start,
            term_end=register.term_end,
        )
        return JsonResponse(
            {
                "status": "ok",
                "holidays": parsed.get("holidays", []),
                "total": parsed.get("total", 0),
                "raw_text": parsed.get("raw_text", "")[:2500],
            }
        )

    if uploaded_file:
        filename = uploaded_file.name.lower()
        if filename.endswith(".pdf"):
            try:
                extracted = extract_text_from_pdf(uploaded_file)
                raw_text = f"{raw_text}\n{extracted}".strip() if raw_text else extracted
            except Exception as e:
                return JsonResponse({"status": "error", "message": f"Could not read PDF: {e}"}, status=400)
        elif any(filename.endswith(ext) for ext in [".png", ".jpg", ".jpeg", ".webp", ".bmp"]):
            try:
                parsed = parse_holidays_from_image(
                    uploaded_file, term_start=register.term_start, term_end=register.term_end
                )
                return JsonResponse(
                    {
                        "status": "ok",
                        "holidays": parsed.get("holidays", []),
                        "total": parsed.get("total", 0),
                        "raw_text": parsed.get("raw_text", "")[:2500],
                    }
                )
            except ServerOcrUnavailableError:
                return JsonResponse({"status": "needs_client_ocr"})
            except Exception as e:
                return JsonResponse({"status": "error", "message": f"Image recognition failed: {e}"}, status=400)
        elif filename.endswith(".docx"):
            try:
                parsed = parse_holidays_from_docx(
                    uploaded_file, term_start=register.term_start, term_end=register.term_end
                )
                return JsonResponse(
                    {
                        "status": "ok",
                        "holidays": parsed.get("holidays", []),
                        "total": parsed.get("total", 0),
                        "raw_text": parsed.get("raw_text", "")[:2500],
                    }
                )
            except ServerOcrUnavailableError:
                return JsonResponse(
                    {
                        "status": "error",
                        "message": "This Word file contains only an embedded image. Please upload the image directly or export as PDF.",
                    },
                    status=400,
                )
            except Exception as e:
                return JsonResponse({"status": "error", "message": f"Could not read Word document: {e}"}, status=400)
        elif filename.endswith(".doc"):
            return JsonResponse(
                {
                    "status": "error",
                    "message": "Legacy .doc format is not supported. Please save the file as .docx or .pdf and upload again.",
                },
                status=400,
            )
        elif any(filename.endswith(ext) for ext in [".txt", ".csv", ".tsv"]):
            extracted = uploaded_file.read().decode("utf-8", errors="ignore")
            raw_text = f"{raw_text}\n{extracted}".strip() if raw_text else extracted

    if not raw_text:
        return JsonResponse({"status": "error", "message": "Upload a holiday image/PDF or paste holiday text."}, status=400)

    parsed = parse_holidays_text(raw_text, term_start=register.term_start, term_end=register.term_end)
    return JsonResponse(
        {
            "status": "ok",
            "holidays": parsed.get("holidays", []),
            "total": parsed.get("total", 0),
            "raw_text": raw_text[:2500],
        }
    )


@api_login_required
@never_cache
@require_http_methods(["POST"])
def apply_holidays_batch(request, register_id):
    """Save reviewed holidays from the Holiday Reader into the register atomically."""
    try:
        register = owned_register(request.user, register_id)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=404)

    if register.archived_at:
        return JsonResponse({"status": "error", "message": "Restore this register before editing holidays."}, status=400)

    try:
        body = json.loads(request.body)
        items = body.get("holidays", [])
        replace_existing = bool(body.get("replace_existing", False))
    except Exception:
        return JsonResponse({"status": "error", "message": "Invalid JSON payload."}, status=400)

    if not items or not isinstance(items, list):
        return JsonResponse({"status": "error", "message": "No holidays provided to save."}, status=400)

    saved_count = 0
    try:
        if replace_existing:
            from django.db import transaction

            with transaction.atomic():
                ScheduleConflict.objects.filter(session__register=register).delete()
                register.holidays.all().delete()
                register.revision += 1
                register.save(update_fields=["revision", "updated_at"])

        for item in items:
            sd = parse_date(item.get("start_date"))
            ed = parse_date(item.get("end_date") or item.get("start_date"))
            reason = (item.get("reason") or "Holiday").strip()
            if not sd or not ed or ed < sd:
                continue
            register.refresh_from_db()
            save_holiday(
                request.user,
                register.pk,
                values={"start_date": sd, "end_date": ed, "reason": reason},
                expected_revision=register.revision,
                request_id=uuid.uuid4(),
            )
            saved_count += 1

        messages.success(request, f"Saved {saved_count} holiday(s) to this register.")
        return JsonResponse(
            {
                "status": "ok",
                "count": saved_count,
                "redirect": reverse("register-workspace", args=[register.pk, "holidays"]),
            }
        )
    except DomainError as error:
        return JsonResponse({"status": "error", "message": str(error)}, status=error.status)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=400)


@api_login_required
@never_cache
@require_http_methods(["POST"])
def save_preview_edits(request, register_id):
    """Save inline edits made directly in Print Preview and optionally generate a fresh Word export."""
    try:
        register = owned_register(request.user, register_id)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=404)

    if register.archived_at:
        return JsonResponse({"status": "error", "message": "Restore this register before editing it."}, status=400)

    try:
        body = json.loads(request.body)
        reg_updates = body.get("register", {})
        lesson_updates = body.get("lessons", [])
        student_updates = body.get("students", [])
        att_updates = body.get("attendance", [])
        mark_updates = body.get("marks", [])
        export_word = bool(body.get("export_word", False))
        through_str = body.get("through")
    except Exception:
        return JsonResponse({"status": "error", "message": "Invalid JSON payload."}, status=400)

    def _parse_preview_date(val):
        val = (val or "").strip()
        if not val:
            return None
        from datetime import datetime
        for fmt in ("%d/%m/%y", "%d/%m/%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(val, fmt).date()
            except ValueError:
                continue
        return parse_date(val)

    def apply_preview_changes(r):
        editable_reg = {"academic_year", "branch", "semester", "section", "subject_code", "subject_name", "faculty_name"}
        changed_reg_fields = []
        for field, val in (reg_updates or {}).items():
            if field in editable_reg and isinstance(val, str):
                clean_val = val.strip()
                if clean_val and getattr(r, field) != clean_val:
                    setattr(r, field, clean_val)
                    changed_reg_fields.append(field)
        if changed_reg_fields:
            r.full_clean()
            r.save(update_fields=[*changed_reg_fields, "updated_at"])

        for item in (lesson_updates or []):
            lid = item.get("id")
            lesson = r.lessons.filter(pk=lid).first() if lid else None
            if not lesson and item.get("number") and (item.get("topic") or "").strip():
                lesson = LessonPlanRow(register=r, original_number=int(item["number"]), topic=item["topic"].strip())
            if not lesson:
                continue
            if "topic" in item:
                lesson.topic = (item["topic"] or "").strip()
            if "remarks" in item:
                lesson.remarks = (item["remarks"] or "").strip()
            if "planned_date" in item:
                lesson.original_date = _parse_preview_date(item["planned_date"])
            if "execution_date" in item:
                lesson.reported_execution_date = _parse_preview_date(item["execution_date"])
            lesson.revision += 1
            lesson.save()

        for item in (student_updates or []):
            sid = item.get("id")
            student = r.students.filter(pk=sid).first() if sid else None
            if not student and (item.get("usn") or "").strip() and (item.get("name") or "").strip():
                next_serial = (r.students.order_by("-serial_number").values_list("serial_number", flat=True).first() or 0) + 1
                student = Enrollment(
                    register=r,
                    usn=item["usn"].strip().upper(),
                    name=item["name"].strip(),
                    serial_number=next_serial,
                    eligible_from=r.term_start,
                )
            if not student:
                continue
            if "usn" in item and (item["usn"] or "").strip():
                student.usn = item["usn"].strip().upper()
            if "name" in item and (item["name"] or "").strip():
                student.name = item["name"].strip()
            student.revision += 1
            student.save()

    try:
        mutate_register(
            request.user,
            register.pk,
            action="save_preview_edits",
            values={
                "register": reg_updates,
                "lessons": len(lesson_updates),
                "students": len(student_updates),
                "attendance": len(att_updates),
                "marks": len(mark_updates),
            },
            change=apply_preview_changes,
            expected_revision=register.revision,
            request_id=uuid.uuid4(),
        )

        # Apply attendance cell edits via save_attendance
        if att_updates:
            by_sess = {}
            for item in att_updates:
                sid = str(item.get("session_id") or "")
                eid = str(item.get("enrollment_id") or "")
                st = item.get("status")
                if sid and eid and st in ("present", "absent", "unmarked"):
                    by_sess.setdefault(sid, []).append({"enrollment_id": eid, "status": st})
            for sid, cells in by_sess.items():
                register.refresh_from_db()
                save_attendance(
                    request.user,
                    register.pk,
                    session_id=sid,
                    cells=cells,
                    complete=False,
                    expected_revision=register.revision,
                    request_id=uuid.uuid4(),
                )
                sess_obj = register.sessions.filter(pk=sid, status="planned").first()
                if sess_obj and sess_obj.date <= timezone.localdate() and any(c["status"] in ("present", "absent") for c in cells):
                    sess_obj.status = "conducted"
                    sess_obj.actual_date = sess_obj.actual_date or sess_obj.scheduled_date
                    sess_obj.fixed = True
                    sess_obj.revision += 1
                    sess_obj.save(update_fields=["status", "actual_date", "fixed", "revision"])

        # Apply assessment mark edits via save_marks
        if mark_updates:
            register.refresh_from_db()
            save_marks(
                request.user,
                register.pk,
                rows=mark_updates,
                expected_revision=register.revision,
                request_id=uuid.uuid4(),
            )

        register.refresh_from_db()
        download_url = None
        if export_word:
            through_date = parse_date(through_str) if through_str else min(max(timezone.localdate(), register.term_start), register.term_end)
            exp_res = create_export(
                request.user,
                register.pk,
                through=through_date,
                draft=True,
                expected_revision=register.revision,
                request_id=uuid.uuid4(),
            )
            export_id = exp_res["data"]["export_id"]
            download_url = reverse("export-download", args=[export_id])
            messages.success(request, "Preview edits saved and Word booklet (.docx) generated!")
        else:
            messages.success(request, "Preview edits saved to database and reflected across the register.")
        redirect_url = reverse("register-workspace", args=[register.pk, "preview"]) + "?live=1"
        return JsonResponse({"status": "ok", "download_url": download_url, "redirect_url": redirect_url, "revision": register.revision})
    except DomainError as error:
        return JsonResponse({"status": "error", "message": str(error)}, status=error.status)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=400)


@api_login_required
@never_cache
@require_http_methods(["POST"])
def parse_holiday_upload(request, register_id):
    """Extract holiday dates and reasons from an uploaded Calendar of Events image, PDF, or text."""
    try:
        register = owned_register(request.user, register_id)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=404)

    from scheduling.holiday_parser import (
        parse_holidays_from_docx,
        parse_holidays_from_image,
        parse_holidays_from_ocr_payload,
        parse_holidays_text,
    )

    raw_text = request.POST.get("raw_text", "").strip()
    uploaded_file = request.FILES.get("file")

    ocr_text = request.POST.get("ocr_text", "").strip()
    ocr_words_raw = request.POST.get("ocr_words", "").strip()
    if ocr_text or ocr_words_raw:
        try:
            words_data = json.loads(ocr_words_raw) if ocr_words_raw else []
        except Exception:
            words_data = []
        try:
            img_width = float(request.POST.get("img_width") or 1000.0)
            img_height = float(request.POST.get("img_height") or 800.0)
        except (TypeError, ValueError):
            img_width, img_height = 1000.0, 800.0
        parsed = parse_holidays_from_ocr_payload(
            words_data,
            ocr_text,
            img_width=img_width,
            img_height=img_height,
            term_start=register.term_start,
            term_end=register.term_end,
        )
        return JsonResponse(
            {
                "status": "ok",
                "holidays": parsed.get("holidays", []),
                "total": parsed.get("total", 0),
                "raw_text": parsed.get("raw_text", "")[:2500],
            }
        )

    if uploaded_file:
        filename = uploaded_file.name.lower()
        if filename.endswith(".pdf"):
            try:
                extracted = extract_text_from_pdf(uploaded_file)
                raw_text = f"{raw_text}\n{extracted}".strip() if raw_text else extracted
            except Exception as e:
                return JsonResponse({"status": "error", "message": f"Could not read PDF: {e}"}, status=400)
        elif any(filename.endswith(ext) for ext in [".png", ".jpg", ".jpeg", ".webp", ".bmp"]):
            try:
                parsed = parse_holidays_from_image(
                    uploaded_file, term_start=register.term_start, term_end=register.term_end
                )
                return JsonResponse(
                    {
                        "status": "ok",
                        "holidays": parsed.get("holidays", []),
                        "total": parsed.get("total", 0),
                        "raw_text": parsed.get("raw_text", "")[:2500],
                    }
                )
            except ServerOcrUnavailableError:
                return JsonResponse({"status": "needs_client_ocr"})
            except Exception as e:
                return JsonResponse({"status": "error", "message": f"Image recognition failed: {e}"}, status=400)
        elif filename.endswith(".docx"):
            try:
                parsed = parse_holidays_from_docx(
                    uploaded_file, term_start=register.term_start, term_end=register.term_end
                )
                return JsonResponse(
                    {
                        "status": "ok",
                        "holidays": parsed.get("holidays", []),
                        "total": parsed.get("total", 0),
                        "raw_text": parsed.get("raw_text", "")[:2500],
                    }
                )
            except ServerOcrUnavailableError:
                return JsonResponse(
                    {
                        "status": "error",
                        "message": "This Word file contains only an embedded image. Please upload the image directly or export as PDF.",
                    },
                    status=400,
                )
            except Exception as e:
                return JsonResponse({"status": "error", "message": f"Could not read Word document: {e}"}, status=400)
        elif filename.endswith(".doc"):
            return JsonResponse(
                {
                    "status": "error",
                    "message": "Legacy .doc format is not supported. Please save the file as .docx or .pdf and upload again.",
                },
                status=400,
            )
        elif any(filename.endswith(ext) for ext in [".txt", ".csv", ".tsv"]):
            extracted = uploaded_file.read().decode("utf-8", errors="ignore")
            raw_text = f"{raw_text}\n{extracted}".strip() if raw_text else extracted

    if not raw_text:
        return JsonResponse({"status": "error", "message": "Upload a holiday image/PDF or paste holiday text."}, status=400)

    parsed = parse_holidays_text(raw_text, term_start=register.term_start, term_end=register.term_end)
    return JsonResponse(
        {
            "status": "ok",
            "holidays": parsed.get("holidays", []),
            "total": parsed.get("total", 0),
            "raw_text": raw_text[:2500],
        }
    )


@api_login_required
@never_cache
@require_http_methods(["POST"])
def apply_holidays_batch(request, register_id):
    """Save reviewed holidays from the Holiday Reader into the register atomically."""
    try:
        register = owned_register(request.user, register_id)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=404)

    if register.archived_at:
        return JsonResponse({"status": "error", "message": "Restore this register before editing holidays."}, status=400)

    try:
        body = json.loads(request.body)
        items = body.get("holidays", [])
        replace_existing = bool(body.get("replace_existing", False))
    except Exception:
        return JsonResponse({"status": "error", "message": "Invalid JSON payload."}, status=400)

    if not items or not isinstance(items, list):
        return JsonResponse({"status": "error", "message": "No holidays provided to save."}, status=400)

    saved_count = 0
    try:
        if replace_existing:
            from django.db import transaction

            with transaction.atomic():
                ScheduleConflict.objects.filter(session__register=register).delete()
                register.holidays.all().delete()
                register.revision += 1
                register.save(update_fields=["revision", "updated_at"])

        for item in items:
            sd = parse_date(item.get("start_date"))
            ed = parse_date(item.get("end_date") or item.get("start_date"))
            reason = (item.get("reason") or "Holiday").strip()
            if not sd or not ed or ed < sd:
                continue
            register.refresh_from_db()
            save_holiday(
                request.user,
                register.pk,
                values={"start_date": sd, "end_date": ed, "reason": reason},
                expected_revision=register.revision,
                request_id=uuid.uuid4(),
            )
            saved_count += 1

        messages.success(request, f"Saved {saved_count} holiday(s) to this register.")
        return JsonResponse(
            {
                "status": "ok",
                "count": saved_count,
                "redirect": reverse("register-workspace", args=[register.pk, "holidays"]),
            }
        )
    except DomainError as error:
        return JsonResponse({"status": "error", "message": str(error)}, status=error.status)
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=400)

