## Итог: ПРИНЯТО (attempt 2, HEAD 38929de)

Оба пункта возврата attempt 1 закрыты коммитом 38929de. Сито Jev снова помечает те же два файла (doc_stale.py 0.84, test_jev_doc_stale.py 0.80). Нового воспроизводимого дефекта нет.

## Повтор двух замечаний

- Файл с `#` в первой строке: `split_sections` даёт `[(1, 'Заголовок'), (4, 'Второй')]`. Текст до заголовка по-прежнему `(preamble)`.
- Без ключа: rc 0, stdout ровно `doc_stale: 0 stale of 0 sections (0 not_candidate), $0.000000, degraded=True`, stderr пустой.
- Тесты не удалялись. Добавлен `test_splitter_first_line_heading_is_not_preamble`. Сбойный тест ждёт пустой список.

## Замер

- HEAD 38929de08f62c099dc00c9a4a850f3691753edfd совпадает с origin/feat/agents-jev-doc-stale. В porcelain только этот файл вердикта.
- G1: 1163 passed, 1 skipped, rc 0, 105 с.
- G2: HEAD 313, origin/main 317, новых кодов 0. Четыре F841 есть только на main. Новые файлы: All checks passed.
- G3: 13 passed, rc 0.
- G4 на копии /var/tmp: смена метки красит тест (rc 1, 0.89 >= 0.7), возврат файла даёт 1 passed. Копия удалена, diff fixture пустой.
- G5: rc 0, `doc_stale: 88 stale of 88 sections (0 not_candidate), $0.000000, degraded=False`.
- `test_jev_doc_stale.py`: 15 passed.

## Предел

origin/main не предок: ветка позади на 4 коммита gc (кончик fa5e783). `git merge-tree` без конфликта. Платный прогон не повторялся, список attempt 1 остаётся.
