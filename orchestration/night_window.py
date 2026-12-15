"""Ночное окно: единственное место, где живут часы «ночи».

Окно 22:00-07:00 Europe/Paris (решение владельца 23.11.2026, наряд enh-aa3198):
в это время вопрос владельцу не доходит — берётся рекомендованный вариант или
советник. Раньше часы окна дублировались в ci_decision и ci_debt (23:00) —
теперь оба импортируют отсюда: одно решение живёт в одном месте.

Наивное время считается уже парижским; aware переводится в Paris.
"""
import os
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Paris")
NIGHT_START = 22
NIGHT_END = 7


def is_night_hour(hour: int) -> bool:
    """Час (0-23) попадает в ночное окно."""
    return hour >= NIGHT_START or hour < NIGHT_END


def is_night(dt: datetime) -> bool:
    """Ночь ли это время: naive dt — уже парижское, aware переводится в Paris."""
    hour = dt.hour if dt.tzinfo is None else dt.astimezone(TZ).hour
    return is_night_hour(hour)


def hook_now() -> datetime:
    """Сейчас для хуков: HW_NOW (ISO) только при HW_HOOK_TEST=1, иначе время по Paris.

    Единственное место разбора HW_NOW: гейт вопроса и сторож Stop-хука решают
    по одному и тому же времени. Подмена часов доступна только тестам: без
    HW_HOOK_TEST=1 в окружении HW_NOW игнорируется (возврат 1 Codex) — живой
    хук всегда смотрит настоящие часы. Битое значение молча игнорируется.
    """
    if os.environ.get("HW_HOOK_TEST") == "1":
        raw = os.environ.get("HW_NOW")
        if raw:
            try:
                return datetime.fromisoformat(raw)
            except ValueError:
                pass
    return datetime.now(TZ)
