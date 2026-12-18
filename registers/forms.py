from django import forms

from assessments.calculations import ROUNDING, build_dynamic_rule, validate_rule
from core.forms import MutationForm

from .models import Register


class RegisterForm(MutationForm, forms.ModelForm):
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
        required=False, min_value=0, max_value=100, initial=50, label="Tests Weight (%)"
    )
    test_method = forms.ChoiceField(
        required=False,
        choices=[
            ("mean_normalised", "Average percentages"),
            ("sum_ratio", "Total earned / total possible"),
            ("best_n", "Best N percentages"),
        ],
        initial="mean_normalised",
        label="Tests Calculation",
    )
    test_best_n = forms.IntegerField(
        required=False, min_value=1, max_value=3, initial=2, label="Tests Best N"
    )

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
        required=False, min_value=0, max_value=100, initial=50, label="Assignments Weight (%)"
    )
    assignment_method = forms.ChoiceField(
        required=False,
        choices=[
            ("mean_normalised", "Average percentages"),
            ("sum_ratio", "Total earned / total possible"),
            ("best_n", "Best N percentages"),
        ],
        initial="mean_normalised",
        label="Assignments Calculation",
    )
    assignment_best_n = forms.IntegerField(
        required=False, min_value=1, max_value=3, initial=2, label="Assignments Best N"
    )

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
        required=False, min_value=0, max_value=100, initial=0, label="Activities Weight (%)"
    )

    other_label = forms.CharField(
        required=False, max_length=30, initial="", label="4. Other Option Label (e.g. Quiz / Seminar)"
    )
    other_marks = forms.DecimalField(
        required=False, min_value=1, max_value=1000000, initial=10, label="Other Marks"
    )
    other_weight = forms.DecimalField(
        required=False, min_value=0, max_value=100, initial=0, label="Other Weight (%)"
    )

    final_maximum = forms.DecimalField(
        required=False, min_value=1, max_value=1000000, initial=50, label="Final CIE Maximum"
    )
    rounding = forms.ChoiceField(
        required=False,
        choices=[(key, key.replace("_", " ").capitalize()) for key in ROUNDING],
        initial="whole_half_up",
        label="Rounding",
    )

    class Meta:
        model = Register
        fields = [
            "subject_name",
            "subject_code",
            "academic_year",
            "faculty_name",
            "branch",
            "semester",
            "section",
            "term_start",
            "term_end",
        ]
        labels = {
            "branch": "Department / branch",
            "subject_name": "Subject name",
            "subject_code": "Subject code",
            "term_start": "Term starts",
            "term_end": "Term ends",
        }
        widgets = {
            "term_start": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "term_end": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        }

    RULE_FIELDS = (
        "test_count",
        "each_test_marks",
        "test_weight",
        "test_method",
        "test_best_n",
        "assignment_count",
        "each_assignment_marks",
        "assignment_weight",
        "assignment_method",
        "assignment_best_n",
        "activity_count",
        "each_activity_marks",
        "activity_weight",
        "other_label",
        "other_marks",
        "other_weight",
        "final_maximum",
        "rounding",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and not self.instance._state.adding:
            for fname in self.RULE_FIELDS:
                self.fields.pop(fname, None)

    def values(self):
        return {key: self.cleaned_data[key] for key in self.Meta.fields}

    def clean(self):
        cleaned = super().clean()
        if not self.instance._state.adding:
            return cleaned
        definition = self.rule_definition(cleaned)
        errors = validate_rule(definition)
        if errors:
            raise forms.ValidationError(errors[0]["message"])
        return cleaned

    def rule_definition(self, data=None):
        data = data or self.cleaned_data
        other_label = (data.get("other_label") or "").strip()
        other_weight = data.get("other_weight") if data.get("other_weight") is not None else 0
        return build_dynamic_rule(
            final_maximum=str(data.get("final_maximum") or 50),
            rounding=data.get("rounding") or "whole_half_up",
            test_count=int(data.get("test_count") if data.get("test_count") not in (None, "") else 3),
            each_test_marks=str(data.get("each_test_marks") or 25),
            test_weight=str(data.get("test_weight") if data.get("test_weight") is not None else 50),
            test_method=data.get("test_method") or "mean_normalised",
            test_best_n=int(data.get("test_best_n") or 2),
            assignment_count=int(data.get("assignment_count") if data.get("assignment_count") not in (None, "") else 3),
            each_assignment_marks=str(data.get("each_assignment_marks") or 25),
            assignment_weight=str(data.get("assignment_weight") if data.get("assignment_weight") is not None else 50),
            assignment_method=data.get("assignment_method") or "mean_normalised",
            assignment_best_n=int(data.get("assignment_best_n") or 2),
            activity_count=int(data.get("activity_count") if data.get("activity_count") not in (None, "") else 0),
            each_activity_marks=str(data.get("each_activity_marks") or 10),
            activity_weight=str(data.get("activity_weight") if data.get("activity_weight") is not None else 0),
            other_enabled=bool(other_weight and float(other_weight) > 0),
            other_label=other_label or "Other",
            other_marks=str(data.get("other_marks") or 10),
            other_weight=str(other_weight),
        )


class ArchiveForm(MutationForm):
    archived = forms.TypedChoiceField(
        choices=[("yes", "Archive"), ("no", "Restore")],
        coerce=lambda value: value == "yes",
        widget=forms.HiddenInput,
    )
