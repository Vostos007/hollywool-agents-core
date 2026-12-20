"""rules.py: каждая ось из модуля имеет порог и три текста (наряд п.5)."""
from orchestration.jev import rules


def test_every_axis_from_module_has_threshold_and_three_texts():
    axes = rules.AXES
    thresholds = rules.THRESHOLD
    assert axes, "в rules.py нет осей"
    assert set(axes) == set(thresholds), (
        f"оси без порога: {set(axes) - set(thresholds)}; "
        f"пороги без оси: {set(thresholds) - set(axes)}"
    )
    for axis, spec in axes.items():
        assert 0.0 < thresholds[axis] <= 1.0, f"{axis}: порог вне (0, 1]"
        for key in ("instructions", "true_when", "false_when"):
            value = spec.get(key, "")
            assert isinstance(value, str) and value.strip(), f"{axis}: пустой текст {key}"


def test_questions_one_noul_per_axis():
    questions = rules.questions()
    assert set(questions) == set(rules.AXES)
    for axis, question in questions.items():
        assert question["type"] == "noul"
        spec = rules.AXES[axis]
        assert question["instructions"] == spec["instructions"]
        assert question["true_when"] == spec["true_when"]
        assert question["false_when"] == spec["false_when"]
