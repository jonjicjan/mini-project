from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation

KEYS = ("A1", "A2", "A3", "T1", "T2", "T3")
ALL_KEYS = ("A1", "A2", "A3", "T1", "T2", "T3", "C1", "C2", "C3", "O1")
ROUNDING = {
    "whole_half_up": ("1", ROUND_HALF_UP),
    "one_decimal_half_up": ("0.1", ROUND_HALF_UP),
    "two_decimals_half_up": ("0.01", ROUND_HALF_UP),
    "whole_ceiling": ("1", ROUND_CEILING),
    "whole_floor": ("1", ROUND_FLOOR),
}


def decimal(value):
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            raise ValueError
        return result
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("Use a finite numeric value.") from None


def default_rule():
    return {
        "schema_version": 1,
        "final_maximum": "50",
        "rounding": "whole_half_up",
        "assessments": {key: "25" for key in KEYS},
        "components": [
            {
                "id": "assignments",
                "kind": "group",
                "assessment_keys": list(KEYS[:3]),
                "weight_percent": "50",
                "aggregation": "mean_normalised",
            },
            {
                "id": "tests",
                "kind": "group",
                "assessment_keys": list(KEYS[3:]),
                "weight_percent": "50",
                "aggregation": "mean_normalised",
            },
        ],
    }


def validate_rule(definition):
    try:
        if definition["schema_version"] != 1 or definition["rounding"] not in ROUNDING:
            raise ValueError("Unsupported scoring rule or rounding.")
        if not 0 < decimal(definition["final_maximum"]) <= 1_000_000:
            raise ValueError("Final maximum must be positive and at most 1,000,000.")
        if not set(KEYS) <= set(definition["assessments"]) or (set(definition["assessments"]) - set(ALL_KEYS)):
            raise ValueError("Configure maxima for A1–A3 and T1–T3.")
        if any(not 0 < decimal(v) <= 1_000_000 for v in definition["assessments"].values()):
            raise ValueError("Every assessment maximum must be positive and at most 1,000,000.")
        used, ids, weight = set(), set(), Decimal(0)
        for component in definition["components"]:
            keys = component["assessment_keys"]
            w = decimal(component["weight_percent"])
            if (
                not 0 <= w <= 100
                or not keys
                or set(keys) - set(ALL_KEYS)
                or len(keys) != len(set(keys))
            ):
                raise ValueError("Invalid component keys or weight.")
            if component["id"] in ids:
                raise ValueError("Component names must be unique.")
            ids.add(component["id"])
            if w and used.intersection(keys):
                raise ValueError("An assessment cannot contribute twice.")
            if w:
                used.update(keys)
            aggregation = component["aggregation"]
            if aggregation not in ("individual", "mean_normalised", "sum_ratio", "best_n"):
                raise ValueError("Unknown aggregation method.")
            if aggregation == "individual" and len(keys) != 1:
                raise ValueError("An individual component needs one assessment.")
            if aggregation == "best_n" and (
                type(component.get("best_n")) is not int
                or not 1 <= component["best_n"] <= len(keys)
            ):
                raise ValueError("Best N must be within the component's assessment count.")
            weight += w
        if weight != 100:
            raise ValueError("Contribution percentages must total exactly 100.")
    except (KeyError, TypeError, ValueError) as error:
        return [{"message": str(error)}]
    return []


def calculate_score(definition, marks):
    errors = validate_rule(definition)
    if errors:
        raise ValueError(errors[0]["message"])
    contributions, pending = {}, []
    final = Decimal(0)
    for component in definition["components"]:
        weight = decimal(component["weight_percent"])
        if not weight:
            continue
        values, maxima = [], []
        missing = []
        for key in component["assessment_keys"]:
            mark = marks.get(key, {"status": "missing"})
            maximum = decimal(definition["assessments"][key])
            if mark["status"] == "missing":
                missing.append(key)
                continue
            if mark["status"] not in ("scored", "absent"):
                raise ValueError("Unknown mark status.")
            value = Decimal(0) if mark["status"] == "absent" else decimal(mark["value"])
            if not 0 <= value <= maximum:
                raise ValueError(f"{key} is outside its configured maximum.")
            values.append(value)
            maxima.append(maximum)
        if missing:
            pending.extend(missing)
            continue
        ratios = [v / m for v, m in zip(values, maxima, strict=True)]
        method = component["aggregation"]
        if method == "sum_ratio":
            ratio = sum(values) / sum(maxima)
        elif method == "best_n":
            chosen = sorted(ratios, reverse=True)[: component["best_n"]]
            ratio = sum(chosen) / len(chosen)
        else:
            ratio = sum(ratios) / len(ratios)
        contribution = ratio * weight / 100 * decimal(definition["final_maximum"])
        contributions[component["id"]] = contribution
        final += contribution
    quantum, mode = ROUNDING[definition["rounding"]]
    return {
        "status": "pending" if pending else "complete",
        "pending_keys": pending,
        "contributions": contributions,
        "unrounded": None if pending else final,
        "rounded": None if pending else final.quantize(Decimal(quantum), rounding=mode),
    }


