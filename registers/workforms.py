from django import forms

from assessments.calculations import (
    ALL_KEYS,
    KEYS,
    ROUNDING,
    active_assessment_keys,
    build_dynamic_rule,
    default_rule,
)
from core.forms import MutationForm
from registers.models import Enrollment, LessonPlanRow
from scheduling.models import Holiday, Session, TimetableEntry


class EntryForm(MutationForm, forms.ModelForm):
    def __init__(self, *args, register, **kwargs):
        self.register = register
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            if isinstance(field, forms.DateField):
                field.input_formats = ["%Y-%m-%d", "%d/%m/%Y"]
                field.widget = forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
            elif isinstance(field, forms.TimeField):
                field.widget = forms.TimeInput(attrs={"type": "time"}, format="%H:%M")

    def values(self):
        values = {key: self.cleaned_data[key] for key in self.Meta.fields}
        if self.instance.pk:
            # UUID defaults exist even on unsaved instances.
            if not self.instance._state.adding:
                values["id"] = str(self.instance.pk)
        return values


class StudentForm(EntryForm):
    class Meta:
        model = Enrollment
        fields = ["usn", "name", "serial_number", "eligible_from", "eligible_to"]
        labels = {
            "eligible_from": "Attendance eligibility starts",
            "eligible_to": "Eligibility ends (optional)",
        }


class LessonForm(EntryForm):
    class Meta:
        model = LessonPlanRow
        fields = [
            "original_number",
            "topic",
            "original_date",
            "original_period",
            "reported_execution_date",
            "remarks",
        ]
        widgets = {
            "topic": forms.Textarea(attrs={"rows": 3}),
            "remarks": forms.Textarea(attrs={"rows": 2}),
        }


class SlotForm(EntryForm):
    class Meta:
        model = TimetableEntry
        fields = ["weekday", "period", "start_time", "end_time", "effective_from", "effective_to"]


class SessionForm(EntryForm):
    replacement = forms.ModelChoiceField(
        queryset=Session.objects.none(),
        required=False,
        label="Replace this unrecorded class (optional)",
        help_text="For a test, select the class it replaces. Leave empty for an extra event.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["lesson"].queryset = self.register.lessons.all()
        self.fields["replacement"].queryset = self.register.sessions.filter(
            status="planned", attendance__isnull=True
        )

    def values(self):
        return super().values() | {
            "replacement": self.cleaned_data["replacement"].pk
            if self.cleaned_data["replacement"]
            else None
        }

    class Meta:
        model = Session
        fields = [
            "lesson",
            "kind",
            "test_number",
            "scheduled_date",
            "actual_date",
            "period",
            "start_time",
            "end_time",
            "status",
            "exception_reason",
        ]
        labels = {
            "actual_date": "Actual date (historical correction)",
            "exception_reason": "Correction / exception reason",
        }


class HolidayForm(EntryForm):
    class Meta:
        model = Holiday
        fields = ["start_date", "end_date", "reason"]


class PasteForm(MutationForm):
    text = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 7}), max_length=500000, label="Paste rows"
    )
    delimiter = forms.ChoiceField(
        choices=[("tab", "Tabs (Excel / Word table)"), ("comma", "Comma-separated CSV")]
    )
    columns = forms.CharField(
        label="Column order",
        help_text="Comma-separated field names in the same order as your pasted columns.",
    )


