"""Бриф ревьюера: порог и метка строгого пути (review_brief, задача TruthSource #186).

Только внешнее поведение: временный git-репозиторий с двумя коммитами → вызов
`hw_run.main(["review-brief", ...])` → код возврата и вывод (текст или JSON).
Настоящих агентов, сети и GitHub нет; SHA и файлы — песочница tmp_path, значения
в примерах вымышленные. Порог и правила строгого пути берутся из config/ этого
чекоута (один источник — то, что и проверяем).
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import hw_review  # noqa: E402  — тот же модуль, что у шлюза: второй регулярок не заводим
import hw_run  # noqa: E402
import hw_verdict  # noqa: E402
import review_brief  # noqa: E402

# Ровно такой placeholder стоит в config/review-threshold.md в примере ответа.
PLACEHOLDER_SHA = "0" * 64
GIT_ID = ["-c", "user.name=Проверка", "-c", "user.email=proverka@example.invalid"]


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *GIT_ID, *args],
                          check=True, capture_output=True, text=True, timeout=60)
    return proc.stdout.strip()


@pytest.fixture
def sandbox(tmp_path) -> tuple[Path, str]:
    """Песочница: коммит базы docs/readme.md, кандидаты добавляются поверх него."""
    repo = tmp_path / "sandbox"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "docs").mkdir()
    (repo / "docs" / "readme.md").write_text("введение проекта\n", encoding="utf-8")
    git(repo, "add", "docs/readme.md")
    git(repo, "commit", "-q", "-m", "база")
    return repo, git(repo, "rev-parse", "HEAD")


def candidate(repo: Path, rel_path: str, text: str) -> str:
    path = repo / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    git(repo, "add", rel_path)
    git(repo, "commit", "-q", "-m", f"кандидат: {rel_path}")
    return git(repo, "rev-parse", "HEAD")


def run_brief(sandbox, sha: str, *extra: str) -> int:
    repo, base = sandbox
    return hw_run.main(["review-brief", "--workdir", str(repo), "--base", base, "--sha", sha, *extra])


def test_normal_path_brief_has_threshold_and_format(sandbox, capsys):
    sha = candidate(sandbox[0], "docs/readme.md", "введение проекта, второй абзац\n")
    rc = run_brief(sandbox, sha)
    out = capsys.readouterr().out
    assert rc == 0
    assert "Путь: обычный" in out
    # порог: возврат только за блокирующую находку со сценарием поломки
    assert "блокирующая находка" in out
    assert "сценарий поломки" in out
    # формат ответа, который разбирает hw_verdict
    assert "ВЕРДИКТ:" in out
    assert "SHA:" in out
    assert "любой серьёзности" not in out


def test_strict_by_path_glob(sandbox, capsys):
    sha = candidate(sandbox[0], "app/payments/charge.py", "price = 10\n")
    rc = run_brief(sandbox, sha)
    out = capsys.readouterr().out
    assert rc == 0
    assert "Путь: строгий" in out
    assert "app/payments/charge.py → **/payment*/**" in out


def test_strict_by_file_name_word(sandbox, capsys):
    sha = candidate(sandbox[0], "core/my_secret_key.py", "value = 'demo'\n")
    rc = run_brief(sandbox, sha)
    out = capsys.readouterr().out
    assert rc == 0
    assert "Путь: строгий" in out
    assert "my_secret_key.py" in out


@pytest.mark.parametrize("rel_path, level", [
    ("shop/product.py", "обычный"),       # «prod» — целое слово, не подстрока
    ("docs/AUTHORS.md", "обычный"),       # «auth» не ловит author
    ("ops/prod_check.py", "строгий"),
    ("api/payments_hook.py", "строгий"),
    ("lib/oauth-client.ts", "строгий"),
    ("src/AuthService.ts", "строгий"),    # camelCase (находка проверки безопасности)
    ("api/APIToken.ts", "строгий"),       # граница после аббревиатуры: API|Token (#639)
    ("src/checkAUTHz.ts", "строгий"),     # прежнее деление сохраняется: check, authz (ревью #841)
    ("src/getTOKENs.ts", "строгий"),      # get, tokens — не toke, ns (ревью #841)
    ("core/HTTPSAuth.ts", "строгий"),     # HTTPS|Auth → auth тем же правилом
    ("core/tokenCache.py", "строгий"),
    ("api/authz/rules.py", "строгий"),
    ("etc/passwd_sync.sh", "строгий"),
    ("shop/product_list.tsx", "обычный"),
    ("shop/productlist.tsx", "обычный"),  # строчная склейка: слова «prod» в ней нет (#639)
    ("shop/ProductList.tsx", "обычный"),   # магазинные компоненты — не прод
    ("shop/ProductCard.vue", "обычный"),
    ("docs/AuthorCard.md", "обычный"),
    ("ops/productionDeploy.sh", "строгий"),  # production — не ложный друг
    ("api/Authorization.ts", "строгий"),
    ("lib/SandBox.ts", "строгий"),        # camelCase внутри слова правил: сырое слово тоже
    ("lib/PassWord.py", "строгий"),
    ("lib/PayMent.go", "строгий"),
])
def test_path_words_are_whole_words(sandbox, capsys, rel_path, level):
    sha = candidate(sandbox[0], rel_path, "x = 1\n")
    rc = run_brief(sandbox, sha, "--json")
    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert data["level"] == level, data["reasons"]


def test_strict_by_path_word_case_insensitive(sandbox, capsys):
    sha = candidate(sandbox[0], "core/Token_Cache.py", "cache = {}\n")
    rc = run_brief(sandbox, sha, "--json")
    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert data["level"] == "строгий"
    assert "слово token" in data["reasons"][0]


def test_json_output_shape(sandbox, capsys):
    sha = candidate(sandbox[0], "app/payments/charge.py", "price = 10\n")
    rc = run_brief(sandbox, sha, "--json")
    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert data["level"] == "строгий"
    assert data["paths"] == ["app/payments/charge.py"]
    assert data["reasons"] == ["app/payments/charge.py → **/payment*/**"]
    assert "Путь: строгий" in data["brief"]
    assert "git diff" in data["brief"]


def test_coordinator_may_raise_level(sandbox, capsys):
    sha = candidate(sandbox[0], "docs/readme.md", "введение проекта, второй абзац\n")
    rc = run_brief(sandbox, sha, "--level", "strict")
    out = capsys.readouterr().out
    assert rc == 0
    assert "Путь: строгий" in out
    assert "поднято координатором" in out


def test_demote_strict_denied(sandbox, capsys):
    sha = candidate(sandbox[0], "app/payments/charge.py", "price = 10\n")
    rc = run_brief(sandbox, sha, "--level", "normal")
    out = capsys.readouterr().out
    assert rc == 3
    assert "понизить строгий путь нельзя" in out
    assert "Путь:" not in out  # брифа нет


def test_unknown_sha_refused(sandbox, capsys):
    rc = run_brief(sandbox, "0" * 40)
    out = capsys.readouterr().out
    assert rc == 2
    assert "Путь:" not in out  # без брифа: молча «обычный» нельзя
    assert "git" in out


def test_workdir_without_git_refused(tmp_path, capsys):
    plain = tmp_path / "plain"
    plain.mkdir()
    rc = hw_run.main(["review-brief", "--workdir", str(plain), "--base", "main", "--sha", "0" * 40])
    out = capsys.readouterr().out
    assert rc == 2
    assert "Путь:" not in out


def test_reasons_capped_at_ten(sandbox, capsys):
    repo, _ = sandbox
    for i in range(12):
        candidate(repo, f"app/payments/charge_{i}.py", f"price = {i}\n")
    head = git(repo, "rev-parse", "HEAD")
    rc = run_brief(sandbox, head, "--json")
    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert data["level"] == "строгий"
    assert len(data["reasons"]) == 10


def test_brief_example_parses_as_accepted(sandbox, capsys):
    sha = candidate(sandbox[0], "docs/readme.md", "введение проекта, второй абзац\n")
    assert run_brief(sandbox, sha, "--json") == 0
    brief = json.loads(capsys.readouterr().out)["brief"]
    lines = brief.split("Пример ответа целиком", 1)[1].splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("ВЕРДИКТ:"))
    example = "\n".join(lines[start:]).split("Кандидат:", 1)[0].replace(PLACEHOLDER_SHA, sha).strip()
    parsed = hw_verdict.parse_verdict(example, sha)
    assert parsed["verdict"] == hw_verdict.ACCEPTED_WITH_NOTES
    assert parsed["blocking"] == []
    assert len(parsed["notes"]) == 1


def test_brief_has_no_wrapper_flag_tokens(sandbox, capsys):
    """Бриф доходит до ревьюера одним argv-элементом (stdin или --prompt-file), поэтому «-x»
    внутри текста опцией не разбирается (systemic-1215): опасен только бриф, начинающийся
    с токена вида «-x». Пример команды в пороге не должен так начинаться:
    leading_flag_token(brief) is None на обоих путях (#651)."""
    for rel_path in ("docs/readme.md", "app/payments/charge.py"):  # обычный и строгий
        sha = candidate(sandbox[0], rel_path, "x = 1\n")
        assert run_brief(sandbox, sha, "--json") == 0
        brief = json.loads(capsys.readouterr().out)["brief"]
        assert hw_review.leading_flag_token(brief) is None, f"{rel_path}: {brief}"


def test_rename_of_strict_file_keeps_strict(sandbox, capsys):
    """Перенос строгого файла под обычное имя не снимает строгость: старый путь в diff
    тоже (находка Codex: --name-only при diff.renames показывал только новый путь)."""
    repo, _ = sandbox
    body = "".join(f"line {i}\n" for i in range(40))
    base = candidate(repo, "billing/charge.py", body)
    (repo / "core").mkdir()
    git(repo, "mv", "billing/charge.py", "core/charge.py")
    git(repo, "config", "diff.renames", "true")  # как у людей: rename-детекция включена
    git(repo, "commit", "-q", "-m", "перенос")
    sha = git(repo, "rev-parse", "HEAD")
    rc = hw_run.main(["review-brief", "--workdir", str(repo), "--base", base, "--sha", sha,
                      "--level", "normal", "--json"])
    out = capsys.readouterr().out
    assert rc == 3, out


def test_prod_ops_guard_is_strict(sandbox, capsys):
    sha = candidate(sandbox[0], "orchestration/hw_ops.py", "x = 1\n")
    rc = run_brief(sandbox, sha, "--json")
    data = json.loads(capsys.readouterr().out)
    assert rc == 0 and data["level"] == "строгий", data


@pytest.mark.parametrize("path", ["config/strict-paths.yaml", "config/review-threshold.md",
                                  "tools/hw-run/review_brief.py", "tools/hw-run/hw_verdict.py",
                                  "tools/hw-run/notes_pass.py", "tools/hw_review.py",
                                  "tools/hw_merge.py"])
def test_review_machinery_is_strict(path):
    """Порог, метка пути, разбор ответа и шлюз слияния — строгий путь: их ослабление снимает
    проверку со всех правок, и разбор долга (Haiku) не должен их трогать."""
    level, reasons = review_brief.classify([path], review_brief.load_rules())
    assert level == "строгий", reasons


def test_main_reviewer_gets_the_same_threshold():
    """hw-review пишет порог сам: правило «случится в нашей работе» и строгие темы не теряются ни там, ни тут."""
    brief = review_brief.load_threshold()
    for prompt in (hw_review.VERDICT_DEMAND, hw_review.CLAUDE_DEMAND):
        text = " ".join(prompt.format(head="0" * 40).split())
        assert "случится в нашей обычной работе" in text and "кто и при каком обычном действии" in text
        for topic in ("безопасность", "недоверенного источника", "деньги", "заказы", "остатки", "доступы", "секреты", "данные клиентов",
                      "прод", "обращения человека", "само ревью и слияние"):
            assert topic in text and topic in " ".join(brief.split())
