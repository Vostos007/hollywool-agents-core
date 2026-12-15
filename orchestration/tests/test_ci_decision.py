"""Решение для проверок: класс правки, набор, место, причина (таблица случаев)."""
import importlib.util
import json
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parent.parent / "ci_decision.py"


def _load():
    spec = importlib.util.spec_from_file_location("ci_decision_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cd = _load()
CLASSES = {"ordinary": ["docs/", "tools/"], "risky": ["shop/", "pay/"]}


def run(paths=("docs/a.md",), classes=CLASSES, hour=12, wait=0, spend=0.0,
        event="push", light=False):
    return cd.decide(list(paths), classes, hour, wait, spend, event, light)


CASES = [
    # id, kwargs, класс, набор, место
    ("unknown_path", dict(paths=["misc/x.py"], light=True), "risky", "full", "own"),
    ("empty_paths", dict(paths=[], light=True), "risky", "full", "own"),
    ("no_classes_file", dict(classes=None, light=True), "risky", "full", "own"),
    ("mixed", dict(paths=["docs/a.md", "shop/b.php"], light=True), "risky", "full", "own"),
    ("ordinary_light_off", dict(), "ordinary", "full", "own"),
    ("ordinary_light_on", dict(light=True), "ordinary", "light", "own"),
    ("risky_light_on", dict(paths=["pay/x.py"], light=True), "risky", "full", "own"),
    ("2159", dict(light=True, hour=21), "ordinary", "light", "own"),
    ("2200", dict(light=True, hour=22), "ordinary", "full", "own"),
    ("0659", dict(light=True, hour=6), "ordinary", "full", "own"),
    ("0700", dict(light=True, hour=7), "ordinary", "light", "own"),
    ("wait9", dict(wait=9), "ordinary", "full", "own"),
    ("wait10", dict(wait=10), "ordinary", "full", "own"),
    ("wait11", dict(wait=11), "ordinary", "full", "cloud"),
    ("spend1499", dict(wait=11, spend=14.99), "ordinary", "full", "cloud"),
    ("spend1500", dict(wait=11, spend=15.00), "ordinary", "full", "cloud"),
    ("spend1501", dict(wait=11, spend=15.01), "ordinary", "full", "own"),
    ("night_event_day", dict(light=True, event="night"), "ordinary", "full", "own"),
    ("path_prefix_not_substring", dict(paths=["docsx/a.md"], light=True), "risky", "full", "own"),
    ("dotdot_escape", dict(paths=["docs/../shop/a"], light=True), "risky", "full", "own"),
]


@pytest.mark.parametrize("name,kw,cls,suite,place", CASES, ids=[c[0] for c in CASES])
def test_table(name, kw, cls, suite, place):
    out = run(**kw)
    assert (out["class"], out["suite"], out["place"]) == (cls, suite, place)
    assert out["reason"] and "\n" not in out["reason"]


def test_budget_reason():
    assert "бюджет исчерпан" in run(wait=11, spend=15.01)["reason"]
    assert "бюджет исчерпан" not in run(wait=10, spend=15.0)["reason"]


def test_bad_input_fails_closed():
    with pytest.raises(ValueError):
        run(event="weird")
    with pytest.raises(ValueError):
        run(hour=24)


def test_load_classes(tmp_path):
    f = tmp_path / "c.txt"
    f.write_text("# c\nordinary docs/\nrisky shop/\n")
    assert cd.load_classes(f) == {"ordinary": ["docs/"], "risky": ["shop/"]}
    assert cd.load_classes(tmp_path / "missing") is None
    f.write_text("ordinary docs/\nмусор\n")
    assert cd.load_classes(f) is None
    f.write_bytes(b"\xff\xfe\x00")
    assert cd.load_classes(f) is None


def test_load_classes_accepts_exact_file_entry(tmp_path):
    f = tmp_path / "c.txt"
    f.write_text("ordinary docs/\nrisky docs/plans/secret.md\n")
    assert cd.load_classes(f) == {
        "ordinary": ["docs/"], "risky": ["docs/plans/secret.md"],
    }
    out = _cli("--path", "docs/plans/secret.md", "--classes", str(f),
               "--hour", "12", "--wait-min", "0", "--spend", "1",
               "--event", "push", "--light")
    assert json.loads(out.stdout)["class"] == "risky"


def _cli(*args):
    p = subprocess.run([sys.executable, str(MODULE), *args], capture_output=True, text=True)
    return p


def test_cli_json(tmp_path):
    f = tmp_path / "c.txt"
    f.write_text("ordinary docs/\n")
    p = _cli("--path", "docs/a.md", "--classes", str(f), "--hour", "12",
             "--wait-min", "0", "--spend", "1", "--event", "push", "--light")
    assert p.returncode == 0
    d = json.loads(p.stdout)
    assert set(d) == {"class", "suite", "place", "reason"}
    assert (d["class"], d["suite"]) == ("ordinary", "light")


def test_cli_bad_input_fails_closed():
    p = _cli("--hour", "abc")
    assert p.returncode == 0
    d = json.loads(p.stdout)
    assert (d["class"], d["suite"]) == ("risky", "full")


@pytest.mark.parametrize("event", ["push", "deploy"])
def test_inner_dotdot_is_risky(event):
    out = run(paths=["pay/../docs/a"], light=True, event=event)
    assert (out["class"], out["suite"]) == ("risky", "full")
    out = run(paths=["docs/./../docs/a"], light=True, event=event)
    assert (out["class"], out["suite"]) == ("risky", "full")


def test_backslash_in_folder_list_invalidates_all(tmp_path):
    classes = {"ordinary": ["src/"], "risky": ["src\\pay"]}
    out = run(paths=["src/pay/a"], classes=classes, light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")
    out = run(paths=["src/other"], classes=classes, light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")
    f = tmp_path / "c.txt"
    f.write_text("ordinary src/\nrisky src\\pay\n")
    assert cd.load_classes(f) is None


def test_backslash_in_changed_path_is_risky():
    out = run(paths=["docs\\a.md"], light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


@pytest.mark.parametrize("p", [
    "./docs/a", "docs//a", "docs/./a", "docs/a/./b", "docs/a ", " docs/a",
    "docs/a/", "/docs/a", "docs\\a", "docs/../docs/a",
])
def test_noncanonical_changed_path_is_risky(p):
    out = run(paths=[p], light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


@pytest.mark.parametrize("f", [
    "/pay/", "pay/../shop/", "shop/.", "shop//", " shop/", "shop/ ", "shop\\pay",
])
def test_bad_folder_entry_invalidates_whole_list(f):
    classes = {"ordinary": ["docs/"], "risky": [f]}
    out = run(paths=["docs/a.md"], classes=classes, light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")
    out = run(paths=["shop/b.php"], classes=classes, light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


@pytest.mark.parametrize("line", [
    "risky /pay/", "risky shop/../pay/", "risky shop/.", "risky shop//",
    "risky shop\\pay", "fancy docs/", "ordinary docs/ extra",
])
def test_load_classes_bad_line_rejects_whole_file(tmp_path, line):
    f = tmp_path / "c.txt"
    f.write_text("ordinary docs/\n" + line + "\n")
    assert cd.load_classes(f) is None


@pytest.mark.parametrize("val", ["false", "true", 1, "", "yes"])
def test_light_only_for_strict_true(val):
    out = cd.decide(["docs/a.md"], CLASSES, 12, 0, 0.0, "push", val)
    assert (out["class"], out["suite"]) == ("ordinary", "full")
    out = cd.decide(["docs/a.md"], CLASSES, 12, 0, 0.0, "push", True)
    assert out["suite"] == "light"


# Каноничность пути: невидимые знаки, край сегмента, форма NFC.


def test_review_examples_invisible_and_trailing_dot_are_risky():
    for p in ("docs/a\npay/x", "docs/\u200bpay/x", "docs/a."):
        out = run(paths=[p], light=True)
        assert (out["class"], out["suite"]) == ("risky", "full"), p


UNICODE_BAD = [
    ("Cc", "\x01"),
    ("Cf", "\u200b"),
    ("Cs", "\ud800"),
    ("Co", "\ue000"),
    ("Cn", "\u0378"),
    ("Zs", "\u00a0"),
    ("Zl", "\u2028"),
    ("Zp", "\u2029"),
]


@pytest.mark.parametrize("cat,ch", UNICODE_BAD, ids=[c[0] for c in UNICODE_BAD])
def test_rare_unicode_category_in_path_is_risky(cat, ch):
    assert unicodedata.category(ch) == cat
    out = run(paths=["docs/a" + ch + "b"], light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


@pytest.mark.parametrize("cat,ch", UNICODE_BAD, ids=[c[0] for c in UNICODE_BAD])
def test_rare_unicode_category_in_folder_invalidates_whole_list(cat, ch):
    classes = {"ordinary": ["docs/"], "risky": ["pay" + ch + "/"]}
    for p in ("docs/a.md", "pay/x.py"):
        out = run(paths=[p], classes=classes, light=True)
        assert (out["class"], out["suite"]) == ("risky", "full"), (cat, p)


def test_segment_edges_rejected():
    for p in ("docs/ a", "docs/a./b", "docs/a. "):
        out = run(paths=[p], light=True)
        assert (out["class"], out["suite"]) == ("risky", "full"), p


def test_plain_space_inside_name_is_ordinary():
    out = run(paths=["docs/a b.md"], light=True)
    assert (out["class"], out["suite"]) == ("ordinary", "light")


def test_not_nfc_path_is_risky():
    out = run(paths=["docs/cafe\u0301.md"], light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


def test_not_nfc_folder_invalidates_whole_list():
    classes = {"ordinary": ["docs/"], "risky": ["docs/cafe\u0301/"]}
    out = run(paths=["docs/a.md"], classes=classes, light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


def test_folder_segment_ending_with_dot_invalidates_whole_list():
    classes = {"ordinary": ["docs/"], "risky": ["docs./"]}
    out = run(paths=["docs/a.md"], classes=classes, light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


# Словарь правил: только известные ключи, значения только список или кортеж строк.


def test_classes_wrong_value_type_invalidates_whole_list():
    for classes in (
        {"ordinary": ["docs/"], "risky": "pay"},
        {"ordinary": ["docs/"], "risky": "docs/pay"},
        {"ordinary": "docs/", "risky": ["pay/"]},
        {"ordinary": ["docs/"], "risky": [("pay",)]},
        {"ordinary": ["docs/", None], "risky": ["pay/"]},
    ):
        for p in ("docs/a.md", "docs/pay/a.py", "pay/a.py"):
            out = run(paths=[p], classes=classes, light=True)
            assert (out["class"], out["suite"]) == ("risky", "full"), (classes, p)


def test_classes_keys_must_be_exactly_ordinary_and_risky():
    for classes in (
        {"ordinary": ["docs/"], "riski": ["pay/"]},
        {"ordinary": ["docs/"]},
        {"risky": ["pay/"]},
        {"ordinary": ["docs/"], "risky": [], "extra": ["x/"]},
    ):
        for p in ("docs/a.md", "pay/a.py"):
            out = run(paths=[p], classes=classes, light=True)
            assert (out["class"], out["suite"]) == ("risky", "full"), (classes, p)


def test_classes_tuple_values_accepted():
    classes = {"ordinary": ("docs/",), "risky": ("pay/",)}
    out = run(paths=["docs/a.md"], classes=classes, light=True)
    assert (out["class"], out["suite"]) == ("ordinary", "light")
    out = run(paths=["pay/a.py"], classes=classes, light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


# Совпадение папок: регистр, двойники, границы, перекрытия.


def test_folder_match_is_case_sensitive():
    out = run(paths=["Docs/a.md"], light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")
    classes = {"ordinary": ["Docs/"], "risky": ["pay/"]}
    out = run(paths=["docs/a.md"], classes=classes, light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


def test_unicode_lookalike_of_latin_letter_is_risky():
    out = run(paths=["d\u043ecs/a.md"], light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")
    classes = {"ordinary": ["d\u043ecs/"], "risky": ["pay/"]}
    out = run(paths=["docs/a.md"], classes=classes, light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


def test_path_equal_to_folder_name_is_risky():
    out = run(paths=["docs"], light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")
    out = run(paths=["shop"], light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


# Точная запись без слэша: покрывает сам путь (файл или папку) и содержимое;
# запись со слэшем — только содержимое. Приоритет прежний: risky побеждает.


def test_exact_file_entry_beats_ordinary_folder():
    classes = {"ordinary": ["docs/"], "risky": ["docs/plans/secret.md"]}
    out = run(paths=["docs/plans/secret.md"], classes=classes, light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


def test_exact_file_entry_leaves_siblings_ordinary():
    classes = {"ordinary": ["docs/"], "risky": ["docs/plans/secret.md"]}
    for p in ("docs/plans/open.md", "docs/plans/2026-01-01-open.md"):
        out = run(paths=[p], classes=classes, light=True)
        assert (out["class"], out["suite"]) == ("ordinary", "light"), p


def test_slashless_folder_entry_covers_itself_and_contents():
    classes = {"ordinary": [], "risky": ["pay"]}
    for p in ("pay", "pay/x.py"):
        out = run(paths=[p], classes=classes, light=True)
        assert (out["class"], out["suite"]) == ("risky", "full"), p


def test_slashless_entry_in_ordinary_list_is_ordinary():
    classes = {"ordinary": ["docs/plans/open.md"], "risky": ["shop/"]}
    out = run(paths=["docs/plans/open.md"], classes=classes, light=True)
    assert (out["class"], out["suite"]) == ("ordinary", "light")


def test_overlap_risky_inside_ordinary_wins():
    classes = {"ordinary": ["docs/"], "risky": ["docs/pay/"]}
    out = run(paths=["docs/pay/x.py"], classes=classes, light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


def test_overlap_ordinary_inside_risky_not_softening():
    classes = {"ordinary": ["docs/pay/"], "risky": ["docs/"]}
    out = run(paths=["docs/pay/x.py"], classes=classes, light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


# Список путей: длина, переименование, удаление, пустота.


def test_long_list_with_one_risky_at_the_end():
    paths = ["docs/f%d.md" % i for i in range(4999)] + ["pay/x.py"]
    out = run(paths=paths, light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


def test_rename_decision_uses_both_paths():
    out = run(paths=["shop/old.php", "docs/new.php"], light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")
    out = run(paths=["pay/old.py", "docs/new.md"], light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


def test_deletion_from_risky_folder_is_full():
    out = run(paths=["shop/gone.php"], light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")


def test_empty_or_missing_paths_full():
    out = run(paths=[], light=True)
    assert (out["class"], out["suite"]) == ("risky", "full")
    out = cd.decide(None, CLASSES, 12, 0, 0.0, "push", True)
    assert (out["class"], out["suite"]) == ("risky", "full")
