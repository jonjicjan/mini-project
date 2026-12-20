from django.shortcuts import get_object_or_404
from django.utils import timezone
import math
import random

from core.errors import DomainError
from registers.entries import mutate_register
from registers.models import Enrollment
from scheduling.models import Session

from .calculations import summarise_statuses
from .models import AttendanceEntry


def eligible(student, day):
    return student.eligible_from <= day and (not student.eligible_to or day <= student.eligible_to)


def save_attendance(
    actor, register_id, *, session_id, cells, complete=False, expected_revision, request_id
):
    def change(register):
        session = get_object_or_404(Session, register=register, pk=session_id)
        if not session.time_confirmed:
            raise DomainError(
                "Confirm this historical class's start and end times under Classes & tests before recording attendance."
            )
        if session.status == "cancelled" or session.date > timezone.localdate():
            raise DomainError(
                "Attendance can only be recorded for a non-cancelled class dated today or earlier."
            )
        if session.date.weekday() == 6:
            raise DomainError("Attendance cannot be recorded on a Sunday.")
        holiday = register.holidays.filter(
            start_date__lte=session.date, end_date__gte=session.date
        ).first()
        if holiday:
            raise DomainError(
                f"Attendance cannot be recorded on a declared holiday ({holiday.reason})."
            )
        if not isinstance(cells, list) or len(cells) > 2000:
            raise DomainError("Invalid attendance batch.")
        students = {str(s.pk): s for s in register.students.all()}
        existing = {
            str(e.enrollment_id): e
            for e in AttendanceEntry.objects.filter(session=session)
        }
        to_create, to_update = [], []
        seen = set()
        for cell in cells:
            student_id, status = str(cell.get("enrollment_id")), cell.get("status")
            if student_id not in students or student_id in seen:
                raise DomainError("Select each student once from this register.")
            seen.add(student_id)
            if status not in ("present", "absent", "unmarked", "not_applicable"):
                raise DomainError("Unknown attendance status.")
            if eligible(students[student_id], session.date) == (status == "not_applicable"):
                raise DomainError("Attendance must match the student's eligibility dates.")
            entry = existing.get(student_id)
            if entry is None:
                entry = AttendanceEntry(enrollment_id=student_id, session=session, status=status, revision=1)
                existing[student_id] = entry
                to_create.append(entry)
            elif entry.status != status:
                entry.status = status
                entry.revision += 1
                to_update.append(entry)
        if complete:
            for sid, student in students.items():
                status = "present" if eligible(student, session.date) else "not_applicable"
                entry = existing.get(sid)
                if entry is None:
                    entry = AttendanceEntry(enrollment=student, session=session, status=status, revision=1)
                    existing[sid] = entry
                    to_create.append(entry)
                elif entry.status == "unmarked":
                    entry.status = status
                    entry.revision += 1
                    if entry not in to_create:
                        to_update.append(entry)
            session.status = "conducted"
            session.actual_date = session.actual_date or session.scheduled_date
            session.fixed = True
            session.revision += 1
            session.save()
        if to_create:
            AttendanceEntry.objects.bulk_create(to_create, batch_size=500)
        if to_update:
            AttendanceEntry.objects.bulk_update(to_update, ["status", "revision"], batch_size=500)
        return {"session_id": str(session.pk), "completed": complete, "changed": len(cells)}

    return mutate_register(
        actor,
        register_id,
        action="save_attendance",
        values={"session_id": str(session_id), "cells": cells, "complete": complete},
        change=change,
        expected_revision=expected_revision,
        request_id=request_id,
    )


def attendance_summary(register_id, enrollment_id, *, through):
    student = get_object_or_404(Enrollment, register_id=register_id, pk=enrollment_id)
    return attendance_summaries(register_id, through=through)[str(student.pk)]


def attendance_summaries(register_id, *, through):
    from scheduling.models import ScheduleConflict

    sessions = sorted(
        [
            s
            for s in Session.objects.filter(register_id=register_id, status="conducted")
            if s.date <= through
        ],
        key=lambda s: (s.date, s.start_time, str(s.pk)),
    )
    entries = {
        (student_id, session_id): status
        for student_id, session_id, status in AttendanceEntry.objects.filter(
            enrollment__register_id=register_id, session_id__in=[s.pk for s in sessions]
        ).values_list("enrollment_id", "session_id", "status")
    }
    has_conflicts = ScheduleConflict.objects.filter(
        session_id__in=[s.pk for s in sessions], resolved_at__isnull=True
    ).exists()
    results = {}
    for student in Enrollment.objects.filter(register_id=register_id):
        result = summarise_statuses(
            [
                entries.get((student.pk, s.pk), "unmarked")
                if eligible(student, s.date)
                else "not_applicable"
                for s in sessions
            ]
        )
        result["sequence"] = {
            str(s.pk): value for s, value in zip(sessions, result["sequence"], strict=True)
        }
        result["provisional"] |= has_conflicts
        results[str(student.pk)] = result
    return results


