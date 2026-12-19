"""Граница ключа Jev: JEV_KEY_CMD или hw-secrets по умолчанию + один re-exec.

Ключи PI_TYPESAFE_API_KEY и OPENROUTER_API_KEY в окружении полосы/панели pi нет;
ключ получает только доверенный дочерний процесс Jev: ровно один запуск под
префиксом, который достаёт их сам (hw-secrets run … --). Источник по умолчанию —
Infisical `shared-services/prod` папка `/jev` (имена PI_TYPESAFE_API_KEY,
OPENROUTER_API_KEY, JEV_PROBE; значения не в репозитории). JEV_KEY_CMD —
переопределение.
"""
import os
import shlex
import shutil
import subprocess
import sys

KEY_CMD_DEFAULT = "hw-secrets run --project shared-services --env prod --path /jev --"
_AUTHORIZED_JEV_PREFIX = shlex.split(KEY_CMD_DEFAULT)


def _hw_secrets_search_path(env: dict | None = None) -> str:
    """PATH с ~/.local/bin: lane up / orca часто стартуют без него, а hw-secrets там."""
    src = env if env is not None else os.environ
    base = src.get("PATH") or os.defpath
    home = src.get("HOME") or os.path.expanduser("~")
    extra = os.path.join(home, ".local", "bin")
    parts = base.split(os.pathsep)
    if extra not in parts:
        return extra + os.pathsep + base
    return base


def _which_hw_secrets(env: dict | None = None) -> str | None:
    for directory in _hw_secrets_search_path(env).split(os.pathsep):
        if not directory:
            continue
        candidate = os.path.join(directory, "hw-secrets")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("hw-secrets")


def key_prefix() -> list:
    """argv-префикс команды, подводящей ключи Jev (PI_TYPESAFE_API_KEY / OPENROUTER_API_KEY).

    JEV_KEY_CMD задан — shlex.split её значения; иначе hw-secrets run … --,
    когда hw-secrets есть на PATH; иначе [] (вызов уйдёт без ключа и вернётся
    degraded). Пустая строка JEV_KEY_CMD — явный «без префикса».
    """
    key_cmd = os.environ.get("JEV_KEY_CMD")
    if key_cmd is not None:
        return shlex.split(key_cmd)
    return shlex.split(KEY_CMD_DEFAULT) if _which_hw_secrets() else []


def has_key() -> bool:
    """Текущий процесс уже имеет любой поддерживаемый ключ Jev."""
    return bool(os.environ.get("PI_TYPESAFE_API_KEY") or os.environ.get("OPENROUTER_API_KEY"))


def _authorized_jev_key_prefix(prefix: list) -> bool:
    return prefix == _AUTHORIZED_JEV_PREFIX


def _may_inject_prod_gate() -> bool:
    """Не поднимать prod-разрешение поверх явного запрета в родителе."""
    return os.environ.get("HW_SECRETS_ALLOW_PROD") != "0"


def keyed_env() -> dict | None:
    """env подпроцесса с префиксом по умолчанию: HW_SECRETS_ALLOW_PROD=1.

    Явный JEV_KEY_CMD несёт свою логику окружения — окружение не меняем (None);
    без префикса менять нечего. Явный HW_SECRETS_ALLOW_PROD=0 в родителе не снимаем.
    """
    if os.environ.get("JEV_KEY_CMD") is not None:
        return None
    if not _which_hw_secrets():
        return None
    env = {**os.environ, "PATH": _hw_secrets_search_path()}
    if _may_inject_prod_gate():
        env["HW_SECRETS_ALLOW_PROD"] = "1"
    return env


class KeyWrapperFailure:
    """Обёртка ключа не запустилась: заполнитель вместо CompletedProcess.

    reason — только имя причины, без слов и значений секретов:
    'timeout' (обёртка не уложилась), 'missing' (бинаря префикса нет,
    FileNotFoundError), 'failed' (прочий отказ запуска подпроцесса, вкл.
    иной OSError и прочий SubprocessError). Отличим от CompletedProcess
    через isinstance, чтобы вызывающий различал причину деградации.
    """

    def __init__(self, reason: str):
        self.reason = reason
        self.returncode = -1
        self.stdout = ""
        self.stderr = ""


def reexec_with_key(argv: list, *, timeout: int, distinguish: bool = False):
    """Один перезапуск `[*key_prefix(), sys.executable, *argv]` с ключом.

    Граница ключа = процесс (наряд jev-shared-key): ключ получает только этот
    дочерний процесс, маркированный JEV_KEYED=1. None — вызывающий работает
    сам: ключ уже есть (OPENROUTER_API_KEY или JEV_KEYED=1) либо префикса нет.
    Ровно один запуск: capture_output, timeout, env = keyed_env() + JEV_KEYED=1
    (явный JEV_KEY_CMD — окружение наследуется целиком; stdin наследуется —
    ночь/самопроверка читают его в дочернем процессе). Никогда не печатает
    env. Отказ/таймаут обёртки — CompletedProcess с rc≠0 либо None; исключений
    наружу нет, ВТОРОГО запуска нет. distinguish=True — вместо None на отказ
    запуска возвращается KeyWrapperFailure с причиной 'timeout'/'missing'/
    'failed' (по умолчанию различение выключено: старые вызывающие ждут None).
    """
    if has_key() or os.environ.get("JEV_KEYED") == "1":
        return None
    prefix = key_prefix()
    if not prefix:
        return None
    base = keyed_env()
    env = {**(base if base is not None else os.environ), "JEV_KEYED": "1"}
    env["PATH"] = _hw_secrets_search_path(env)
    # Prod-разрешение только для /jev и только без явного запрета в родителе.
    if _authorized_jev_key_prefix(prefix) and _may_inject_prod_gate():
        env["HW_SECRETS_ALLOW_PROD"] = "1"
    # `-m orchestration.jev.dispatch` в дочернем процессе ищет пакет от cwd: из
    # чекаута потребителя (lane up через шим, 21.09 hollywool-ru) его там нет → rc 1
    # и тихий degraded. Корень дома агентов — в PYTHONPATH дочернего процесса.
    home = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    # Наряд jev-402-breaker: расход хуков виден — дочерний Jev пишет в журнал дома
    # агентов, если вызывающий не задал JEV_COST_LOG (pi/opencode его не задавали).
    env.setdefault("JEV_COST_LOG",
                   os.path.join(home, "orchestration", "state", "jev_cost.jsonl"))
    env["PYTHONPATH"] = home + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    try:
        return subprocess.run([*prefix, sys.executable, *argv], capture_output=True,
                              text=True, check=False, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return KeyWrapperFailure("timeout") if distinguish else None
    except FileNotFoundError:
        return KeyWrapperFailure("missing") if distinguish else None
    except OSError:
        return KeyWrapperFailure("failed") if distinguish else None
    except subprocess.SubprocessError:
        return KeyWrapperFailure("failed") if distinguish else None
