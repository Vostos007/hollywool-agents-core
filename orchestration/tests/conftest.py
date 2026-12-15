import os
from pathlib import Path

import pytest


# Наряд agents-tests-no-paid-sieve: дом агентов для sieve-подпроцессов relay под
# pytest — репозиторий ПОД ТЕСТОМ, а не чекаут таймеров (~/.config/example-agents/home).
# Единственный читатель переменной — agents_home.candidates(); lane_relay резолвит
# AGENTS_HOME при импорте, conftest импортируется раньше любого тестового модуля.
os.environ["AGENTS_HOME"] = str(Path(__file__).resolve().parent.parent.parent)

# Наследие GIT_* из окружения побеждает cwd подпроцессов: тесты строят временные
# репозитории и гоняют их `git -C`, а GIT_DIR/GIT_INDEX_FILE от обрамляющего
# чекаута молча подменяют их индекс (дважды случилось 2026-08-21 в storefront:
# 9161 учтённых файлов стали 3). Снимаем один раз на сессию, до любого теста.
GIT_ENVIRONMENT = (
    "GIT_DIR",
    "GIT_INDEX_FILE",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CEILING_DIRECTORIES",
    "GIT_PREFIX",
)


@pytest.fixture(autouse=True, scope="session")
def detach_from_the_surrounding_git_repository() -> None:
    for name in GIT_ENVIRONMENT:
        os.environ.pop(name, None)


@pytest.fixture(autouse=True)
def _isolated_permit_slots(monkeypatch, tmp_path):
    """Наряд lane-slot-reserve: slot_gate резервирует слот hw-permit по-настоящему,
    а тесты не смеют трогать живые слоты сервера. Каталог состояния уходит во
    временный: модуль читает SLOT_DIR при импорте, поэтому патчатся все копии
    hw_permit в sys.modules (двойной импорт «hw_permit»/«orchestration.hw_permit»);
    подпроцессы CLI наследуют настоящий env — они изолируются сами (HW_PERMIT_DIR)."""
    import sys
    # Любой лист cgroup, заведённый тестом, носит префикс hw-permit-test- (A1 r6).
    monkeypatch.setenv("HW_PERMIT_LEAF_PREFIX", "hw-permit-test")
    # Наряд #680 п.2: резерв памяти шага CI (HW_PERMIT_RESERVE_MB) наследуется
    # подпроцессами, и run_result('tests') требует такой же запас группы вызывающего.
    # Кто резерву нужен, ставит его сам (test_hw_permit_reserved_mem.py).
    monkeypatch.delenv("HW_PERMIT_RESERVE_MB", raising=False)
    monkeypatch.delenv("HW_PERMIT_URGENT_RESERVE_MB", raising=False)
    try:
        import hw_permit  # noqa: F401
    except ImportError:
        pass
    try:
        from orchestration import hw_permit  # noqa: F401
    except ImportError:
        pass
    for name in list(sys.modules):
        if name == "hw_permit" or name.endswith(".hw_permit"):
            monkeypatch.setattr(sys.modules[name], "SLOT_DIR", tmp_path / "hw-permit-slots")
            # Наряд #700: резерв urgent модуль читает из окружения при импорте
            # (hw_permit.py), поэтому delenv не чинит копию, импортированную на
            # сборке раньше фикстур; кому резерв нужен, ставит его сам
            # (test_hw_permit_urgent.py).
            monkeypatch.setattr(sys.modules[name], "URGENT_RESERVE_MB", 0)


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path):
    """Durable state (orchestration/state_paths.py) belongs to the test, never the host."""
    monkeypatch.setenv("HW_STATE_HOME", str(tmp_path / "hw-state"))
    monkeypatch.delenv("LANE_STATE_HOME", raising=False)


@pytest.fixture(autouse=True)
def _isolated_model_review(monkeypatch, tmp_path):
    """Обзор моделей hw-run (models_discovered.json) — состояние машины: тест его не читает,
    рецепты семейств остаются такими, как в the private registry."""
    monkeypatch.setenv("HW_RUN_MODELS_DISCOVERED", str(tmp_path / "models_discovered.json"))


@pytest.fixture(autouse=True)
def _isolated_codex_home(tmp_path, monkeypatch):
    """Tests use an isolated Codex config; provider-specific cases override it explicitly."""
    codex_home = tmp_path.parent / f"{tmp_path.name}-isolated-codex-config"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        "check_for_update_on_startup = false\n", encoding="utf-8"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))


@pytest.fixture(autouse=True)
def _jev_mock_allowed(monkeypatch):
    """Наряд jev-shared-key: mock-бэкенд Jev — не рабочее разрешение (client.backend_ask
    без JEV_ALLOW_MOCK=1 даёт JevUnavailable). Тесты, использующие mock, получают
    разрешение здесь — сами тесты не ослабляются; проверяющим отказ нужен
    monkeypatch.delenv("JEV_ALLOW_MOCK"). Наряд agents-tests-no-paid-sieve:
    JEV_BACKEND=mock в той же фикстуре — сита в подпроцессах (cli, verdict_screen)
    наследуют окружение и берут mock, keyed-обёртка (private adapter) не зовётся."""
    monkeypatch.setenv("JEV_ALLOW_MOCK", "1")
    monkeypatch.setenv("JEV_BACKEND", "mock")


@pytest.fixture(autouse=True, scope="session")
def _repo_root_stays_clean():
    """P0 (Opus): гейт тестов не смеет создавать или стирать durable state в корне живого чекаута
    (после A9 там лежат записи владения целями). Снимок до и после - без удалений."""
    from pathlib import Path
    repo = Path(__file__).resolve().parent.parent.parent
    names = (".contour-state.json", ".contour-state.json.lock", ".contour-instructions.json")
    before = {n: (repo / n).read_bytes() if (repo / n).exists() else None for n in names}
    yield
    after = {n: (repo / n).read_bytes() if (repo / n).exists() else None for n in names}
    assert after == before, f"тесты тронули корень чекаута: {[n for n in names if before[n] != after[n]]}"


