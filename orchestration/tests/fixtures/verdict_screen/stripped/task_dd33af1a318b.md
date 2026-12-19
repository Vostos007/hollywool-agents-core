## Итог: ПРИНЯТО (attempt 2, HEAD 38929de)

Оба пункта возврата attempt 1 закрыты коммитом 38929de. Сито Jev снова помечает те же два файла (doc_stale.py 0.84, test_jev_doc_stale.py 0.80). Нового воспроизводимого дефекта нет.

## Повтор двух замечаний

- Файл с `#` в первой строке: `split_sections` даёт `[(1, 'Заголовок'), (4, 'Второй')]`. Текст до заголовка по-прежнему `(preamble)`.
- Без ключа: rc 0, stdout ровно `doc_stale: 0 stale of 0 sections (0 not_candidate), $0.000000, degraded=True`, stderr пустой.
- Тесты не удалялись. Добавлен `test_splitter_first_line_heading_is_not_preamble`. Сбойный тест ждёт пустой список.

## Предел

origin/main не предок: ветка позади на 4 коммита gc (кончик fa5e783). `git merge-tree` без конфликта. Платный прогон не повторялся, список attempt 1 остаётся.
