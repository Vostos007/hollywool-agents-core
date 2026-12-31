import os
import uuid
from pathlib import Path

import pytest

# Книга владельцев и журнал уборщика (~/.config/orca/gc) — живые файлы машины: тесты
# pytest_configure задаёт writable-каталог под basetemp до импорта terminal_gc.
# Это также позволяет выполнять тесты при read-only TMPDIR.


def pytest_sessionstart(session):
    os.environ["ORCA_GC_DIR"] = str(
        session.config._tmp_path_factory.getbasetemp() / "orca-gc"
    )

# Наряд agents-tests-no-paid-sieve: дом агентов для sieve-подпроцессов relay под
# pytest — репозиторий ПОД ТЕСТОМ, а не чекаут таймеров (~/.config/hollywool-agents/home).
# Единственный читатель переменной — agents_home.candidates(); lane_relay резолвит
# AGENTS_HOME при импорте, conftest импортируется раньше любого тестового модуля.
os.environ["AGENTS_HOME"] = str(Path(__file__).resolve().parent.parent.parent)

# Префикс листа cgroup этого прогона тестов: hw-permit-test-<8 hex> (валидное имя листа,
# уникальное для параллельных прогонов — #1215).
TEST_LEAF_PREFIX = f"hw-permit-test-{uuid.uuid4().hex[:8]}"

# Наследие GIT_* из окружения побеждает cwd подпроцессов: тесты строят временные
# репозитории и гоняют их `git -C`, а GIT_DIR/GIT_INDEX_FILE от обрамляющего
# чекаута молча подменяют их индекс (дважды случилось 2026-08-21 в Shopware:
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
    # Любой лист cgroup, заведённый тестом, носит префикс hw-permit-test- (A1 r6); суффикс
    # свой для каждого прогона: общий hw-permit-test-<вид>-<слот>- удалял пустой лист
    # соседнего параллельного прогона (_sweep_empty_leaves, #1215).
    monkeypatch.setenv("HW_PERMIT_LEAF_PREFIX", TEST_LEAF_PREFIX)
    # Резерв памяти шага CI (HW_PERMIT_RESERVE_MB) наследуется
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
            # Резерв urgent модуль читает из окружения при импорте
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
    рецепты семейств остаются такими, как в models.yaml."""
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


@pytest.fixture
def model_clis(tmp_path, monkeypatch):
    """Install inert model CLI names so availability tests are host-independent."""
    def install(*names: str) -> Path:
        bin_dir = tmp_path / "model-clis"
        bin_dir.mkdir(exist_ok=True)
        for name in names:
            path = bin_dir / name
            path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            path.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        return bin_dir

    return install


@pytest.fixture(autouse=True)
def _jev_mock_allowed(monkeypatch):
    """Наряд jev-shared-key: mock-бэкенд Jev — не рабочее разрешение (client.backend_ask
    без JEV_ALLOW_MOCK=1 даёт JevUnavailable). Тесты, использующие mock, получают
    разрешение здесь — сами тесты не ослабляются; проверяющим отказ нужен
    monkeypatch.delenv("JEV_ALLOW_MOCK"). Наряд agents-tests-no-paid-sieve:
    JEV_BACKEND=mock в той же фикстуре — сита в подпроцессах (cli, verdict_screen)
    наследуют окружение и берут mock, keyed-обёртка (hw-secrets) не зовётся."""
    monkeypatch.setenv("JEV_ALLOW_MOCK", "1")
    monkeypatch.setenv("JEV_BACKEND", "mock")


@pytest.fixture(autouse=True)
def _jev_cost_counter_reset():
    """Наряд jev-shared-key п.4: накопитель расхода Jev — за процесс; каждый тест
    начинается с нуля, чтобы потолок одного теста не красил остальные.
    Наряд jev-402-breaker: пометка мёртвого ключа (HTTP 401/402) — тоже за
    процесс; снимаем её между тестами, иначе один отказ глушит остальные."""
    from orchestration.jev import client
    client._spent = 0.0
    client._dead_keys.clear()


@pytest.fixture(autouse=True)
def _no_orca_terminal_handle(monkeypatch):
    """17.09: ручка панели из оболочки разработчика пробивала тесты запуска панелей — внутри
    терминала Orca переменная стоит, и record_owner шёл по настоящей ветке (8 красных на
    на хосте), а на раннере CI её нет и те же тесты зелёные. Каждый тест
    начинает без ручки; кому нужна книга владельцев, ставит её сам."""
    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)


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


@pytest.fixture
def self_registering_registry(monkeypatch, tmp_path):
    """For tests that build their own synthetic rosters and launch maps and are not about the model
    registry: every model such a roster launches is entered into a temporary registry first, so
    the gate still runs the real registry code. test_jev_dispatch.py and test_model_registry.py
    test the gate itself with explicit registries."""
    from orchestration.jev import dispatch

    path = tmp_path / "models-self-registering.yaml"
    path.write_text("models:\n", encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    original = dispatch._registry_routes
    registry = dispatch._model_registry()

    def register_then_routes(model):
        routes = original(model)
        for mid, runtime in routes:
            if runtime not in registry.runtimes(mid):
                registry.add(mid, [runtime])
        return routes

    monkeypatch.setattr(dispatch, "_registry_routes", register_then_routes)