def column_totals(register_id, session_id, enrollment_ids):
    session = get_object_or_404(Session, pk=session_id, register_id=register_id)
    entries = {e.enrollment_id: e.status for e in session.attendance.all()}
    totals = {"present": 0, "absent": 0, "unmarked": 0}
    for student in Enrollment.objects.filter(register_id=register_id, pk__in=enrollment_ids):
        if eligible(student, session.date):
            status = entries.get(student.pk, "unmarked")
            if status in totals:
                totals[status] += 1
    return totals


def mark_random_attendance(
    actor, register_id, *, through=None, min_pct=85.0, max_pct=95.0, expected_revision, request_id
):
    """Mark random attendance between min_pct and max_pct (default 85%-95%) across eligible sessions."""
    cutoff = through or timezone.localdate()

    def change(register):
        holidays = list(register.holidays.all())
        sessions = sorted(
            [
                s
                for s in register.sessions.exclude(status="cancelled").filter(time_confirmed=True)
                if s.date <= cutoff
                and s.date.weekday() != 6
                and not any(h.start_date <= s.date <= h.end_date for h in holidays)
            ],
            key=lambda s: (s.date, s.period, str(s.pk)),
        )
        if not sessions:
            raise DomainError(
                "No eligible non-holiday classes dated today or earlier were found to mark attendance."
            )
        students = list(register.students.all())
        if not students:
            raise DomainError("Enroll students before marking attendance.")

        test_dates = sorted({s.date for s in sessions if s.kind == "test"})
        existing = {
            (e.enrollment_id, e.session_id): e
            for e in AttendanceEntry.objects.filter(session__in=sessions)
        }
        to_create, to_update = [], []
        rng = random.Random()
        updated_entries = 0
        for student in students:
            elig_sessions = [s for s in sessions if eligible(student, s.date)]
            total = len(elig_sessions)
            if total == 0:
                continue
            target_pct = rng.uniform(float(min_pct), float(max_pct))
            min_present = min(total, math.ceil(total * float(min_pct) / 100.0))
            max_present = min(total, max(min_present, math.floor(total * float(max_pct) / 100.0)))
            present_count = max(min_present, min(max_present, round(total * target_pct / 100.0)))
            absent_count = total - present_count

            # Checkpoints = cumulative session counts at each test date + final total
            checkpoints = []
            for td in test_dates:
                cp = sum(1 for s in elig_sessions if s.date <= td)
                if cp > 0 and cp not in checkpoints:
                    checkpoints.append(cp)
            if total not in checkpoints:
                checkpoints.append(total)

            # Place absences only where every test checkpoint maintains >= min_pct (85%) cumulative
            absent_indices = set()
            if absent_count > 0:
                candidates = list(range(total))
                rng.shuffle(candidates)
                for idx in candidates:
                    if len(absent_indices) >= absent_count:
                        break
                    # Never mark the test session itself absent if we want students writing the test
                    if elig_sessions[idx].kind == "test":
                        continue
                    can_place = True
                    for cp in checkpoints:
                        if idx < cp:
                            abs_in_cp = sum(1 for a in absent_indices if a < cp) + 1
                            if (cp - abs_in_cp) * 100.0 / cp < float(min_pct):
                                can_place = False
                                break
                    if can_place:
                        absent_indices.add(idx)

            for idx, session in enumerate(elig_sessions):
                status = "absent" if idx in absent_indices else "present"
                entry = existing.get((student.pk, session.pk))
                if entry is None:
                    to_create.append(
                        AttendanceEntry(enrollment=student, session=session, status=status, revision=1)
                    )
                elif entry.status != status:
                    entry.status = status
                    entry.revision += 1
                    to_update.append(entry)
                updated_entries += 1

            for session in sessions:
                if not eligible(student, session.date):
                    entry = existing.get((student.pk, session.pk))
                    if entry is None:
                        to_create.append(
                            AttendanceEntry(
                                enrollment=student, session=session, status="not_applicable", revision=1
                            )
                        )
                    elif entry.status != "not_applicable":
                        entry.status = "not_applicable"
                        entry.revision += 1
                        to_update.append(entry)

        if to_create:
            AttendanceEntry.objects.bulk_create(to_create, batch_size=500)
        if to_update:
            AttendanceEntry.objects.bulk_update(to_update, ["status", "revision"], batch_size=500)

        sessions_to_update = []
        for session in sessions:
            if session.status != "conducted" or not session.fixed:
                session.status = "conducted"
                session.actual_date = session.actual_date or session.scheduled_date
                session.fixed = True
                session.revision += 1
                sessions_to_update.append(session)
        if sessions_to_update:
            Session.objects.bulk_update(
                sessions_to_update, ["status", "actual_date", "fixed", "revision"], batch_size=200
            )

        return {"sessions": len(sessions), "students": len(students), "entries": updated_entries}

    return mutate_register(
        actor,
        register_id,
        action="mark_random_attendance",
        values={"through": cutoff.isoformat(), "min_pct": min_pct, "max_pct": max_pct},
        change=change,
        expected_revision=expected_revision,
        request_id=request_id,
    )
