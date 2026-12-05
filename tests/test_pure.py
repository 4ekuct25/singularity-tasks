"""Быстрые проверки: ни сети, ни токена.

Покрыто то, что ломается молча и на глаз не видно: разбор Quill-дельты (в карточке
окажется сырой JSON вместо текста), нормализация заголовков, ширина колонки
держателя, приоритет 0, порядок очереди и главный инвариант скилла — перенос в
колонку подтверждается ПЕРЕЧИТЫВАНИЕМ, а не кодом ответа.

Запуск: tests/run.py fast
"""

import argparse
import contextlib
import io
import json
import os
import datetime
import re
import ssl
import subprocess
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import support  # noqa: E402

sing = support.load_sing("sing_pure")


@contextlib.contextmanager
def quiet():
    """`die()` пишет в stderr — ловим текст вместо того, чтобы засорять вывод."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        yield err


def _orphan_task(tid, pid, title, checked=0, journal=None, removed=False,
                 tags=()):
    """Карта для OrphanCommandTest: только поля, которые читает скан и пре-чек."""
    return {"id": tid, "title": title, "projectId": pid, "checked": checked,
            "journalDate": journal, "removed": removed, "deleteDate": None,
            "isNote": False, "tags": list(tags)}


# --------------------------------------------------------------------- заметка


class NoteDeltaTest(unittest.TestCase):
    """Заметка хранится как Quill-delta. Приложение понимает ГОЛЫЙ МАССИВ операций;
    объект-обёртку `{"ops": [...]}` оно не разбирает и показывает сырой JSON."""

    def test_reads_all_three_shapes(self):
        self.assertEqual(sing.note_ops(None), [])
        self.assertEqual(sing.note_ops(""), [])
        # уже разобранный список
        self.assertEqual(sing.note_ops([{"insert": "x"}]), [{"insert": "x"}])
        # правильная форма — массив в строке
        self.assertEqual(sing.note_ops('[{"insert": "x"}]'), [{"insert": "x"}])
        # объект-обёртка: читаем, но сами так не пишем
        self.assertEqual(sing.note_ops('{"ops": [{"insert": "x"}]}'), [{"insert": "x"}])
        # legacy — простой текст, не JSON
        self.assertEqual(sing.note_ops("просто текст"), [{"insert": "просто текст"}])
        # JSON, но не дельта: 42 — валидный JSON и при этом не список и не объект
        self.assertEqual(sing.note_ops("42"), [{"insert": "42"}])
        # битый JSON не должен ронять команду
        self.assertEqual(sing.note_ops('[{"insert": '), [{"insert": '[{"insert": '}])

    def test_to_text_skips_non_text_ops(self):
        ops = [{"insert": "а"}, {"insert": {"image": "..."}}, "мусор", {"insert": "б"}]
        self.assertEqual(sing.note_to_text(ops), "аб")

    def test_append_writes_bare_array_not_object(self):
        """Главный инвариант: на выходе МАССИВ. Объект приложение не разберёт."""
        raw = sing.note_append(None, "текст")
        parsed = json.loads(raw)
        self.assertIsInstance(parsed, list)
        self.assertEqual(sing.note_to_text(raw), "текст\n")

    def test_append_normalises_object_form(self):
        """Пришла заметка в виде объекта — дописали и привели к массиву."""
        raw = sing.note_append('{"ops": [{"insert": "старое\\n"}]}', "новое")
        self.assertIsInstance(json.loads(raw), list)
        self.assertEqual(sing.note_to_text(raw), "старое\n\nновое\n")

    def test_append_separator_gives_exactly_one_blank_line(self):
        """Разделитель зависит от того, кончается ли прошлая операция переводом
        строки. Обе ветки обязаны дать ОДНУ пустую строку, а не две и не ноль."""
        with_nl = sing.note_append('[{"insert": "старое\\n"}]', "новое")
        without_nl = sing.note_append('[{"insert": "старое"}]', "новое")
        self.assertEqual(sing.note_to_text(with_nl), "старое\n\nновое\n")
        self.assertEqual(sing.note_to_text(without_nl), "старое\n\nновое\n")

    def test_label_is_a_separate_bold_op(self):
        """По метке `ПЛАН (agent:*)` cmd_done решает, бралась ли задача в работу."""
        raw = sing.note_append(None, "шаг", label="ПЛАН (agent:claude-tests)")
        ops = json.loads(raw)
        self.assertEqual(ops[0], {"insert": "ПЛАН (agent:claude-tests)",
                                  "attributes": {"bold": True}})
        self.assertEqual(ops[1], {"insert": ": "})
        self.assertIn("ПЛАН (", sing.note_to_text(raw))

    def test_bullets_hang_on_newline_not_on_text(self):
        """Блочный атрибут Quill вешается на "\\n". Перепутать легко, и тогда
        приложение нарисует абзац вместо списка."""
        ops = json.loads(sing.note_append(None, "- один\n* два\nобычная"))
        self.assertEqual(ops[0], {"insert": "один"})
        self.assertEqual(ops[1], {"insert": "\n", "attributes": {"list": "bullet"}})
        self.assertEqual(ops[2], {"insert": "два"})
        self.assertEqual(ops[3], {"insert": "\n", "attributes": {"list": "bullet"}})
        self.assertEqual(ops[4], {"insert": "обычная\n"})

    def test_display_marks_images_and_files_in_place(self):
        """Картинка из заметки не пропадает молча: на её месте пометка с путём в кэше
        десктопа, а нет в кэше — с подсказкой. note_to_text при этом не меняется."""
        ops = [{"insert": "до\n"},
               {"insert": {"image": {"fileId": "FL-aaaa-1234", "fileName": "shot.png"}}},
               {"insert": "\n"},
               {"insert": {"file": {"fileId": "FL-bbbb-5678", "fileName": "doc.pdf"}}},
               {"insert": {"divider": True}}, {"insert": "после\n"}]
        with tempfile.TemporaryDirectory() as d:
            folder = os.path.join(d, "1234", "FL-aaaa-1234")
            os.makedirs(folder)
            open(os.path.join(folder, "shot.png"), "wb").close()
            old, sing.APP_FILES_DIR = sing.APP_FILES_DIR, d
            try:
                text = sing.note_to_display(ops)
                files = sing.note_files(ops)
            finally:
                sing.APP_FILES_DIR = old
        shot = os.path.join(folder, "shot.png")
        self.assertEqual(text, f"до\n[картинка: shot.png → {shot}]\n"
                               "[файл: doc.pdf → нет в кэше десктопа — открой карточку в приложении]"
                               "после\n")
        self.assertEqual([(f["kind"], f["path"]) for f in files],
                         [("image", shot), ("file", None)])
        self.assertEqual(sing.note_to_text(ops), "до\n\nпосле\n")

    def test_display_finds_the_file_when_the_name_drifted(self):
        """Имя в заметке разошлось с файлом в кэше — в каталоге id лежит один файл."""
        ops = [{"insert": {"image": {"fileId": "FL-cccc-9999", "fileName": "old.png"}}}]
        with tempfile.TemporaryDirectory() as d:
            folder = os.path.join(d, "9999", "FL-cccc-9999")
            os.makedirs(folder)
            open(os.path.join(folder, "new.png"), "wb").close()
            old, sing.APP_FILES_DIR = sing.APP_FILES_DIR, d
            try:
                path = sing.note_files(ops)[0]["path"]
            finally:
                sing.APP_FILES_DIR = old
        self.assertEqual(path, os.path.join(folder, "new.png"))

    def test_display_picks_the_named_file_among_several(self):
        """Файлов в каталоге несколько — берётся тот, что назван в заметке."""
        ops = [{"insert": {"image": {"fileId": "FL-dddd-0001", "fileName": "b.png"}}}]
        with tempfile.TemporaryDirectory() as d:
            folder = os.path.join(d, "0001", "FL-dddd-0001")
            os.makedirs(folder)
            for name in ("a.png", "b.png"):
                open(os.path.join(folder, name), "wb").close()
            old, sing.APP_FILES_DIR = sing.APP_FILES_DIR, d
            try:
                path = sing.note_files(ops)[0]["path"]
            finally:
                sing.APP_FILES_DIR = old
        self.assertEqual(path, os.path.join(folder, "b.png"))

    def test_dump_keeps_cyrillic_readable(self):
        self.assertIn("привет", sing.note_dump([{"insert": "привет"}]))


class NoteReplaceTest(unittest.TestCase):
    """note_replace — ядро `note-edit`: замена ОДНОГО вхождения в ops Quill-delta.

    Гейт «ровно 1 вхождение» держится здесь: замена по первому вхождению при двух
    и больше угадывала бы, какую строку человек имел в виду (T-d22670bd).
    """

    def test_single_op_replacement(self):
        ops = [{"insert": "одна строка\n"}, {"insert": "две строки\n"}]
        out = sing.note_replace(ops, "одна", "три")
        self.assertEqual(out, [{"insert": "три строка\n"}, {"insert": "две строки\n"}])

    def test_not_found_returns_none(self):
        self.assertIsNone(sing.note_replace([{"insert": "текст\n"}], "нет", "x"))

    def test_two_occurrences_return_none(self):
        ops = [{"insert": "дубль\n"}, {"insert": "дубль\n"}]
        self.assertIsNone(sing.note_replace(ops, "дубль", "x"))

    def test_spanning_ops_keeps_the_tail(self):
        ops = [{"insert": "пре "}, {"insert": "жирное", "attributes": {"bold": True}},
               {"insert": " пост\n"}]
        out = sing.note_replace(ops, "пре жирное", "новое")
        self.assertEqual(out, [{"insert": "новое"}, {"insert": " пост\n"}],
                         "оп, где вхождение заканчивается, обязан сохранить хвост")

    def test_spanning_ops_middle_dropped(self):
        ops = [{"insert": "а"}, {"insert": "б"}, {"insert": "в"}, {"insert": "г\n"}]
        out = sing.note_replace(ops, "бв", "X")
        self.assertEqual(out, [{"insert": "а"}, {"insert": "X"}, {"insert": "г\n"}])

    def test_match_at_text_boundaries(self):
        ops = [{"insert": "начало\n"}, {"insert": "конец\n"}]
        self.assertEqual(sing.note_replace(ops, "начало", "Н1"),
                         [{"insert": "Н1\n"}, {"insert": "конец\n"}])
        self.assertEqual(sing.note_replace(ops, "конец", "К2"),
                         [{"insert": "начало\n"}, {"insert": "К2\n"}])

    def test_deletion_with_empty_new(self):
        ops = [{"insert": "лишнее слово тут\n"}]
        out = sing.note_replace(ops, "лишнее ", "")
        self.assertEqual(out, [{"insert": "слово тут\n"}])

    def test_attributes_of_the_start_op_survive(self):
        ops = [{"insert": "жирная строка\n", "attributes": {"bold": True}}]
        out = sing.note_replace(ops, "жирная", "новая")
        self.assertEqual(out, [{"insert": "новая строка\n",
                                "attributes": {"bold": True}}])

    def test_embeds_stay_untouched(self):
        img = {"insert": {"image": {"fileId": "FL-aaaa-1234", "fileName": "a.png"}}}
        ops = [{"insert": "до\n"}, img, {"insert": "после\n"}]
        out = sing.note_replace(ops, "после", "после-то")
        self.assertEqual(out[1], img, "встроенная картинка уехала")
        self.assertEqual(sing.note_to_text(out), "до\nпосле-то\n")


class WallWarningTest(unittest.TestCase):
    """Стена в карточке: длинный абзац без единой строки списка.

    Замер по живым карточкам проекта (tools/note-format-audit.py, снапшот
    2026-09-19): 68 из 76 записей агентов без маркеров, 38 из 76 — сплошным
    абзацем. Предупреждение обязано краснеть ровно на таких и молчать на
    нормально оформленных, иначе его перестанут читать.
    """

    WALL = "факт про замер, " * 40          # ~640 символов, одна строка
    # Каждая строка списка сама длиннее порога: иначе проверка проходила бы по
    # длине, не задев ветку «есть маркер», и сломанный разбор маркеров не ловила.
    LIST = ("итог одной фразой\n"
            + "- " + "факт с числом, " * 40 + "\n"
            + "- " + "ещё факт, " * 40)

    def test_long_single_paragraph_warns(self):
        msg = sing.wall_warning(self.WALL, "результат")
        self.assertIsNotNone(msg)
        self.assertIn("результат", msg)
        self.assertIn(str(len(self.WALL.strip())), msg)

    def test_bulleted_text_is_silent_even_when_long(self):
        self.assertGreater(len(self.LIST), sing.WALL_CHARS)
        self.assertIsNone(sing.wall_warning(self.LIST))

    def test_star_bullet_counts_too(self):
        self.assertIsNone(sing.wall_warning("итог\n* " + "факт, " * 100))

    def test_short_text_is_silent(self):
        self.assertIsNone(sing.wall_warning("починено, тесты 19/19"))
        self.assertIsNone(sing.wall_warning(""))
        self.assertIsNone(sing.wall_warning(None))

    def test_measures_longest_paragraph_not_total_length(self):
        """Шесть коротких строк — не стена, хотя сумма больше порога.

        Порог на сумме ругался бы на нормально разбитый отчёт, и предупреждение
        стало бы фоном.
        """
        many_short = "\n".join(["строка отчёта с числом 42, коротко"] * 20)
        self.assertGreater(len(many_short), sing.WALL_CHARS)
        self.assertIsNone(sing.wall_warning(many_short))

    def test_warning_is_printed_not_raised(self):
        """Предупреждение не роняет команду: гейт в середине работы дороже
        некрасивой карточки."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sing.warn_wall(self.WALL, "план")
        self.assertIn("стена", out.getvalue())
        self.assertIn("план", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sing.warn_wall("коротко")
        self.assertEqual("", out.getvalue())

    def test_warning_labeled_not_a_refusal(self):
        """Подсказка на хвосте вывода add прочитана как ОТКАЗ (27.10, T-12a7842d):
        агент повторил команду и почти завёл дубль. Пометки «предупреждение»
        и «команда выполнена» обязательны — без них текст по форме
        неотличим от die-отказа."""
        msg = sing.wall_warning(self.WALL, "постановка")
        self.assertIn("предупреждение", msg)
        self.assertIn("не отказ", msg)
        self.assertIn("выполнена", msg)


class AddCreatedFirstTest(unittest.TestCase):
    """Вывод add однозначен (T-12a7842d): строка «создана в колонке» — первая
    в выводе после создания, а предупреждения (поле не взято, стена в заметке) —
    после неё. Предупреждение на первом месте читается как отказ, и агент
    повторяет команду: 27.10 так чуть не появился дубль.

    Сетевые вызовы подменены в процессе (command_config, board_tasks, request,
    move_to_column) — остальное в cmd_add чистые функции, сеть и токен не нужны.
    """

    TID = "T-12345678-1234-5678-1234-123456789abc"
    WALL = "факт про замер, " * 40

    def _run_add(self, priority=None):
        cfg = {"projectId": "P-1", "columns": {"todo": "KS-P-1-TODO"}}
        args = argparse.Namespace(
            title="zz-тест вывода", note=self.WALL, column="todo",
            priority=priority, deadline=None, start=None,
            parent=None, group=None, new_group=False,
            dup_ok=False, no_note=False)

        def fake_request(method, path, query=None, body=None, soft=False):
            self.assertEqual((method, path), ("POST", "/task"))
            # ответа без priority: prio_of отдаст 1, и запрошенный 0
            # сочтётся «не применён» — путь предупреждения «трекер не взял»
            return {"id": self.TID, "title": "zz-тест вывода"}

        with mock.patch.object(sing, "command_config",
                               return_value=(cfg, None)), \
                mock.patch.object(sing, "board_tasks", return_value=[]), \
                mock.patch.object(sing, "request", side_effect=fake_request), \
                mock.patch.object(sing, "move_to_column",
                                  return_value="KS-P-1-TODO"), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            sing.cmd_add(args)
        return out.getvalue()

    def test_created_line_is_first_with_wall_note(self):
        text = self._run_add()
        first = text.splitlines()[0]
        self.assertTrue(
            first.startswith(f"{self.TID}: создана в колонке 'todo'"),
            f"первая строка не о создании: {first!r}")
        created = text.index("создана в колонке")
        self.assertLess(created, text.index("стена"))
        self.assertNotIn("⚠", text[:created],
                         "предупреждение до строки успеха читается как отказ")

    def test_dropped_field_warning_stays_after_created_line(self):
        text = self._run_add(priority=0)
        self.assertIn("трекер не взял", text)
        created = text.index("создана в колонке")
        dropped = text.index("трекер не взял")
        wall = text.index("стена")
        first = text.splitlines()[0]
        self.assertTrue(
            first.startswith(f"{self.TID}: создана в колонке 'todo'"),
            f"первая строка не о создании: {first!r}")
        self.assertLess(created, dropped,
                        "предупреждение о поле раньше строки успеха")
        self.assertLess(dropped, wall)


class FuzzyAddDupTest(unittest.TestCase):
    """add: близкий дубль открытого заголовка (переформулировка) —
    предупреждение с названием и полной ссылкой, а не отказ (T-09b1cad9):
    решение создать — за человеком, ложный отказ блокировал бы легитимную
    близкую карточку.

    Порог прижат живым замером (setup-qwencode, 2026-10-29) с ДВУХ сторон:
    максимальный overlap легитимных серий (разные PR/тикет) — 0.79, лежит
    НИЖЕ порога; близкая переформулировка — 0.875, ВЕРХЕ. Сдвинуть
    FUZZY_TITLE_THRESHOLD за (0.79, 0.875) — тест краснеет.
    """

    EXIST = "T-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    LINK = f"https://web.singularity-app.com/#/?&id={EXIST}"
    TID = "T-12345678-1234-5678-1234-123456789abc"

    SERIES_A = ("Прогнать Windows-ногу PR #14335 на UTM Win-VM "
                "(head fee106a072) и обновить Tested-on в теле PR")
    SERIES_B = ("Прогнать Windows-ногу PR #15815 на UTM Win-VM "
                "(head 4eeed491d8) и обновить Tested-on в теле PR")
    REPHRASED = ("Довести Windows-ногу PR fix/approval-double-scrollbar "
                 "на UTM Win-VM и опубликовать issue и PR")
    REPHRASED2 = ("Докончить Windows-ногу PR fix/approval-double-scrollbar "
                  "на UTM Win-VM и опубликовать issue и PR")

    def test_threshold_window_pinned_by_live_data(self):
        """Легитимная серия (разные PR) — ниже порога, близкая
        переформулировка — выше. Ниже 0.79 предупреждения начнут летать
        на серии, выше 0.875 перестанут ловить переформулировки."""
        self.assertLess(sing.fuzzy_title_overlap(self.SERIES_A, self.SERIES_B),
                        sing.FUZZY_TITLE_THRESHOLD)
        self.assertGreaterEqual(
            sing.fuzzy_title_overlap(self.REPHRASED, self.REPHRASED2),
            sing.FUZZY_TITLE_THRESHOLD)

    def test_overlap_values(self):
        # то же множество слов в другом порядке — 1.0
        self.assertEqual(sing.fuzzy_title_overlap(
            "Довести PR и опубликовать issue",
            "Опубликовать issue и довести PR"), 1.0)
        # общих токенов нет
        self.assertEqual(sing.fuzzy_title_overlap(
            "Обновить тесты", "Закрыть ветку"), 0.0)
        # пунктуационный вариант: множества совпали, а точный дубль их
        # НЕ видит — ровно то, мимо чего проходит same_title
        self.assertEqual(sing.fuzzy_title_overlap(
            "опубликовать issue/pr", "опубликовать issue+PR"), 1.0)
        self.assertFalse(sing.same_title("опубликовать issue/pr",
                                         "опубликовать issue+PR"))

    def test_fuzzy_twins_skips_closed_and_recurring(self):
        t_open = {"id": "T-1", "title": self.REPHRASED, "checked": 0}
        t_done = {"id": "T-2", "title": self.REPHRASED, "checked": 1}
        t_recur = {"id": "T-3", "title": self.REPHRASED, "checked": 0,
                   "recurrenceGeneratorId": "R-1"}
        self.assertEqual(sing.fuzzy_twins([t_open, t_done, t_recur],
                                          self.REPHRASED2), [t_open])

    def _run_add(self, board, title, dup_ok=False):
        cfg = {"projectId": "P-1", "columns": {"todo": "KS-P-1-TODO"}}
        args = argparse.Namespace(
            title=title, note="коротко", column="todo",
            priority=None, deadline=None, start=None,
            parent=None, group=None, new_group=False,
            dup_ok=dup_ok, no_note=False)

        def fake_request(method, path, query=None, body=None, soft=False):
            # GET — только на пути отказа точного двойника (column_map берёт
            # колонки для пометки); на успехе add GET не шлёт вовсе
            if method == "GET":
                return {}
            self.assertEqual((method, path), ("POST", "/task"))
            return {"id": self.TID, "title": title}

        with mock.patch.object(sing, "command_config",
                               return_value=(cfg, None)), \
                mock.patch.object(sing, "board_tasks", return_value=board), \
                mock.patch.object(sing, "request", side_effect=fake_request), \
                mock.patch.object(sing, "move_to_column",
                                  return_value="KS-P-1-TODO"), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            sing.cmd_add(args)
        return out.getvalue()

    def test_warning_with_name_and_link_before_creation(self):
        board = [{"id": self.EXIST, "title": self.REPHRASED, "checked": 0}]
        text = self._run_add(board, self.REPHRASED2)
        created = text.index("создана в колонке")
        warn = text.index("похожая уже открыта")
        self.assertLess(warn, created,
                        "предупреждение после строки успеха читается как отказ")
        # название и полная ссылка на существующую карточку
        self.assertIn("Довести Windows-ногу PR", text[:created])
        self.assertIn(self.LINK, text[:created])
        # строка успеха сразу за предупреждением и после неё — без «⚠»:
        # предсозданные предупреждения легальны (как у закрытого двойника),
        # постсозданные — читаются как отказ
        line_start = text.rfind("\n", 0, created) + 1
        self.assertEqual(text[line_start:created], f"{self.TID}: ")
        self.assertNotIn("⚠", text[line_start:])

    def test_series_pair_not_warned(self):
        """Легитимная серия (другой PR, другой head) — предупреждения нет:
        порог подобран, чтобы на сериях не срабатывать."""
        board = [{"id": self.EXIST, "title": self.SERIES_A, "checked": 0}]
        text = self._run_add(board, self.SERIES_B)
        self.assertNotIn("похожая уже открыта", text)
        self.assertIn(f"{self.TID}: создана в колонке 'todo'", text)

    def test_dup_ok_suppresses_fuzzy_warning(self):
        """--dup-ok гасит ВСЮ проверку, включая fuzzy: это обещано в самом
        тексте предупреждения."""
        board = [{"id": self.EXIST, "title": self.REPHRASED, "checked": 0}]
        text = self._run_add(board, self.REPHRASED2, dup_ok=True)
        self.assertNotIn("похожая уже открыта", text)
        self.assertIn(f"{self.TID}: создана в колонке 'todo'", text)

    def test_exact_open_twin_still_refused(self):
        """Точный дубль — по-прежнему отказ: fuzzy-проверка его не поглотила."""
        board = [{"id": self.EXIST, "title": "Обновить тесты", "checked": 0}]
        with quiet(), self.assertRaises(SystemExit):
            self._run_add(board, "обновить  тесты")


class ResolveTaskIdTest(unittest.TestCase):
    """Короткий префикс id задачи: разрешение среди задач привязанного проекта.

    Сервер на коротком id отвечает 404, неотличимым от сбоя API, поэтому
    main() разрешает префикс в полный UUID до диспетчеризации (T-22e9cfc2).
    Полный UUID ходит как есть — без доп. запроса.
    """

    TASKS = [
        {"id": "T-dc271f60-aaaa-bbbb-cccc-000000000001", "title": "alpha"},
        {"id": "T-dc271f61-aaaa-bbbb-cccc-000000000002", "title": "alpha 2"},
        {"id": "T-22e9cfc2-e466-4a9e-98a7-3eae9a5fe34a", "title": "beta"},
        {"id": "T-11111111-2222-3333-4444-555555555555", "title": "удалена",
         "removed": True},
    ]
    _UNSET = object()

    def _resolve(self, ref, tasks=None, cfg=_UNSET):
        """resolve_task_id с замещённой границей: привязка + листинг проекта."""
        if tasks is None:
            tasks = self.TASKS
        if cfg is self._UNSET:
            cfg = {"projectId": "P-1"}

        def fake_paged(path, key, query=None, **kw):
            return [dict(t) for t in tasks] if path == "/task" else []

        with mock.patch.object(sing, "load_config",
                               return_value=(cfg, None)), \
                mock.patch.object(sing, "paged",
                                  side_effect=fake_paged) as paged_p, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                result = sing.resolve_task_id(ref)
            except SystemExit as e:
                result = e
        return result, err.getvalue(), paged_p

    def test_full_uuid_passes_through_without_fetch(self):
        full = "T-dc271f60-aaaa-bbbb-cccc-000000000001"
        result, _err, paged_p = self._resolve(full)
        self.assertEqual(result, full)
        paged_p.assert_not_called()   # полного id не требует доп. запроса

    def test_unique_prefix_resolves_to_full_id(self):
        result, err, _p = self._resolve("T-dc271f60")
        self.assertEqual(result, "T-dc271f60-aaaa-bbbb-cccc-000000000001")
        self.assertIn("разрешено как T-dc271f60-aaaa-bbbb-cccc-000000000001",
                      err)

    def test_ambiguous_prefix_refuses_with_candidates(self):
        result, err, _p = self._resolve("T-dc271f")
        self.assertIsInstance(result, SystemExit)
        self.assertEqual(result.code, 1)
        # оба кандидата названы полными id — по ним и выбирают
        self.assertIn("T-dc271f60-aaaa-bbbb-cccc-000000000001", err)
        self.assertIn("T-dc271f61-aaaa-bbbb-cccc-000000000002", err)
        self.assertIn("sing.py list", err)

    def test_no_match_refuses_with_hint(self):
        result, err, _p = self._resolve("T-zzzzzzzz")
        self.assertIsInstance(result, SystemExit)
        self.assertIn("не найдена", err)
        self.assertIn("sing.py list", err)

    def test_removed_task_is_not_a_candidate(self):
        # удалённая задача с уникальным префиксом — не кандидат, а «не найдена»
        result, err, _p = self._resolve("T-11111111")
        self.assertIsInstance(result, SystemExit)
        self.assertIn("не найдена", err)

    def test_no_binding_refuses_before_fetch(self):
        result, err, paged_p = self._resolve("T-dc271f60", cfg=None)
        self.assertIsInstance(result, SystemExit)
        self.assertIn("не привязан", err)
        paged_p.assert_not_called()

    def test_main_resolves_short_id_before_dispatch(self):
        """Хук в main(): короткая id доходит до команды уже полной UUID."""
        full = "T-dc271f60-aaaa-bbbb-cccc-000000000001"

        def fake_paged(path, key, query=None, **kw):
            return [dict(t) for t in self.TASKS] if path == "/task" else []

        with mock.patch.object(sing, "load_config",
                               return_value=({"projectId": "P-1"}, None)), \
                mock.patch.object(sing, "paged", side_effect=fake_paged), \
                mock.patch.object(sys, "argv",
                                  ["sing.py", "show", "T-dc271f60"]), \
                mock.patch.object(sing, "cmd_show") as show_p, \
                mock.patch.object(sing, "warn_if_skill_drifted"), \
                contextlib.redirect_stderr(io.StringIO()):
            sing.main()
        show_p.assert_called_once()
        self.assertEqual(show_p.call_args[0][0].id, full)


class BareTaskIdTest(unittest.TestCase):
    """Голый id задачи в тексте для человека: полный UUID получает ссылку в
    точке, где текст становится заметкой, короткому — предупреждение.
    Механизм, а не память модели: карточку прочтёт человек, и открыть голый
    id нечем (T-87f44fac, инцидент — голый T-... в блоке РЕЗУЛЬТАТ)."""

    FULL = "T-12345678-1234-5678-1234-56789abcdef0"
    FULL2 = "T-abcdef12-abcd-1234-abcd-123456789abc"
    LINK = f"https://web.singularity-app.com/#/?&id={FULL}"

    def test_bare_full_id_gets_a_link(self):
        new, n = sing.linkify_bare_task_ids(
            f"дубль карточки {self.FULL} — работа продолжается там")
        self.assertEqual(n, 1)
        self.assertIn(f"{self.FULL} ({self.LINK})", new)

    def test_two_bare_ids_both_get_links(self):
        new, n = sing.linkify_bare_task_ids(f"{self.FULL} и {self.FULL2}")
        self.assertEqual(n, 2)
        self.assertIn(f"({sing.task_link(self.FULL2)})", new)

    def test_id_inside_url_is_untouched(self):
        self.assertEqual(sing.linkify_bare_task_ids(self.LINK), (self.LINK, 0))

    def test_id_followed_by_task_url_is_untouched(self):
        text = f"{self.FULL} {self.LINK}"
        self.assertEqual(sing.linkify_bare_task_ids(text), (text, 0))

    def test_id_followed_by_parenthesized_task_url_is_untouched(self):
        text = f"{self.FULL} ({self.LINK})"
        self.assertEqual(sing.linkify_bare_task_ids(text), (text, 0))

    def test_other_url_next_to_id_is_not_its_link(self):
        text = f"{self.FULL} см. https://example.com/x"
        new, n = sing.linkify_bare_task_ids(text)
        self.assertEqual(n, 1)
        self.assertIn(f"({self.LINK})", new)

    def test_short_prefix_is_not_rewritten(self):
        text = "дубль T-12345678"
        self.assertEqual(sing.linkify_bare_task_ids(text), (text, 0))
        full, short = sing.bare_task_ids(text)
        self.assertEqual(full, ())
        self.assertEqual(short, ("T-12345678",))

    def test_note_append_carries_the_link(self):
        dump = sing.note_append(None, f"дубль {self.FULL}")
        self.assertIn(self.LINK, dump)

    def test_warn_prints_for_bare_full(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sing.warn_bare_ids(f"дубль {self.FULL}")
        self.assertIn("без ссылки", out.getvalue())

    def test_warn_prints_for_short_prefix(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sing.warn_bare_ids("дубль T-12345678")
        self.assertIn("короткий", out.getvalue())

    def test_warn_is_silent_when_everything_is_linked(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sing.warn_bare_ids(f"{self.FULL} ({self.LINK})")
        self.assertEqual("", out.getvalue())

    # Suffixed-id экземпляра серии: id шаблона + «-ГГГГММДД». Весь токен —
    # ОДИН id (операционные поля — references/ops.md «Повторяющиеся серии»);
    # старая версия паттерна матчила базовый UUID внутри и вставляла ссылку
    # СРЕДИ id (05.12, multihop: «T-…(url)…-20261130», дважды за сессию).
    SUFFIXED = f"{FULL}-20261130"
    SUFFIXED_LINK = f"https://web.singularity-app.com/#/?&id={FULL}-20261130"

    def test_suffixed_series_id_gets_link_after_suffix(self):
        new, n = sing.linkify_bare_task_ids(f"…на {self.SUFFIXED}")
        self.assertEqual(n, 1)
        self.assertIn(f"{self.SUFFIXED} ({self.SUFFIXED_LINK})", new,
                      "ссылка обязана стоять ПОСЛЕ суффикса и вести на "
                      "инстанс, а не врываться среди id")

    def test_suffixed_id_already_linked_is_untouched(self):
        text = f"{self.SUFFIXED} ({self.SUFFIXED_LINK})"
        self.assertEqual(sing.linkify_bare_task_ids(text), (text, 0))

    def test_suffixed_short_form_still_untouched(self):
        # Короткая форма (8hex + дата) — задокументированное поведение:
        # ни ссылки, ни предупреждения (ссылку не построить, человек найдёт
        # инстанс по board/list). Фикс полной формы её не задет.
        text = "инстанс T-12345678-20261130"
        self.assertEqual(sing.linkify_bare_task_ids(text), (text, 0))
        full, short = sing.bare_task_ids(text)
        self.assertEqual(full, ())
        self.assertEqual(short, ())


# --------------------------------------------------------------------- заголовки


class TitleTest(unittest.TestCase):
    """Клиент приложения оборачивает похожее на домен в <a href>, и после
    синхронизации тот же заголовок перестаёт совпадать побайтно."""

    def test_plain_unwraps_links_only(self):
        self.assertEqual(
            sing.plain('<a href="http://banlist-ufm-cft.md">banlist-ufm-cft.md</a>'),
            "banlist-ufm-cft.md")
        self.assertEqual(sing.plain(None), "")
        # угловые скобки сами по себе — осмысленный текст задачи, не разметка
        self.assertEqual(sing.plain("Live-check FR12: <details> → expand"),
                         "Live-check FR12: <details> → expand")
        self.assertEqual(sing.plain("<ac:structured-macro> в заголовке"),
                         "<ac:structured-macro> в заголовке")

    def test_same_title_ignores_html_case_and_spaces(self):
        self.assertTrue(sing.same_title(
            'Проверить <a href="http://ex.md">ex.md</a>', "проверить  ex.md"))
        self.assertTrue(sing.same_title("  A  B  ", "a b"))
        self.assertFalse(sing.same_title("Проверить ex.md", "Проверить ex.com"))
        self.assertTrue(sing.same_title(None, ""))


class DupTwinsTest(unittest.TestCase):
    """Кого `add` считает двойником (T-cf565316).

    До этой правки двойник искался только среди открытых задач: уже сделанную
    работу агент заводил заново, а отказ писал «уже открыта». Разделение на
    «открытые — отказ» и «закрытые — предупреждение» и есть поведение, поэтому
    оно проверяется отдельно от команды.
    """

    OPEN = {"id": "T-open", "title": "Починить X", "checked": 0}
    DONE = {"id": "T-done", "title": "починить  X", "checked": 1}
    # закрытие и дневник — РАЗНЫЕ состояния: архив проекта уносит и незакрытое
    ARCHIVED_UNCHECKED = {"id": "T-arch", "title": "Починить X", "checked": 0,
                          "journalDate": "2026-09-13T23:15:30.158Z"}

    def test_open_twin_and_closed_twin_land_in_different_baskets(self):
        opened, done = sing.dup_twins(
            [self.OPEN, self.DONE, {"id": "T-other", "title": "Другое"}],
            "починить x")
        self.assertEqual([t["id"] for t in opened], ["T-open"])
        self.assertEqual([t["id"] for t in done], ["T-done"])

    def test_archived_without_checked_counts_as_closed(self):
        """`journalDate` без `checked` — не открытая задача: в очередь её не
        вернуть, и предлагать «продолжи её» бессмысленно."""
        opened, done = sing.dup_twins([self.ARCHIVED_UNCHECKED], "Починить X")
        self.assertEqual(opened, [])
        self.assertEqual([t["id"] for t in done], ["T-arch"])

    def test_recurring_instances_are_not_closed_twins(self):
        """Экземпляр серии совпадает по заголовку ВСЕГДА — предупреждение на
        каждом приучает его игнорировать. На живой доске все три группы
        одинаковых заголовков — это серии."""
        pool = [{"id": "T-gen-20260917", "title": "Ротация логов", "checked": 1,
                 "journalDate": "2026-09-17T21:00:00.000Z",
                 "recurrenceGeneratorId": "T-gen"},
                {"id": "T-gen", "title": "Ротация логов", "checked": 1,
                 "recurrence": {"type": "daily"}}]
        opened, done = sing.dup_twins(pool, "Ротация логов")
        self.assertEqual((opened, done), ([], []))

    def test_open_instance_of_a_series_is_still_an_open_twin(self):
        """Открытый экземпляр уже стоит на доске — заводить его заново незачем,
        и прежний отказ здесь остаётся правильным ответом."""
        opened, done = sing.dup_twins(
            [{"id": "T-gen-20260921", "title": "Ротация логов", "checked": 0,
              "recurrenceGeneratorId": "T-gen"}], "Ротация логов")
        self.assertEqual([t["id"] for t in opened], ["T-gen-20260921"])
        self.assertEqual(done, [])


class ClosedMarkTest(unittest.TestCase):
    """Даты закрытия у задачи нет ни одной (api.md): `complete`=0,
    `completeLast`=null у всех 55 закрытых живой доски. Поэтому фраза обязана
    называть источник даты, а не выдавать её за дату закрытия."""

    def test_journal_date_is_shown_as_the_journal_date(self):
        day = support.utc_of_local(datetime.date(2026, 9, 14), 10)
        self.assertEqual(sing.closed_mark({"journalDate": day}),
                         "в дневнике с 2026-09-14")

    def test_without_journal_falls_back_to_the_last_edit(self):
        """`modificatedDate` — epoch МС строкой, а не ISO: срез строки и
        `local_date()` дали бы здесь мусор."""
        stamp = datetime.datetime(2026, 9, 18, 15, 0).timestamp()
        self.assertEqual(sing.closed_mark({"modificatedDate": str(int(stamp * 1000))}),
                         "последняя правка 2026-09-18")

    def test_no_dates_at_all_says_so(self):
        self.assertEqual(sing.closed_mark({"id": "T-x"}),
                         "когда закрыта — трекер не говорит")


# --------------------------------------------------------------------- доска


class BoardHolderTest(unittest.TestCase):

    def test_pad_keeps_columns_aligned(self):
        pad = sing.board_pad({"T-1": "@codex", "T-2": "@qwen"})
        self.assertEqual(len(pad("@codex")), len(pad(None)))
        self.assertEqual(len(pad("@qwen")), len(pad(None)))
        self.assertTrue(pad("@codex").startswith("  @codex"))

    def test_pad_without_holders_adds_nothing(self):
        """Тегов на доске нет — вывод обязан совпасть с прежним байт в байт."""
        self.assertEqual(sing.board_pad({})("что угодно"), "  ")
        self.assertEqual(sing.board_pad({})(None), "  ")

    def test_pad_truncates_long_name_without_shifting_board(self):
        long = "@" + "x" * 40
        pad = sing.board_pad({"T-1": long})
        self.assertEqual(len(pad(long)), sing.HOLDER_COL_MAX + 4)
        self.assertTrue(pad(long).strip().endswith("…"))
        self.assertEqual(len(pad(None)), len(pad(long)))

    def test_holders_skips_tag_request_when_no_tags(self):
        """Доска нового проекта не должна дорожать ради заведомо пустой колонки."""
        calls = []
        self.addCleanup(setattr, sing, "paged", sing.paged)
        sing.paged = lambda *a, **kw: calls.append(a) or []
        self.assertEqual(sing.board_holders([{"id": "T-1"}, {"id": "T-2", "tags": []}]), {})
        self.assertEqual(calls, [], "лишний GET /tag на доске без тегов")

    def test_holders_lists_agents_sorted_and_ignores_other_tags(self):
        self.addCleanup(setattr, sing, "paged", sing.paged)
        sing.paged = lambda *a, **kw: [
            {"id": "A-1", "title": "agent:zeta"},
            {"id": "A-2", "title": "agent:alpha"},
            {"id": "A-3", "title": "важное"},
        ]
        holders = sing.board_holders([
            {"id": "T-1", "tags": ["A-1", "A-2", "A-3"]},
            {"id": "T-2", "tags": ["A-3"]},
        ])
        self.assertEqual(holders, {"T-1": "@alpha,zeta"})


class BoardLayoutTest(unittest.TestCase):
    """Раскладка доски по ролям. Ловушка, ради которой тест написан: ключ None в
    `by_col` — это задачи ВНЕ колонок, и роль, которой нет в привязке, получала
    именно их (T-278ad639). Доска показывала задачи, которых в этой колонке нет."""

    STATUSES = {"KS-T": "Новые", "KS-W": "В работе", "KS-D": "Готово",
                "KS-B": "Заблокировано"}

    def _by_col(self):
        return {
            "KS-T": [{"id": "T-1", "title": "в очереди"}],
            None: [{"id": "T-loose1", "title": "вне колонок"},
                   {"id": "T-loose2", "title": "вне колонок 2"}],
        }

    def _cfg(self, **columns):
        return {"projectId": "P-x", "columns": columns}

    def test_unbound_role_gets_nothing_not_the_loose_tasks(self):
        cfg = self._cfg(todo="KS-T", wip="KS-W", done="KS-D", blocked="KS-B")
        layout = {role: (cid, name, items)
                  for role, cid, name, items, _ in
                  sing.board_layout(cfg, self._by_col(), self.STATUSES, 10)}
        cid, name, items = layout["review"]
        self.assertIsNone(cid)
        self.assertEqual(items, [], "роль без колонки забрала задачи вне колонок")
        self.assertEqual(name, sing.UNBOUND_COLUMN)
        # соседние роли не пострадали
        self.assertEqual([t["id"] for t in layout["todo"][2]], ["T-1"])
        self.assertEqual(layout["todo"][1], "Новые")

    def test_every_missing_role_is_empty_not_a_copy_of_the_same_list(self):
        """Пустая привязка — пять ролей, и ни одна не повторяет чужой список."""
        layout = sing.board_layout(self._cfg(), self._by_col(), self.STATUSES, 10)
        self.assertEqual([r for r, *_ in layout], sing.COLUMN_ORDER)
        self.assertEqual([len(items) for *_, items, _ in layout], [0] * 5)

    def test_bound_role_with_dead_column_keeps_its_tasks(self):
        """Колонка в привязке есть, а в трекере её уже нет: это другой случай,
        задачи по ней показываем (их и чинить), а диагноз ставит doctor."""
        cfg = self._cfg(review="KS-GONE")
        by_col = dict(self._by_col(), **{"KS-GONE": [{"id": "T-9", "title": "x"}]})
        role, cid, name, items, _ = sing.board_layout(cfg, by_col, self.STATUSES, 10)[2]
        self.assertEqual((role, cid, name), ("review", "KS-GONE", "?"))
        self.assertEqual([t["id"] for t in items], ["T-9"])

    def test_done_is_cut_by_limit_but_count_stays_full(self):
        cfg = self._cfg(done="KS-D")
        by_col = {"KS-D": [{"id": f"T-{i}", "modificatedDate": f"2026-01-0{i}"}
                           for i in range(1, 5)]}
        *_, items, shown = sing.board_layout(cfg, by_col, self.STATUSES, 2)[3]
        self.assertEqual(len(items), 4, "счётчик колонки обязан считать все")
        self.assertEqual([t["id"] for t in shown], ["T-4", "T-3"], "показаны не свежие")


class ClosedInQueueTest(unittest.TestCase):
    """Закрытая задача со связкой на колонку очереди (todo/wip) — аномалия,
    а не содержимое: очередь её не выдаёт (pool_from по открытым), и счётчик
    «Новые» обязан равняться очереди (T-50a3e7d1; живой случай 20.09 —
    экземпляр серии закрыт и в дневнике, связка на TODO)."""

    def _cfg(self, **columns):
        return {"projectId": "P-x", "columns": columns}

    def test_closed_on_todo_leaves_the_column_and_is_reported(self):
        by_col = {"KS-T": [{"id": "T-open", "checked": 0},
                           {"id": "T-closed", "checked": 1}]}
        cfg = self._cfg(todo="KS-T", wip="KS-W", done="KS-D")
        _, anomalies = sing.split_closed_in_queue(by_col, cfg)
        self.assertEqual([t["id"] for t in by_col["KS-T"]], ["T-open"],
                         "счётчик «Новые» обязан равняться очереди")
        self.assertEqual([(r, c, t["id"]) for r, c, t in anomalies],
                         [("todo", "KS-T", "T-closed")])

    def test_journal_date_counts_as_closed_even_without_checked(self):
        by_col = {"KS-W": [{"id": "T-j", "journalDate": "2026-09-01T00:00:00.000Z"}]}
        cfg = self._cfg(todo="KS-T", wip="KS-W")
        by, anomalies = sing.split_closed_in_queue(by_col, cfg)
        self.assertEqual(by["KS-W"], [])
        self.assertEqual([(r, t["id"]) for r, _c, t in anomalies],
                         [("wip", "T-j")])

    def test_closed_in_done_is_not_touched(self):
        """Граница карты: закрытые в «Готово» остаются в колонке — доска
        показывает сделанное, иначе агент заводит работу заново."""
        by_col = {"KS-D": [{"id": "T-done", "checked": 1,
                            "journalDate": "2026-09-01T00:00:00.000Z"}]}
        cfg = self._cfg(todo="KS-T", done="KS-D")
        by, anomalies = sing.split_closed_in_queue(by_col, cfg)
        self.assertEqual(anomalies, [])
        self.assertEqual([t["id"] for t in by["KS-D"]], ["T-done"])

    def test_unbound_queue_role_keeps_its_column_intact(self):
        """Роль без колонки в привязке: про её колонку доска не знает ничего —
        выносить задачи оттуда не имеешь права (как и в board_layout)."""
        by_col = {"KS-T": [{"id": "T-closed", "checked": 1}]}
        cfg = self._cfg(done="KS-D")   # todo не в привязке
        by, anomalies = sing.split_closed_in_queue(by_col, cfg)
        self.assertEqual(anomalies, [])
        self.assertEqual([t["id"] for t in by["KS-T"]], ["T-closed"])

    def test_task_closed_matches_the_board_loose_criterion(self):
        """Один признак закрытости на доску: то же, что в `loose` у cmd_board."""
        self.assertTrue(sing.task_closed({"checked": 1}))
        self.assertTrue(sing.task_closed({"journalDate": "2026-09-01"}))
        self.assertFalse(sing.task_closed({"checked": 0}))
        self.assertFalse(sing.task_closed({}))


class DeadBoardLinksTest(unittest.TestCase):
    """T-ec4c39e1: «связки нет» и «связка на мёртвую колонку» — разные случаи.

    Задача из приложения вообще не имеет канбан-связки — легитимно лежит в
    «Новые». Задача, чья связка смотрит на колонку, исчезнувшую из трекера
    (инцидент 10-23: проект пересоздан в облаке), в «Новые» не должна падать:
    ни одна очередь её не берёт, доска показывает отдельно.
    """

    OWN = {"KS-todo", "KS-wip", "KS-done"}

    def test_only_board_links_to_non_live_statuses(self):
        links = [
            # канбан-связка на исчезнувшую колонку — единственная, что найдена
            {"id": "KTS-T-dead", "taskId": "T-dead", "statusId": "KS-gone"},
            # связка системной доски «Сегодня» — канбан-связкой не является
            {"id": "KTS-T-plain-TODAY", "taskId": "T-plain", "statusId": "KS-today"},
            # связка на живую колонку — не мёртвая
            {"id": "KTS-T-live", "taskId": "T-live", "statusId": "KS-todo"},
            # удалённая связка — в счёт не идёт
            {"id": "KTS-T-rem", "taskId": "T-rem", "statusId": "KS-gone",
             "removed": True},
            # чужой id (не KTS-<taskId>) — канбан-связка другого формата
            {"id": "KTS-42", "taskId": "T-plain", "statusId": "KS-gone"},
        ]
        self.assertEqual(sing.dead_board_links(links, self.OWN),
                         {"T-dead": "KS-gone"})

    def test_effective_column_returns_the_dead_cid_not_todo(self):
        cfg = {"columns": {"todo": "KS-todo"}}
        self.assertEqual(sing.effective_column(
            {"id": "T-dead", "checked": 0}, {}, cfg,
            dead={"T-dead": "KS-gone"}), "KS-gone")

    def test_no_link_task_still_lands_in_todo(self):
        """Граница карты: задача приложения без связки — в «Новые» и с пустой
        картой мёртвых связок, и без аргумента вовсе."""
        cfg = {"columns": {"todo": "KS-todo"}}
        t = {"id": "T-app", "checked": 0}
        self.assertEqual(sing.effective_column(t, {}, cfg, dead={}), "KS-todo")
        self.assertEqual(sing.effective_column(t, {}, cfg), "KS-todo")

    def test_live_link_wins_over_dead(self):
        """Колонка задачи жива (она в cmap) — мёртвая карта не спрашивается,
        задача остаётся в своей колонке."""
        cfg = {"columns": {"todo": "KS-todo", "wip": "KS-wip"}}
        self.assertEqual(sing.effective_column(
            {"id": "T-both", "checked": 0}, {"T-both": "KS-wip"}, cfg,
            dead={"T-both": "KS-gone"}), "KS-wip")

    def test_pool_from_excludes_dead_and_keeps_orphan_and_live(self):
        cfg = {"columns": {"todo": "KS-todo"}}
        cmap = {"T-live": "KS-todo"}
        source = [{"id": "T-live", "checked": 0},
                  {"id": "T-app", "checked": 0},
                  {"id": "T-dead", "checked": 0}]
        pool = sing.pool_from(source, cmap, cfg, "KS-todo",
                              dead={"T-dead": "KS-gone"})
        self.assertEqual([t["id"] for t in pool], ["T-live", "T-app"])


class DoctorDeadLinksTest(unittest.TestCase):
    """T-7232ff76: doctor печатал «мёртвых связок» по таблице связок ВСЕГО
    АККАУНТА: dead_board_links отбирает только по колонкам, а живые связки
    всех остальных проектов для колонок привязанного проекта выглядят
    «мёртвыми» (wt_manager: 1392 вместо 0). Счёт — только по задачам
    привязанного проекта: своя связка на исчезнувшую колонку видна, чужой
    проект число не завышает."""

    PID = "P-11111111-0000-0000-0000-000000000001"
    T_DEAD = "T-dead1111-0000-0000-0000-000000000001"
    T_LIVE = "T-live1111-0000-0000-0000-000000000001"
    T_OTHER = "T-other111-0000-0000-0000-000000000001"
    LINKS = [
        {"id": f"KTS-{T_DEAD}", "taskId": T_DEAD, "statusId": "KS-1-GONE"},
        {"id": f"KTS-{T_LIVE}", "taskId": T_LIVE, "statusId": "KS-1-TODO"},
        # чужой проект: для колонок привязанного проекта эта связка тоже
        # «на исчезнувшую колонку», а для своего проекта — живая
        {"id": f"KTS-{T_OTHER}", "taskId": T_OTHER, "statusId": "KS-2-GONE"},
    ]
    TASKS = [{"id": T_DEAD, "title": "на исчезнувшей колонке"},
             {"id": T_LIVE, "title": "в живой колонке"}]
    STATUSES = [{"id": "KS-1-TODO", "name": "Новые", "removed": False,
                 "kanbanOrder": 1},
                {"id": "KS-1-WIP", "name": "В работе", "removed": False,
                 "kanbanOrder": 2},
                {"id": "KS-1-DONE", "name": "Готово", "removed": False,
                 "kanbanOrder": 3}]

    def _run_doctor(self):
        cfg = {"projectId": self.PID, "projectTitle": "тест",
               "columns": {"todo": "KS-1-TODO", "wip": "KS-1-WIP",
                           "done": "KS-1-DONE"}}

        def fake_paged(path, key, query=None, **kw):
            if path == "/project":
                return [{"id": self.PID, "title": "тест"}]
            if path == "/kanban-status":
                return [dict(s) for s in self.STATUSES]
            if path == "/kanban-task-status":
                return [dict(l) for l in self.LINKS]
            if path == "/task":
                return [dict(t) for t in self.TASKS]
            return []

        with mock.patch.object(sing, "token_source",
                               return_value=("Keychain (fake)", sing.KC_OK)), \
                mock.patch.object(sing, "load_config",
                                  return_value=(cfg, None)), \
                mock.patch.object(sing, "paged", side_effect=fake_paged), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            sing.cmd_doctor(_Args())
        return out.getvalue()

    def test_counts_only_own_project_tasks(self):
        text = self._run_doctor()
        self.assertIn("мёртвых связок: 1", text)
        self.assertNotIn("мёртвых связок: 2", text)

    def test_other_projects_do_not_warn(self):
        """Только чужая «мёртвая на чужом проекте» связка — предупреждения
        по привязанному проекту быть не должно вовсе."""
        self.LINKS = [l for l in self.LINKS
                      if l["taskId"] not in (self.T_DEAD, self.T_LIVE)]
        text = self._run_doctor()
        self.assertNotIn("мёртвых связок", text)


# --------------------------------------------------------------------- приоритет


class PriorityTest(unittest.TestCase):
    """priority 0 — это «высокий», а не «не задан». `or 1` здесь ловушка:
    ноль ложный, и вся очередь съезжает. Баг был реальным."""

    def test_zero_is_high_not_default(self):
        self.assertEqual(sing.prio_of({"priority": 0}), 0)
        self.assertEqual(sing.prio_of({}), 1)
        self.assertEqual(sing.prio_of({"priority": None}), 1)
        self.assertEqual(sing.prio_of({"priority": "2"}), 2)

    def test_brief_shows_high_for_zero(self):
        line = sing.brief({"id": "T-1", "priority": 0, "title": "x"})
        self.assertIn("!высокий", line)
        self.assertIn("T-1", line)

    def test_brief_cuts_deadline_to_date_and_unwraps_html(self):
        line = sing.brief({"id": "T-1", "deadline": "2026-01-02T10:00:00.000Z",
                           "title": '<a href="http://ex.md">ex.md</a>'})
        self.assertIn("дедлайн=2026-01-02", line)
        self.assertIn("ex.md", line)
        self.assertNotIn("<a", line)

    def test_brief_line_carries_the_web_link(self):
        """Ссылка — в самой строке задачи: вывод читающих команд пересказывают
        в саммари человеку, и перевод id→ссылка, который делала модель, — ровно
        то, что срывалось (10-10, саммари «Ждут от вас» голыми T-id)."""
        line = sing.brief({"id": "T-1", "title": "x"})
        self.assertTrue(line.endswith(sing.task_link("T-1")), line)


class QueueOrderTest(unittest.TestCase):
    """Порядок очереди: приоритет → дедлайн → возраст. Сетей не трогаем —
    подменяем сборщики данных на границе сети."""

    def setUp(self):
        self.cfg = {"projectId": "P-x", "columns": {"todo": "KS-T"}}
        for name in ("project_statuses", "paged", "open_tasks", "live_tasks"):
            self.addCleanup(setattr, sing, name, getattr(sing, name))

    def _serve(self, tasks):
        sing.project_statuses = lambda pid: [{"id": "KS-T"}]
        sing.paged = lambda path, key, query=None, limit=None, page=None: (
            [{"id": f"KTS-{t['id']}", "taskId": t["id"], "statusId": "KS-T"}
             for t in tasks])
        sing.open_tasks = lambda pid: tasks
        sing.live_tasks = lambda pid: tasks

    def test_high_priority_first_then_deadline_then_age(self):
        self._serve([
            {"id": "T-low", "priority": 2, "createdDate": "2020"},
            {"id": "T-high", "priority": 0, "createdDate": "2030"},
            {"id": "T-norm-late", "priority": 1, "deadline": "2030-01-01",
             "createdDate": "2020"},
            {"id": "T-norm-soon", "priority": 1, "deadline": "2026-01-01",
             "createdDate": "2021"},
            {"id": "T-norm-old", "priority": 1, "createdDate": "2019"},
        ])
        order = [t["id"] for t in sing._pick_pool(self.cfg, "todo")]
        self.assertEqual(order[0], "T-high", "задача с приоритетом 0 не первая")
        self.assertEqual(order[1], "T-norm-soon")
        self.assertEqual(order[2], "T-norm-late")
        # без дедлайна — в хвост своей группы приоритета, но раньше низкого
        self.assertEqual(order[3], "T-norm-old")
        self.assertEqual(order[4], "T-low")


class PoolJournalTest(unittest.TestCase):
    """`list` и `next` берут РАЗНЫЕ выборки, и разница — дневник.

    Приложение уносит закрытые задачи в архив (`journalDate`), поэтому колонка
    «Готово» у показа пустеет, если показ идёт от live_tasks. Проверка красная,
    если `_pick_pool(include_done=True)` вернуть на live_tasks.
    """

    def setUp(self):
        self.cfg = {"projectId": "P-x", "columns": {"done": "KS-D"}}
        self.tasks = [
            {"id": "T-fresh", "checked": 1},
            {"id": "T-journal", "checked": 1, "journalDate": "2026-09-13T23:15:30Z"},
        ]
        for name in ("project_statuses", "paged", "open_tasks", "live_tasks",
                     "board_tasks"):
            self.addCleanup(setattr, sing, name, getattr(sing, name))
        # Связки — на живую колонку KS-D: иначе dead_board_links сочла бы их
        # мёртвыми, и проверяемое (дневник) смешалось бы с тем, что не проверяем.
        sing.project_statuses = lambda pid: [{"id": "KS-D"}]
        sing.paged = lambda path, key, query=None, limit=None, page=None: (
            [{"id": f"KTS-{t['id']}", "taskId": t["id"], "statusId": "KS-D"}
             for t in self.tasks])
        sing.board_tasks = lambda pid: list(self.tasks)
        sing.live_tasks = lambda pid: [t for t in self.tasks if not t.get("journalDate")]
        sing.open_tasks = lambda pid: [t for t in sing.live_tasks(pid)
                                       if not int(t.get("checked") or 0)]

    def test_view_shows_journaled_and_queue_does_not(self):
        shown = [t["id"] for t in sing._pick_pool(self.cfg, "done", include_done=True)]
        self.assertIn("T-journal", shown,
                      "показ колонки «Готово» потерял унесённое в дневник")
        self.assertIn("T-fresh", shown)
        queue = [t["id"] for t in sing._pick_pool(self.cfg, "done")]
        self.assertEqual(queue, [], "в очередь не должно попасть ничего закрытого")

    def test_journaled_subtask_does_not_hold_parent(self):
        self.tasks.append({"id": "T-kid", "checked": 0, "parent": "T-fresh",
                           "journalDate": "2026-09-13T23:15:30Z"})
        reasons = {}
        sing._pick_pool(self.cfg, "done", include_done=True, reasons=reasons)
        self.assertNotIn("T-fresh", reasons,
                         "подзадача из дневника не должна держать родителя")


class TaskFilterTest(unittest.TestCase):
    """Что вообще попадает в выборку.

    `journalDate` («унесено в дневник», оно же архив) закреплён с двух сторон:
    выдача задачи его не видит, а показ истории обязан видеть. Карточка про
    пропажу закрытых задач с доски закрыта, поведение выбрано — см. references/api.md.
    """

    def setUp(self):
        self.addCleanup(setattr, sing, "fetch_tasks", sing.fetch_tasks)
        sing.fetch_tasks = lambda pid, include_archived=False: [
            t for t in [
                {"id": "T-open", "checked": 0},
                {"id": "T-done", "checked": 1},
                {"id": "T-journal", "checked": 1, "journalDate": "2026-09-13T23:15:30Z"},
                {"id": "T-removed", "checked": 0, "removed": True},
                {"id": "T-deleted", "checked": 0, "deleteDate": "2026-01-01"},
                {"id": "T-note", "checked": 0, "isNote": True},
            ] if include_archived or not t.get("journalDate")
        ]

    def test_live_tasks_drop_journaled_but_board_keeps_them(self):
        self.assertNotIn("T-journal", [t["id"] for t in sing.live_tasks("P-x")],
                         "унесённую в дневник задачу нельзя отдавать в работу")
        self.assertIn("T-journal", [t["id"] for t in sing.board_tasks("P-x")],
                      "история сделанного обязана показывать дневник")

    def test_live_tasks_keep_completed_but_drop_trash_and_notes(self):
        ids = [t["id"] for t in sing.live_tasks("P-x")]
        self.assertIn("T-open", ids)
        self.assertIn("T-done", ids, "выполненная задача обязана остаться на доске")
        self.assertNotIn("T-removed", ids)
        self.assertNotIn("T-deleted", ids)
        self.assertNotIn("T-note", ids)

    def test_open_tasks_drops_completed(self):
        self.assertEqual([t["id"] for t in sing.open_tasks("P-x")], ["T-open"])

    def test_project_notes_keeps_only_notes(self):
        self.assertEqual([t["id"] for t in sing.project_notes("P-x")], ["T-note"])


# --------------------------------------------------------------------- колонки


class ColumnTest(unittest.TestCase):

    def test_system_status_id_only_for_system_roles(self):
        self.assertEqual(sing.system_status_id("P-x", "todo"), "KS-P-x-TODO")
        self.assertEqual(sing.system_status_id("P-x", "wip"), "KS-P-x-IN-PROGRESS")
        self.assertEqual(sing.system_status_id("P-x", "done"), "KS-P-x-DONE")
        self.assertIsNone(sing.system_status_id("P-x", "review"))
        self.assertIsNone(sing.system_status_id("P-x", "blocked"))

    def test_column_orders_use_live_neighbours(self):
        """Соседи далеко — новые колонки встают между ними, двигать некого."""
        mapping = {"wip": "KS-W", "done": "KS-D"}
        statuses = [{"id": "KS-W", "kanbanOrder": 40000},
                    {"id": "KS-D", "kanbanOrder": 90000}]
        orders, moves = sing.plan_column_orders(mapping, statuses, ["review", "blocked"])
        self.assertEqual(orders["review"], 65000)
        self.assertEqual(orders["blocked"], 140000)
        self.assertEqual(moves, [])
        # соседей не видно — откат на фиксированную подсказку
        orders, moves = sing.plan_column_orders({}, [], ["review"])
        self.assertEqual(orders["review"], sing.COLUMN_ORDER_HINT["review"])
        self.assertEqual(moves, [])

    def test_column_orders_make_room_when_neighbours_are_adjacent(self):
        """Свежий проект: системные колонки 1 / 2 / 3, середины между 2 и 3 нет.

        Прежняя формула `(wip + done) // 2` давала здесь 2 — ровно порядок «В
        работе», и «На проверке» вставала ПЕРЕД ней (замер на живом свежем
        проекте: 1 / 2 / 2 / 3 / 50003). Целого между соседями не существует,
        дробное поле не хранит, поэтому правым соседям надо освободить место.
        """
        mapping = {"todo": "KS-T", "wip": "KS-W", "done": "KS-D"}
        statuses = [{"id": "KS-T", "kanbanOrder": 1},
                    {"id": "KS-W", "kanbanOrder": 2},
                    {"id": "KS-D", "kanbanOrder": 3}]
        orders, moves = sing.plan_column_orders(mapping, statuses, ["review", "blocked"])
        gap = sing.COLUMN_ORDER_GAP
        self.assertEqual(orders["review"], 2 + gap)
        self.assertEqual(moves, [("KS-D", 2 + 2 * gap)], "«Готово» обязано уступить место")
        self.assertEqual(orders["blocked"], 2 + 3 * gap)
        # результат — строго возрастающая последовательность без совпадений
        final = [1, 2, orders["review"], 2 + 2 * gap, orders["blocked"]]
        self.assertEqual(final, sorted(set(final)), f"порядки совпали: {final}")

    def test_column_orders_repair_a_board_already_broken(self):
        """Доска, разложенная прежней версией: review стоит там же, где wip.

        `init` по такой доске проходит повторно (колонки переиспользуются), и
        раскладка обязана её починить, а не оставить как есть.
        """
        mapping = {"todo": "KS-T", "wip": "KS-W", "review": "KS-R",
                   "done": "KS-D", "blocked": "KS-B"}
        statuses = [{"id": "KS-T", "kanbanOrder": 1}, {"id": "KS-W", "kanbanOrder": 2},
                    {"id": "KS-R", "kanbanOrder": 2}, {"id": "KS-D", "kanbanOrder": 3},
                    {"id": "KS-B", "kanbanOrder": 50003}]
        orders, moves = sing.plan_column_orders(mapping, statuses, [])
        gap = sing.COLUMN_ORDER_GAP
        self.assertEqual(orders, {})
        # «Заблокировано» стояло на 50003 — после сдвига «Готово» оно оказалось
        # левее него, и едет следом: сдвиг соседа тянет за собой всех правых.
        self.assertEqual(moves, [("KS-R", 2 + gap), ("KS-D", 2 + 2 * gap),
                                 ("KS-B", 2 + 3 * gap)])

    def test_column_orders_leave_a_healthy_board_alone(self):
        """Идемпотентность: по разложенной доске второй проход не двигает ничего."""
        mapping = {"todo": "KS-T", "wip": "KS-W", "review": "KS-R",
                   "done": "KS-D", "blocked": "KS-B"}
        statuses = [{"id": "KS-T", "kanbanOrder": 1}, {"id": "KS-W", "kanbanOrder": 2},
                    {"id": "KS-R", "kanbanOrder": 50002},
                    {"id": "KS-D", "kanbanOrder": 100002},
                    {"id": "KS-B", "kanbanOrder": 150002}]
        self.assertEqual(sing.plan_column_orders(mapping, statuses, []), ({}, []))

    def test_column_order_problems_sees_a_tie_and_keeps_quiet_on_a_good_board(self):
        mapping = {"todo": "KS-T", "wip": "KS-W", "review": "KS-R", "done": "KS-D"}
        tie = [{"id": "KS-T", "kanbanOrder": 1}, {"id": "KS-W", "kanbanOrder": 2},
               {"id": "KS-R", "kanbanOrder": 2}, {"id": "KS-D", "kanbanOrder": 3}]
        problems = sing.column_order_problems(mapping, tie)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("review", problems[0])
        self.assertIn("то же место", problems[0])
        good = [{"id": "KS-T", "kanbanOrder": 1}, {"id": "KS-W", "kanbanOrder": 2},
                {"id": "KS-R", "kanbanOrder": 50002}, {"id": "KS-D", "kanbanOrder": 100002}]
        self.assertEqual(sing.column_order_problems(mapping, good), [])

    def test_col_id_refuses_missing_role(self):
        with quiet() as err, self.assertRaises(SystemExit):
            sing.col_id({"columns": {"todo": "KS-T"}}, "review")
        self.assertIn("review", err.getvalue())


class MoveToColumnTest(unittest.TestCase):
    """AGENTS.md §4: этот API умеет ответить 200, ничего не сделав. Перенос обязан
    подтверждаться перечитыванием связки, а не кодом ответа."""

    def setUp(self):
        self.calls = []
        self.addCleanup(setattr, sing, "request", sing.request)
        self.addCleanup(setattr, sing, "board_links", sing.board_links)
        self.addCleanup(setattr, sing, "task_project", sing.task_project)
        # у задачи бывает связка с доской «Сегодня», поэтому move_to_column берёт
        # связки не как есть, а через board_links — по колонкам своего проекта
        sing.task_project = lambda tid: "P-1"
        self.addCleanup(setattr, sing, "task_column", sing.task_column)
        self.addCleanup(setattr, sing, "NET_BACKOFF", sing.NET_BACKOFF)
        sing.NET_BACKOFF = 0          # паузы в проверке ни к чему
        sing.request = lambda m, p, **kw: self.calls.append((m, p)) or {}

    def _links(self, link):
        sing.board_links = (lambda tid, project_id=None, include_removed=False:
                            [link] if link else [])

    def _columns(self, *sequence):
        it = iter(sequence)
        last = [None]

        # project_id добавился, когда task_column научился выбирать связку доски
        # СВОЕГО проекта: у задачи бывает ещё связка с доской «Сегодня»
        def col(tid, project_id=None):
            try:
                last[0] = next(it)
            except StopIteration:
                pass
            return last[0]

        sing.task_column = col

    def test_noop_when_already_there(self):
        self._columns("KS-T")
        self._links({"id": "KTS-1"})
        self.assertEqual(sing.move_to_column("T-1", "KS-T"), "уже в колонке")
        self.assertEqual(self.calls, [], "лишний запрос на задаче, уже стоящей в колонке")

    def test_patches_existing_link(self):
        self._columns("KS-OLD", "KS-T")
        self._links({"id": "KTS-1"})
        self.assertEqual(sing.move_to_column("T-1", "KS-T"), "перемещена")
        self.assertEqual(self.calls, [("PATCH", "/kanban-task-status/KTS-1")])

    def test_recreates_link_when_column_was_deleted(self):
        self._columns(None, "KS-T")
        self._links({"id": "KTS-1", "removed": True})
        self.assertEqual(sing.move_to_column("T-1", "KS-T"), "привязана к колонке")
        self.assertEqual(self.calls, [("POST", "/kanban-task-status")])

    def test_silent_200_is_a_failure_not_a_success(self):
        """Сервер отвечает 200, связка не меняется. Это обязано быть отказом."""
        self._columns("KS-OLD")          # колонка не меняется никогда
        self._links({"id": "KTS-1"})
        # Колонка есть в списке проекта: это режим «перенос не применяется»,
        # а не «колонка отсутствует на сервере» — своя диагностика.
        self.addCleanup(setattr, sing, "project_statuses", sing.project_statuses)
        sing.project_statuses = lambda pid: [{"id": "KS-T"}]
        with quiet() as err, self.assertRaises(SystemExit):
            sing.move_to_column("T-1", "KS-T")
        self.assertIn("перенос не применился", err.getvalue())
        self.assertNotIn("отсутствует в списке колонок проекта", err.getvalue())
        self.assertEqual(len(self.calls), sing.NET_RETRIES,
                         "повторов не столько, сколько объявлено NET_RETRIES")

    def test_missing_column_in_project_list_names_the_repair(self):
        """Целевой колонки нет в списке проекта: не окно и не троттлинг —
        диагностика называет механизм и ремонт, а не «повторите позже»."""
        self._columns("KS-OLD")
        self._links({"id": "KTS-1"})
        self.addCleanup(setattr, sing, "project_statuses", sing.project_statuses)
        sing.project_statuses = lambda pid: []
        with quiet() as err, self.assertRaises(SystemExit):
            sing.move_to_column("T-1", "KS-T")
        self.assertIn("перенос не применился", err.getvalue())
        self.assertIn("отсутствует в списке колонок проекта", err.getvalue())
        self.assertIn("не троттлинг", err.getvalue())
        self.assertIn("SingularityApp", err.getvalue())

    def test_non_fatal_returns_none_so_caller_can_name_the_task(self):
        """`add` обязан назвать уже созданный T-id, иначе сироту не найти."""
        self._columns("KS-OLD")
        self._links({"id": "KTS-1"})
        self.assertIsNone(sing.move_to_column("T-1", "KS-T", fatal=False))


# --------------------------------------------------------------------- окружение


class AgentNameTest(unittest.TestCase):

    def test_precedence_flag_env_config_default(self):
        with support.env(SINGULARITY_AGENT="from-env"):
            self.assertEqual(sing.agent_name({"agent": "from-cfg"}, "from-flag"),
                             "from-flag")
            self.assertEqual(sing.agent_name({"agent": "from-cfg"}), "from-env")
        with support.env(SINGULARITY_AGENT=None):
            self.assertEqual(sing.agent_name({"agent": "from-cfg"}), "from-cfg")
            # detect_agent() смотрит в дерево процессов и путь копии скилла —
            # в тесте это заглушка: иначе «дефолт»-ветка была бы агентом
            # сессии-хоста, и fast краснел в qwen-сессии (10-10: «qwen» !=
            # «claude»), а в терминале зелёный — вердикт зависел от места прогона.
            real = sing.detect_agent
            try:
                sing.detect_agent = lambda: None
                self.assertEqual(sing.agent_name(None), "claude")
                sing.detect_agent = lambda: "detected"
                self.assertEqual(sing.agent_name(None), "detected",
                                 "детект стоит между config и дефолтом")
            finally:
                sing.detect_agent = real


class ConfigLookupTest(unittest.TestCase):
    """Привязка ищется в .agents/, затем .claude/, затем в корне — и вверх по дереву."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sing-cfg-")
        self.addCleanup(__import__("shutil").rmtree, self.tmp, ignore_errors=True)

    def _put(self, rel):
        path = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(path) or self.tmp, exist_ok=True)
        with open(path, "w") as f:
            json.dump({"projectId": "P-x"}, f)
        return path

    def test_agents_wins_over_claude_and_root(self):
        self._put("singularity.json")
        self._put(".claude/singularity.json")
        want = self._put(".agents/singularity.json")
        self.assertEqual(sing.find_config(self.tmp), want)

    def test_claude_still_read_when_agents_absent(self):
        want = self._put(".claude/singularity.json")
        self.assertEqual(sing.find_config(self.tmp), want)

    def test_walks_up_from_subdirectory(self):
        want = self._put(".agents/singularity.json")
        deep = os.path.join(self.tmp, "a", "b", "c")
        os.makedirs(deep)
        self.assertEqual(sing.find_config(deep), want)

    def test_nothing_found_is_not_a_false_hit(self):
        found = sing.find_config(self.tmp) or ""
        self.assertFalse(found.startswith(self.tmp))


class ProjectChainTest(unittest.TestCase):

    def test_survives_a_cycle(self):
        """Цикл parent→parent в данных не должен вешать команду."""
        projects = [{"id": "A", "parent": "B"}, {"id": "B", "parent": "A"}]
        chain = sing.project_chain("A", projects)
        self.assertEqual([p["id"] for p in chain], ["A", "B"])

    def test_walks_up_to_root(self):
        projects = [{"id": "C", "parent": "B"}, {"id": "B", "parent": "A"},
                    {"id": "A"}]
        self.assertEqual([p["id"] for p in sing.project_chain("C", projects)],
                         ["C", "B", "A"])


if __name__ == "__main__":
    unittest.main()


class RenameTaskTest(unittest.TestCase):
    """AGENTS.md §4: 200 ничего не доказывает. Переименование обязано
    подтверждаться перечитыванием и не задевать остальное состояние задачи."""

    def setUp(self):
        self.addCleanup(setattr, sing, "request", sing.request)
        self.addCleanup(setattr, sing, "TAG_SETTLE_PAUSE", sing.TAG_SETTLE_PAUSE)
        sing.TAG_SETTLE_PAUSE = 0          # паузы в проверке ни к чему
        self.patched = []

    def _server(self, reads):
        """reads — что отдаёт GET после PATCH, по одному на перечитывание."""
        it = iter(reads)
        last = [reads[0]]

        def req(method, path, **kw):
            if method == "PATCH":
                self.patched.append(kw.get("body"))
                return {}
            try:
                last[0] = next(it)
            except StopIteration:
                pass
            return last[0]

        sing.request = req

    def test_confirms_by_reread_not_by_status(self):
        task = {"title": "старый", "checked": 0, "tags": ["A-1"]}
        self._server([dict(task, title="новый")])
        old, saved = sing.rename_task("T-1", "новый", task)
        self.assertEqual((old, saved), ("старый", "новый"))
        self.assertEqual(self.patched, [{"title": "новый"}],
                         "PATCH обязан нести только title")

    def test_waits_out_a_lagging_queue(self):
        """Первое чтение отдаёт старое — это лаг очереди, а не отказ."""
        task = {"title": "старый", "checked": 0, "tags": []}
        self._server([task, task, dict(task, title="новый")])
        self.assertEqual(sing.rename_task("T-1", "новый", task)[1], "новый")

    def test_dies_when_title_never_applies(self):
        task = {"title": "старый", "checked": 0, "tags": []}
        self._server([task])
        with self.assertRaises(SystemExit):
            sing.rename_task("T-1", "новый", task)

    def test_dies_when_rename_touches_anything_else(self):
        """PATCH с лишним полем стирает состояние — это обязано быть замечено."""
        task = {"title": "старый", "checked": 1, "tags": ["A-1"]}
        self._server([{"title": "новый", "checked": 0, "tags": ["A-1"]}])
        with self.assertRaises(SystemExit):
            sing.rename_task("T-1", "новый", task)

    def test_returns_saved_title_not_the_sent_one(self):
        """Клиент приложения нормализует заголовок — показывать надо сохранённое."""
        task = {"title": "старый", "checked": 0, "tags": []}
        self._server([{"title": "новый", "checked": 0, "tags": []}])
        self.assertEqual(sing.rename_task("T-1", "новый ", task)[1], "новый")


class TagClobberTest(unittest.TestCase):
    """Список тегов правится чтением-записью, CAS этот API не умеет. Между GET и
    PATCH другой агент успевает добавить метку — запись старым списком её стирала,
    а подтверждение этого не замечало, потому что смотрело только на свои теги."""

    def setUp(self):
        self.addCleanup(setattr, sing, "request", sing.request)
        self.addCleanup(setattr, sing, "TAG_SETTLE_PAUSE", sing.TAG_SETTLE_PAUSE)
        sing.TAG_SETTLE_PAUSE = 0
        self.bodies = []

    def _server(self, reads):
        it = iter(reads); last = [reads[0]]

        def req(method, path, **kw):
            if method == "PATCH":
                self.bodies.append(kw.get("body", {}).get("tags"))
                return {}
            try:
                last[0] = next(it)
            except StopIteration:
                pass
            return {"tags": last[0]}

        sing.request = req

    def test_foreign_tag_added_mid_flight_is_merged_not_wiped(self):
        """Чужая метка появилась после первого чтения — она обязана уцелеть."""
        self._server([[], ["A-чужой"], ["A-чужой", "A-мой"]])
        self.assertTrue(sing.set_task_tags("T-1", add=["A-мой"]))
        self.assertEqual(self.bodies, [["A-мой", "A-чужой"]],
                         "запись обязана нести и чужую метку, а не только свою")

    def test_losing_a_foreign_tag_is_reported_not_swallowed(self):
        """Если чужая метка всё же пропала — это потеря следа, а не успех."""
        self._server([[], ["A-чужой"], ["A-мой"], ["A-мой"], ["A-мой"], ["A-мой"]])
        with self.assertRaises(SystemExit):
            sing.set_task_tags("T-1", add=["A-мой"])

    def test_own_drop_still_works(self):
        """Снятие своей метки не должно ломаться подмешиванием."""
        self._server([["A-мой", "A-чужой"], ["A-мой", "A-чужой"], ["A-чужой"]])
        self.assertTrue(sing.set_task_tags("T-1", drop=["A-мой"]))
        self.assertEqual(self.bodies, [["A-чужой"]])


class DetectAgentTest(unittest.TestCase):
    """Имя агента определяется само. Забытый export означал бы, что все
    подписываются одинаково, а на метке «кто взял задачу» держится защита
    от гонки — то есть тихо ломается именно то, ради чего метка нужна."""

    def setUp(self):
        self.addCleanup(setattr, sing, "__file__", sing.__file__)
        for v in ("SINGULARITY_AGENT", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID"):
            self.addCleanup(os.environ.pop, v, None)
            os.environ.pop(v, None)
        # Дерево процессов — главный признак, и под тестовым прогоном оно указывает
        # на того, кто запустил тесты. Запасные пути проверяются без него.
        self._no_ancestors()

    def _no_ancestors(self, chain=()):
        self.addCleanup(setattr, sing, "process_ancestors", sing.process_ancestors)
        sing.process_ancestors = lambda pid=None: list(chain)

    def _running_from(self, path):
        sing.__file__ = path

    def test_every_install_dir_is_recognised(self):
        home = os.path.expanduser("~")
        for marker, expected in sing.AGENT_BY_SKILL_DIR:
            self._running_from(os.path.join(home, marker, "scripts", "sing.py"))
            self.assertEqual(sing.detect_agent(), expected, f"не опознан {marker}")

    def test_install_dirs_cover_every_deploy_target(self):
        """У каждой цели раскатки со СВОЕЙ копией есть распознавание по каталогу:
        иначе при недоступном дереве процессов инструмент подпишется чужим именем.
        Общая цель agents — не инструмент: её читают несколько, имя у неё не одно."""
        script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(sing.__file__))),
                              "tools", "install.sh")
        if not os.path.exists(script):
            self.skipTest("install.sh рядом нет (запуск из установленной копии)")
        text = open(script, encoding="utf-8").read()
        block = re.search(r'^TARGETS="(.*?)"$', text, re.S | re.M).group(1)
        targets = {line.split("|")[0].strip() for line in block.splitlines() if line.strip()}
        # Прежнее условие ("$HOME" in line) не совпадало ни с одной строкой —
        # цели записаны через $TARGET_HOME, — и тест сравнивал пустое множество.
        self.assertGreaterEqual(len(targets), 3, f"цели не разобраны: {targets}")
        self.assertIn("agents", targets)
        known = {name for _, name in sing.AGENT_BY_SKILL_DIR}
        self.assertEqual(targets - known - {"agents"}, set(),
                         "цель раскатки есть, а распознавания имени для неё нет")

    def test_nearest_known_ancestor_wins(self):
        """Вложенный запуск: codex из сессии claude — это codex."""
        chain = ["/bin/zsh",
                 "/Users/u/.codex/packages/standalone/releases/0.156.1/bin/codex",
                 "/bin/zsh",
                 "/Users/u/Library/Application Support/Claude/claude-code/2.1.286/x/"
                 "claude.app/Contents/MacOS/claude"]
        self.assertEqual(sing.agent_by_process(chain)[0], "codex")
        self.assertEqual(sing.agent_by_process(chain[2:])[0], "claude")

    def test_every_agent_signature_is_recognised(self):
        """Пути сняты с живых процессов 2026-10-04."""
        cases = {
            "/Users/u/.local/share/claude/versions/2.1.283": "claude",
            "/Users/u/Library/Application Support/Claude/claude-code/2.1.286/x/"
            "claude.app/Contents/MacOS/claude": "claude",
            "/Users/u/.codex/packages/standalone/releases/0.156.1-aarch64/bin/codex": "codex",
            "/Users/u/.opencode/bin/opencode": "opencode",
            "/Users/u/.local/lib/qwen-code/node/bin/node.real": "qwen",
            "/Applications/Antigravity.app/Contents/Resources/bin/language_server":
                "antigravity",
            "/Users/u/.gemini/bin/agy": "antigravity",
        }
        for path, expected in cases.items():
            self.assertEqual(sing.agent_by_process([path])[0], expected, path)
        for alien in ("/bin/zsh", "/usr/bin/python3", "/Applications/Claude.app/Contents/"
                      "MacOS/Claude", "/opt/homebrew/bin/node"):
            self.assertIsNone(sing.agent_by_process([alien])[0], alien)

    def test_process_beats_skill_dir_and_env(self):
        """Общая копия в ~/.agents и унаследованный CLAUDECODE не должны
        перебивать того, кто реально запустил скрипт."""
        self._no_ancestors(["/bin/zsh", "/Users/u/.opencode/bin/opencode"])
        self._running_from(os.path.join(os.path.expanduser("~"), ".claude", "skills",
                                        "singularity-tasks", "scripts", "sing.py"))
        os.environ["CLAUDECODE"] = "1"
        self.assertEqual(sing.detect_agent(), "opencode")

    def test_real_process_tree_is_readable(self):
        """Живой smoke: на этой ОС дерево процессов читается без внешних команд."""
        if sys.platform not in ("darwin", "linux"):
            self.skipTest("чтение предков реализовано для macOS и Linux")
        self.addCleanup(setattr, sing, "process_ancestors", sing.process_ancestors)
        sing.process_ancestors = type(self)._real_ancestors
        chain = sing.process_ancestors()
        self.assertTrue(chain, "ни одного предка — libproc//proc не прочитаны")
        self.assertTrue(all(p.startswith("/") for p in chain), chain)

    _real_ancestors = staticmethod(sing.process_ancestors)

    def test_unknown_dir_falls_back_to_session_marker(self):
        self._running_from("/tmp/где-то/sing.py")
        self.assertIsNone(sing.detect_agent())
        os.environ["CLAUDECODE"] = "1"
        self.assertEqual(sing.detect_agent(), "claude")

    def test_explicit_override_wins_over_detection(self):
        self._running_from(os.path.join(os.path.expanduser("~"), ".qwen", "skills",
                                        "singularity-tasks", "scripts", "sing.py"))
        self.assertEqual(sing.agent_name(), "qwen")
        self.assertEqual(sing.agent_name(cfg={"agent": "из-конфига"}), "из-конфига",
                         "заданное человеком не должно перебиваться догадкой по среде")
        os.environ["SINGULARITY_AGENT"] = "свой"
        self.assertEqual(sing.agent_name(), "свой")
        self.assertEqual(sing.agent_name(override="из-флага"), "из-флага")


class RepoProjectNameTest(unittest.TestCase):
    """Имя проекта по умолчанию — имя репозитория. Промпт, где надо подставить
    значение руками, подставляют неправильно или забывают вовсе."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_plain_directory_gives_its_own_name(self):
        d = os.path.join(self.tmp, "мой-репозиторий")
        os.makedirs(d)
        self.assertEqual(sing.repo_project_name(d), "мой-репозиторий")

    def test_subdirectory_of_a_repo_gives_the_repo_name(self):
        """Запуск из tools/ не должен дать проект «tools»."""
        repo = os.path.join(self.tmp, "репо")
        sub = os.path.join(repo, "tools")
        os.makedirs(sub)
        subprocess.run(["git", "init", "-q", repo], check=True)
        self.assertEqual(sing.repo_project_name(sub), "репо")

    def test_trailing_separator_does_not_eat_the_name(self):
        d = os.path.join(self.tmp, "хвост")
        os.makedirs(d)
        self.assertEqual(sing.repo_project_name(d + os.sep), "хвост")


class InitInWorktreeTest(unittest.TestCase):
    """git worktree: каталог рабочего дерева назван по ВЕТКЕ, а не по репозиторию.

    Поймано на живой сессии: `init` в worktree репозитория multihop предложил завести
    проект «se-aeza-timeout-963b4c» — имя ветки. Проект multihop при этом существовал.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(self._drop)
        self.repo = os.path.join(self.tmp, "основной-репозиторий")
        os.makedirs(self.repo)
        self._git("init", "-q", "-b", "main", ".")
        self._git("commit", "-q", "--allow-empty", "-m", "старт")
        # worktree лежит ВНУТРИ репозитория (как .claude/worktrees/*) — так же,
        # как в бою: подниматься к основному дереву по файловой системе нельзя,
        # надо спрашивать git.
        self.wt = os.path.join(self.repo, ".worktrees", "vetka-963b4c")
        self._git("worktree", "add", "-q", self.wt, "-b", "vetka-963b4c")

    def _drop(self):
        # worktree заперт своим служебным каталогом — сносим весь временный корень
        shutil.rmtree(self.tmp, True)

    def _git(self, *args):
        r = subprocess.run(["git", "-C", self.repo, *args],
                           capture_output=True, text=True)
        if r.returncode != 0:
            self.skipTest(f"git не отработал ({' '.join(args)}): {r.stderr.strip()}")
        return r

    def test_name_comes_from_main_worktree_not_from_branch_directory(self):
        self.assertEqual(sing.repo_project_name(self.wt), "основной-репозиторий",
                         "имя каталога worktree — это имя ветки, проект по нему одноразовый")

    def test_subdirectory_of_a_worktree_gives_the_same_name(self):
        sub = os.path.join(self.wt, "tools")
        os.makedirs(sub, exist_ok=True)
        self.assertEqual(sing.repo_project_name(sub), "основной-репозиторий")

    def test_worktree_is_recognised_as_such(self):
        root, linked = sing.git_main_worktree(self.wt)
        self.assertTrue(linked, "не опознан worktree — сообщение соврёт про имя")
        self.assertEqual(os.path.realpath(root), os.path.realpath(self.repo))

    def test_main_worktree_is_not_mistaken_for_a_linked_one(self):
        root, linked = sing.git_main_worktree(self.repo)
        self.assertFalse(linked, "обычный репозиторий объявлен worktree")
        self.assertEqual(os.path.realpath(root), os.path.realpath(self.repo))
        self.assertEqual(sing.repo_project_name(self.repo), "основной-репозиторий")

    def test_not_a_repository_at_all(self):
        plain = os.path.join(self.tmp, "не-репозиторий")
        os.makedirs(plain)
        self.assertEqual(sing.git_main_worktree(plain), (None, False))
        self.assertEqual(sing.repo_project_name(plain), "не-репозиторий")


class KanbanNotDeployedTest(unittest.TestCase):
    """Проект без системных колонок: `init` отказывается, и отказ обязан быть
    полезным. Автоматически развернуть канбан нельзя — замерено
    (`tools/check-kanban-lazy.py`): свой id колонке API не даёт (400), ссылку на
    несуществующую колонку отвергает (400), системную колонку не удаляет (403).
    Поэтому ценность отказа вся в том, что он называет ДЕЙСТВУЮЩИЙ выход."""

    def setUp(self):
        # сети нет: GET колонки по id — единственный запрос на этом пути
        self.addCleanup(setattr, sing, "request", sing.request)
        sing.request = lambda *a, **kw: None

    def _die_text(self, own_columns=False):
        with quiet() as err, self.assertRaises(SystemExit):
            sing.plan_columns("P-свежий", dict(sing.DEFAULT_COLUMNS), [],
                              own_columns, [])
        return err.getvalue()

    def test_refusal_names_both_ways_out(self):
        text = self._die_text()
        self.assertIn("--project", text,
                      "короткий путь (пусть проект заведёт сам init) не назван")
        self.assertIn("в приложении", text, "второй выход не назван")
        self.assertIn("--own-columns", text, "осознанный обход не назван")

    def test_refusal_says_why_it_cannot_be_done_automatically(self):
        """Без причины отказ читается как «скилл поленился», и его обходят."""
        text = self._die_text()
        for fact in ("400", "403"):
            self.assertIn(fact, text, "в отказе нет замера, только запрет")

    def test_own_columns_is_a_way_through_not_a_wall(self):
        mapping, to_create = sing.plan_columns(
            "P-свежий", dict(sing.DEFAULT_COLUMNS), [], True, [])
        self.assertEqual(mapping, {}, "переиспользовать нечего — колонок нет")
        self.assertEqual([r for r, _ in to_create], sing.COLUMN_ORDER)

    def test_system_columns_present_are_reused_not_created(self):
        """Главный инвариант: свои «Новые»/«В работе»/«Готово» не создаются никогда."""
        existing = [{"id": f"KS-P-свежий{suf}", "name": name, "kanbanOrder": i}
                    for i, (suf, name) in enumerate(
                        [("-TODO", "Новые"), ("-IN-PROGRESS", "В работе"),
                         ("-DONE", "Готово")])]
        plan = []
        mapping, to_create = sing.plan_columns(
            "P-свежий", dict(sing.DEFAULT_COLUMNS), existing, False, plan)
        self.assertEqual(mapping["todo"], "KS-P-свежий-TODO")
        self.assertEqual([r for r, _ in to_create], ["review", "blocked"])
        self.assertFalse([l for l in plan if l.startswith("СОЗДАТЬ колонку «Новые»")])


class InitDryRunMatchesApplyTest(unittest.TestCase):
    """План сухого прогона обязан показывать то, что реально произойдёт.

    Было: план обещал «СОЗДАТЬ проект», а `--apply` по тому же вводу отказывал —
    план, расходящийся с поведением, читают как разрешение.

    Сети здесь нет: список проектов подставляется в памятку `_PROJECTS_CACHE`, и
    на этом пути (имя угадано, проекта нет) запросов не делается вовсе.
    """

    ROOT = {"id": "P-root", "title": sing.ROOT_PROJECT_TITLE, "parent": None}

    def setUp(self):
        self.repo = os.path.join(tempfile.mkdtemp(), "zz-takogo-proekta-net")
        os.makedirs(self.repo)
        self.addCleanup(shutil.rmtree, os.path.dirname(self.repo), True)
        sing.forget_projects()
        sing._PROJECTS_CACHE.extend([self.ROOT])
        self.addCleanup(sing.forget_projects)

    def _args(self, apply):
        return argparse.Namespace(project=None, path=self.repo, apply=apply,
                                  columns=None, own_columns=False, no_tasks=False)

    def _dry_run(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), quiet() as err:
            sing.cmd_init(self._args(apply=False))
        return out.getvalue(), err.getvalue()

    def test_plan_promises_refusal_not_creation(self):
        out, err = self._dry_run()
        self.assertNotIn("СОЗДАТЬ проект", out,
                         "план обещает создание, которого --apply не сделает")
        self.assertIn("ОТКАЗАТЬСЯ создавать проект", out)
        self.assertIn("--project", out + err, "нет способа продолжить — отказ бесполезен")

    def test_plan_does_not_promise_anything_after_the_refusal(self):
        out, _ = self._dry_run()
        for promised in ("ЗАПИСАТЬ", "СОЗДАТЬ задачу", "СОЗДАТЬ колонку", "РАЗОБРАТЬ"):
            self.assertNotIn(promised, out,
                             f"после отказа ничего не произойдёт, а план обещает «{promised}»")

    def test_dry_run_touches_nothing_on_disk(self):
        self._dry_run()
        self.assertEqual(os.listdir(self.repo), [],
                         "сухой прогон обязан быть сухим")

    def test_apply_refuses_with_the_same_text(self):
        _, plan_err = self._dry_run()
        with contextlib.redirect_stdout(io.StringIO()), quiet() as err, \
                self.assertRaises(SystemExit) as exc:
            sing.cmd_init(self._args(apply=True))
        self.assertEqual(exc.exception.code, 1)
        self.assertEqual(err.getvalue(), plan_err,
                         "сухой прогон и --apply обязаны говорить одно и то же")


class InitRebindDeadRoleTest(unittest.TestCase):
    """init --apply перевязывает карты пропавшей роли на новую колонку.

    Инцидент 10-24: колонка роли пропала из облака, а связка переживает
    удаление и остаётся на мёртвом id — карты роли стояли в «Новых», пока
    их не перевели руками (16 связок на 14 проектах). Теперь init переводит
    сам: старый id — из привязки до перезаписи, живую связку — PATCH,
    помеченную removed — заново POST, сверка — перечитыванием
    (references/api.md, «связка ПЕРЕЖИВАЕТ удаление»).
    """

    ROOT = {"id": "P-root", "title": sing.ROOT_PROJECT_TITLE, "parent": None}
    PROJ = {"id": "P-1", "title": "проект", "parent": "P-root"}
    LIVE = {
        "KS-P-1-TODO": ("Новые", 0),
        "KS-P-1-IN-PROGRESS": ("В работе", 50000),
        "KS-P-1-DONE": ("Готово", 100000),
    }
    NEW_IDS = {"На проверке": "KS-NEW-REVIEW", "Заблокировано": "KS-NEW-BLOCKED"}

    def setUp(self):
        self.repo = os.path.join(tempfile.mkdtemp(), "репо")
        os.makedirs(os.path.join(self.repo, ".agents"))
        self.addCleanup(shutil.rmtree, os.path.dirname(self.repo), True)
        self.cfg_path = os.path.join(self.repo, ".agents", "singularity.json")
        self._write_binding(self._old_binding())
        self.statuses = {cid: {"id": cid, "name": name,
                               "kanbanOrder": order, "removed": False}
                         for cid, (name, order) in self.LIVE.items()}
        self.links = {
            "KTS-T-live": {"id": "KTS-T-live", "taskId": "T-live",
                           "statusId": "KS-DEAD-REVIEW", "removed": False},
            "KTS-T-orphan": {"id": "KTS-T-orphan", "taskId": "T-orphan",
                             "statusId": "KS-DEAD-REVIEW", "removed": True},
            "KTS-T-wip": {"id": "KTS-T-wip", "taskId": "T-wip",
                          "statusId": "KS-P-1-IN-PROGRESS", "removed": False},
        }
        sing.forget_projects()
        sing._PROJECTS_CACHE.extend([self.ROOT, self.PROJ])
        self.addCleanup(sing.forget_projects)
        board_patch = mock.patch.object(sing, "board_tasks", return_value=[])
        board_patch.start()
        self.addCleanup(board_patch.stop)

    def _old_binding(self):
        return {
            "projectId": "P-1",
            "projectTitle": "проект",
            "columns": {
                "todo": "KS-P-1-TODO",
                "wip": "KS-P-1-IN-PROGRESS",
                "review": "KS-DEAD-REVIEW",
                "done": "KS-P-1-DONE",
                "blocked": "KS-DEAD-BLOCKED",
            },
            "columnNames": dict(sing.DEFAULT_COLUMNS),
        }

    def _write_binding(self, cfg):
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False)

    def _read_binding(self):
        with open(self.cfg_path, encoding="utf-8") as f:
            return json.load(f)

    def _fake_request(self, method, path, query=None, body=None, soft=False):
        if method == "GET" and path == "/kanban-status":
            items = sorted(self.statuses.values(),
                           key=lambda s: s.get("kanbanOrder") or 0)
            return {"kanbanStatuses": items, "pagination": {"total": len(items)}}
        if method == "GET" and path.startswith("/kanban-status/"):
            return self.statuses.get(path.rsplit("/", 1)[1])
        if method == "GET" and path == "/kanban-task-status":
            items = sorted(self.links.values(), key=lambda l: l["id"])
            return {"kanbanTaskStatuses": items, "pagination": {"total": len(items)}}
        if method == "PATCH" and path.startswith("/kanban-status/"):
            self.statuses[path.rsplit("/", 1)[1]]["kanbanOrder"] = body["kanbanOrder"]
            return {}
        if method == "POST" and path == "/kanban-status":
            cid = self.NEW_IDS[body["name"]]
            self.statuses[cid] = {"id": cid, "name": body["name"],
                                  "kanbanOrder": body["kanbanOrder"], "removed": False}
            return {"id": cid}
        if method == "PATCH" and path.startswith("/kanban-task-status/"):
            self.links[path.rsplit("/", 1)[1]]["statusId"] = body["statusId"]
            return {}
        if method == "POST" and path == "/kanban-task-status":
            lid = f"KTS-{body['taskId']}"
            self.links[lid] = {"id": lid, "taskId": body["taskId"],
                               "statusId": body["statusId"], "removed": False}
            return {"id": lid}
        raise AssertionError(f"неожиданный запрос: {method} {path}")

    def _run_init(self, apply):
        args = argparse.Namespace(project="проект", path=self.repo, apply=apply,
                                  columns=None, own_columns=False, no_tasks=True)
        out = io.StringIO()
        with mock.patch.object(sing, "request", side_effect=self._fake_request), \
                contextlib.redirect_stdout(out), quiet() as err:
            sing.cmd_init(args)
        return out.getvalue(), err.getvalue()

    def test_apply_moves_live_link_on_dead_column_to_new_column(self):
        out, _ = self._run_init(apply=True)
        self.assertEqual(self.links["KTS-T-live"]["statusId"], "KS-NEW-REVIEW",
                         "живая связка мёртвой колонки обязана перевестись PATCH-ем")
        self.assertEqual(self.links["KTS-T-wip"]["statusId"], "KS-P-1-IN-PROGRESS",
                         "связка на живой колонке не должна трогаться")
        cfg = self._read_binding()
        self.assertEqual(cfg["columns"]["review"], "KS-NEW-REVIEW")
        self.assertEqual(cfg["columns"]["blocked"], "KS-NEW-BLOCKED")
        self.assertEqual(cfg["columns"]["todo"], "KS-P-1-TODO",
                         "живые роли остаются на прежних колонках")
        self.assertIn("переведены со мёртвой колонки KS-DEAD-REVIEW", out,
                      "вывод обязан назвать, что переведено и сверено")

    def test_apply_recreates_link_marked_removed(self):
        self._run_init(apply=True)
        self.assertEqual(self.links["KTS-T-orphan"]["statusId"], "KS-NEW-REVIEW")
        self.assertFalse(self.links["KTS-T-orphan"]["removed"],
                         "removed-связку PATCH не воскрешает — её место живая новая")

    def test_dry_run_promises_rebind_and_touches_nothing(self):
        out, _ = self._run_init(apply=False)
        self.assertIn("ПЕРЕПРИВЯЗАТЬ связки роли review", out)
        self.assertIn("ПЕРЕПРИВЯЗАТЬ связки роли blocked", out)
        self.assertEqual(self._read_binding()["columns"]["review"], "KS-DEAD-REVIEW",
                         "сухой прогон обязан остаться сухим")
        self.assertEqual(self.links["KTS-T-live"]["statusId"], "KS-DEAD-REVIEW")
        self.assertNotIn("KS-NEW-REVIEW", self.statuses)

    def test_live_old_column_is_not_touched(self):
        self.statuses["KS-ALIVE-REVIEW"] = {"id": "KS-ALIVE-REVIEW",
                                            "name": "На проверке",
                                            "kanbanOrder": 60000, "removed": False}
        self.statuses["KS-ALIVE-BLOCKED"] = {"id": "KS-ALIVE-BLOCKED",
                                             "name": "Заблокировано",
                                             "kanbanOrder": 120000, "removed": False}
        self.links["KTS-T-alive"] = {"id": "KTS-T-alive", "taskId": "T-alive",
                                     "statusId": "KS-ALIVE-REVIEW", "removed": False}
        binding = self._old_binding()
        binding["columns"]["review"] = "KS-ALIVE-REVIEW"
        binding["columns"]["blocked"] = "KS-ALIVE-BLOCKED"
        self._write_binding(binding)
        out, _ = self._run_init(apply=True)
        self.assertNotIn("ПЕРЕПРИВЯЗАТЬ", out,
                         "старая колонка жива — переводить нечего")
        self.assertEqual(self.links["KTS-T-alive"]["statusId"], "KS-ALIVE-REVIEW")

    def test_other_projects_binding_is_not_touched(self):
        binding = self._old_binding()
        binding["projectId"] = "P-other"
        self._write_binding(binding)
        out, _ = self._run_init(apply=True)
        self.assertNotIn("ПЕРЕПРИВЯЗАТЬ", out,
                         "привязка другого проекта — чужие колонки и чужие задачи")
        self.assertEqual(self.links["KTS-T-live"]["statusId"], "KS-DEAD-REVIEW")


class AgentsRuleTest(unittest.TestCase):
    """После привязки правило «работа по доске» обязано оказаться в правилах
    репозитория: агент, зашедший в него, узнаёт о доске оттуда, а не из промпта."""

    def setUp(self):
        self.repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo, True)
        self.cfg = os.path.join(self.repo, ".agents", "singularity.json")

    def _apply(self):
        return sing.ensure_agents_rule(self.repo, "проект", self.cfg, apply=True)

    def _read(self, name):
        with open(os.path.join(self.repo, name), encoding="utf-8") as f:
            return f.read()

    def test_creates_both_files_in_an_empty_repo(self):
        self._apply()
        self.assertIn(sing.AGENTS_MARK, self._read("AGENTS.md"))
        self.assertEqual(self._read("CLAUDE.md").strip(), "@AGENTS.md",
                         "Claude Code читает CLAUDE.md — без заглушки правило не видно")

    def test_second_run_does_not_duplicate(self):
        self._apply()
        self.assertEqual(self._apply(), [], "повторный запуск обязан быть пустым")
        self.assertEqual(self._read("AGENTS.md").count(sing.AGENTS_MARK), 1)

    def test_existing_rules_are_kept(self):
        with open(os.path.join(self.repo, "AGENTS.md"), "w", encoding="utf-8") as f:
            f.write("# Свои правила\n\nНе трогать vendor/.\n")
        self._apply()
        text = self._read("AGENTS.md")
        self.assertIn("Не трогать vendor/.", text, "чужие правила затёрты")
        self.assertLess(text.index("Не трогать"), text.index(sing.AGENTS_MARK))

    def test_foreign_claude_md_is_warned_about_not_overwritten(self):
        with open(os.path.join(self.repo, "CLAUDE.md"), "w", encoding="utf-8") as f:
            f.write("Чужие правила, не заглушка.\n")
        done = self._apply()
        self.assertEqual(self._read("CLAUDE.md"), "Чужие правила, не заглушка.\n")
        self.assertTrue(any("не ссылается на AGENTS.md" in d for d in done),
                        "молчаливое «не видно правила» хуже предупреждения")


class InitReusesExistingBindingTest(unittest.TestCase):
    """Повторный init (например, чтобы дописать правило в AGENTS.md) обязан брать
    проект из привязки, а не из имени каталога: они совпадают не всегда, и репозиторий
    уехал бы на другой проект или упёрся в «проекта нет»."""

    def setUp(self):
        self.repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo, True)

    def _bind(self, where, title, pid="P-известный"):
        d = os.path.join(self.repo, where)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "singularity.json"), "w", encoding="utf-8") as f:
            json.dump({"projectId": pid, "projectTitle": title, "columns": {}}, f)

    def test_binding_wins_over_directory_name(self):
        self._bind(".agents", "совсем-другое-имя")
        cfg_path = sing.find_config(self.repo)
        self.assertTrue(cfg_path.startswith(self.repo))
        with open(cfg_path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["projectTitle"], "совсем-другое-имя")
        self.assertNotEqual(sing.repo_project_name(self.repo), "совсем-другое-имя",
                            "проверка бессмысленна, если имена совпали")

    def test_legacy_claude_binding_is_found_too(self):
        self._bind(".claude", "старая-привязка")
        self.assertTrue(sing.find_config(self.repo).endswith(
            os.path.join(".claude", "singularity.json")))


class NotReadyReasonTest(unittest.TestCase):
    """`next` не должен предлагать то, что человек явно отодвинул: «отложить» и
    «начать такого-то числа» — его решения, и очередь, их игнорирующая, перестаёт
    быть очередью."""

    def setUp(self):
        self.today = datetime.date.today().isoformat()

    def test_deferred_is_not_offered(self):
        self.assertEqual(sing.not_ready_reason({"deferred": True}), "отложена")

    def test_future_start_is_not_offered(self):
        self.assertEqual(sing.not_ready_reason({"start": "2099-01-01T12:00:00.000Z"}),
                         "начало 2099-01-01")

    def test_today_is_ready_even_late_in_the_day(self):
        """start приходит полным ISO со временем: сравнение строк целиком
        отложило бы задачу «на сегодня 23:59» до завтра.

        23:59 берётся ПО МЕСТНЫМ часам (support.utc_of_local): написанное руками
        `…T23:59Z` — это вообще другой календарный день восточнее Гринвича.
        """
        late = support.utc_of_local(datetime.date.today(), 23, 59)
        self.assertIsNone(sing.not_ready_reason({"start": late}))

    def test_past_start_and_plain_task_are_ready(self):
        self.assertIsNone(sing.not_ready_reason({"start": "2020-01-01"}))
        self.assertIsNone(sing.not_ready_reason({}))
        self.assertIsNone(sing.not_ready_reason({"deferred": False, "start": ""}))

    def test_pool_hides_them_only_when_asked(self):
        """board и list обязаны показывать такие задачи: исчезнувшая карточка
        выглядит потерянной."""
        tasks = [{"id": "T-1", "deferred": True}, {"id": "T-2"}]
        ready = [t for t in tasks if not sing.not_ready_reason(t)]
        self.assertEqual([t["id"] for t in ready], ["T-2"])
        self.assertEqual(len(tasks), 2, "из общей выборки задачи не исчезают")


class OpenChildrenTest(unittest.TestCase):
    """Родитель — это его подзадачи. Взять его раньше них значит либо сделать их
    работу мимо доски, либо закрыть заголовок, под которым осталось незакрытое."""

    def test_counts_only_unfinished_children(self):
        tasks = [{"id": "P"},
                 {"id": "A", "parent": "P", "checked": 0},
                 {"id": "B", "parent": "P", "checked": 1},
                 {"id": "C", "checked": 0}]
        self.assertEqual(sing.open_children_counts(tasks), {"P": 1})

    def test_parent_waits_for_children(self):
        self.assertEqual(sing.not_ready_reason({"id": "P"}, open_children=2),
                         "ждёт подзадач: 2")

    def test_parent_is_ready_once_children_are_closed(self):
        self.assertIsNone(sing.not_ready_reason({"id": "P"}, open_children=0))

    def test_subtask_itself_is_offered(self):
        """Подзадача — обычная работа, её брать можно и нужно."""
        self.assertIsNone(sing.not_ready_reason({"id": "A", "parent": "P"}))

    def test_deferred_beats_children_in_the_message(self):
        """Причина одна и самая сильная: отложенное не «ждёт подзадач»."""
        self.assertEqual(sing.not_ready_reason({"deferred": True}, open_children=3),
                         "отложена")


class RecurrenceTest(unittest.TestCase):
    """Шаблон серии — правило её порождения, а не задача: закрыть его как обычную
    значит тронуть всю серию. Экземпляры серии — обычная работа."""

    def test_series_template_is_not_offered(self):
        t = {"recurrence": {"repeat": {"type": "EVERYDAY"}}}
        self.assertEqual(sing.not_ready_reason(t),
                         "повторяющаяся: это шаблон серии, а не задача")

    def test_instance_of_a_series_is_ordinary_work(self):
        self.assertIsNone(sing.not_ready_reason({"recurrenceGeneratorId": "T-серия"}))

    def test_future_instance_still_waits_its_date(self):
        self.assertEqual(
            sing.not_ready_reason({"recurrenceGeneratorId": "T-серия",
                                   "start": "2099-01-01T12:00:00.000Z"}),
            "начало 2099-01-01")

    def test_template_is_hidden_by_its_own_right_not_by_a_future_date(self):
        """В базе 30 из 31 шаблона имели дату в будущем и скрывались случайно.
        Шаблон без даты обязан скрываться сам по себе."""
        self.assertIsNotNone(sing.not_ready_reason({"recurrence": {}, "start": ""}))

    def _instance(self, day):
        """Экземпляр серии ровно в той форме, в какой его отдаёт живой API.

        Снято с карточек `T-3309e039-…-20260921` и `T-efcc60fa-…-20260921`
        (19.09.2026): суффикс id — ЛОКАЛЬНАЯ дата дня, `start` — полночь этого
        дня в UTC (`2026-09-20T21:00:00.000Z` при +03), `recurrence` нет,
        `recurrenceGeneratorId` указывает на шаблон.
        """
        return {"id": "T-серия-" + day.strftime("%Y%m%d"),
                "recurrenceGeneratorId": "T-серия",
                "start": support.utc_of_local(day)}

    def test_instance_at_local_midnight_is_not_offered_a_day_early(self):
        """Тот самый дефект (T-d4d2eac7): «скрипт предлагает задачи, у которых
        дата ещё не настала».

        Срез `start[:10]` читал UTC-дату — для полуночного старта это
        ПРЕДЫДУЩИЙ день, и накануне сравнение `start > today` становилось ложным:
        экземпляр «на 21 сентября» очередь выдавала 20-го.
        """
        day = datetime.date.today() + datetime.timedelta(days=2)
        eve = (day - datetime.timedelta(days=1)).isoformat()
        inst = self._instance(day)
        self.assertEqual(sing.not_ready_reason(inst, today=eve),
                         f"начало {day.isoformat()}",
                         "накануне экземпляр серии уже считается свободным")
        self.assertIsNone(sing.not_ready_reason(inst, today=day.isoformat()),
                          "в свой день экземпляр обязан браться как обычная работа")

    def test_the_date_shown_is_the_one_in_the_instance_id(self):
        """Суффикс id — независимый свидетель того, какой день имеет в виду
        приложение: по живой базе он совпал с локальной датой `start` у 914
        экземпляров из 967 и лишь у 4 — с UTC-датой. Значит пометка обязана
        называть его, а не день по Гринвичу."""
        day = datetime.date.today() + datetime.timedelta(days=3)
        inst = self._instance(day)
        suffix = datetime.datetime.strptime(inst["id"].rsplit("-", 1)[1],
                                            "%Y%m%d").date()
        self.assertEqual(sing.starts_later(inst), suffix.isoformat(),
                         "пометка называет день по Гринвичу, а не тот, что в id")


class EffectiveColumnTest(unittest.TestCase):
    """Задача из приложения приходит без kanban-связки, а приложение показывает её
    в «Новые» — проверено на канбане проекта. Очередь обязана видеть то же самое,
    иначе агент говорит «пусто» при непустом проекте."""

    CFG = {"columns": {"todo": "KS-TODO", "wip": "KS-WIP", "done": "KS-DONE"}}

    def test_unlinked_open_task_counts_as_todo(self):
        self.assertEqual(
            sing.effective_column({"id": "T-1"}, {}, self.CFG), "KS-TODO")

    def test_existing_link_wins(self):
        self.assertEqual(
            sing.effective_column({"id": "T-1"}, {"T-1": "KS-WIP"}, self.CFG), "KS-WIP")

    def test_finished_task_without_link_is_not_dragged_into_todo(self):
        """Закрытую и унесённую в дневник приложение в «Новые» тоже не кладёт."""
        self.assertIsNone(
            sing.effective_column({"id": "T-1", "checked": 1}, {}, self.CFG))
        self.assertIsNone(
            sing.effective_column({"id": "T-2", "journalDate": "2026-09-14"}, {},
                                  self.CFG))

    def test_no_todo_in_binding_means_no_guess(self):
        """Привязка неполная — придумывать колонку нельзя."""
        self.assertIsNone(sing.effective_column({"id": "T-1"}, {}, {"columns": {}}))


class TaskLinkTest(unittest.TestCase):
    """Голый T-... человеку бесполезен — открыть его нечем. Формат ссылки взят из
    бандла приложения (`singularityapp://?&page=any&id=${n}`), а не придуман."""

    def test_web_link_is_the_default(self):
        """Веб кликается везде и открывается с телефона; схема — только там,
        где стоит десктоп-приложение."""
        self.assertEqual(sing.task_link("T-abc"),
                         "https://web.singularity-app.com/#/?&id=T-abc")

    def test_app_scheme_link_is_still_available(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with mock.patch.dict(os.environ, {"SINGULARITY_APP_PATHS": here}):
            self.assertEqual(sing.task_link_app("T-abc"),
                             "singularityapp://?&page=any&id=T-abc")

    def test_no_app_scheme_link_without_the_app(self):
        """Регистрация схемы в LaunchServices переживает удаление приложения в
        Корзину, поэтому критерий — бандл на диске, а не обработчик схемы."""
        with mock.patch.dict(os.environ,
                             {"SINGULARITY_APP_PATHS": "/нет/SingularityApp.app"}):
            self.assertIsNone(sing.task_link_app("T-abc"))

    def test_id_goes_into_the_link_as_is(self):
        """Никакого экранирования: id — это [A-Za-z0-9-], и подмена его формы
        сделала бы ссылку нерабочей."""
        tid = "T-21722406-d150-4c4b-a864-9ec775df7d76-20260914"
        self.assertTrue(sing.task_link(tid).endswith(tid))


class DefaultProjectTasksTest(unittest.TestCase):
    """Обязательные задачи проекта при init."""

    def test_plan_creates_tasks_when_git_repo_and_not_exists(self):
        plan, to_create = sing.plan_default_tasks([], is_git=True, has_logs=True)
        self.assertEqual(len(to_create), 2)
        titles = [t["title"] for t in to_create]
        self.assertIn("Удалить влитые и устаревшие ветки в локальном и удалённом репозитории", titles)
        self.assertIn("Выполнить ротацию логов проекта", titles)
        self.assertEqual(len([line for line in plan if "СОЗДАТЬ" in line]), 2)

    def test_plan_skips_when_already_exists(self):
        existing = [
            {"title": "Удалить влитые и устаревшие ветки в локальном и удалённом репозитории"},
            {"title": "Выполнить ротацию логов проекта"},
        ]
        plan, to_create = sing.plan_default_tasks(existing, is_git=True, has_logs=True)
        self.assertEqual(len(to_create), 0)
        self.assertEqual(len([line for line in plan if "ПРОПУСТИТЬ" in line]), 2)

    def test_plan_case_and_whitespace_insensitive(self):
        existing = [
            {"title": "   удалить влитые и устаревшие ВЕТКИ в локальном и удалённом репозитории \n"},
            {"title": "  выполнить РОТАЦИЮ логов проекта  "},
        ]
        plan, to_create = sing.plan_default_tasks(existing, is_git=True, has_logs=True)
        self.assertEqual(len(to_create), 0)
        self.assertEqual(len([line for line in plan if "ПРОПУСТИТЬ" in line]), 2)

    def test_plan_non_git_with_logs_gets_log_rotation_only(self):
        plan, to_create = sing.plan_default_tasks([], is_git=False, has_logs=True)
        self.assertEqual(len(to_create), 1)
        self.assertEqual(to_create[0]["title"], "Выполнить ротацию логов проекта")

    def test_plan_non_git_without_logs_skips_all(self):
        plan, to_create = sing.plan_default_tasks([], is_git=False, has_logs=False)
        self.assertEqual(len(to_create), 0)
        self.assertEqual(plan, [])

    def test_plan_no_tasks_flag(self):
        plan, to_create = sing.plan_default_tasks([], is_git=True, has_logs=True, no_tasks=True)
        self.assertEqual(len(to_create), 0)
        self.assertEqual(plan, [])

    def test_is_git_repo(self):
        self.assertTrue(sing.is_git_repo(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        self.assertFalse(sing.is_git_repo(tempfile.gettempdir()))

    def test_has_logs_or_journal(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.assertTrue(sing.has_logs_or_journal(repo_root))
        with tempfile.TemporaryDirectory() as td:
            self.assertFalse(sing.has_logs_or_journal(td))
            with open(os.path.join(td, "JOURNAL.md"), "w") as f:
                f.write("# Journal\n")
            self.assertTrue(sing.has_logs_or_journal(td))


# --------------------------------------------------------- дедлайн и старт


class ParseDateTest(unittest.TestCase):
    """`--deadline` обещал «ISO-дату», а API берёт только полный ISO-8601 с явной
    таймзоной: голая `2026-10-15` — `400`, задача не создаётся (T-daa1e87c).
    Разбор обязан быть ЛОКАЛЬНЫМ: формат ловится до запроса, с примером в тексте."""

    def test_short_date_becomes_noon_utc(self):
        """Полдень, а не полночь: полночь в зоне со сдвигом уезжает в соседние
        сутки по UTC, и доска (`brief()` режет deadline[:10]) показала бы 14-е."""
        self.assertEqual(sing.parse_date("2026-10-15"),
                         "2026-10-15T12:00:00.000Z")
        self.assertEqual(sing.parse_date("  2026-10-15  "),
                         "2026-10-15T12:00:00.000Z")
        # Календарный день держится при сдвиге −11:59…+11:59. Шире не бывает:
        # зоны занимают 26 часов, одной точки, верной для всех, не существует.
        stamp = sing.parse_date("2026-10-15")
        self.assertTrue(stamp.startswith("2026-10-15"))
        moment = datetime.datetime(2026, 10, 15, 12, tzinfo=datetime.timezone.utc)
        for minutes in (-719, -540, -330, 0, 180, 345, 719):
            shifted = moment.astimezone(
                datetime.timezone(datetime.timedelta(minutes=minutes)))
            self.assertEqual(shifted.date(), datetime.date(2026, 10, 15),
                             f"календарный день съехал при сдвиге {minutes:+d} мин")

    def test_full_iso_passes_through_unchanged(self):
        """Явная зона — осознанный выбор автора, нормализовать её нельзя."""
        for raw in ("2026-10-15T18:00:00.000Z",
                    "2026-10-15T18:00:00Z",
                    "2026-10-15T18:00Z",
                    "2026-10-15T18:00:00.123456Z",
                    "2026-10-15T18:00:00+03:00",
                    "2026-10-15T18:00:00-08:00",
                    "2026-10-15T18:00:00+0300"):
            self.assertEqual(sing.parse_date(raw), raw, raw)

    def test_empty_means_nothing_to_send(self):
        """Пустой ввод — это «снять дедлайн»; отличать его от «не трогать»
        обязан вызывающий, по `is None` самого аргумента."""
        self.assertIsNone(sing.parse_date(""))
        self.assertIsNone(sing.parse_date("   "))
        self.assertIsNone(sing.parse_date(None))

    def test_datetime_without_timezone_is_refused_with_a_hint(self):
        with quiet() as err, self.assertRaises(SystemExit):
            sing.parse_date("2026-10-15T18:00:00")
        text = err.getvalue()
        self.assertIn("таймзон", text)
        self.assertIn("2026-10-15T18:00:00.000Z", text, "нет примера формата")

    def test_impossible_calendar_dates_are_refused_locally(self):
        """Сервер на них отвечает тем же 400 — незачем узнавать это по сети."""
        for raw in ("2026-02-30", "2026-13-01", "2026-04-31",
                    "2026-02-30T12:00:00Z", "2026-10-15T25:00:00Z"):
            with quiet() as err, self.assertRaises(SystemExit):
                sing.parse_date(raw)
            self.assertIn("календар", err.getvalue(), raw)

    def test_garbage_is_refused_with_an_example(self):
        for raw in ("завтра", "15.10.2026", "2026/10/15", "2026-10",
                    "15-10-2026", "2026-10-15T18:00:00+25:00"):
            with quiet() as err, self.assertRaises(SystemExit):
                sing.parse_date(raw)
            text = err.getvalue()
            self.assertIn("--deadline", text, raw)
            self.assertIn("2026-10-15", text, f"нет примера формата для {raw}")

    def test_field_name_appears_in_the_refusal(self):
        """Одно и то же сообщение обслуживает и `add`, и правку существующей
        карточки — имя поля должно быть тем, которое человек набрал."""
        with quiet() as err, self.assertRaises(SystemExit):
            sing.parse_date("завтра", field="--deadline у set")
        self.assertIn("--deadline у set", err.getvalue())

    def test_the_same_parser_serves_the_start_date(self):
        """Второй разбор дат означал бы два набора правил дополнения и два
        текста отказа: сервер берёт `start` и `deadline` в одном виде (api.md)."""
        self.assertEqual(sing.parse_date("2026-10-15", "--start"),
                         "2026-10-15T12:00:00.000Z")
        with quiet() as err, self.assertRaises(SystemExit):
            sing.parse_date("2026-02-30", "--start")
        self.assertIn("--start", err.getvalue())
        self.assertIn("календар", err.getvalue())


class DateInstantTest(unittest.TestCase):
    """Сохранённое сравнивается как МОМЕНТ, а не строкой: одно и то же время
    записывается по-разному (в базе три формы дробной части), а зону сервер
    вправе нормализовать. Строковая сверка тогда сказала бы «поле не
    изменилось» и уронила бы команду на успешной правке."""

    def test_same_moment_in_different_notations(self):
        same = ["2026-10-15T15:00:00.000Z", "2026-10-15T15:00:00Z",
                "2026-10-15T15:00:00.000000Z", "2026-10-15T18:00:00+03:00",
                "2026-10-15T07:00:00-08:00", "2026-10-15 15:00:00Z"]
        moments = {sing.date_instant(s) for s in same}
        self.assertEqual(len(moments), 1, f"одно время разошлось: {moments}")

    def test_different_moments_stay_different(self):
        self.assertNotEqual(sing.date_instant("2026-10-15T12:00:00Z"),
                            sing.date_instant("2026-10-15T12:00:00+03:00"))

    def test_empty_and_garbage_are_none(self):
        for raw in (None, "", "   ", "завтра", "2026-10-15", "2026-10-15T12:00:00"):
            self.assertIsNone(sing.date_instant(raw), raw)


class LocalDateTest(unittest.TestCase):
    """Датное поле -> КАЛЕНДАРНЫЙ ДЕНЬ, который человек видит в карточке.

    Приложение хранит выбранный день его ЛОКАЛЬНОЙ полночью в UTC (замер по
    живой базе: 970 задач со `start` ровно `21:00:00Z` при зоне +03). Срез
    строки `raw[:10]` возвращал бы предыдущий день — и возвращал: доска писала
    «начало 2026-09-20» на экземпляре серии от 21 сентября (T-d4d2eac7).
    """

    def test_local_midnight_stays_its_own_day(self):
        day = datetime.date(2026, 9, 21)
        self.assertEqual(sing.local_date(support.utc_of_local(day)),
                         "2026-09-21")

    def test_both_ends_of_a_local_day_are_the_same_day(self):
        """Оба конца суток, а не только один: срез ошибался ровно на границе."""
        day = datetime.date(2026, 9, 21)
        for hh, mm in ((0, 0), (0, 1), (12, 0), (23, 59)):
            self.assertEqual(sing.local_date(support.utc_of_local(day, hh, mm)),
                             "2026-09-21", f"{hh:02d}:{mm:02d}")

    def test_explicit_zone_is_honoured_not_sliced(self):
        """Один и тот же момент в разных записях — один и тот же местный день."""
        same = {sing.local_date(s) for s in
                ("2026-09-20T21:00:00.000Z", "2026-09-20T21:00:00Z",
                 "2026-09-21T00:00:00+03:00", "2026-09-20T13:00:00-08:00")}
        self.assertEqual(len(same), 1, f"один момент дал разные дни: {same}")

    def test_noon_utc_keeps_its_day_in_this_zone(self):
        """Мы сами пишем дату полднем UTC (DATE_ONLY_TIME) именно ради этого —
        иначе правка чтения сломала бы собственную запись скилла."""
        self.assertEqual(sing.local_date("2026-10-15" + sing.DATE_ONLY_TIME),
                         "2026-10-15")

    def test_empty_is_none_and_garbage_falls_back_to_the_old_slice(self):
        for raw in (None, "", "   "):
            self.assertIsNone(sing.local_date(raw), repr(raw))
        # Неразбираемое не выдумываем: прежний срез — не хуже, чем было.
        self.assertEqual(sing.local_date("2026-10-15"), "2026-10-15")


class FieldAppliedTest(unittest.TestCase):
    """Сверка по смыслу поля, а не по `==` из словаря."""

    def test_missing_priority_means_normal(self):
        """Ноль ложный, а отсутствие приоритета — это «обычный» (1)."""
        self.assertTrue(sing.field_applied("priority", {}, 1))
        self.assertFalse(sing.field_applied("priority", {}, 0))
        self.assertTrue(sing.field_applied("priority", {"priority": 0}, 0))

    def test_deadline_compared_as_a_moment(self):
        task = {"deadline": "2026-10-15T15:00:00.000Z"}
        self.assertTrue(sing.field_applied("deadline", task,
                                           "2026-10-15T18:00:00+03:00"))
        self.assertFalse(sing.field_applied("deadline", task,
                                            "2026-10-16T15:00:00.000Z"))

    def test_cleared_deadline_matches_only_emptiness(self):
        self.assertTrue(sing.field_applied("deadline", {"deadline": None}, None))
        self.assertTrue(sing.field_applied("deadline", {}, None))
        self.assertFalse(sing.field_applied("deadline",
                                            {"deadline": "2026-10-15T12:00:00Z"}, None))

    def test_start_is_compared_the_same_way_as_a_deadline(self):
        """Подтверждение записи сравнивает моменты: сервер вправе вернуть тот же
        момент в другой записи, и строковая сверка уронила бы успешную правку."""
        task = {"start": "2026-10-15T15:00:00.000Z"}
        self.assertTrue(sing.field_applied("start", task,
                                           "2026-10-15T18:00:00+03:00"))
        self.assertFalse(sing.field_applied("start", task,
                                            "2026-10-16T15:00:00.000Z"))
        self.assertTrue(sing.field_applied("start", {}, None))
        self.assertFalse(sing.field_applied("start", task, None))


class StartsLaterTest(unittest.TestCase):
    """Одна точка сравнения «старт ещё не наступил» на весь скилл: её читает и
    очередь, и `add`/`set`, объясняя, почему задача не выдаётся. Своё сравнение
    в каждом месте разъехалось бы с очередью — сообщение противоречило бы делу."""

    def setUp(self):
        self.today = datetime.date.today().isoformat()

    def test_future_yes_today_and_past_no(self):
        self.assertEqual(sing.starts_later({"start": "2099-01-01T12:00:00.000Z"}),
                         "2099-01-01")
        late = support.utc_of_local(datetime.date.today(), 23, 59)
        self.assertIsNone(sing.starts_later({"start": late}))
        self.assertIsNone(sing.starts_later({"start": "2020-01-01"}))

    def test_nothing_set_is_not_a_future_date(self):
        for task in ({}, {"start": ""}, {"start": None}):
            self.assertIsNone(sing.starts_later(task), task)

    def test_the_queue_says_exactly_the_same_thing(self):
        task = {"start": "2099-01-01T00:00:00.000Z"}
        self.assertEqual(sing.not_ready_reason(task),
                         f"начало {sing.starts_later(task)}")


class StartAfterDeadlineTest(unittest.TestCase):
    """Старт позже дедлайна — почти всегда описка, но это ПРЕДУПРЕЖДЕНИЕ.

    Отказ уронил бы законное `set --deadline`: второе поле лежит в трекере, и
    человек, двигающий дедлайн ближе из-за срочности, получил бы отказ вместо
    правки. Данные при этом не портятся — очередь ведёт себя предсказуемо."""

    def test_pair_is_reported_as_dates(self):
        self.assertEqual(
            sing.start_after_deadline({"start": "2026-11-01T12:00:00.000Z",
                                       "deadline": "2026-10-15T12:00:00.000Z"}),
            ("2026-11-01", "2026-10-15"))

    def test_sane_or_incomplete_pairs_stay_silent(self):
        for task in ({"start": "2026-10-01T12:00:00.000Z",
                      "deadline": "2026-10-15T12:00:00.000Z"},
                     {"start": "2026-10-15T12:00:00.000Z",
                      "deadline": "2026-10-15T12:00:00.000Z"},
                     {"start": "2026-11-01T12:00:00.000Z"},
                     {"deadline": "2026-10-15T12:00:00.000Z"},
                     {}):
            self.assertIsNone(sing.start_after_deadline(task), task)

    def test_it_never_raises(self):
        """Ровно то, что отличает предупреждение от отказа."""
        out = io.StringIO()
        sing.warn_start_after_deadline({"id": "T-1",
                                        "start": "2026-11-01T12:00:00.000Z",
                                        "deadline": "2026-10-15T12:00:00.000Z"}, out)
        self.assertIn("позже дедлайна", out.getvalue())


class SetTaskFieldsTest(unittest.TestCase):
    """AGENTS.md §4: 200 ничего не доказывает. Правка полей обязана
    подтверждаться перечитыванием и не задевать остального."""

    def setUp(self):
        self.addCleanup(setattr, sing, "request", sing.request)
        self.addCleanup(setattr, sing, "TAG_SETTLE_PAUSE", sing.TAG_SETTLE_PAUSE)
        sing.TAG_SETTLE_PAUSE = 0
        self.patched = []

    def _server(self, reads):
        it = iter(reads)
        last = [reads[0]]

        def req(method, path, **kw):
            if method == "PATCH":
                self.patched.append(kw.get("body"))
                return {}
            try:
                last[0] = next(it)
            except StopIteration:
                pass
            return last[0]

        sing.request = req

    def test_confirms_by_reread_not_by_status(self):
        task = {"title": "з", "checked": 0, "tags": [], "priority": 1}
        self._server([dict(task, priority=0)])
        before, fresh = sing.set_task_fields("T-1", {"priority": 0}, task)
        self.assertEqual(before, {"priority": 1})
        self.assertEqual(fresh["priority"], 0)
        self.assertEqual(self.patched, [{"priority": 0}],
                         "PATCH обязан нести только названные поля")

    def test_waits_out_a_lagging_queue(self):
        task = {"title": "з", "checked": 0, "tags": [], "priority": 1}
        self._server([task, task, dict(task, priority=0)])
        _, fresh = sing.set_task_fields("T-1", {"priority": 0}, task)
        self.assertEqual(fresh["priority"], 0)

    def test_silent_200_is_a_failure_not_a_success(self):
        """Сервер ответил успехом, поле не изменилось — это отказ, а не успех."""
        task = {"title": "з", "checked": 0, "tags": [], "priority": 1}
        self._server([task])
        with quiet() as err, self.assertRaises(SystemExit):
            sing.set_task_fields("T-1", {"priority": 0}, task)
        text = err.getvalue()
        self.assertIn("не применилась", text)
        self.assertIn("приоритет", text, "не названо поле, которое не записалось")

    def test_clearing_a_deadline_is_confirmed_too(self):
        task = {"title": "з", "checked": 0, "tags": [],
                "deadline": "2026-10-15T12:00:00.000Z"}
        self._server([dict(task, deadline=None)])
        sing.set_task_fields("T-1", {"deadline": None}, task)
        self.assertEqual(self.patched, [{"deadline": None}])

    def test_deadline_that_stays_is_a_failure(self):
        task = {"title": "з", "checked": 0, "tags": [],
                "deadline": "2026-10-15T12:00:00.000Z"}
        self._server([task])
        with quiet() as err, self.assertRaises(SystemExit):
            sing.set_task_fields("T-1", {"deadline": None}, task)
        self.assertIn("дедлайн", err.getvalue())

    def test_normalized_timezone_is_not_a_failure(self):
        """Сервер вправе вернуть тот же момент в другой записи — это успех."""
        task = {"title": "з", "checked": 0, "tags": [], "deadline": None}
        self._server([dict(task, deadline="2026-10-15T15:00:00.000Z")])
        sing.set_task_fields("T-1", {"deadline": "2026-10-15T18:00:00+03:00"}, task)

    def test_dies_when_the_patch_touches_anything_else(self):
        """PATCH с лишним полем стирает состояние задачи — это обязано вскрыться."""
        task = {"title": "з", "checked": 1, "tags": ["A-1"], "priority": 1}
        self._server([{"title": "з", "checked": 0, "tags": ["A-1"], "priority": 0}])
        with quiet() as err, self.assertRaises(SystemExit):
            sing.set_task_fields("T-1", {"priority": 0}, task)
        self.assertIn("задела лишнее", err.getvalue())


class SetCommandTest(unittest.TestCase):
    """`--deadline ''` (снять) и отсутствие флага (не трогать) — разные вещи."""

    def setUp(self):
        self.addCleanup(setattr, sing, "load_config", sing.load_config)
        self.addCleanup(setattr, sing, "assert_task_allowed", sing.assert_task_allowed)
        self.addCleanup(setattr, sing, "set_task_fields", sing.set_task_fields)
        sing.load_config = lambda **kw: ({"projectId": "P-1"}, "/tmp/x.json")
        self.task = {"id": "T-1", "priority": 1,
                     "deadline": "2026-10-15T12:00:00.000Z"}
        sing.assert_task_allowed = lambda tid, cfg=None: self.task
        self.sent = []

        def fake(task_id, fields, task=None):
            self.sent.append(fields)
            fresh = dict(self.task, **fields)
            return {k: self.task.get(k) for k in fields}, fresh

        sing.set_task_fields = fake

    def _run(self, **kw):
        args = argparse.Namespace(id="T-1", priority=None, deadline=None,
                                  start=None)
        for k, v in kw.items():
            setattr(args, k, v)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sing.cmd_set(args)
        return out.getvalue()

    def test_empty_deadline_clears_it(self):
        self._run(deadline="")
        self.assertEqual(self.sent, [{"deadline": None}],
                         "пустая строка обязана писать null, а не пропускаться")

    def test_missing_flag_touches_nothing(self):
        self._run(priority=0)
        self.assertEqual(self.sent, [{"priority": 0}],
                         "дедлайн ушёл в запрос, хотя его не просили менять")

    def test_both_fields_go_in_one_patch(self):
        self._run(priority=0, deadline="2026-11-20")
        self.assertEqual(self.sent, [{"priority": 0,
                                      "deadline": "2026-11-20T12:00:00.000Z"}])

    def test_nothing_to_change_is_refused_with_examples(self):
        with quiet() as err, self.assertRaises(SystemExit):
            self._run()
        text = err.getvalue()
        self.assertIn("нечего менять", text)
        self.assertIn("--deadline ''", text)
        self.assertIn("--start", text, "флаг есть у команды, но не назван в подсказке")
        self.assertEqual(self.sent, [])

    def test_all_three_fields_go_in_one_patch(self):
        """Один PATCH, а не три: каждый лишний — ещё один шанс задеть соседнее
        поле и ещё одно перечитывание на подтверждение."""
        self._run(priority=0, deadline="2026-11-20", start="2026-11-01")
        self.assertEqual(self.sent, [{"priority": 0,
                                      "deadline": "2026-11-20T12:00:00.000Z",
                                      "start": "2026-11-01T12:00:00.000Z"}])

    def test_same_value_is_not_written_at_all(self):
        """Запись «того же самого» не подтверждает ничего: поле равно ожидаемому
        и до PATCH, то есть проверка перестала бы быть проверкой."""
        out = self._run(priority=1, deadline="2026-10-15T15:00:00+03:00")
        self.assertEqual(self.sent, [])
        self.assertIn("уже", out)

    def test_clearing_an_absent_deadline_writes_nothing(self):
        self.task.pop("deadline")
        out = self._run(deadline="")
        self.assertEqual(self.sent, [])
        self.assertIn("уже", out)

    def test_broken_deadline_never_reaches_the_request(self):
        with quiet(), self.assertRaises(SystemExit):
            self._run(deadline="2026-02-30")
        self.assertEqual(self.sent, [])


# ------------------------------------------------------------- машинный вывод


class JsonFlagCoverageTest(unittest.TestCase):
    """`--json` обязан быть у КАЖДОЙ показывающей команды, без исключений.

    Дефект, из-за которого это проверяется (T-16593b9c): флаг был у `next` и
    `projects`, а у `list`, `show`, `board` и `groups` argparse отвечал
    `unrecognized arguments: --json`. Обнаружилось это не при правке, а через
    месяц — посреди сверки тридцати карточек, которую пришлось дописывать
    регексом по человекочитаемому выводу.

    Проверяются обе стороны списка: команда из JSON_COMMANDS без флага и флаг у
    команды, которой нет в списке, — одинаково красные. Иначе список превратится
    в комментарий, расходящийся с кодом.
    """

    def subparsers(self):
        p = sing.build_parser()
        hit = next(a for a in p._actions
                   if isinstance(a, argparse._SubParsersAction))
        return hit.choices

    def with_json(self):
        return {name for name, sp in self.subparsers().items()
                if any("--json" in a.option_strings for a in sp._actions)}

    def test_every_showing_command_takes_json(self):
        missing = set(sing.JSON_COMMANDS) - self.with_json()
        self.assertEqual(missing, set(),
                         f"argparse ответит «unrecognized arguments: --json»: {missing}")

    def test_no_command_carries_json_past_the_list(self):
        self.assertEqual(self.with_json(), set(sing.JSON_COMMANDS))

    def test_the_flag_actually_parses(self):
        """Состав флагов — ещё не разбор: проверяем, что команда с ним доходит
        до своей функции, а не падает на parse_args."""
        needs_id = {"show", "regroup"}
        for name in sing.JSON_COMMANDS:
            argv = [name, "T-1"] if name in needs_id else [name]
            args = sing.build_parser().parse_args([*argv, "--json"])
            self.assertTrue(args.json, name)


class TaskJsonTest(unittest.TestCase):
    """Объект задачи для машины: полный набор ключей и никаких украшений."""

    def test_keys_are_always_there_even_when_empty(self):
        a = sing.task_json({"id": "T-1", "title": "пусто"})
        b = sing.task_json({"id": "T-2", "title": "полно", "priority": 0,
                            "checked": 1, "deferred": True, "group": "Q-9",
                            "deadline": "2026-10-15T12:00:00.000Z"},
                           role="done", column_name="Готово", tags=["agent:x"],
                           group_title="Раздел", open_children=2,
                           not_ready="отложена")
        self.assertEqual(set(a), set(b), "набор ключей зависит от содержимого")
        self.assertEqual([a["column"], a["columnName"], a["groupTitle"],
                          a["deadline"], a["notReady"], a["parent"]], [None] * 6)
        self.assertEqual(a["tags"], [])

    def test_priority_zero_is_high_not_default(self):
        """Та же ловушка, что и в prio_of: ноль ложный, и `or 1` здесь нельзя."""
        d = sing.task_json({"id": "T-1", "title": "x", "priority": 0})
        self.assertEqual((d["priority"], d["priorityName"]), (0, "высокий"))
        self.assertEqual(sing.task_json({"id": "T-2", "title": "x"})["priority"], 1)

    def test_no_human_decorations(self):
        d = sing.task_json({"id": "T-1", "priority": 0,
                            "title": '<a href="http://x.md">имя</a>'})
        self.assertEqual(d["title"], "имя")
        self.assertNotIn("!", d["priorityName"])

    def test_start_is_a_calendar_date_not_a_timestamp(self):
        d = sing.task_json({"id": "T-1", "title": "x",
                            "start": "2999-01-01T09:00:00.000Z"})
        self.assertEqual(d["start"], "2999-01-01")
        self.assertIsNone(sing.task_json({"id": "T-2", "title": "x"})["start"])

    def test_empty_strings_from_the_api_become_null(self):
        """Замер на живой задаче: отсутствующий родитель приходит как `""`.
        Для машины «ничего нет» обязано выглядеть одинаково, иначе каждый
        читающий пишет `if v not in (None, "")`."""
        d = sing.task_json({"id": "T-1", "title": "x", "parent": "",
                            "group": "", "deadline": ""})
        self.assertEqual([d["parent"], d["group"], d["deadline"]], [None] * 3)

    def test_unknown_tag_id_survives_as_an_id(self):
        """Молча потерять чужой тег дороже, чем показать его сырым."""
        t = {"id": "T-1", "title": "x", "tags": ["TG-known", "TG-strange"]}
        self.assertEqual(sing.task_tags(t, {"TG-known": "agent:a"}),
                         ["TG-strange", "agent:a"])


# ------------------------------------------------------------ вердикт по прогону


class EnvRefusalTest(unittest.TestCase):
    """Красный от отказа трекера и красный от регрессии — разные новости.

    Живой набор упирается в троттлинг аккаунта (429), в `500 Sync error` на
    запись и в `400 Default task group not found`; ни одно из трёх не означает,
    что скилл поменял поведение. Набор обязан называть такие отказы — и обязан
    МОЛЧАТЬ, когда их нет, иначе «опять трекер» станет универсальным объяснением
    любого падения.
    """

    runner = support.load_module("run_under_test",
                                 os.path.join(support.HERE, "run.py"))

    def test_throttling_is_named_and_counted(self):
        text = ("GET /task/T-1 -> HTTP 429 (попыток: 4, ждали 9.0 с)\n"
                "GET /task/T-2 -> HTTP 429 (попыток: 4, ждали 9.0 с)\n")
        found = self.runner.env_refusals(text)
        self.assertEqual(len(found), 1)
        why, n = found[0]
        self.assertEqual(n, 2)
        self.assertIn("429", why)

    def test_write_refusals_are_named_too(self):
        text = ('POST /task -> HTTP 400: {"message":"Default task group not found"}\n'
                'POST /project -> HTTP 500: {"message":"Sync error: number in queue 7"}\n')
        self.assertEqual(sorted(n for _, n in self.runner.env_refusals(text)), [1, 1])

    def test_network_timeout_is_named_with_a_fork_not_a_cause(self):
        """Замер 30.10: live-прогон упал на таймауте, набор причину не назвал,
        развилку разрешал только ручной повтор. Теперь сетевой отказ называется —
        и как НЕ регрессия скилла, с той же развилкой, что и одиночный лаг."""
        text = ("FAIL: test_full_cycle_start_report_done (test_live.CycleTest)\n"
                "AssertionError: 1 != 0 : sing.py done T-7c1f0b2d-9a3e-4c51-8f27-"
                "63d4a8b9e0c1 -> код 1\n"
                "stderr: Сеть недоступна для POST /task/T-7c1f0b2d-9a3e-4c51-8f27-"
                "63d4a8b9e0c1/complete: [Errno 60] Operation timed out\n")
        found = self.runner.env_refusals(text)
        self.assertEqual(len(found), 1)
        why, n = found[0]
        self.assertEqual(n, 1)
        self.assertIn("не регрессия", why,
                      "сетевой отказ назван как подозрение на скилл")
        self.assertIn("в изоляции", why,
                      "развилка не говорит, чем её разрешить")

    def test_plain_assertion_failure_is_not_blamed_on_the_tracker(self):
        """Контроль: без строк отказа вердикт пуст. Иначе ловушка прикрывала бы
        настоящую регрессию — ровно то, ради чего она и заводилась."""
        text = ("FAIL: test_full_cycle_start_report_done\n"
                "AssertionError: 'wip' != 'done'\n")
        self.assertEqual(self.runner.env_refusals(text), [])


class UnconfirmedWriteVerdictTest(unittest.TestCase):
    """Отставшая очередь трекера выглядит как регрессия — и наоборот.

    Замер 19.09 (T-0c7531ce): живой прогон упал на `test_block_records_the_reason`
    строкой «правка тегов не применилась за 4 перечитываний», `429` в логе ноль,
    повтор класса в изоляции 3 из 3 зелёных, следующий полный прогон 41 зелёный.
    По прежнему классификатору это падение было неотличимо от регрессии.

    Но тем же текстом сообщает о себе настоящий дефект: `change-column` отвечает
    `200` и не меняет связку — именно так его и поймали. Поэтому проверок здесь
    две в обе стороны: на одиночном объекте вердикт есть и он развилка, а не
    причина; на нескольких объектах (так выглядит сломанное подтверждение)
    классификатор обязан молчать.
    """

    runner = support.load_module("run_verdict",
                                 os.path.join(support.HERE, "run.py"))

    # дословный кусок живого лога падения, только id заменён на другой реальный
    LAG = ("FAIL: test_block_records_the_reason (test_live.BlockTest)\n"
           "AssertionError: 1 != 0 : sing.py block T-9f2b1c0a-4d55-4f3e-8c21-7b6e0d1a2f34"
           " -> код 1\nstdout: \nstderr: "
           "T-9f2b1c0a-4d55-4f3e-8c21-7b6e0d1a2f34: правка тегов не применилась за 4 "
           "перечитываний (3 с) — у задачи теги ['TG-a'], ожидались ['TG-b'].\n"
           "  Причин две, и отсюда они неразличимы: очередь синхронизации трекера "
           "ещё не применила запись, либо сервер принял её и не применил.\n"
           "  Различает повтор: та же команда прошла — была очередь; упала снова — "
           "смотри задачу в трекере.\n"
           "FAILED (failures=1)\n")

    def test_a_single_stuck_object_is_named_as_a_fork_not_as_a_cause(self):
        found = self.runner.env_refusals(self.LAG)
        self.assertEqual(len(found), 1, "одиночное неподтверждение не названо вовсе")
        why, n = found[0]
        self.assertEqual(n, 1)
        self.assertIn("похоже", why, "вердикт звучит как установленная причина")
        self.assertIn("дефект", why, "вердикт снимает подозрение с дефекта")
        self.assertIn("в изоляции", why, "вердикт не говорит, чем разрешить развилку")
        # «отказ трекера» — формула ДРУГОГО класса, где причину сказал сам
        # сервер. Здесь её нет ни в каком виде: иначе развилка на слух
        # превращается в приговор среде, и повторять никто не пойдёт.
        self.assertNotIn("отказ трекера", why)

    def test_the_same_object_twice_is_still_one_incident(self):
        """Один отказ печатается дважды: из `die()` и в тексте упавшей проверки.
        Считаются объекты, иначе один и тот же лаг выглядел бы серией."""
        found = self.runner.env_refusals(self.LAG + self.LAG)
        self.assertEqual([n for _, n in found], [2])

    def test_several_stuck_objects_are_not_blamed_on_the_queue(self):
        """Сломанное подтверждение валит подряд всё, что идёт тем же путём.
        Списать такое на среду — прикрыть ровно тот класс дефектов, ради
        которого циклы подтверждения и писались."""
        text = "".join(
            f"T-{i}c3d4e5f-1111-2222-3333-444455556666: правка не применилась за 4 "
            f"перечитываний (3 с):\n    приоритет: просили 1, в трекере 2\n"
            for i in "abc")
        self.assertEqual(self.runner.env_refusals(text), [])

    def test_the_suites_own_stub_line_is_not_evidence(self):
        """⚠ Замер: ЗЕЛЁНЫЙ прогон `fast` печатает эту строку сам — в нём
        проверяется die-ветка `rename_task` на заглушке. Без гейта на форму id
        классификатор ловил бы собственный набор и объявлял отставшую очередь на
        любом красном `fast`."""
        text = ("T-1: заголовок не применился за 4 перечитываний (0 с) — "
                "в трекере по-прежнему «старый».\n"
                "  Причин две, и отсюда они неразличимы: очередь синхронизации "
                "трекера ещё не применила запись, либо сервер принял её и не "
                "применил.\n"
                "FAIL: test_something_else\nAssertionError: 'a' != 'b'\n")
        self.assertEqual(self.runner.env_refusals(text), [])

    def test_every_mark_is_a_literal_from_the_source(self):
        """Формулировки взяты из кода, а не по памяти, и обязаны там остаться:
        переписали сообщение в `die()` — краснеет этот тест, а не следующий
        живой прогон, который молча перестал бы узнавать свой же отказ."""
        sources = ""
        for path in (support.SING, os.path.join(support.TOOLS, "zz-project.py")):
            with open(path, encoding="utf-8") as f:
                sources += f.read()
        for mark in self.runner.SETTLE_MARKS:
            self.assertIn(mark, sources,
                          f"формулировки «{mark}» в коде больше нет — "
                          "классификатор ловит текст, которого никто не печатает")
        # Сетевой маркер ENV_REFUSALS тоже литерал die() request() (f-строка
        # собирается в рантайме, префикс «Сеть недоступна» — дословно). Остальные
        # маркеры ENV_REFUSALS литералами в коде не являются: «HTTP 429»
        # собирается из номера, «Sync error»/«Default task group not found» —
        # это текст ОТВЕТА сервера, а не нашей печати.
        self.assertIn("Сеть недоступна", sources,
                      "маркера «Сеть недоступна» в коде больше нет — "
                      "классификатор ловит текст, которого никто не печатает")
        # «429-окно» — литерал sing.LOCK_429_MARK, по нему run.py (preflight
        # и env_refusals) отличает межпроцессный лок от HTTP 429.
        self.assertIn("429-окно", sources,
                      "маркера «429-окно» в коде больше нет — "
                      "классификатор ловит текст, которого никто не печатает")
# ------------------------------------------------------- токен: Keychain vs sandbox


class KeychainDiagnosisTest(unittest.TestCase):
    """Ложный диагноз «Токен не найден» в sandbox уводил пересоздавать живой токен.

    Транскрипты stderr ниже — снятые с `security` дословно, а не сочинённые:
    под запретом mach-lookup на com.apple.SecurityServer утилита отвечает ТЕМ ЖЕ
    кодом 44 и ТОЙ ЖЕ строкой «could not be found», что и при отсутствии записи.
    Поэтому проверка на коде возврата покраснеть не может — судим по stderr.

    Keychain здесь не читается ни разу: `subprocess` подменён в пространстве
    имён модуля (группа fast обязана проходить там, где Keychain пуст).
    """

    ABSENT_ERR = ("security: SecKeychainSearchCopyNext: The specified item "
                  "could not be found in the keychain.\n")
    DENIED_ERR = ("security: SecKeychainSearchCreateFromAttributes: One or more "
                  "parameters passed to a function were not valid.\n"
                  "security: SecKeychainSearchCopyNext: The specified item "
                  "could not be found in the keychain.\n")

    def fake_subprocess(self, result=None, raises=None):
        """Подменить subprocess ТОЛЬКО внутри sing, не трогая настоящий модуль."""
        import types

        def run(*a, **kw):
            if raises is not None:
                raise raises
            return result

        saved = sing.subprocess
        self.addCleanup(lambda: setattr(sing, "subprocess", saved))
        sing.subprocess = types.SimpleNamespace(
            run=run,
            SubprocessError=subprocess.SubprocessError,
            TimeoutExpired=subprocess.TimeoutExpired,
        )

    @staticmethod
    def completed(returncode, stdout="", stderr=""):
        return subprocess.CompletedProcess([], returncode, stdout, stderr)

    # --- классификация (чистая функция, без Keychain вовсе)

    def test_absent_and_denied_share_exit_code(self):
        """Главный факт задачи: код 44 одинаков, решает только stderr."""
        self.assertEqual(sing.classify_keychain(44, "", self.ABSENT_ERR),
                         sing.KC_ABSENT)
        self.assertEqual(sing.classify_keychain(44, "", self.DENIED_ERR),
                         sing.KC_DENIED)

    def test_ok_when_value_read(self):
        self.assertEqual(sing.classify_keychain(0, "t0k\n", ""), sing.KC_OK)
        # код 0 без значения — не «ок»
        self.assertNotEqual(sing.classify_keychain(0, "  \n", ""), sing.KC_OK)

    def test_killed_without_stderr_is_denied(self):
        """Процесс убит песочницей: об отсутствии записи `security` говорит вслух,
        молчаливый отказ — это не «записи нет»."""
        self.assertEqual(sing.classify_keychain(-9, "", ""), sing.KC_DENIED)

    # --- чтение (подменён subprocess)

    def test_missing_security_binary(self):
        self.fake_subprocess(raises=FileNotFoundError("security"))
        self.assertEqual(sing.read_keychain_token(), (None, sing.KC_NO_SECURITY))

    def test_timeout_is_denied_not_absent(self):
        """Залоченный Keychain ждёт диалога разблокировки — это отказ, не отсутствие."""
        self.fake_subprocess(raises=subprocess.TimeoutExpired("security", 10))
        self.assertEqual(sing.read_keychain_token(), (None, sing.KC_DENIED))

    def test_reads_value_without_leaking_it_on_failure(self):
        self.fake_subprocess(result=self.completed(0, "t0k3n\n"))
        self.assertEqual(sing.read_keychain_token(), ("t0k3n", sing.KC_OK))
        self.fake_subprocess(result=self.completed(44, "", self.DENIED_ERR))
        self.assertEqual(sing.read_keychain_token(), (None, sing.KC_DENIED))

    # --- сообщения

    def test_messages_differ_and_are_actionable(self):
        absent = sing.token_problem(sing.KC_ABSENT)
        denied = sing.token_problem(sing.KC_DENIED)
        self.assertNotEqual(absent, denied)
        # отсутствие записи -> создать и положить
        self.assertIn("add-generic-password", absent)
        # отказ среды -> НЕ пересоздавать токен, а разобраться с доступом
        self.assertIn("list-keychains", denied)
        self.assertIn("sandbox", denied.lower())
        self.assertNotIn("add-generic-password", denied)

    def test_messages_never_advise_putting_secret_into_env(self):
        """Совет «экспортируй токен в переменную» уводит секрет в историю шелла."""
        for status in (sing.KC_ABSENT, sing.KC_DENIED, sing.KC_NO_SECURITY):
            msg = sing.token_problem(status)
            self.assertNotIn("SINGULARITY_TOKEN", msg)
            self.assertNotIn("export", msg.lower())

    def test_get_token_dies_with_the_matching_diagnosis(self):
        """Ни токена в окружении, ни файла: остаётся ровно диагноз Keychain."""
        with tempfile.TemporaryDirectory() as home:
            for status, err, mark in (
                (sing.KC_ABSENT, self.ABSENT_ERR, "add-generic-password"),
                (sing.KC_DENIED, self.DENIED_ERR, "list-keychains"),
            ):
                self.fake_subprocess(result=self.completed(44, "", err))
                with support.env(SINGULARITY_TOKEN=None, HOME=home):
                    with quiet() as out, self.assertRaises(SystemExit):
                        sing.get_token()
                text = out.getvalue()
                self.assertIn(mark, text, status)
                # сам секрет в отказ не попадает ни при каком исходе
                self.assertNotIn("t0k3n", text)

    # --- doctor

    def test_token_source_names_place_not_value(self):
        self.fake_subprocess(result=self.completed(0, "t0k3n\n"))
        with support.env(SINGULARITY_TOKEN=None):
            src, status = sing.token_source()
        self.assertEqual(status, sing.KC_OK)
        self.assertIn("Keychain", src)
        self.assertNotIn("t0k3n", src)

    def test_token_source_reports_denied_keychain_behind_fallback_file(self):
        """Токен взялся из файла, а Keychain молчит — doctor обязан это назвать."""
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, ".claude"))
            with open(os.path.join(home, ".claude", ".singularity-token"), "w") as f:
                f.write("t0k3n\n")
            self.fake_subprocess(result=self.completed(44, "", self.DENIED_ERR))
            with support.env(SINGULARITY_TOKEN=None, HOME=home):
                src, status = sing.token_source()
        self.assertIn(".singularity-token", src)
        self.assertEqual(status, sing.KC_DENIED)
# ------------------------------------------------- адресация соседнего проекта


class _Args:
    """Заменитель argparse.Namespace: command_config читает только --project."""

    def __init__(self, project=None):
        self.project = project


class AdHocProjectTest(unittest.TestCase):
    """`--project` — адресация ОДНОЙ команды (T-11e50aee).

    Проверяется главное, что может сломаться молча: ограничение области держится
    по АДРЕСУЕМОМУ проекту, колонки берутся с его доски, а привязка репозитория
    на диске остаётся нетронутой — флаг адресует, а не переключает.
    """

    ROOT = {"id": "P-root", "title": sing.ROOT_PROJECT_TITLE}
    MINE = {"id": "P-mine", "title": "мой-репозиторий", "parent": "P-root"}
    NEIGHBOUR = {"id": "P-neigh", "title": "соседний", "parent": "P-root"}
    TWIN = {"id": "P-twin", "title": "соседний-двойник", "parent": "P-root"}
    NESTED = {"id": "P-nest", "title": "вложенный", "parent": "P-neigh"}
    OUTSIDE = {"id": "P-out", "title": "личное", "parent": None}
    # тёзка снаружи области: он не должен даже попадать в поиск, иначе отказ
    # приходит от последней проверки, а до неё чужой проект успевает найтись
    OUTSIDE_TWIN = {"id": "P-out2", "title": "соседний-чужой", "parent": None}
    ALL = [ROOT, MINE, NEIGHBOUR, TWIN, NESTED, OUTSIDE, OUTSIDE_TWIN]

    def setUp(self):
        self.addCleanup(setattr, sing, "all_projects", sing.all_projects)
        self.addCleanup(setattr, sing, "project_statuses", sing.project_statuses)
        sing.all_projects = lambda: [dict(p) for p in self.ALL]
        self.statuses = self._full_board
        sing.project_statuses = lambda pid: self.statuses(pid)

    @staticmethod
    def _full_board(pid):
        cols = [{"id": sing.system_status_id(pid, r), "name": sing.DEFAULT_COLUMNS[r]}
                for r in ("todo", "wip", "done")]
        cols += [{"id": f"KS-{pid}-REVIEW", "name": sing.DEFAULT_COLUMNS["review"]},
                 {"id": f"KS-{pid}-BLOCK", "name": sing.DEFAULT_COLUMNS["blocked"]}]
        return cols

    # ---------------------------------------------------------- область работы

    def test_project_outside_the_root_is_refused(self):
        """Главное свойство флага: он адресует, но не расширяет область."""
        with quiet() as err, self.assertRaises(SystemExit):
            sing.config_for_project("личное")
        self.assertIn("ЗАПРЕЩЕНО", err.getvalue())
        self.assertIn(sing.ROOT_PROJECT_TITLE, err.getvalue())

    def test_project_outside_the_root_is_refused_by_id_too(self):
        """P-id мимо названия — та же дверь, а не обход."""
        with quiet() as err, self.assertRaises(SystemExit):
            sing.config_for_project("P-out")
        self.assertIn("ЗАПРЕЩЕНО", err.getvalue())

    def test_root_project_itself_is_refused(self):
        with quiet() as err, self.assertRaises(SystemExit):
            sing.config_for_project(sing.ROOT_PROJECT_TITLE)
        self.assertIn("корневой", err.getvalue())

    def test_unknown_project_is_a_refusal_not_a_fallback(self):
        """Промах по имени обязан быть отказом: молчаливый откат на привязку
        завёл бы карточку не в тот проект и выглядел бы как успех."""
        with quiet() as err, self.assertRaises(SystemExit):
            sing.config_for_project("такого-нет")
        self.assertIn(sing.ROOT_PROJECT_TITLE, err.getvalue())

    def test_ambiguous_reference_is_refused_with_the_list(self):
        with quiet() as err, self.assertRaises(SystemExit):
            sing.config_for_project("сосед")
        self.assertIn("P-neigh", err.getvalue())
        self.assertIn("P-twin", err.getvalue())
        self.assertNotIn("P-out2", err.getvalue(),
                         "проект вне области не должен даже попадать в поиск")

    def test_exact_title_wins_over_substring(self):
        """Иначе однозначный запрос «соседний» выглядел бы неоднозначным."""
        cfg = sing.config_for_project("соседний")
        self.assertEqual(cfg["projectId"], "P-neigh")

    def test_nested_subproject_is_addressable(self):
        """Область — всё дерево под корнем, а не только его прямые дети."""
        self.assertEqual(sing.config_for_project("вложенный")["projectId"], "P-nest")

    def test_scope_list_excludes_the_root_itself(self):
        ids = {p["id"] for p in sing.projects_in_scope()}
        self.assertEqual(ids, {"P-mine", "P-neigh", "P-twin", "P-nest"},
                         "в области — только дерево под корнем, без самого корня")

    # ---------------------------------------------------------------- колонки

    def test_columns_are_read_from_the_addressed_board(self):
        cfg = sing.config_for_project("P-neigh")
        self.assertEqual(cfg["columns"]["todo"],
                         sing.system_status_id("P-neigh", "todo"))
        self.assertEqual(cfg["columns"]["review"], "KS-P-neigh-REVIEW")
        self.assertEqual(cfg["projectTitle"], "соседний")
        self.assertEqual(cfg["adhoc"], "P-neigh")

    def test_system_column_wins_over_a_namesake(self):
        """Системная колонка приоритетна, как и в init: своя колонка с тем же
        названием не должна подменять доску приложения."""
        self.statuses = lambda pid: (
            [{"id": "KS-самодельная", "name": sing.DEFAULT_COLUMNS["todo"]}]
            + self._full_board(pid))
        self.assertEqual(sing.config_for_project("P-neigh")["columns"]["todo"],
                         sing.system_status_id("P-neigh", "todo"))

    def test_removed_column_is_not_used(self):
        self.statuses = lambda pid: [
            {"id": "KS-мертвая", "name": sing.DEFAULT_COLUMNS["todo"], "removed": True}]
        self.assertEqual(sing.config_for_project("P-neigh")["columns"], {})

    def test_missing_role_is_not_guessed(self):
        """Колонки под роль нет — значит нет. Придуманная колонка положила бы
        задачу не туда и отчиталась бы об успехе."""
        self.statuses = lambda pid: [
            {"id": sing.system_status_id(pid, "todo"),
             "name": sing.DEFAULT_COLUMNS["todo"]}]
        cfg = sing.config_for_project("P-neigh")
        self.assertEqual(list(cfg["columns"]), ["todo"])
        with quiet() as err, self.assertRaises(SystemExit):
            sing.col_id(cfg, "review")
        text = err.getvalue()
        self.assertIn("соседний", text)
        self.assertNotIn("init --apply", text,
                         "совет привязать ТЕКУЩИЙ репозиторий к чужому проекту вреден")

    # ------------------------------------------------- привязка на диске цела

    def test_project_flag_does_not_touch_the_binding_on_disk(self):
        """`--project` — адресация, а не переключение репозитория."""
        repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repo, True)
        cfg_path = os.path.join(repo, ".agents", "singularity.json")
        os.makedirs(os.path.dirname(cfg_path))
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump({"projectId": "P-mine", "projectTitle": "мой-репозиторий",
                       "columns": {"todo": "KS-P-mine-TODO"}}, f, ensure_ascii=False)
        with open(cfg_path, encoding="utf-8") as f:
            before = f.read()

        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(repo)

        picked, _ = sing.command_config(_Args(project="соседний"))
        self.assertEqual(picked["projectId"], "P-neigh")
        with open(cfg_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), before,
                             "--project переписал привязку репозитория")
        # следующая команда снова работает со своим проектом
        own, path = sing.command_config(_Args())
        self.assertEqual(own["projectId"], "P-mine")
        self.assertEqual(os.path.realpath(path), os.path.realpath(cfg_path))
        self.assertNotIn("adhoc", own)


class ProjectFlagSurfaceTest(unittest.TestCase):
    """Кто умеет адресовать чужой проект, а кто намеренно нет.

    Решение: читать чужую доску и завести в ней карточку безопасно, а БРАТЬ
    оттуда задачу в работу — нет. `start`/`next` держат задачу agent-тегом и
    колонкой «В работе», а делать её пришлось бы в чужом репозитории; сессии,
    работающие в нём, этого захвата не ждут. Проверяется argparse — то, обо что
    упирается агент.
    """

    def _help(self, cmd):
        p = subprocess.run([sys.executable, support.SING, cmd, "--help"],
                           env=support.clean_env(SINGULARITY_API="http://127.0.0.1:1"),
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_add_list_board_take_project(self):
        for cmd in ("add", "list", "board"):
            self.assertIn("--project", self._help(cmd), f"{cmd} без --project")

    def test_next_and_start_do_not_take_project(self):
        for cmd in ("next", "start", "move", "done"):
            self.assertNotIn("--project", self._help(cmd),
                             f"{cmd} не должен адресовать чужой проект")

    def test_next_with_project_fails_before_any_request(self):
        """Отказ argparse, а не тихое игнорирование флага: молча забытый флаг —
        это выдача задачи из СВОЕГО проекта под видом чужого."""
        p = subprocess.run([sys.executable, support.SING, "next", "--project", "любой"],
                           env=support.clean_env(SINGULARITY_API="http://127.0.0.1:1"),
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)
        self.assertIn("unrecognized arguments", p.stderr)


class OrphanCommandTest(unittest.TestCase):
    """sing.py orphan: сироты — открытые карты без живой kanban-связки.

    Замещена граница сети (paged + request); всё остальное —
    all_projects/projects_in_scope/board_tasks/project_statuses — работает
    в бою через тот же paged. Успех bind подтверждается ПЕРЕЧИТЫВАНИЕМ
    связки, а не кодом POST: в наборе есть и случай, когда API ответил 200,
    ничего не сделав.
    """

    ROOT = {"id": "P-root1111-0000-0000-0000-000000000000",
            "title": "ИИ проекты", "parent": None, "removed": False}
    PA = {"id": "P-aaaa0000-0000-0000-0000-000000000001", "title": "alpha",
          "parent": ROOT["id"], "removed": False}
    PB = {"id": "P-bbbb0000-0000-0000-0000-000000000001", "title": "beta",
          "parent": ROOT["id"], "removed": False}
    PC = {"id": "P-cccc0000-0000-0000-0000-000000000001", "title": "archived",
          "parent": ROOT["id"], "removed": False,
          "journalDate": "2026-01-01T00:00:00.000Z"}
    PD = {"id": "P-dddd0000-0000-0000-0000-000000000001", "title": "delta",
          "parent": ROOT["id"], "removed": False}
    PE = {"id": "P-eeee0000-0000-0000-0000-000000000001", "title": "eps",
          "parent": ROOT["id"], "removed": False}
    PROJECTS = [ROOT, PA, PB, PC, PD, PE]

    PA_TODO = "KS-PA-TODO"
    PA_WIP = "KS-PA-WIP"

    T_BIND = "T-11111111-0000-0000-0000-000000000001"
    T_AGENT = "T-22222222-0000-0000-0000-000000000002"
    T_USER = "T-0d4984b3-0000-0000-0000-000000000003"
    T_LINKED = "T-33333333-0000-0000-0000-000000000004"
    T_DONE = "T-44444444-0000-0000-0000-000000000005"
    T_JOUR = "T-55555555-0000-0000-0000-000000000006"
    T_REMOVED = "T-66666666-0000-0000-0000-000000000007"
    T_OFFPRJ = "T-77777777-0000-0000-0000-000000000008"
    T_TODAY = "T-99999999-0000-0000-0000-000000000009"
    T_BETA = "T-bbbb0001-0000-0000-0000-000000000001"
    T_DELTA = "T-bbbb0002-0000-0000-0000-000000000001"
    T_EPS = "T-bbbb0003-0000-0000-0000-000000000001"
    T_ARCH = "T-cccc0001-0000-0000-0000-000000000001"
    T_PRE_AGENT = "T-bbbb0011-0000-0000-0000-000000000001"
    T_PRE_PROJ = "T-bbbb0012-0000-0000-0000-000000000001"
    T_PRE_NOREAD = "T-bbbb0013-0000-0000-0000-000000000001"

    TASKS = [
        _orphan_task(T_BIND, PA["id"], "кандидат на bind", tags=["TG-work"]),
        _orphan_task(T_AGENT, PA["id"], "агентская карта", tags=["TG-agent"]),
        _orphan_task(T_USER, PA["id"], "карта из пользовательского списка"),
        _orphan_task(T_LINKED, PA["id"], "в колонке"),
        _orphan_task(T_DONE, PA["id"], "выполнена", checked=1),
        _orphan_task(T_JOUR, PA["id"], "в дневнике", checked=1,
                     journal="2026-01-02T00:00:00.000Z"),
        _orphan_task(T_REMOVED, PA["id"], "удалена", removed=True),
        _orphan_task(T_OFFPRJ, PA["id"], "на колонке чужого проекта"),
        _orphan_task(T_TODAY, PA["id"], "на «Сегодня»"),
        _orphan_task(T_BETA, PB["id"], "сирота beta"),
        _orphan_task(T_DELTA, PD["id"], "сирота delta"),
        _orphan_task(T_EPS, PE["id"], "сирота eps"),
        _orphan_task(T_ARCH, PC["id"], "сирота архивного"),
    ]

    LINKS = [
        {"id": "KTS-" + T_LINKED, "taskId": T_LINKED, "statusId": PA_TODO,
         "removed": False},
        # чужая колонка и системная «Сегодня» — живые связки, но не на свой
        # проект: это offproject, а не «связана»
        {"id": "KTS-" + T_OFFPRJ, "taskId": T_OFFPRJ,
         "statusId": "KS-PB-TODO", "removed": False},
        {"id": "KTS-" + T_TODAY, "taskId": T_TODAY,
         "statusId": "KS-P-TODAY-0000", "removed": False},
        # удалённая связка не спасает карту: T_BIND остаётся сиротой
        {"id": "KTS-" + T_BIND, "taskId": T_BIND, "statusId": PA_TODO,
         "removed": True},
    ]

    STATUSES = {
        PA["id"]: [
            {"id": PA_TODO, "name": "Новые", "removed": False},
            {"id": PA_WIP, "name": "В работе", "removed": False},
        ],
        # две «Новые» — split
        PB["id"]: [
            {"id": "KS-PB-TODO", "name": "Новые", "removed": False},
            {"id": "KS-PB-ALT", "name": "Новые", "removed": False},
        ],
        # «Новых» нет, системный TODO тоже отсутствует — missing
        PD["id"]: [
            {"id": "KS-PD-DONE", "name": "Готово", "removed": False},
        ],
        # «Новых» нет, но системный TODO жив — id-only
        PE["id"]: [
            {"id": "KS-PE-DONE", "name": "Готово", "removed": False},
        ],
        PC["id"]: [
            {"id": "KS-PC-TODO", "name": "Новые", "removed": False},
        ],
    }

    # Ключи — полные пути ручки GET /kanban-status/<id>, как их шлёт sing.py
    SYS_TODO = {
        f"/kanban-status/KS-{PD['id']}-TODO": None,
        f"/kanban-status/KS-{PE['id']}-TODO":
            {"id": f"KS-{PE['id']}-TODO", "name": "Новые", "removed": False},
    }

    TAGS = [
        {"id": "TG-agent", "title": "agent:claude"},
        {"id": "TG-work", "title": "work"},
    ]

    def _run(self, argv, tasks=None, links=None, statuses=None,
             projects=None, tags=None, sys_todo=None, task_by_id=None,
             race_links=None, posted_visible=True, underfilled=False):
        """sing.main() с замещённой границей сети. Возвращает
        (exit_code, stdout, stderr, state)."""
        tasks = self.TASKS if tasks is None else tasks
        links = self.LINKS if links is None else links
        statuses = self.STATUSES if statuses is None else statuses
        projects = self.PROJECTS if projects is None else projects
        tags = self.TAGS if tags is None else tags
        sys_todo = self.SYS_TODO if sys_todo is None else sys_todo
        race = race_links or []
        if task_by_id is None:
            task_by_id = {t["id"]: t for t in tasks}
        state = {"calls": [], "posted": [], "task_pids": []}

        def fake_request(method, path, query=None, body=None, soft=False):
            state["calls"].append((method, path))
            if method == "POST" and path == "/kanban-task-status":
                state["posted"].append(dict(body))
                return {}
            if method == "GET" and path.startswith("/task/"):
                t = task_by_id.get(path.rsplit("/", 1)[1])
                if t is None:
                    return None if soft else {"id": path.rsplit("/", 1)[1]}
                return dict(t)
            if method == "GET" and path.startswith("/kanban-status/"):
                return sys_todo.get(path)
            return {}

        def fake_paged(path, key, query=None, **kw):
            q = query or {}
            if path == "/project":
                return [dict(p) for p in projects]
            if path == "/task":
                pid = q.get("projectId")
                state["task_pids"].append(pid)
                return [dict(t) for t in tasks
                        if t.get("projectId") == pid]
            if path == "/kanban-task-status":
                tid = q.get("taskId")
                if underfilled and tid is None:
                    # недобор находят ВО ВРЕМЯ скана (перед ним снапшот длины)
                    sing.UNDERFILLED.append(("/kanban-task-status", 5, 3))
                out = [dict(l) for l in links
                       if tid is None or l.get("taskId") == tid]
                # связь, появившаяся МЕЖДУ сканом и пре-чеком (гонка)
                out += [dict(l) for l in race
                        if tid is not None and l.get("taskId") == tid]
                if posted_visible:
                    # живое API отдаёт по ?taskId= только связки ЭТОЙ карты
                    out += [{"id": "KTS-" + b["taskId"], "taskId": b["taskId"],
                             "statusId": b["statusId"], "removed": False}
                            for b in state["posted"]
                            if tid is None or b["taskId"] == tid]
                return out
            if path == "/tag":
                return [dict(t) for t in tags]
            if path == "/kanban-status":
                return [dict(s) for s in statuses.get(q.get("projectId"), [])]
            return []

        out, err = io.StringIO(), io.StringIO()
        code = None
        with mock.patch.object(sing, "paged", side_effect=fake_paged), \
                mock.patch.object(sing, "request", side_effect=fake_request), \
                mock.patch.object(sing, "_PROJECTS_CACHE", []), \
                mock.patch.object(sys, "argv", ["sing.py"] + list(argv)), \
                mock.patch.object(sing, "warn_if_skill_drifted"), \
                mock.patch("time.sleep"), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            try:
                sing.main()
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue(), state

    def test_scan_counts_and_categories(self):
        code, out, _err, state = self._run(["orphan"])
        self.assertIsNone(code)
        self.assertIn("open=6 orphans=3  todo=ok", out)
        self.assertIn("open=1 orphans=1  todo=split", out)
        self.assertIn("open=1 orphans=1  todo=missing", out)
        self.assertIn("open=1 orphans=1  todo=id-only", out)
        self.assertIn("связок живых 3 из 4", out)
        self.assertIn("открытых 9, сирот 6 (bind 4 · user-list 1 · agent 1)", out)
        self.assertIn("вне своих колонок: 2", out)
        self.assertIn("Архивных подпроектов пропущено: 1", out)
        self.assertIn("кандидаты на привязку: 4", out)
        self.assertIn("пользовательский список: 1", out)
        self.assertIn("agent-тег: 1", out)
        # сироты названы полным id с проектом; agent-тег — в скобках
        self.assertIn(f"{self.T_BIND}  [alpha]", out)
        self.assertIn(f"{self.T_USER}  [alpha]", out)
        self.assertIn(f"{self.T_AGENT}  [alpha]  агентская карта  (agent:claude)",
                      out)
        # не-сироты в списке нет: выполненная, дневник, удалённая, архивный проект
        for absent in (self.T_DONE, self.T_JOUR, self.T_REMOVED, self.T_ARCH):
            self.assertNotIn(absent, out)
        # скан не пишет: ни одного POST
        self.assertNotIn("POST", [m for m, _ in state["calls"]])
        # архивный проект даже не запрашивается
        self.assertNotIn(self.PC["id"], state["task_pids"])

    def test_scan_no_orphans_line(self):
        links = self.LINKS + [
            {"id": "KTS-" + t, "taskId": t, "statusId": self.PA_TODO,
             "removed": False}
            for t in (self.T_BIND, self.T_AGENT, self.T_USER)
        ] + [
            {"id": "KTS-" + self.T_BETA, "taskId": self.T_BETA,
             "statusId": "KS-PB-TODO", "removed": False},
            {"id": "KTS-" + self.T_DELTA, "taskId": self.T_DELTA,
             "statusId": "KS-PD-DONE", "removed": False},
            {"id": "KTS-" + self.T_EPS, "taskId": self.T_EPS,
             "statusId": "KS-PE-DONE", "removed": False},
        ]
        code, out, _err, _state = self._run(["orphan"], links=links)
        self.assertIsNone(code)
        self.assertIn("сирот нет", out)
        self.assertIn("сирот 0", out)
        # offproject при этом остаётся: чужие колонки не делают карту своей
        self.assertIn("вне своих колонок: 2", out)

    def test_underfilled_refuses_scan_and_bind(self):
        code, _out, err, state = self._run(["orphan", "--bind"],
                                           underfilled=True)
        self.assertEqual(code, 3)
        self.assertIn("Неполная выборка", err)
        self.assertIn("привязка не выполнена", err)
        self.assertEqual(state["posted"], [])
        self.assertNotIn("POST", [m for m, _ in state["calls"]])

    def test_bind_confirms_by_reread_not_post_status(self):
        code, out, _err, state = self._run(["orphan", "--bind"])
        self.assertIsNone(code)
        self.assertIn(f"{self.T_BIND}  bound  [alpha] (попытка 1)", out)
        self.assertIn(f"{self.T_EPS}  bound  [eps] (попытка 1)", out)
        self.assertIn("СВОДКА: привязано 2 / пропущено 2 / не удалось 0 из 4",
                      out)
        self.assertIn("пропуск: нет колонки «Новые» (split) — 1", out)
        self.assertIn("пропуск: нет колонки «Новые» (missing) — 1", out)
        # POST только у кандидатов: alpha — по единственной «Новые»,
        # eps — по системному id, которого нет в списке колонок
        self.assertEqual(state["posted"], [
            {"taskId": self.T_BIND, "statusId": self.PA_TODO},
            {"taskId": self.T_EPS,
             "statusId": f"KS-{self.PE['id']}-TODO"},
        ])

    def test_bind_fails_when_reread_shows_nothing(self):
        """API ответил 200, а связка не появилась: успех — только по
        перечитыванию, 3 попытки, итог failed и код 1."""
        code, out, _err, state = self._run(["orphan", "--bind"],
                                           posted_visible=False)
        self.assertEqual(code, 1)
        bodies = [(b["taskId"], b["statusId"]) for b in state["posted"]]
        self.assertEqual(len(bodies), 6)
        self.assertEqual(bodies.count((self.T_BIND, self.PA_TODO)), 3)
        self.assertEqual(
            bodies.count((self.T_EPS, f"KS-{self.PE['id']}-TODO")), 3)
        self.assertIn("не удалось 2 из 4", out)
        self.assertIn("связка не появилась за 3 попытки", out)

    def test_bind_prechecks_skip_without_blind_post(self):
        """Между сканом и bind карта перестала быть сиротой — skip/failed
        БЕЗ POST: живая связка, agent-тег, чужой проект, не читается."""
        extra = [
            _orphan_task(self.T_PRE_AGENT, self.PA["id"], "живой agent-тег"),
            _orphan_task(self.T_PRE_PROJ, self.PA["id"], "сменила проект"),
            _orphan_task(self.T_PRE_NOREAD, self.PA["id"], "не читается"),
        ]
        tasks = self.TASKS + extra
        by_id = {t["id"]: t for t in tasks}
        live_agent = dict(by_id[self.T_PRE_AGENT])
        live_agent["tags"] = ["TG-agent"]
        live_moved = dict(by_id[self.T_PRE_PROJ])
        live_moved["projectId"] = "P-other000-0000-0000-0000-000000000001"
        by_id[self.T_PRE_AGENT] = live_agent
        by_id[self.T_PRE_PROJ] = live_moved
        by_id[self.T_PRE_NOREAD] = None
        race = [{"id": "KTS-" + self.T_BIND, "taskId": self.T_BIND,
                 "statusId": self.PA_TODO, "removed": False}]
        code, out, _err, state = self._run(
            ["orphan", "--bind"], tasks=tasks, task_by_id=by_id,
            race_links=race)
        self.assertEqual(code, 1)   # T_PRE_NOREAD не привязалась
        self.assertIn("живая связка уже есть", out)
        self.assertIn("agent-тег: agent:claude", out)
        self.assertIn("проект сменился", out)
        self.assertIn("карта не читается", out)
        # привязана только eps: гонка/тег/проект/нечитаемость — без POST
        self.assertEqual(state["posted"],
                         [{"taskId": self.T_EPS,
                           "statusId": f"KS-{self.PE['id']}-TODO"}])
        self.assertIn("не удалось 1 из 7", out)


# ----------------------------------------------------------------------- TLS


class SslContextTest(unittest.TestCase):
    """TLS-верификация в sing.py: строгая проверка остаётся всегда, доп. CA-бандл
    догружается на macOS только при отсутствии SSL_CERT_FILE / SSL_CERT_DIR."""

    @staticmethod
    def _make_ca_and_leaf(workdir, name):
        """Создаёт пару (ca_cert, leaf_cert, leaf_key) для 127.0.0.1."""
        ca_key = os.path.join(workdir, f"{name}_ca.key")
        ca_crt = os.path.join(workdir, f"{name}_ca.crt")
        leaf_key = os.path.join(workdir, f"{name}_leaf.key")
        leaf_csr = os.path.join(workdir, f"{name}_leaf.csr")
        leaf_crt = os.path.join(workdir, f"{name}_leaf.crt")
        ext_cfg = os.path.join(workdir, f"{name}_ext.cnf")
        with open(ext_cfg, "w", encoding="utf-8") as f:
            f.write(
                "basicConstraints=CA:FALSE\n"
                "keyUsage=digitalSignature,keyEncipherment\n"
                "extendedKeyUsage=serverAuth\n"
                "subjectKeyIdentifier=hash\n"
                "authorityKeyIdentifier=keyid,issuer\n"
                "subjectAltName=IP:127.0.0.1\n"
            )
        ca_ext = os.path.join(workdir, f"{name}_ca_ext.cnf")
        with open(ca_ext, "w", encoding="utf-8") as f:
            f.write(
                "[req]\n"
                "distinguished_name=dn\n"
                "x509_extensions=v3_ca\n"
                "prompt=no\n"
                "[dn]\n"
                f"CN={name} Root CA\n"
                "[v3_ca]\n"
                "basicConstraints=critical,CA:TRUE\n"
                "keyUsage=critical,keyCertSign,cRLSign\n"
                "subjectKeyIdentifier=hash\n"
                "authorityKeyIdentifier=keyid:always,issuer\n"
            )
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-keyout", ca_key, "-out", ca_crt, "-days", "2",
             "-config", ca_ext],
            check=True, capture_output=True,
        )
        subprocess.run(
            ["openssl", "req", "-newkey", "rsa:2048", "-nodes",
             "-keyout", leaf_key, "-out", leaf_csr,
             "-subj", "/CN=127.0.0.1"],
            check=True, capture_output=True,
        )
        subprocess.run(
            ["openssl", "x509", "-req", "-in", leaf_csr,
             "-CA", ca_crt, "-CAkey", ca_key, "-CAcreateserial",
             "-out", leaf_crt, "-days", "2", "-extfile", ext_cfg],
            check=True, capture_output=True,
        )
        return ca_crt, leaf_crt, leaf_key

    @staticmethod
    def _start_tls_server(leaf_crt, leaf_key, counter):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                counter[0] += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"projects": []}')

            def log_message(self, *_args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        srv_ctx.load_cert_chain(certfile=leaf_crt, keyfile=leaf_key)
        srv.socket = srv_ctx.wrap_socket(srv.socket, server_side=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv

    def test_defaults_keep_strict_verification(self):
        sing._SSL_CTX_CACHE.clear()
        ctx = sing.build_ssl_context(env={}, ca_bundles=())
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    @unittest.skipUnless(shutil.which("openssl"), "нужен openssl для генерации тестовых TLS-сертификатов")
    def test_extra_bundle_accepts_trusted_and_rejects_untrusted(self):
        with tempfile.TemporaryDirectory() as tmp:
            ca_a, leaf_a, key_a = self._make_ca_and_leaf(tmp, "trusted")
            ca_b, leaf_b, key_b = self._make_ca_and_leaf(tmp, "other")
            hits_a = [0]
            hits_b = [0]
            srv_a = self._start_tls_server(leaf_a, key_a, hits_a)
            srv_b = self._start_tls_server(leaf_b, key_b, hits_b)
            self.addCleanup(lambda: (srv_a.shutdown(), srv_a.server_close()))
            self.addCleanup(lambda: (srv_b.shutdown(), srv_b.server_close()))
            url_a = f"https://127.0.0.1:{srv_a.server_address[1]}/project"
            url_b = f"https://127.0.0.1:{srv_b.server_address[1]}/project"

            sing._SSL_CTX_CACHE.clear()
            with mock.patch.object(sys, "platform", "darwin"):
                # 1. Доп. CA-бандл позволяет пройти верификацию против своего сервера
                ctx_a = sing.build_ssl_context(env={}, ca_bundles=(ca_a,))
                with urllib.request.urlopen(url_a, timeout=5, context=ctx_a) as resp:
                    self.assertEqual(resp.status, 200)

                # 2. Недоверенная цепочка по-прежнему отвергается
                with self.assertRaises(urllib.error.URLError) as cm:
                    urllib.request.urlopen(url_b, timeout=5, context=ctx_a)
                self.assertIsInstance(cm.exception.reason, ssl.SSLCertVerificationError)

                # 3. Явный SSL_CERT_FILE не смешивается с ca_bundles
                ctx_env = sing.build_ssl_context(
                    env={"SSL_CERT_FILE": ca_b}, ca_bundles=(ca_a,),
                )
                with self.assertRaises(urllib.error.URLError) as cm2:
                    urllib.request.urlopen(url_a, timeout=5, context=ctx_env)
                self.assertIsInstance(cm2.exception.reason, ssl.SSLCertVerificationError)
                with urllib.request.urlopen(url_b, timeout=5, context=ctx_env) as resp:
                    self.assertEqual(resp.status, 200)

            # 4. request() при TLS-ошибке падает сразу без 3 повторов и даёт подсказку
            s_mod = support.load_sing("sing_tls", api=f"https://127.0.0.1:{srv_a.server_address[1]}")
            s_mod.get_token = lambda: "stub"
            err = io.StringIO()
            with mock.patch.dict(os.environ, {"SSL_CERT_FILE": ca_b}, clear=False):
                with contextlib.redirect_stderr(err):
                    with self.assertRaises(SystemExit) as ex:
                        s_mod.request("GET", "/project")
            self.assertEqual(ex.exception.code, 1)
            self.assertIn("Сеть недоступна для GET /project", err.getvalue())
            self.assertIn("TLS-проверка не прошла", err.getvalue())
            self.assertNotIn("попыток:", err.getvalue())