class RulesForm(MutationForm):
    final_maximum = forms.DecimalField(min_value=1, max_value=1000000, initial=50)
    test_count = forms.ChoiceField(
        required=False,
        choices=[("0", "0 Tests"), ("1", "1 Test"), ("2", "2 Tests"), ("3", "3 Tests")],
        initial="3",
        label="1. Number of Tests",
    )
    each_test_marks = forms.DecimalField(
        required=False, min_value=1, max_value=1000000, initial=25, label="Each Test Marks"
    )
    test_weight = forms.DecimalField(
        min_value=0, max_value=100, initial=50, label="Tests contribution (%)"
    )
    test_method = forms.ChoiceField(
        choices=[
            ("mean_normalised", "Average percentages"),
            ("sum_ratio", "Total earned / total possible"),
            ("best_n", "Best N percentages"),
        ]
    )
    test_best_n = forms.IntegerField(min_value=1, max_value=3, initial=2)

    assignment_count = forms.ChoiceField(
        required=False,
        choices=[("0", "0 Assignments"), ("1", "1 Assignment"), ("2", "2 Assignments"), ("3", "3 Assignments")],
        initial="3",
        label="2. Number of Assignments",
    )
    each_assignment_marks = forms.DecimalField(
        required=False, min_value=1, max_value=1000000, initial=25, label="Each Assignment Marks"
    )
    assignment_weight = forms.DecimalField(
        min_value=0, max_value=100, initial=50, label="Assignments contribution (%)"
    )
    assignment_method = forms.ChoiceField(
        choices=[
            ("mean_normalised", "Average percentages"),
            ("sum_ratio", "Total earned / total possible"),
            ("best_n", "Best N percentages"),
        ]
    )
    assignment_best_n = forms.IntegerField(min_value=1, max_value=3, initial=2)

    activity_count = forms.ChoiceField(
        required=False,
        choices=[("0", "0 Activities"), ("1", "1 Activity"), ("2", "2 Activities"), ("3", "3 Activities")],
        initial="0",
        label="3. Number of Activities",
    )
    each_activity_marks = forms.DecimalField(
        required=False, min_value=1, max_value=1000000, initial=10, label="Each Activity Marks"
    )
    activity_weight = forms.DecimalField(
        min_value=0,
        max_value=100,
        initial=0,
        required=False,
        label="Activities contribution (%)",
    )

    other_label = forms.CharField(
        required=False, max_length=30, initial="", label="4. Other Option Label (e.g. Quiz / Seminar)"
    )
    other_marks = forms.DecimalField(
        required=False, min_value=1, max_value=1000000, initial=10, label="Other Marks"
    )
    other_weight = forms.DecimalField(
        required=False, min_value=0, max_value=100, initial=0, label="Other contribution (%)"
    )

    rounding = forms.ChoiceField(
        choices=[(key, key.replace("_", " ").capitalize()) for key in ROUNDING]
    )

    def __init__(self, *args, definition=None, **kwargs):
        definition = definition or default_rule()
        initial = kwargs.setdefault("initial", {})
        initial.update(final_maximum=definition["final_maximum"], rounding=definition["rounding"])
        comps = {c["id"]: c for c in definition.get("components", [])}
        assign_comp = comps.get("assignments")
        test_comp = comps.get("tests")
        act_comp = comps.get("activity")
        other_comp = comps.get("other")
        dyn = definition.get("dynamic_config", {})

        if assign_comp:
            initial.update(
                assignment_weight=assign_comp["weight_percent"],
                assignment_method=assign_comp["aggregation"],
                assignment_best_n=assign_comp.get("best_n", 2),
                assignment_count=str(dyn.get("assignment_count", len(assign_comp.get("assessment_keys", [])))),
                each_assignment_marks=dyn.get("each_assignment_marks", definition["assessments"].get("A1", "25")),
            )
        else:
            initial.update(assignment_weight="0", assignment_count="0", each_assignment_marks="25")

        if test_comp:
            initial.update(
                test_weight=test_comp["weight_percent"],
                test_method=test_comp["aggregation"],
                test_best_n=test_comp.get("best_n", 2),
                test_count=str(dyn.get("test_count", len(test_comp.get("assessment_keys", [])))),
                each_test_marks=dyn.get("each_test_marks", definition["assessments"].get("T1", "25")),
            )
        else:
            initial.update(test_weight="0", test_count="0", each_test_marks="25")

        initial.update(
            activity_weight=act_comp["weight_percent"] if act_comp else "0",
            activity_count=str(dyn.get("activity_count", len(act_comp.get("assessment_keys", [])) if act_comp else 0)),
            each_activity_marks=dyn.get(
                "each_activity_marks",
                definition["assessments"].get("C1", definition["assessments"].get("A3", "10")),
            ),
            other_label=dyn.get("other_label", other_comp.get("label", "") if other_comp else ""),
            other_marks=dyn.get("other_marks", definition["assessments"].get("O1", "10")),
            other_weight=other_comp["weight_percent"] if other_comp else dyn.get("other_weight", "0"),
        )
        initial.update({f"maximum_{key}": definition["assessments"][key] for key in KEYS})
        super().__init__(*args, **kwargs)
        for key in KEYS:
            self.fields[f"maximum_{key}"] = forms.DecimalField(
                required=False, min_value=1, max_value=1000000, label=f"{key} maximum"
            )

    def definition(self):
        data = self.cleaned_data
        custom_maxima = {}
        for key in KEYS:
            if data.get(f"maximum_{key}") is not None:
                custom_maxima[key] = str(data[f"maximum_{key}"])
        test_count = int(data["test_count"]) if data.get("test_count") not in (None, "") else 3
        assign_count = int(data["assignment_count"]) if data.get("assignment_count") not in (None, "") else 3
        act_count = int(data["activity_count"]) if data.get("activity_count") not in (None, "") else 0
        other_w = data.get("other_weight") if data.get("other_weight") is not None else 0
        act_w = data.get("activity_weight") if data.get("activity_weight") is not None else 0
        if act_w and act_count == 0 and not data.get("activity_count"):
            # Backward-compatible mode: activity_weight > 0 without explicit activity_count uses A3
            result = default_rule()
            result.update(final_maximum=str(data["final_maximum"]), rounding=data["rounding"])
            result["assessments"] = {key: custom_maxima.get(key, "25") for key in KEYS}
            assign_comp, test_comp = result["components"][0], result["components"][1]
            assign_comp.update(
                assessment_keys=["A1", "A2"],
                weight_percent=str(data["assignment_weight"]),
                aggregation=data["assignment_method"],
                best_n=data["assignment_best_n"],
            )
            test_comp.update(
                weight_percent=str(data["test_weight"]),
                aggregation=data["test_method"],
                best_n=data["test_best_n"],
            )
            result["components"] = [
                assign_comp,
                {
                    "id": "activity",
                    "kind": "individual",
                    "assessment_keys": ["A3"],
                    "weight_percent": str(act_w),
                    "aggregation": "individual",
                },
                test_comp,
            ]
            return result

        return build_dynamic_rule(
            final_maximum=str(data["final_maximum"]),
            rounding=data["rounding"],
            test_count=test_count,
            each_test_marks=str(data.get("each_test_marks") or custom_maxima.get("T1") or 25),
            test_weight=str(data["test_weight"]),
            test_method=data["test_method"],
            test_best_n=data["test_best_n"],
            assignment_count=assign_count,
            each_assignment_marks=str(data.get("each_assignment_marks") or custom_maxima.get("A1") or 25),
            assignment_weight=str(data["assignment_weight"]),
            assignment_method=data["assignment_method"],
            assignment_best_n=data["assignment_best_n"],
            activity_count=act_count,
            each_activity_marks=str(data.get("each_activity_marks") or 10),
            activity_weight=str(act_w),
            other_enabled=bool(other_w and float(other_w) > 0),
            other_label=(data.get("other_label") or "Other").strip(),
            other_marks=str(data.get("other_marks") or 10),
            other_weight=str(other_w),
            custom_maxima=custom_maxima if not data.get("each_test_marks") and not data.get("each_assignment_marks") else None,
        )


class MarksForm(MutationForm):
    usn = forms.ChoiceField(label="Student")

    def __init__(self, *args, register, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["usn"].choices = [
            (s.usn, f"{s.usn} · {s.name}") for s in register.students.all()
        ]
        rule = register.marking_rule.definition if hasattr(register, "marking_rule") else default_rule()
        keys = active_assessment_keys(rule)
        for key in keys:
            label = key
            if key.startswith("C"):
                label = f"Activity {key[1:]}"
            elif key == "O1":
                other_comp = next((c for c in rule.get("components", []) if c.get("id") == "other"), None)
                label = other_comp.get("label", "Other") if other_comp else "Other"
            self.fields[key] = forms.CharField(
                required=False,
                max_length=20,
                label=label,
                help_text="Number, AB (absent), or CLEAR. Blank keeps the saved mark.",
            )


class ThroughForm(MutationForm):
    through = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))
    draft = forms.BooleanField(
        required=False, initial=True, label="Draft export (allows incomplete attendance / marks)"
    )
