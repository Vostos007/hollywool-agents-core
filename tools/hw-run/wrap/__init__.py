"""Общий мотор обёртки hw-run (ADR 0005): просмотрщик заданий, журнал исходов, классификатор.

Модули импортируются плоско (hw_run_view, hw_run_state, hw_run_classify — каталог в
sys.path), а не как wrap.*: так у входов плагина и ядра hw-run одна ViewError и одна
redact(). Пакет здесь — только чтобы каталог был обычным пакетом для инструментов.
"""

from .hw_run_courier import CourierSpec, classify_courier_failure, select_courier