def build_dynamic_rule(
    *,
    final_maximum="50",
    rounding="whole_half_up",
    test_count=3,
    each_test_marks="25",
    test_weight="50",
    test_method="mean_normalised",
    test_best_n=2,
    assignment_count=3,
    each_assignment_marks="25",
    assignment_weight="50",
    assignment_method="mean_normalised",
    assignment_best_n=2,
    activity_count=0,
    each_activity_marks="10",
    activity_weight="0",
    activity_method="mean_normalised",
    other_enabled=False,
    other_label="Quiz / Other",
    other_marks="10",
    other_weight="0",
    custom_maxima=None,
):
    """Build a validated RegisterMarkingRule definition from dynamic counts and per-item marks."""
    test_count = max(0, min(3, int(test_count)))
    assignment_count = max(0, min(3, int(assignment_count)))
    activity_count = max(0, min(3, int(activity_count)))
    other_enabled = bool(other_enabled) and decimal(other_weight or 0) > 0

    assessments = {k: "25" for k in KEYS}
    for i in range(1, 4):
        assessments[f"T{i}"] = str(each_test_marks or "25")
        assessments[f"A{i}"] = str(each_assignment_marks or "25")
    if activity_count > 0:
        for i in range(1, activity_count + 1):
            assessments[f"C{i}"] = str(each_activity_marks or "10")
    if other_enabled:
        assessments["O1"] = str(other_marks or "10")

    if custom_maxima:
        for k, v in custom_maxima.items():
            if k in assessments and v is not None and str(v).strip():
                assessments[k] = str(v)

    components = []
    if assignment_count > 0 and decimal(assignment_weight or 0) > 0:
        a_keys = [f"A{i}" for i in range(1, assignment_count + 1)]
        a_method = assignment_method if len(a_keys) > 1 or assignment_method != "best_n" else "mean_normalised"
        a_best = min(int(assignment_best_n or 1), len(a_keys))
        components.append(
            {
                "id": "assignments",
                "kind": "group",
                "assessment_keys": a_keys,
                "weight_percent": str(assignment_weight),
                "aggregation": a_method,
                "best_n": a_best,
            }
        )

    if activity_count > 0 and decimal(activity_weight or 0) > 0:
        c_keys = [f"C{i}" for i in range(1, activity_count + 1)]
        c_method = activity_method if len(c_keys) > 1 else "individual"
        components.append(
            {
                "id": "activity",
                "kind": "individual" if len(c_keys) == 1 else "group",
                "assessment_keys": c_keys,
                "weight_percent": str(activity_weight),
                "aggregation": c_method,
            }
        )

    if other_enabled and decimal(other_weight or 0) > 0:
        components.append(
            {
                "id": "other",
                "kind": "individual",
                "label": (other_label or "Other").strip()[:30],
                "assessment_keys": ["O1"],
                "weight_percent": str(other_weight),
                "aggregation": "individual",
            }
        )

    if test_count > 0 and decimal(test_weight or 0) > 0:
        t_keys = [f"T{i}" for i in range(1, test_count + 1)]
        t_method = test_method if len(t_keys) > 1 or test_method != "best_n" else "mean_normalised"
        t_best = min(int(test_best_n or 1), len(t_keys))
        components.append(
            {
                "id": "tests",
                "kind": "group",
                "assessment_keys": t_keys,
                "weight_percent": str(test_weight),
                "aggregation": t_method,
                "best_n": t_best,
            }
        )

    return {
        "schema_version": 1,
        "final_maximum": str(final_maximum),
        "rounding": rounding,
        "assessments": assessments,
        "components": components,
        "dynamic_config": {
            "test_count": test_count,
            "each_test_marks": str(each_test_marks),
            "assignment_count": assignment_count,
            "each_assignment_marks": str(each_assignment_marks),
            "activity_count": activity_count,
            "each_activity_marks": str(each_activity_marks),
            "activity_weight": str(activity_weight),
            "other_enabled": other_enabled,
            "other_label": (other_label or "Quiz / Other").strip()[:30],
            "other_marks": str(other_marks),
            "other_weight": str(other_weight),
        },
    }


def active_assessment_keys(definition):
    """Return ordered list of assessment keys active in the register's marking rule."""
    seen = set()
    ordered = []
    for comp in definition.get("components", []):
        if decimal(comp.get("weight_percent", 0)) <= 0:
            continue
        for k in comp.get("assessment_keys", []):
            if k not in seen:
                seen.add(k)
                ordered.append(k)
    return ordered or list(KEYS)
