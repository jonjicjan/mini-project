"""Student Academic Risk Prediction analytics & pluggable scikit-learn integration interface.

Reads live data from existing Register, Enrollment, Session, AttendanceEntry,
RegisterMarkingRule, and Mark models without modifying schemas or official records.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol

from django.conf import settings
from django.utils import timezone

from assessments.calculations import KEYS, calculate_score, decimal, default_rule
from attendance.models import AttendanceEntry
from attendance.services import attendance_summaries, eligible
from registers.models import Register


@dataclass
class RiskAssessmentResult:
    risk_level: str  # "High" | "Medium" | "Low" | "Insufficient Data"
    risk_probability: Optional[float]  # 0.0 - 100.0, or None if insufficient data
    factors: List[str]
    interventions: List[str]


class AcademicRiskPredictor(Protocol):
    """Interface for academic risk prediction models (rule-based or validated scikit-learn)."""

    model_name: str
    is_ml_model: bool

    def predict(
        self,
        *,
        attendance_pct: Optional[float],
        assignment_pct: Optional[float],
        cie_pct: Optional[float],
        absent_tests: int,
        has_sufficient_data: bool,
    ) -> RiskAssessmentResult: ...


class RuleBasedAcademicRiskEvaluator:
    """Deterministic threshold evaluator used when no trained scikit-learn model is configured.

    Does not claim ML/AI prediction; evaluates explicit academic thresholds.
    """

    model_name = "Deterministic Academic Threshold Evaluator (No ML model loaded)"
    is_ml_model = False

    def predict(
        self,
        *,
        attendance_pct: Optional[float],
        assignment_pct: Optional[float],
        cie_pct: Optional[float],
        absent_tests: int,
        has_sufficient_data: bool,
    ) -> RiskAssessmentResult:
        if not has_sufficient_data:
            return RiskAssessmentResult(
                risk_level="Insufficient Data",
                risk_probability=None,
                factors=["No conducted classes or assessment marks have been recorded yet."],
                interventions=[
                    "Record class attendance or enter internal assessment marks to generate a risk evaluation."
                ],
            )

        score = 0.0
        factors: List[str] = []
        interventions: List[str] = []

        if attendance_pct is not None:
            if attendance_pct < 65.0:
                score += 50.0
                factors.append(f"Critical attendance deficit ({attendance_pct:.1f}% < 65%).")
                interventions.append("Issue immediate attendance shortage notice and notify student mentor/parents.")
            elif attendance_pct < 75.0:
                score += 35.0
                factors.append(f"Attendance ({attendance_pct:.1f}%) is below the 75% eligibility threshold.")
                interventions.append("Counsel student on attendance recovery and monitor upcoming classes.")
            elif attendance_pct < 85.0:
                score += 12.0
                factors.append(f"Borderline attendance ({attendance_pct:.1f}% between 75% and 85%).")
                interventions.append("Remind student to maintain >85% attendance buffer.")

        if cie_pct is not None:
            if cie_pct < 40.0:
                score += 40.0
                factors.append(f"Low CIE performance ({cie_pct:.1f}% < 40% passing benchmark).")
                interventions.append("Assign targeted remedial coaching and practice problems before the next test.")
            elif cie_pct < 60.0:
                score += 20.0
                factors.append(f"Moderate CIE performance ({cie_pct:.1f}% < 60%).")
                interventions.append("Review weak syllabus modules and assign formative feedback.")

        if assignment_pct is not None and assignment_pct < 50.0:
            score += 10.0
            factors.append(f"Low assignment score ({assignment_pct:.1f}%).")
            interventions.append("Follow up on pending or incomplete assignment submissions.")

        if absent_tests > 0:
            score += min(20.0, absent_tests * 10.0)
            factors.append(f"Marked absent (AB) in {absent_tests} internal assessment(s).")
            interventions.append("Verify medical/official absence reason and arrange makeup assessment if eligible.")

        probability = min(98.0, max(5.0, round(score, 1)))
        if probability >= 60.0 or (attendance_pct is not None and attendance_pct < 75.0 and cie_pct is not None and cie_pct < 50.0):
            level = "High"
        elif probability >= 30.0:
            level = "Medium"
        else:
            level = "Low"
            if not factors:
                factors.append("Attendance and internal assessment scores are on track.")
                interventions.append("Continue regular academic progress monitoring.")

        return RiskAssessmentResult(
            risk_level=level,
            risk_probability=probability,
            factors=factors,
            interventions=interventions,
        )


class SklearnAcademicRiskAdapter:
    """Clean integration adapter for a future validated scikit-learn (.joblib) classifier."""

    def __init__(self, model_path: Path):
        import joblib  # type: ignore

        self._model = joblib.load(model_path)
        self.model_name = f"Validated scikit-learn model ({model_path.name})"
        self.is_ml_model = True

    def predict(
        self,
        *,
        attendance_pct: Optional[float],
        assignment_pct: Optional[float],
        cie_pct: Optional[float],
        absent_tests: int,
        has_sufficient_data: bool,
    ) -> RiskAssessmentResult:
        if not has_sufficient_data:
            return RuleBasedAcademicRiskEvaluator().predict(
                attendance_pct=attendance_pct,
                assignment_pct=assignment_pct,
                cie_pct=cie_pct,
                absent_tests=absent_tests,
                has_sufficient_data=False,
            )
        features = [[
            attendance_pct if attendance_pct is not None else 0.0,
            assignment_pct if assignment_pct is not None else 0.0,
            cie_pct if cie_pct is not None else 0.0,
            float(absent_tests),
        ]]
        pred = str(self._model.predict(features)[0])
        proba = None
        if hasattr(self._model, "predict_proba"):
            probs = self._model.predict_proba(features)[0]
            proba = round(float(max(probs)) * 100.0, 1)
        base = RuleBasedAcademicRiskEvaluator().predict(
            attendance_pct=attendance_pct,
            assignment_pct=assignment_pct,
            cie_pct=cie_pct,
            absent_tests=absent_tests,
            has_sufficient_data=True,
        )
        return RiskAssessmentResult(
            risk_level=pred if pred in ("High", "Medium", "Low") else base.risk_level,
            risk_probability=proba if proba is not None else base.risk_probability,
            factors=base.factors,
            interventions=base.interventions,
        )


def get_risk_predictor() -> AcademicRiskPredictor:
    """Return a validated scikit-learn model if configured and present, else the rule-based evaluator."""
    configured = os.environ.get("ACADEMIC_RISK_MODEL_PATH") or str(
        Path(settings.DATA_DIR) / "models" / "academic_risk.joblib"
    )
    model_path = Path(configured)
    if model_path.is_file():
        try:
            return SklearnAcademicRiskAdapter(model_path)
        except Exception:
            pass
    return RuleBasedAcademicRiskEvaluator()


def _safe_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def build_academic_risk_report(
    actor,
    *,
    register_id: Optional[str] = None,
    department: str = "",
    semester: str = "",
    section: str = "",
    subject: str = "",
    risk_category: str = "",
    query: str = "",
) -> Dict[str, Any]:
    """Build live academic risk analytics across owned active registers."""
    predictor = get_risk_predictor()
    today = timezone.localdate()

    owned = Register.objects.filter(owner=actor, archived_at__isnull=True).order_by(
        "branch", "semester", "section", "subject_code"
    )
    if register_id:
        owned = owned.filter(pk=register_id)

    all_registers = list(owned)
    filter_options = {
        "departments": sorted({r.branch for r in all_registers if r.branch}),
        "semesters": sorted({r.semester for r in all_registers if r.semester}),
        "sections": sorted({r.section for r in all_registers if r.section}),
        "subjects": sorted({f"{r.subject_code} · {r.subject_name}" for r in all_registers}),
    }

    filtered_registers = [
        r
        for r in all_registers
        if (not department or r.branch == department)
        and (not semester or r.semester == semester)
        and (not section or r.section == section)
        and (not subject or f"{r.subject_code} · {r.subject_name}" == subject or r.subject_code == subject)
    ]

    records: List[Dict[str, Any]] = []
    for reg in filtered_registers:
        students = list(reg.students.prefetch_related("marks"))
        if not students:
            continue

        rule = reg.marking_rule.definition if hasattr(reg, "marking_rule") else default_rule()
        final_max = float(decimal(rule["final_maximum"]))
        summaries = attendance_summaries(reg.pk, through=today)

        conducted_sessions = sorted(
            [s for s in reg.sessions.filter(status="conducted") if s.date <= today],
            key=lambda s: (s.date, s.start_time, str(s.pk)),
        )
        att_entries = {
            (e.enrollment_id, e.session_id): e.status
            for e in AttendanceEntry.objects.filter(
                session__in=conducted_sessions, enrollment__register=reg
            )
        } if conducted_sessions else {}

        for st in students:
            st_summary = summaries.get(str(st.pk), {})
            att_pct = _safe_float(st_summary.get("percentage"))
            eligible_classes = int(st_summary.get("eligible") or 0)
            attended_classes = int(st_summary.get("attended") or 0)

            marks_dict = {
                m.assessment_key: {
                    "status": m.status,
                    "value": str(m.value) if m.value is not None else None,
                }
                for m in st.marks.all()
            }

            # Compute Assignment average & CIE average from available/completed marks
            scored_or_absent = [k for k, v in marks_dict.items() if v["status"] in ("scored", "absent")]
            absent_tests = sum(1 for k, v in marks_dict.items() if v["status"] == "absent")

            def _component_pct(keys: List[str]) -> Optional[float]:
                ratios = []
                for k in keys:
                    m = marks_dict.get(k)
                    if not m or m["status"] == "missing":
                        continue
                    max_k = float(decimal(rule["assessments"][k]))
                    if max_k <= 0:
                        continue
                    val = 0.0 if m["status"] == "absent" else float(decimal(m["value"]))
                    ratios.append((val / max_k) * 100.0)
                return round(sum(ratios) / len(ratios), 1) if ratios else None

            assign_pct = _component_pct(["A1", "A2", "A3"])
            test_pct = _component_pct(["T1", "T2", "T3"])

            calc = calculate_score(rule, marks_dict)
            if calc["status"] == "complete" and calc["unrounded"] is not None and final_max > 0:
                cie_score = round(float(calc["unrounded"]), 2)
                cie_pct = round((cie_score / final_max) * 100.0, 1)
            else:
                avail_pcts = [p for p in (assign_pct, test_pct) if p is not None]
                cie_pct = round(sum(avail_pcts) / len(avail_pcts), 1) if avail_pcts else None
                cie_score = round((cie_pct / 100.0) * final_max, 2) if cie_pct is not None else None

            has_sufficient_data = (eligible_classes > 0) or (len(scored_or_absent) > 0)
            prediction = predictor.predict(
                attendance_pct=att_pct,
                assignment_pct=assign_pct,
                cie_pct=cie_pct,
                absent_tests=absent_tests,
                has_sufficient_data=has_sufficient_data,
            )

            # Build per-student attendance history & CIE breakdown for details drawer
            history = []
            for sess in conducted_sessions[-20:]:
                if not eligible(st, sess.date):
                    st_status = "N/A"
                else:
                    raw_s = att_entries.get((st.pk, sess.pk), "unmarked")
                    st_status = "Present" if raw_s == "present" else ("Absent" if raw_s == "absent" else "Unmarked")
                history.append({
                    "date": sess.date.strftime("%d %b"),
                    "period": f"P{sess.period}",
                    "kind": f"Test {sess.test_number}" if sess.kind == "test" else sess.get_kind_display(),
                    "status": st_status,
                })

            cie_breakdown = []
            for k in KEYS:
                m = marks_dict.get(k, {"status": "missing", "value": None})
                max_k = rule["assessments"][k]
                if m["status"] == "absent":
                    disp = "AB"
                    pct_k = 0.0
                elif m["status"] == "scored" and m["value"] is not None:
                    v_num = float(decimal(m["value"]))
                    disp = f"{v_num:g}"
                    pct_k = round((v_num / float(decimal(max_k))) * 100.0, 1)
                else:
                    disp = "—"
                    pct_k = None
                cie_breakdown.append({
                    "key": k,
                    "value": disp,
                    "max": max_k,
                    "pct": pct_k,
                })

            rec = {
                "id": f"{reg.pk}-{st.pk}",
                "student_id": str(st.pk),
                "register_id": str(reg.pk),
                "usn": st.usn,
                "name": st.name,
                "department": reg.branch,
                "semester": reg.semester,
                "section": reg.section,
                "subject_code": reg.subject_code,
                "subject_name": reg.subject_name,
                "faculty_name": reg.faculty_name,
                "attendance_pct": round(att_pct, 1) if att_pct is not None else None,
                "attended_classes": attended_classes,
                "eligible_classes": eligible_classes,
                "assignment_pct": assign_pct,
                "cie_score": cie_score,
                "final_max": final_max,
                "cie_pct": cie_pct,
                "cie_complete": calc["status"] == "complete",
                "risk_level": prediction.risk_level,
                "risk_probability": prediction.risk_probability,
                "factors": prediction.factors,
                "interventions": prediction.interventions,
                "attendance_history": history,
                "cie_breakdown": cie_breakdown,
            }
            records.append(rec)

    # Apply risk category & search query filters
    q_low = query.strip().lower()
    visible_records = [
        r
        for r in records
        if (not risk_category or r["risk_level"].lower() == risk_category.lower())
        and (not q_low or q_low in r["usn"].lower() or q_low in r["name"].lower())
    ]

    counts = {
        "total": len(visible_records),
        "high": sum(1 for r in visible_records if r["risk_level"] == "High"),
        "medium": sum(1 for r in visible_records if r["risk_level"] == "Medium"),
        "low": sum(1 for r in visible_records if r["risk_level"] == "Low"),
        "insufficient": sum(1 for r in visible_records if r["risk_level"] == "Insufficient Data"),
    }

    return {
        "model_name": predictor.model_name,
        "is_ml_model": predictor.is_ml_model,
        "has_registers": len(all_registers) > 0,
        "counts": counts,
        "records": visible_records,
        "filter_options": filter_options,
    }
