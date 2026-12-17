"""Генератор целей инструкций из CANON + adapters (PLAN.md G.17-G.20). Репозиторий канона.

Живёт в hollywool-agents (install/), НЕ в token_contour: связь со счётчиком - только файл
.contour-instructions.json (пишет install/sync, читает token_contour в threads.instructions_hash).
Корни: root - чекаут репозитория (CANON.md, adapters/), home - домашний каталог пользователя
(цели харнессов). Корень адресуется только AGENTS_HOME (контракт README), литералов
абсолютных путей нет. Только обычные файлы (симлинк-цель - отказ), только обнаруженные
харнессы, маркер владения в заголовке, атомарная запись (tmp + fsync + os.replace),
хэш = CANON + adapter + версия генератора + целевая конфигурация, отказ без маркера/при
ручной правке, первая установка - только --adopt с бэкапом рядом. Лимиты: Codex <= 32 KiB,
Antigravity <= 12 000 символов, Grok <= 10 000 (конфликт README/user-guide - консервативный
отказ). Grok-экстры: нейтрализация rules/, отключение compat-каналов ~/.claude и ~/.cursor
(user-guide: default on), golden - по полному фактическому набору.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

GENERATOR_VERSION = "hollywool-agents-instructions-1"
MARKER_KEY = "contour:own"
STATE_FILE = ".contour-state.json"
INTERCHANGE_FILE = ".contour-instructions.json"
OPENCODE_AGENTS = ".config/opencode/AGENTS.md"
OPENCODE_NATIVE_DETAIL = "симлинк TruthSource проверен на диске; загрузка OpenCode v1/v2 не проверена"


def agents_root() -> Path:
    return Path(os.environ.get("AGENTS_HOME", str(Path.home() / ".agents")))


class InstructionsError(RuntimeError):
    pass


@dataclass(frozen=True)
class Row:
    harness: str
    home: str
    kind: str            # composite | at_includes | json_instructions | none | phased
    target: str
    limit: tuple[str, int] | None
    loader: str
    verified: bool = True
    note: str = ""
    project: str = ""                 # проектная ячейка G.18 (человекочитаемо)
    project_loader: str = ""          # структурное поле: загрузчик проектной стороны (Фаза A, Sol-P1)
    project_target: str = ""          # структурное поле: путь проектной цели (Фаза A, Sol-P1)
    detect_glob: str | None = None
    phase: str = "A"                  # Фаза A: полная механика; B: detect + «вне контроля» (круг 5)


def codex_root(home: Path) -> Path:
    """Sol-P1 (CODEX_HOME): один resolver корня Codex для detect и target."""
    return Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME") else home / ".codex"


MATRIX: tuple[Row, ...] = (
    Row("claude", ".claude", "at_includes", ".claude/CLAUDE.md", None,
        "@path; фактическая загрузка проверяется /context, не только хэш",
        note="первая установка = --adopt (живой файл без маркера, L3); phase A",
        project="CLAUDE.md = @AGENTS.md + @.agents/adapters/claude.md (генерируется, только при наличии AGENTS.md)",
        project_loader="at_includes", project_target="CLAUDE.md"),
    Row("codex", ".codex", "composite", ".codex/AGENTS.md", ("bytes", 32768),
        "нет include; цепочка root->cwd", note="AGENTS.override.md вне контура; > 32 KiB -> sync отказает; phase A",
        project="AGENTS.md нативно; проектной delta нет (не генерируется никогда)",
        project_loader="native", project_target="AGENTS.md"),
    Row("opencode", ".config/opencode", "json_instructions", ".config/opencode/opencode.json", None,
        "массив instructions; @file не раскрывается", verified=False,
        note="в TruthSource — существующий нативный AGENTS.md; legacy JSON-канал — только probe до verified; phase A",
        project="AGENTS.md нативно; подтверждение механизма - probe/rollback, затем verified",
        project_loader="native", project_target="AGENTS.md"),
    Row("gemini", ".gemini", "phased", "", None,
        "@file; проектный AGENTS.md через context.fileName",
        note="Фаза B: глобального канона нет (гарантия сужена); GEMINI_CLI.md только delta; не делить файл с Antigravity",
        project="AGENTS.md через context.fileName; GEMINI_CLI.md только delta (ручной шаг, G.20)",
        project_loader="context.fileName", project_target="AGENTS.md", phase="B"),
    Row("antigravity", ".gemini", "composite", ".gemini/GEMINI.md", ("chars", 12000),
        "@filename",
        note="Фаза A: лимит 12 000 символов; живую загрузку нужно проверить отдельно",
        project="workspace-правило Always On со ссылкой на AGENTS.md (руками в IDE)",
        project_loader="ide-workspace-rule", project_target=".gemini/rules",
        detect_glob=".gemini/antigravity*"),
    Row("zcode", ".zcode", "composite", ".zcode/AGENTS.md", None, "нет",
        note="проектной delta нет; phase A",
        project="AGENTS.md нативно (не генерируется)",
        project_loader="native", project_target="AGENTS.md"),
    Row("hermes", ".hermes", "phased", "", None, "нет",
        note="Фаза B: SOUL.md только persona; .hermes.md не создавать (затенит)",
        project="AGENTS.md нативно (не генерируется)",
        project_loader="native", project_target="AGENTS.md", phase="B"),
    Row("grok", ".grok", "phased", ".grok/AGENTS.md", ("chars", 10000),
        "имена скана + $GROK_HOME/rules всегда + compat-каналы (user-guide)",
        note="Фаза B: полная механика (compat-отключение, нейтрализация rules/, golden по полному набору) - "
             "после живой проверки загрузчика; до того - detect + отчёт «вне контроля»",
        project="AGENTS.md нативно; .grok/rules только delta",
        project_loader="native+rules-dirs", project_target="AGENTS.md", phase="B"),
    Row("cursor", ".cursor", "phased", ".cursor/rules/contour.mdc", None,
        "@file в MDC",
        note="Фаза B: Team/User rules вне контроля; до живого сентинела - detect + отчёт",
        project=".cursor/rules/*.mdc только delta",
        project_loader="mdc", project_target=".cursor/rules", phase="B"),
    Row("copilot", ".copilot", "phased", ".copilot/instructions.md", None,
        "CLI: custom instructions from AGENTS.md and related files (живой факт --help)",
        note="Фаза B: org instructions вне контроля; cloud не видит $HOME; до живого сентинела - detect + отчёт",
        project=".github/copilot-instructions.md только delta",
        project_loader="file", project_target=".github/copilot-instructions.md", phase="B"),
)


def detect(home: Path) -> list[Row]:
    """G.17: только обнаруженные харнессы. Antigravity - по подкаталогам antigravity*;
    Codex - через codex_root (Sol-P1: detect и target смотрят в один каталог)."""
    out = []
    for r in MATRIX:
        if r.harness == "codex":
            if codex_root(home).is_dir():
                out.append(r)
            continue
        if not (home / r.home).is_dir():
            continue
        if r.detect_glob:
            if any(home.glob(r.detect_glob)):
                out.append(r)
        else:
            out.append(r)
    return out


def canon_path(root: Path) -> Path:
    return root / "CANON.md"


def adapter_path(root: Path, harness: str) -> Path:
    return root / "adapters" / f"{harness}.md"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _target_path(row: Row, home: Path) -> Path:
    if row.harness == "codex":
        return codex_root(home) / "AGENTS.md"  # Sol-P1: тот же resolver, что у detect
    return home / row.target


def content_hash(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def effective_hash(canon: bytes, adapter: bytes, target_cfg: str) -> str:
    h = hashlib.sha256()
    h.update(GENERATOR_VERSION.encode())
    h.update(b"\0")
    h.update(content_hash(canon).encode())
    h.update(b"\0")
    h.update(content_hash(adapter).encode())
    h.update(b"\0")
    h.update(target_cfg.encode())
    return h.hexdigest()


def marker_line(canon12: str, hash12: str) -> str:
    return (f"<!-- {MARKER_KEY} canon={canon12} hash={hash12} v={GENERATOR_VERSION} "
            f"сгенерировано contour из CANON@{canon12}, не править -->")


def enforce_limit(row: Row, payload: bytes) -> None:
    if row.limit is None:
        return
    unit, cap = row.limit
    size = len(payload) if unit == "bytes" else len(payload.decode("utf-8"))
    if size > cap:
        raise InstructionsError(
            f"{row.harness}: композит {size} {'байт' if unit == 'bytes' else 'символов'} превышает лимит {cap} "
            f"({unit}); сократи CANON/adapter - тихо резать нельзя")


def target_config(row: Row, root: Path) -> str:
    """Фактическая целевая конфигурация для хэша (P1 круга 4): не константа harness:kind:target,
    а то, что реально грузится: @-строки обёртки / массив instructions / вид+лимит композита."""
    canon_p = canon_path(root)
    adapter_p = adapter_path(root, row.harness)
    parts = [row.harness, row.kind, row.target, str(canon_p)]
    if adapter_p.exists():
        parts.append(str(adapter_p))
    if row.kind == "at_includes":
        lines = [f"@{canon_p}"] + ([f"@{adapter_p}"] if adapter_p.exists() else [])
        parts.append("|".join(lines))
    elif row.kind == "json_instructions":
        entries = [str(canon_p)] + ([str(adapter_p)] if adapter_p.exists() else [])
        parts.append(json.dumps(entries))
    else:
        parts.append(f"limit={row.limit}")
        if row.target.endswith(".mdc"):
            parts.append("frontmatter=alwaysApply")
    return ":".join(parts)


CANON_POINTER_MARK = b"<!-- canon-pointer: rules live in TruthSource -->"


def _uses_truthsource(root: Path) -> bool:
    canon = canon_path(root)
    return canon.is_file() and CANON_POINTER_MARK in canon.read_bytes()


def _opencode_uses_truthsource(row: Row, root: Path) -> bool:
    return row.harness == "opencode" and _uses_truthsource(root)


def compose(row: Row, root: Path) -> tuple[bytes, str]:
    canon_p = canon_path(root)
    if not canon_p.exists():
        raise InstructionsError(f"нет {canon_p}: сначала создай CANON.md в репозитории канона")
    canon = canon_p.read_bytes()
    if CANON_POINTER_MARK in canon:
        raise InstructionsError(f"{canon_p} — указатель на TruthSource, правил в нём нет: инструкции ставит TruthSource (render.py), не install/sync")
    adapter_p = adapter_path(root, row.harness)
    adapter = adapter_p.read_bytes() if adapter_p.exists() else b""
    cfg = target_config(row, root)
    eff = effective_hash(canon, adapter, cfg)
    mark = marker_line(content_hash(canon)[:12], eff[:12])
    canon_text = canon.decode("utf-8").rstrip("\n")
    if row.kind == "at_includes":
        lines = [mark, "", f"@{canon_p}"]
        if adapter:
            lines.append(f"@{adapter_p}")
        return ("\n".join(lines) + "\n").encode("utf-8"), eff
    parts = [mark, "", canon_text]
    if adapter:
        parts += ["", adapter.decode("utf-8").rstrip("\n")]
    body = "\n".join(parts) + "\n"
    if row.target.endswith(".mdc"):
        body = "---\nalwaysApply: true\n---\n" + body
    return body.encode("utf-8"), eff


def _atomic_write(path: Path, payload: bytes, *, mode: int | None = None) -> None:
    """P2 круга 4: уникальный tmp (exclusive create в каталоге цели, не предсказуемое имя),
    отказ на симлинк-цели, fsync файла и каталога, режим 0600 для приватных state-файлов."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise InstructionsError(f"{path}: симлинк; контур пишет только обычные файлы")
    import tempfile
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".contour-tmp-")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    dir_fd = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _backup(path: Path) -> Path:
    """Бэкап с уникальным именем (P2 круга 4): коллизия в ту же секунду получает суффикс."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(f"{path.name}.contour-bak-{stamp}")
    n = 0
    while backup.exists():
        n += 1
        backup = path.with_name(f"{path.name}.contour-bak-{stamp}-{n}")
    shutil.copy2(path, backup)
    return backup


def _empty_state() -> dict:
    return {"repo_sha": None, "generator": GENERATOR_VERSION,
            "last_generated": {}, "synced_at": None, "last_check_at": None}


def _state_load(root: Path) -> dict:
    p = root / STATE_FILE
    if p.exists():
        try:
            data = json.loads(p.read_text())
            if isinstance(data, dict) and isinstance(data.get("last_generated"), dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return _empty_state()


def _state_save(root: Path, state: dict) -> None:
    _atomic_write(root / STATE_FILE, (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                  mode=0o600)


@contextmanager
def _state_lock(root: Path):
    """Sol-P1 (lost update): общий lock на read-modify-write state - sync и check
    не могут стереть записи друг друга (flock на отдельном lock-файле)."""
    lock_path = root / (STATE_FILE + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+")
    try:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def _state_update(root: Path, mutator) -> dict:
    """Атомарный read-modify-write под lock: mutator(state) мутирует свежую копию."""
    with _state_lock(root):
        state = _state_load(root)
        mutator(state)
        _state_save(root, state)
        return state


def _recorded_sha(state: dict, target: str) -> str | None:
    rec = state["last_generated"].get(target)
    if isinstance(rec, dict):
        return rec.get("sha")
    return rec  # P0: старый формат (голый SHA) читается, но не даёт права на удаление при restore


def _state_record(state: dict, target: str) -> dict | None:
    rec = state["last_generated"].get(target)
    return rec if isinstance(rec, dict) else None


def _repo_sha(root: Path) -> str:
    import subprocess
    try:
        out = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=10)
        if out.returncode == 0:
            return out.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "unknown"


def _write_interchange(root: Path, records: list[dict]) -> None:
    """Sol-P1 (состав и время): merge без удаления + ИСТОРИЯ ИНТЕРВАЛОВ на харнесс -
    {"hash", "from"}; повторный sync с новым каноном открывает новый интервал, а не
    перезаписывает старый: тредам приписывается конфигурация их времени (token_contour
    выбирает интервал по started_at треда)."""
    p = root / INTERCHANGE_FILE
    existing: dict = {}
    effective_from = None
    if p.exists():
        try:
            data = json.loads(p.read_text())
            if isinstance(data, dict):
                harnesses = data.get("harnesses")
                if isinstance(harnesses, dict):
                    existing = harnesses
                if isinstance(data.get("effective_from"), str):
                    effective_from = data["effective_from"]
        except (OSError, json.JSONDecodeError):
            pass
    for r in records:
        if r["harness"] == "claude-project":
            continue
        history = existing.get(r["harness"])
        if not isinstance(history, list):
            history = []
        if not history or history[-1].get("hash") != r["effective_hash"]:
            # Sol-P1 (время): каждый новый интервал датируется СВОИМ моментом с точностью
            # до микросекунд - верхнеуровневый effective_from не переиспользуется
            history.append({"hash": r["effective_hash"],
                            "from": datetime.now(timezone.utc).isoformat(timespec="microseconds")})
        existing[r["harness"]] = history
    payload = {"generator": GENERATOR_VERSION,
               "effective_from": effective_from or datetime.now(timezone.utc).isoformat(timespec="microseconds"),
               "harnesses": existing}
    _atomic_write(p, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), mode=0o600)


READINESS_FILE = "CANON.readiness.json"
# Sol-P4: полнота канона задана кодом - артефакт обязан покрыть это целиком и не может
# пройти пустыми списками; состав синхронизируется с реестром ядер Фазы A (A9 Step 2)
REQUIRED_CANON_SECTIONS = ("## Рабочий цикл", "## Язык и стиль", "## Запреты")
REQUIRED_ADAPTERS = ("claude", "codex", "opencode", "zcode")


def canon_ready(root: Path) -> tuple[bool, str]:
    """Sol-P1 (перепроверка 3): живой --adopt гейтится owner-approved readiness-артефактом
    CANON.readiness.json - хэши CANON/adapters и обязательные разделы, не «отсутствие TODO».
    Без артефакта - только tmp-дом и --dry-run; одна удалённая строка-заглушка канал не открывает."""
    canon = canon_path(root)
    if not canon.exists():
        return False, f"нет {canon}"
    art = root / READINESS_FILE
    if not art.exists():
        return False, (f"нет {art}: живой --adopt требует owner-approved readiness-артефакт "
                       "(хэши CANON/adapters + обязательные разделы); до него - только tmp-дом и --dry-run")
    try:
        data = json.loads(art.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return False, f"{art}: не читается ({e})"
    canon_bytes = canon.read_bytes()
    if data.get("canon_sha256") != content_hash(canon_bytes):
        return False, f"{art}: canon_sha256 не совпадает с фактическим CANON.md (артефакт устарел)"
    # Sol-P4: полнота задаётся КОДОМ, не утверждениями артефакта: обязательные разделы канона
    # и обязательный состав adapters фиксированы выше; артефакт обязан покрыть их целиком
    text = canon_bytes.decode("utf-8", "replace")
    required_sections = data.get("required_sections")
    if not isinstance(required_sections, list) or not required_sections:
        return False, f"{art}: required_sections пуст - полнота не доказана"
    for section in REQUIRED_CANON_SECTIONS:
        if section not in required_sections:
            return False, f"{art}: обязательный раздел кода не заявлен: {section}"
        if section not in text:
            return False, f"{canon}: обязательный раздел отсутствует: {section}"
    adapters_dir = root / "adapters"
    artifact_adapters = data.get("adapters_sha256")
    if not isinstance(artifact_adapters, dict):
        return False, f"{art}: adapters_sha256 не задан - полнота не доказана"
    for name in REQUIRED_ADAPTERS:
        if name not in artifact_adapters:
            return False, f"{art}: обязательный adapter не заявлен: {name}"
    actual_adapters = {f.stem for f in adapters_dir.glob("*.md")}
    for name, sha in artifact_adapters.items():
        f = adapters_dir / f"{name}.md"
        if not f.exists() or content_hash(f.read_bytes()) != sha:
            return False, f"{art}: adapters_sha256[{name}] не совпадает (artefact устарел)"
    unstamped = actual_adapters - set(artifact_adapters)
    if unstamped:
        return False, f"{art}: adapter без хэша в артефакте: {sorted(unstamped)}"
    if not data.get("approved_by") or not data.get("approved_at"):
        return False, f"{art}: нет approved_by/approved_at - артефакт не подписан владельцем"
    return True, ""


def _sync_json(row: Row, root: Path, home: Path, *, adopt: bool, state: dict) -> dict:
    cfg_path = _target_path(row, home)
    agents_md = home / OPENCODE_AGENTS
    for path in (cfg_path, agents_md):
        if path.is_symlink():
            raise InstructionsError(f"{path}: симлинк; legacy sync не владеет этим путём")
    canon_p = canon_path(root)
    if not canon_p.exists():
        raise InstructionsError(f"нет {canon_p}: сначала создай CANON.md в репозитории канона")
    adapter_p = adapter_path(root, row.harness)
    entries = [str(canon_p)] + ([str(adapter_p)] if adapter_p.exists() else [])
    try:
        cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
        if not isinstance(cfg, dict):
            raise json.JSONDecodeError("не объект", "", 0)
    except (OSError, json.JSONDecodeError) as e:
        raise InstructionsError(f"{cfg_path}: не читается как JSON-объект ({e})")
    cur = cfg.get("instructions")
    if cur is not None and (not isinstance(cur, list) or any(not isinstance(x, str) for x in cur)):
        raise InstructionsError(f"{cfg_path}: ключ instructions должен быть массивом строк, получено {type(cur).__name__}")  # Sol-P2
    existed_before = cfg_path.exists()
    agents_head_ok = False
    if agents_md.exists():
        head = agents_md.read_bytes()[:512].decode("utf-8", "replace")
        agents_head_ok = MARKER_KEY in head
        if not agents_head_ok and not adopt:
            raise InstructionsError(f"{agents_md}: глобальная копия без маркера; нейтрализуется только с --adopt "
                                    "(иначе дубль канона: opencode читает её нативно)")
    # ---- полный preflight выше; ниже journal + единая фаза записи с компенсацией (Sol-P1)
    cfg_backup = None
    new_cfg = None
    if cur != entries:
        if cur is not None and list(cur) != entries and not adopt:
            raise InstructionsError(f"{cfg_path}: ключ instructions уже занят другими путями {cur}; --adopt заменит (бэкап рядом)")
        cfg_backup = _backup(cfg_path) if cfg_path.exists() else None
        new_cfg = dict(cfg)
        new_cfg["instructions"] = entries
    agents_backup = None
    agents_stub = None
    if agents_md.exists() and not agents_head_ok:
        agents_backup = _backup(agents_md)
        agents_stub = (marker_line(content_hash(canon_p.read_bytes())[:12], "stub") + "\n\n"
                       "<!-- Нейтрализовано contour: глобальные инструкции opencode идут через opencode.json.instructions. "
                       "Прежнее содержимое - в бэкапе рядом. Не править. -->\n")
    # Sol-P1 (failure-atomicity): durable prepare с before-image ДО каждой мутации;
    # сбой между мутацией и журналом невозможен - журнал уже на диске
    journal = {"actions": []}
    if new_cfg is not None:
        journal["actions"].append({"kind": "cfg", "path": str(cfg_path),
                                   "backup": str(cfg_backup) if cfg_backup else None,
                                   "existed": existed_before})
        _journal_write(root, journal)
    if agents_stub is not None:
        journal["actions"].append({"kind": "agents_md", "path": str(agents_md),
                                   "backup": str(agents_backup) if agents_backup else None,
                                   "existed": True})
        _journal_write(root, journal)
    try:
        if new_cfg is not None:
            _atomic_write(cfg_path, (json.dumps(new_cfg, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        if agents_stub is not None:
            _atomic_write(agents_md, agents_stub.encode("utf-8"))
    except BaseException:
        _journal_compensate(root, journal)  # откат применённых шагов: ни смесей, ни потери бэкапов
        raise  # журнал НЕ очищается: сбой после мутации оставит prepare для расследования/повтора
    eff = effective_hash(canon_p.read_bytes(), adapter_p.read_bytes() if adapter_p.exists() else b"",
                         target_config(row, root))
    payload = json.dumps(entries).encode("utf-8")
    if agents_stub is not None:
        # P0/probe: нейтрализованный AGENTS.md получает собственную state-запись (SHA заглушки + бэкап),
        # чтобы probe-rollback/restore откатил и её по тем же правилам владения
        _record(state, row, agents_md, agents_stub.encode("utf-8"), eff, agents_backup, created=False)
    rec = _record(state, row, cfg_path, payload, eff, cfg_backup, created=not existed_before)
    rec["json_entries_sha256"] = content_hash(payload)  # P0: доказательство владения ключом при restore
    return rec


def _journal_path(root: Path) -> Path:
    return root / ".contour-journal.json"


def _journal_write(root: Path, journal: dict) -> None:
    _atomic_write(_journal_path(root), (json.dumps(journal, ensure_ascii=False) + "\n").encode("utf-8"), mode=0o600)


def _journal_clear(root: Path) -> None:
    jp = _journal_path(root)
    if jp.exists():
        jp.unlink()


def _journal_compensate(root: Path, journal: dict) -> None:
    """Sol-P1 (failure-atomicity): I/O-сбой посреди многофайловой записи откатывает
    применённые шаги по журналу (бэкап -> вернуть; без бэкапа -> удалить созданное)."""
    for action in reversed(journal.get("actions", [])):
        try:
            path = Path(action["path"])
            backup = Path(action["backup"]) if action.get("backup") else None
            if backup is not None and backup.exists():
                _atomic_write(path, backup.read_bytes())  # before-image возвращён
            elif action.get("existed") is False:
                path.unlink(missing_ok=True)              # contour создал файл - удалено
            # существовавший файл без бэкапа не менялся на этом шаге - не трогаем
        except OSError:
            pass


def _record(state: dict, row: Row, path: Path, payload: bytes, eff: str, backup: Path | None,
            *, created: bool) -> dict:
    rec = {"harness": row.harness, "target": str(path), "kind": row.kind,
           "content_sha256": content_hash(payload), "effective_hash": eff,
           "backup": str(backup) if backup else None, "synced_at": _now()}
    # P0: state хранит доказательство владения: создан ли contour-ом (факт ДО записи) и последний SHA
    state["last_generated"][rec["target"]] = {
        "sha": rec["content_sha256"],
        "created": created,
        "backup": str(backup) if backup else None,
    }
    return rec


def _sync_row(row: Row, root: Path, home: Path, *, adopt: bool, state: dict,
              dry_run: bool = False, probe: bool = False) -> dict:
    pointer = _uses_truthsource(root)
    native = row.harness == "opencode" and pointer
    if not (row.verified or native or probe):
        raise InstructionsError("механизм не подтверждён сентинелом; обратимый прогон: install/sync "
                                "--probe --harness <h> (временная установка), затем --probe-rollback")
    path = _target_path(row, home)
    external = native or (pointer and _is_blessed_truthsource_link(path, home))
    if external or dry_run:
        if native:
            path, payload = _read_native_opencode(home)
        elif external:
            payload = path.read_bytes()
        else:
            payload, _ = compose(row, root)
        enforce_limit(row, payload)
        rec = {"harness": row.harness, "target": str(path)}
        if native:
            rec.update(kind="native", verified=False, detail=OPENCODE_NATIVE_DETAIL)
        if dry_run:
            return {**rec, "dry_run": True, "bytes": len(payload)}
        return {"kind": row.kind, "detail": "симлинк подключённого TruthSource", **rec,
                "effective_hash": content_hash(payload)}
    if row.kind == "json_instructions":
        return _sync_json(row, root, home, adopt=adopt, state=state)
    payload, eff = compose(row, root)
    enforce_limit(row, payload)
    if path.is_symlink():
        raise InstructionsError(f"{path}: симлинк; контур пишет только обычные файлы (G.17)")
    backup = None
    existed_before = path.exists()
    if existed_before:
        head = path.read_bytes()[:512].decode("utf-8", "replace")
        if MARKER_KEY not in head:
            if not adopt:
                raise InstructionsError(f"{path}: файл без маркера владения; первая установка: --adopt (бэкап будет рядом)")
            backup = _backup(path)
        elif path.read_bytes() != payload:
            prev = state["last_generated"].get(str(path))
            if prev is not None and prev.get("sha") == content_hash(path.read_bytes()):
                pass  # штатное устаревание: канон/adapter изменились - перегенерируем (P1 круга 4)
            elif prev is None:
                if not adopt:  # P1 круга 4: утрата state с --adopt восстанавливается, без - отказ
                    raise InstructionsError(f"{path}: файл с маркером, но записи состояния нет ({STATE_FILE} удалён?) и "
                                            "файл отличается; --adopt пересоздаст с бэкапом")
                backup = _backup(path)
            else:
                raise InstructionsError(f"{path}: ручная правка сгенерированного файла; правки живут в CANON/adapter; "
                                        f"вернуть прежнее: install/sync --restore --harness {row.harness}")
    # Sol-P1: prepare с before-image до мутации (бэкап уже создан в preflight)
    journal = {"actions": [{"kind": "target", "path": str(path),
                            "backup": str(backup) if backup else None,
                            "existed": existed_before}]}
    _journal_write(root, journal)
    _atomic_write(path, payload)
    _journal_clear(root)
    rec = _record(state, row, path, payload, eff, backup, created=not existed_before)
    return rec


PROJECT_WRAPPER_NOTE = "проектная обёртка Claude; @AGENTS.md - нативный проектный источник, contour его не генерирует"


def _sync_project_wrapper(repo: Path, root: Path, home: Path, *, adopt: bool, state: dict) -> dict:
    agents = repo / "AGENTS.md"
    if not agents.exists():
        raise InstructionsError(f"{repo}/AGENTS.md не существует: обёртка ссылается на нативный AGENTS.md; "
                                "генерировать проектный AGENTS.md контур не может (G.17)")
    canon_p = canon_path(root)
    if not canon_p.exists():
        raise InstructionsError(f"нет {canon_p}: сначала создай CANON.md в репозитории канона")
    adapter_p = repo / ".agents" / "adapters" / "claude.md"
    cfg = f"claude-project:{repo.resolve()}:{target_config(next(r for r in MATRIX if r.harness == 'claude'), root)}"
    eff = effective_hash(canon_p.read_bytes(), adapter_p.read_bytes() if adapter_p.exists() else b"", cfg)
    path = repo / "CLAUDE.md"
    lines = [marker_line(content_hash(canon_p.read_bytes())[:12], eff[:12]), PROJECT_WRAPPER_NOTE, "", f"@{agents}"]
    if adapter_p.exists():
        lines.append(f"@{adapter_p}")
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    # P1 круга 4: тот же state-алгоритм, что у _sync_row - изменение CANON/adapter обновляет обёртку штатно
    backup = None
    existed_before = path.exists()
    if existed_before:
        head = path.read_bytes()[:512].decode("utf-8", "replace")
        if MARKER_KEY not in head:
            if not adopt:
                raise InstructionsError(f"{path}: файл без маркера владения; первая установка: --adopt (бэкап будет рядом)")
            backup = _backup(path)
        elif path.read_bytes() != payload:
            prev = state["last_generated"].get(str(path))
            cur_sha = content_hash(path.read_bytes())
            if prev is not None and prev.get("sha") != cur_sha:
                # нит круга 4: та же ветка «ручная правка», что у _sync_row - обёртку нельзя молча перезаписывать
                raise InstructionsError(f"{path}: ручная правка сгенерированной обёртки; правки - в CANON/adapter; "
                                        f"бэкап последней генерации: {prev.get('backup')}")
            if prev is None and not adopt:
                raise InstructionsError(f"{path}: обёртка с маркером без записи состояния; --adopt пересоздаст с бэкапом")
            if prev is None:
                backup = _backup(path)
    _atomic_write(path, payload)
    return _record(state, Row("claude-project", repo.name, "at_includes", "CLAUDE.md", None, "нет"),
                   path, payload, eff, backup, created=not existed_before)


def sync_rows(rows, *, adopt: bool, root: Path, home: Path, project: Path | None = None,
              dry_run: bool = False) -> tuple[dict, dict]:
    report = {"synced": [], "refused": [], "skipped": []}
    live = home.resolve() == Path.home().resolve()
    if adopt and live and not dry_run:  # P1 круга 4: живой --adopt на скелете канона запрещён
        ok, why = canon_ready(root)
        if not ok:
            raise InstructionsError(f"{why}: живой --adopt на неготовом каноне; перенеси действующие правила "
                                    "в CANON/adapters (владелец), затем повтори; для пробы - --dry-run или tmp-дом")
    state = _state_load(root)
    for row in rows:
        if row.phase == "B":  # круг 5: Фаза B - detect + «вне контроля», без механики
            report["skipped"].append({"harness": row.harness,
                                      "reason": "Фаза B (после живой проверки загрузчика): только detect и отчёт "
                                                "«вне контроля»; механика - задачами Фазы B"})
            continue
        if row.kind == "none":
            report["skipped"].append({"harness": row.harness, "reason": row.note})
            continue
        before_targets = set(state["last_generated"])
        try:
            rec = _sync_row(row, root, home, adopt=adopt, state=state, dry_run=dry_run)
        except (InstructionsError, OSError) as e:  # OSError: I/O-сбой = управляемый отказ строки
            report["refused"].append({"harness": row.harness, "reason": str(e)})
        else:
            report["synced"].append(rec)
            if dry_run:
                continue
            # Sol-P1 (lost update): под lock в СВЕЖУЮ карту добавляются ТОЛЬКО записи целей
            # этой строки (delta), карта соседей не заменяется устаревшей копией
            delta = {} if rec["kind"] == "native" else {
                target: value for target, value in state["last_generated"].items()
                if target == rec["target"] or target not in before_targets
            }

            def _merge_row(s: dict) -> None:
                s["repo_sha"] = _repo_sha(root)
                s["generator"] = GENERATOR_VERSION
                s["synced_at"] = _now()
                s["last_generated"].update(delta)

            _state_update(root, _merge_row)
    if project is not None and not dry_run:
        proj_before = set(state["last_generated"])  # снапшот ДО вызова: delta = только новые записи
        try:
            report["synced"].append(_sync_project_wrapper(Path(project), root, home, adopt=adopt, state=state))
        except InstructionsError as e:
            report["refused"].append({"harness": "claude-project", "reason": str(e)})
        else:
            rec = report["synced"][-1]
            delta = {rec["target"]: state["last_generated"][rec["target"]]}

            def _merge_proj(s: dict) -> None:
                s["synced_at"] = _now()
                s["last_generated"].update(delta)

            _state_update(root, _merge_proj)
    if report["synced"] and not dry_run:
        _write_interchange(root, report["synced"])
        _journal_clear(root)  # Sol-P1: журнал живёт ДОЛЬШЕ state и interchange, не меньше
    return report, state


def sync(harnesses=None, *, adopt: bool = False, root: Path | None = None, home: Path | None = None,
         project=None, dry_run: bool = False, probe: bool = False, probe_rollback: bool = False) -> dict:
    root = root or agents_root()
    home = home or Path.home()
    rows = detect(home)
    if harnesses:
        want = set(harnesses)
        rows = [r for r in rows if r.harness in want]
    if probe or probe_rollback:  # P1 круга 4: обратимый прогон одной строки
        picked = [r for r in rows if harnesses and r.harness in set(harnesses)]
        if len(picked) != 1 or picked[0].verified or picked[0].phase == "B":
            raise InstructionsError("probe/probe-rollback: ровно одна строка Фазы A, и пока unverified")
        row = picked[0]
        if probe:
            if _opencode_uses_truthsource(row, root):
                raise InstructionsError("opencode: CANON.md — указатель на TruthSource; новый legacy probe запрещён")
            state = _state_load(root)
            rec = _sync_row(row, root, home, adopt=True, state=state, probe=True)  # временная установка с бэкапами
            state["synced_at"] = _now()
            _state_save(root, state)
            return {"probe": rec, "next": "проверь сентинел в цели, затем install/sync --probe-rollback "
                                          "(полный откат) или подними verified и сделай штатный sync"}
        state = _state_load(root)
        target = _target_path(row, home)
        agents = home / OPENCODE_AGENTS
        if row.harness == "opencode" and (target.is_symlink() or agents.is_symlink()):
            raise InstructionsError("opencode: симлинк конфигурации или AGENTS.md; legacy rollback не владеет путём")
        rec = _state_record(state, str(target))
        if rec is None:
            raise InstructionsError(f"{target}: записи состояния нет для rollback")
        backup = Path(rec["backup"]) if rec.get("backup") else None
        if backup is not None and backup.exists():
            _atomic_write(target, backup.read_bytes())
        elif rec.get("created"):
            if row.kind == "json_instructions":
                _atomic_write(target, b"{}\n")
            else:
                target.unlink(missing_ok=True)
        else:
            raise InstructionsError(f"{target}: нет бэкапа для rollback")
        agents_rec = _state_record(state, str(agents))
        if agents_rec is not None:
            agents_backup = Path(agents_rec["backup"]) if agents_rec.get("backup") else None
            if agents_backup is not None and agents_backup.exists():
                _atomic_write(agents, agents_backup.read_bytes())
            elif agents_rec.get("created"):
                agents.unlink(missing_ok=True)
            state["last_generated"].pop(str(agents), None)
        state["last_generated"].pop(str(target), None)
        _state_save(root, state)
        return {"harness": row.harness, "target": str(target), "restored": True}
    report, _state = sync_rows(rows, adopt=adopt, root=root, home=home,
                               project=Path(project) if project else None, dry_run=dry_run)
    return report


def _assert_restorable(state: dict, path: Path) -> dict:
    """Sol-P0 (перепроверка): право на restore даёт ТОЛЬКО активная state-запись с совпадением
    текущего SHA (файл не правили после sync) и записанным бэкапом/флагом создания.
    Любой конфликт - отказ без изменения файла и state (recovery evidence не стирается)."""
    rec = _state_record(state, str(path))
    if rec is None:
        raise InstructionsError(f"{path}: нет активной state-записи - restore невозможен "
                                "(sync не выполнялся или state удалён); чужое не трогаем")
    if rec.get("sha") != content_hash(path.read_bytes()):
        raise InstructionsError(f"{path}: содержимое отличается от последнего сгенерированного "
                                f"(ручная правка после sync); restore отклонён, разбирайся вручную, "
                                f"бэкап: {rec.get('backup')}")
    return rec


def _restore_from_record(path: Path, rec: dict) -> dict:
    """Возврат по записи: только записанный бэкап; созданное contour-ом (бэкапа нет) - удаление."""
    backup = Path(rec["backup"]) if rec.get("backup") else None
    if backup is not None and backup.exists():
        _atomic_write(path, backup.read_bytes())
        return {"target": str(path), "restored_from": str(backup)}
    if rec.get("created"):
        path.unlink()
        return {"target": str(path), "removed": True,
                "detail": "файл был создан contour-ом с нуля - возвращено отсутствие файла"}
    raise InstructionsError(f"{path}: в записи нет ни бэкапа, ни флага создания - restore невозможен")


def _restore_json(row: Row, root: Path, home: Path, state: dict) -> dict:
    """Sol-P0: shared-JSON восстанавливается ТОЛЬКО в управляемой части (ключ instructions),
    посторонние ключи, добавленные после sync, не теряются; ключ удаляется/возвращается только
    при совпадении значения с записью."""
    out = {"harness": row.harness, "actions": []}
    cfg_path = _target_path(row, home)
    agents_md = home / OPENCODE_AGENTS
    for path in (cfg_path, agents_md):
        if path.is_symlink():
            raise InstructionsError(f"{path}: симлинк; legacy restore не владеет этим путём")
    rec = _state_record(state, str(cfg_path))
    if rec is None:
        raise InstructionsError(f"{cfg_path}: нет активной state-записи - restore невозможен")
    try:
        cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
    except (OSError, json.JSONDecodeError):
        raise InstructionsError(f"{cfg_path}: не читается - restore отклонён, файл не тронут")
    cur = cfg.get("instructions") if isinstance(cfg, dict) else None
    if cur is None:
        out["actions"].append({"target": str(cfg_path), "detail": "ключа instructions нет - нечего возвращать"})
    elif content_hash(json.dumps(list(cur)).encode()) == rec.get("sha"):
        backup = Path(rec["backup"]) if rec.get("backup") else None
        if backup is not None and backup.exists() and "instructions" in backup.read_text():
            try:
                old = json.loads(backup.read_text())
                cfg["instructions"] = old["instructions"]
            except (OSError, json.JSONDecodeError, KeyError):
                cfg.pop("instructions", None)
            _atomic_write(cfg_path, (json.dumps(cfg, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            out["actions"].append({"target": str(cfg_path), "restored_key": "instructions"})
        else:
            del cfg["instructions"]
            _atomic_write(cfg_path, (json.dumps(cfg, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            out["actions"].append({"target": str(cfg_path), "removed_key": "instructions"})
    else:
        raise InstructionsError(f"{cfg_path}: ключ instructions отличается от записанного "
                                "(ручная правка после sync); restore отклонён, посторонние ключи целы")
    rec_md = _state_record(state, str(agents_md))
    if rec_md is not None and agents_md.exists():
        if rec_md.get("sha") == content_hash(agents_md.read_bytes()):
            out["actions"].append({"target": str(agents_md), **_restore_from_record(agents_md, rec_md)})
            _state_update(root, lambda s: s["last_generated"].pop(str(agents_md), None))
        else:
            out["actions"].append({"target": str(agents_md),
                                   "detail": "заглушка правлена после sync - откат отклонён, файл не тронут"})
    _state_update(root, lambda s: s["last_generated"].pop(str(cfg_path), None))
    return out


def restore(harness: str, *, root: Path | None = None, home: Path | None = None) -> dict:
    root = root or agents_root()
    home = home or Path.home()
    row = next((r for r in MATRIX if r.harness == harness), None)
    if row is None:
        raise InstructionsError(f"неизвестный харнесс {harness}")
    if row.phase == "B":
        raise InstructionsError(f"{harness}: Фаза B - механика restore появится после живой проверки загрузчика")
    state = _state_load(root)
    if row.kind == "json_instructions":
        return _restore_json(row, root, home, state)
    path = _target_path(row, home)
    if not path.exists():
        raise InstructionsError(f"{path}: файла нет, восстанавливать нечего")
    rec = _assert_restorable(state, path)
    out = {"harness": harness, **_restore_from_record(path, rec)}
    _state_update(root, lambda s: s["last_generated"].pop(str(path), None))
    return out


# --- Task A3 (фрагмент 6 в install/instructions.py) ---

RED_STATUSES = frozenset({"missing", "unmarked", "manual_edit", "limit", "error"})

OUT_OF_CONTROL = [
    "Cursor Team/User Rules: вне каталога проекта, контуром не управляются",
    "Copilot organization instructions (cloud): вне машины",
    "Gemini CLI: глобального entrypoint нет (гарантия сужена; проектный AGENTS.md через context.fileName - ручной шаг)",
    "Hermes: глобального канона нет (SOUL.md - persona, вне контура)",
]




def _check_json(row: Row, root: Path, home: Path) -> dict:
    cfg_path = _target_path(row, home)
    base = {"harness": row.harness, "target": str(cfg_path), "verified": row.verified}
    if not cfg_path.exists():
        return {**base, "status": "missing", "detail": "конфига нет"}
    try:
        cfg = json.loads(cfg_path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        return {**base, "status": "error", "detail": f"не JSON: {e}"}
    cur = cfg.get("instructions") if isinstance(cfg, dict) else None
    canon_p = canon_path(root)
    adapter_p = adapter_path(root, row.harness)
    entries = [str(canon_p)] + ([str(adapter_p)] if adapter_p.exists() else [])
    if not isinstance(cur, list):
        return {**base, "status": "missing", "detail": "ключа instructions нет"}
    if list(cur) != entries:
        return {**base, "status": "manual_edit", "detail": f"instructions = {cur}: чужие пути; ожидается {entries}"}
    return {**base, "status": "ok", "detail": ""}


def effective_files(row: Row, root: Path, home: Path) -> tuple[list[Path], list[Path]]:
    """Полный фактический набор (files) и ОБЯЗАТЕЛЬНАЯ часть (mandatory) - Sol-P1:
    обязательные файлы загрузчика не могут быть «вне контроля»: любой ненейтрализованный
    обязательный файл, не являющийся текущим композитом, - красный, независимо от текста."""
    if row.kind in ("none", "phased"):
        return [], []
    if row.harness == "claude":
        main = _target_path(row, home)
        files, mandatory = [], []
        if main.exists():
            mandatory.append(main)
            for line in main.read_text().splitlines():
                if line.startswith("@"):
                    q = Path(line[1:]).expanduser()
                    if q.exists():
                        files.append(q)
        return files + mandatory, mandatory
    if row.harness == "opencode":
        cfg_path = _target_path(row, home)
        files, mandatory = [], []
        if cfg_path.exists():
            mandatory.append(cfg_path)
            try:
                cfg = json.loads(cfg_path.read_text())
                files += [Path(q) for q in cfg.get("instructions", []) if Path(q).exists()]
            except (OSError, json.JSONDecodeError):
                pass
        agents_md = home / OPENCODE_AGENTS
        if agents_md.exists():
            mandatory.append(agents_md)
        return files + mandatory, mandatory
    tp = _target_path(row, home)
    files = [tp] if tp.exists() else []
    return files, files


def _json_instructions_current(row: Row, root: Path, path: Path) -> bool:
    try:
        cfg = json.loads(path.read_text())
        canon_p = canon_path(root)
        adapter_p = adapter_path(root, row.harness)
        entries = [str(canon_p)] + ([str(adapter_p)] if adapter_p.exists() else [])
        return isinstance(cfg, dict) and (
            cfg.get("instructions") == entries
            # Мир TruthSource (06.09): канал opencode.json.instructions закрыт
            # подключением, доставка глобальных инструкций - симлинком AGENTS.md,
            # проверяемым отдельной обязательной записью. Ключа нет - конфигу
            # нечем врать; есть и чужой - красный как раньше.
            or "instructions" not in cfg
        )
    except (OSError, json.JSONDecodeError):
        return False


def _is_current_composite(row: Row, root: Path, path: Path) -> bool:
    try:
        payload, _ = compose(row, root)
    except InstructionsError:
        return False
    return path.read_bytes() == payload


def _truthsource_root(home: Path, conn: dict) -> Path | None:
    """Корень из connection.json, затем симлинк ~/.truthsource/repository."""
    repo = conn.get("repository")
    if isinstance(repo, str) and (candidate := Path(repo).expanduser()).is_dir():
        return candidate.resolve()
    link = home / ".truthsource" / "repository"
    if link.is_symlink() and (resolved := link.resolve()).is_dir():
        return resolved
    return None


def _unique_json_object(pairs) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _truthsource_connection(home: Path) -> dict:
    conn = json.loads((home / ".truthsource/connection.json").read_text(),
                      object_pairs_hook=_unique_json_object)
    return conn if isinstance(conn, dict) else {}


def _has_native_opencode_entry(home: Path) -> bool:
    path = home / OPENCODE_AGENTS
    if path.is_symlink():
        return True  # незарегистрированный или висячий симлинк тоже надо проверить
    try:
        links = _truthsource_connection(home).get("links")
        return isinstance(links, dict) and str(path) in links
    except (OSError, ValueError, RecursionError):
        return False


def _is_blessed_truthsource_link(path: Path, home: Path, *, adapter: str | None = None) -> bool:
    """Загрузчик - благословленный симлинк подключённого TruthSource (06.09).

    Принимается не «это симлинк», а объявленное подключением отношение: путь
    есть в `links` connection.json, цель совпадает с объявленной и разрешается
    ВНУТРЬ корня TruthSource. Симлинк наружу, ссылка на мусор внутри
    TruthSource, посторонний симлинк без записи в подключении — красные;
    без подключения TruthSource — тоже красный (fail-closed).
    """
    if not path.is_symlink():
        return False
    try:
        conn = _truthsource_connection(home)
        links = conn.get("links")
        expected = links.get(str(path)) if isinstance(links, dict) else None
        if not isinstance(expected, str) or (root := _truthsource_root(home, conn)) is None:
            return False
        resolved = path.resolve(strict=True)
        return (resolved == Path(expected).expanduser().resolve(strict=True) and resolved.is_relative_to(root)
                and (adapter is None or resolved == root / adapter))
    except (OSError, ValueError, RuntimeError):
        return False


def _jsonc_object(text: str) -> dict:
    # Keep quoted tokens intact and comments as whitespace, so malformed tokens cannot join.
    tokens = re.findall(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/|[ \t\r\n]+|.', text)
    out: list[str] = []
    prev = last = ""
    for token in tokens:
        if token[0] in " \t\r\n" or token.startswith(("//", "/*")):
            out.append(" ")
            continue
        if token in ("}", "]") and last == "," and prev not in ("{", "["):
            while out[-1] == " ":
                out.pop()
            out.pop()
        out.append(token)
        prev, last = last, token

    def invalid_constant(_value):
        raise ValueError("not a JSON number")

    obj = json.loads("".join(out), object_pairs_hook=_unique_json_object, parse_constant=invalid_constant)
    if not isinstance(obj, dict):
        raise ValueError("not an object")
    return obj


def _read_native_opencode(home: Path) -> tuple[Path, bytes]:
    path = home / OPENCODE_AGENTS
    if not _is_blessed_truthsource_link(path, home, adapter="adapters/opencode/AGENTS.md") or not path.is_file():
        raise InstructionsError(f"{path}: нужна существующая ссылка TruthSource на точный adapters/opencode/AGENTS.md")
    if not path.parent.resolve().is_relative_to(home.resolve()):
        raise InstructionsError(f"{path}: каталог конфигурации находится вне HOME")
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg and os.path.realpath(xdg) != os.path.realpath(home / ".config"):
        raise InstructionsError("opencode: XDG_CONFIG_HOME меняет каталог глобальной конфигурации")
    for name in ("OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG_CONTENT", "OPENCODE_CLI_CONFIG_CONTENT",
                 "OPENCODE_TEST_HOME", "OPENCODE_DISABLE_GLOBAL_PROMPT"):
        if os.environ.get(name):
            raise InstructionsError(f"opencode: {name} не позволяет подтвердить нативную конфигурацию")
    for name in ("config.json", "opencode.json", "opencode.jsonc"):
        config = path.with_name(name)
        try:
            info = config.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise InstructionsError(f"{config}: конфигурация не обычный файл")
        try:
            text = config.read_text(encoding="utf-8")
            if "{env:" in text or "{file:" in text:
                raise ValueError("runtime substitution")
            obj = _jsonc_object(text)
        except (OSError, ValueError, RecursionError):
            raise InstructionsError(f"{config}: не удалось подтвердить содержимое конфигурации") from None
        if obj.get("instructions", []) != []:
            raise InstructionsError(f"{config}: конкурирующий или неверный ключ instructions")
    payload = path.read_bytes()
    try:
        if payload.decode("utf-8").strip():
            return path, payload
    except UnicodeError:
        pass
    raise InstructionsError(f"{path}: адаптер TruthSource пуст или не UTF-8")


def _expected_stub_sha(row: Row, root: Path, kind: str) -> str | None:
    canon_p = canon_path(root)
    if not canon_p.exists():
        return None
    if kind == "agents_stub":
        body = (marker_line(content_hash(canon_p.read_bytes())[:12], "stub") + "\n\n"
                "<!-- Нейтрализовано contour: глобальные инструкции opencode идут через opencode.json.instructions. "
                "Прежнее содержимое - в бэкапе рядом. Не править. -->\n")
        return content_hash(body.encode("utf-8"))
    return None


def check_golden(root: Path, home: Path) -> dict:
    canon_p = canon_path(root)
    if not canon_p.exists():
        return {"error": f"нет {canon_p}"}
    text = canon_p.read_text()
    out = {}
    for row in detect(home):
        if row.phase == "B" or row.kind == "none":
            continue
        if _opencode_uses_truthsource(row, root):
            problems = []
            if _has_native_opencode_entry(home):
                target = _check_native_opencode(home)
                if target["status"] == "error":
                    problems.append(target["detail"])
            out[row.harness] = {"canon_files": problems, "once": not problems, "unverified": True}
            continue
        files, mandatory = effective_files(row, root, home)
        hits, problems = [], []
        total = None if not row.verified else 0  # unverified: canon-count не считается,
        # но обязательный reader-set проверяется и для неподтверждённых (Sol-P1)
        seen_inodes: set[tuple[int, int]] = set()
        blessed: set[str] = set()  # загрузчики, ставшие симлинками TruthSource (06.09)
        for p in files if total is not None else []:
            try:
                content = p.read_text()
            except (OSError, UnicodeDecodeError):
                continue
            n = content.count(text)
            if n:
                total += n
                hits.append(str(p))
        for p in mandatory:  # Sol-P1: обязательный reader-set
            try:
                content = p.read_text()
                st = p.stat()
            except (OSError, UnicodeDecodeError):
                continue
            head = content[:512]
            key = (st.st_dev, st.st_ino)
            if key in seen_inodes:
                continue
            seen_inodes.add(key)
            if row.kind == "json_instructions" and _json_instructions_current(row, root, p):
                continue  # конфиг json валиден совпадением ключа instructions с ожидаемым
            if _is_current_composite(row, root, p):
                continue  # наш текущий композит/обёртка - ожидаем
            if _is_blessed_truthsource_link(p, home):
                blessed.add(str(p))
                continue  # симлинк подключённого TruthSource - источник истины с 06.09
            if "contour:own neutralized" in head or "hash=stub" in head:
                expected = _expected_stub_sha(row, root, "agents_stub")
                if expected is not None and content_hash(content.encode("utf-8")) != expected:
                    problems.append(f"{p}: нейтрализованная заглушка не совпадает с ожидаемым SHA (правлена?)")
                continue
            problems.append(f"{p}: обязательный файл загрузчика вне контроля контура "
                            "(старая копия/чужой файл) - красный независимо от содержимого")
        if total is None:  # unverified: только обязательный набор, «один раз» не утверждается
            out[row.harness] = {"canon_files": problems, "once": not problems, "unverified": True}
            continue
        if blessed:
            # Источник истины строки - благословленный симлинк TruthSource: старый канал
            # доставки (текст канона в машинерии) закрыт, и ЛЮБОЕ его вхождение -
            # остаток прежней копии, а не единственный экземпляр.
            ok = not problems and total == 0
        else:
            ok = len(hits) == 1 and total == 1 and not problems
        out[row.harness] = {"canon_files": hits + problems, "once": ok}
    return out


def _check_native_opencode(home: Path) -> dict:
    target = {"harness": "opencode", "target": str(home / OPENCODE_AGENTS), "kind": "native", "verified": False}
    try:
        _read_native_opencode(home)
    except (InstructionsError, OSError) as e:
        return {**target, "status": "error", "detail": str(e)}
    return {**target, "status": "unverified", "detail": OPENCODE_NATIVE_DETAIL}


def _check_target(row: Row, root: Path, home: Path, state: dict) -> dict:
    if _opencode_uses_truthsource(row, root):
        if _has_native_opencode_entry(home):
            return _check_native_opencode(home)
        return {"harness": row.harness, "target": str(home / OPENCODE_AGENTS), "kind": "unmanaged",
                "status": "unverified", "verified": False,
                "detail": "нет зарегистрированной ссылки TruthSource; инструкции вне контроля контура"}
    if not row.verified:
        return {"harness": row.harness, "target": str(_target_path(row, home)),
                "status": "unverified", "verified": False,
                "detail": "механизм не подтверждён живым сентинелом; в красные не считается"}
    if row.kind == "json_instructions":
        return _check_json(row, root, home)
    path = _target_path(row, home)
    base = {"harness": row.harness, "target": str(path), "verified": True}
    if not path.exists():
        return {**base, "status": "missing", "detail": "файла нет: install/sync"}
    head = path.read_bytes()[:512].decode("utf-8", "replace")
    if MARKER_KEY not in head:
        if _is_blessed_truthsource_link(path, home):
            try:
                enforce_limit(row, path.read_bytes())
            except InstructionsError as e:
                return {**base, "status": "limit", "detail": str(e)}
            return {**base, "status": "ok", "detail": "симлинк подключённого TruthSource (06.09)"}
        return {**base, "status": "unmarked", "detail": "файл без маркера владения"}
    try:
        payload, _ = compose(row, root)
        enforce_limit(row, payload)
    except InstructionsError as e:
        return {**base, "status": "limit" if "лимит" in str(e) else "error", "detail": str(e)}
    cur = path.read_bytes()
    if cur == payload:
        return {**base, "status": "ok", "detail": ""}
    prev = _recorded_sha(state, str(path))
    if prev is not None and prev == content_hash(cur):
        return {**base, "status": "stale", "detail": "канон/adapter изменились: install/sync"}
    return {**base, "status": "manual_edit", "detail": "ручная правка: install/sync --restore или правь CANON/adapter"}


def check(*, root: Path | None = None, home: Path | None = None) -> dict:
    root = root or agents_root()
    home = home or Path.home()
    state = _state_load(root)
    targets = []
    for row in detect(home):
        if row.phase == "B":
            continue  # Фаза B: только detect + «вне контроля» (круг 5)
        if row.kind == "none":
            continue
        targets.append(_check_target(row, root, home, state))
    golden = check_golden(root, home)
    native = {t["harness"] for t in targets if t.get("kind") == "native"}
    golden_ok = isinstance(golden, dict) and "error" not in golden and all(
        v["once"] for h, v in golden.items() if h in native or not v.get("unverified"))
    out_of_control = list(OUT_OF_CONTROL)
    for row in detect(home):
        if row.phase == "B":
            out_of_control.append(f"{row.harness}: Фаза B - вне контроля контура до живой проверки загрузчика "
                                  "(механика - задачами Фазы B)")
    for t in targets:  # P1 круга 4: каждая unverified строка видна в отчёте
        if t["status"] == "unverified":
            if t.get("kind") in ("native", "unmanaged"):
                out_of_control.append(f"{t['harness']}: {t['detail']}")
            else:
                out_of_control.append(f"{t['harness']}: механизм не подтверждён; probe: install/sync "
                                      f"--probe --harness {t['harness']}")
    restart = bool(state.get("synced_at")) and (
        not state.get("last_check_at") or state["synced_at"] > state["last_check_at"])
    # Sol-P1 (lost update): last_check_at пишется атомарным read-modify-write под lock
    _state_update(root, lambda s: s.update({"last_check_at": _now()}))
    red = [t for t in targets if t["status"] in RED_STATUSES]
    unverified = [t["harness"] for t in targets if t["status"] == "unverified"]
    return {"targets": targets, "golden": golden, "golden_ok": golden_ok,
            "out_of_control": out_of_control, "restart_reminder": restart,
            "targets_ok": not red and golden_ok,          # bootstrap/первичная установка гейтится этим
            "coverage_complete": not red and golden_ok and not unverified,
            "ok": not red and golden_ok and not unverified}


def check_project(root: Path, home: Path, repo: Path) -> dict:
    """Sol-P1 (проектная половина G.18): структурные поля project_loader/project_target
    у всех 10 строк. Маркер допустим только в обёртке claude; канон в проектных файлах -
    красный (канон глобален); нативные project_target не генерируются и фиксируются отчётом."""
    repo = Path(repo).resolve()
    problems = []
    native = []
    wrapper_used = False
    canon_p = canon_path(root)
    canon_text = canon_p.read_text() if canon_p.exists() else None
    for row in MATRIX:
        target = repo / row.project_target
        if row.harness == "claude":
            if target.exists():
                head = target.read_bytes()[:512].decode("utf-8", "replace")
                if MARKER_KEY in head:
                    wrapper_used = True
                else:
                    problems.append(f"{target}: обёртка claude без маркера (ручная?)")
            continue
        if row.project_loader == "native" and target.exists():
            head = target.read_bytes()[:512].decode("utf-8", "replace")
            if MARKER_KEY in head:
                problems.append(f"{target}: наш маркер в нативной проектной цели {row.harness} - генерация запрещена")
            else:
                native.append(str(target))
    if canon_text is not None:
        for row in MATRIX:
            target = repo / row.project_target
            if target.exists() and canon_text in target.read_text():
                problems.append(f"{target}: полный текст канона в проектном файле - канон должен быть глобальным")
    return {"repo": str(repo), "native_project_targets": native, "problems": problems,
            "ok": not problems}
