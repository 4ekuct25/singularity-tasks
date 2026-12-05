"""done на уже закрытую карту — отказ ДО записи (T-2e0394ac).

Рецидив трижды: 10-17 multihop (четыре РЕЗУЛЬТАТ-блока), 17.11 (bloat 41,5 КБ
от повторных done в 429-окно), 19.11 (done повторили после компакции — сводка
контекста не отразила, что done уже был). Механизм: `done` дописывает результат
в заметку, и повторный ход по закрытой карте дописывает второй блок. Отказ
обязан случиться ДО любой записи: заметка не тронута, RC≠0, и текст отказа
называет remediation — `report` (дописывать итог к закрытой карте).

Живой путь (первый done закрыл, второй отказал, ровно один РЕЗУЛЬТАТ) —
tests/test_live.CycleTest; здесь — окно на моках: ни сети, ни токена.

Контрольный красный прогон на старом коде (обязателен, без него правка
недоказуема) — тем же файлом, другой реализацией:

    git show <base>:scripts/sing.py > /tmp/sing-old.py
    SING_UNDER_TEST=/tmp/sing-old.py tests/run.py fast

Запуск: tests/run.py fast
"""

import argparse
import contextlib
import inspect
import io
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import support  # noqa: E402

# Какую реализацию проверяем. По умолчанию — эта, из репозитория; переменной
# подставляется старая, чтобы получить контрольный красный.
SING_UNDER_TEST = os.environ.get("SING_UNDER_TEST") or support.SING
sing = support.load_module("sing_done_closed", SING_UNDER_TEST)
OLD = "карта уже закрыта" not in inspect.getsource(sing.cmd_done)
if OLD:
    print(f"\n  ⚠ контрольный прогон: {SING_UNDER_TEST} — код ДО правки",
          file=sys.stderr)


class DoneClosedTest(unittest.TestCase):

    TID = "T-12345678-1234-5678-1234-123456789abc"
    CFG = {"projectId": "P-1",
           "columns": {"todo": "KS-P1-TODO", "wip": "KS-P1-WIP",
                       "review": "KS-P1-REVIEW", "done": "KS-P1-DONE"}}

    def _run_done(self, column, report="результат: замер 42", plan=True):
        """cmd_done с подменённой границей. Возвращает (код, stderr, stdout, вызовы)."""
        if plan:
            note = sing.note_dump([{"insert": "ПЛАН (agent:zz)\nшаг\n"}])
        else:
            note = None
        task = {"id": self.TID, "title": "zz: done на закрытую карту",
                "projectId": "P-1", "checked": 1, "note": note}
        calls = []

        def spy(name):
            def _spied(*args, **kwargs):
                calls.append(name)
            return _spied

        args = argparse.Namespace(id=self.TID, report=report,
                                  no_report=False, review=False,
                                  no_plan=False, agent=None)
        with mock.patch.object(sing, "load_config",
                               return_value=(self.CFG, None)), \
                mock.patch.object(sing, "assert_task_allowed",
                                  return_value=task), \
                mock.patch.object(sing, "task_column", return_value=column), \
                mock.patch.object(sing, "note_append_fresh",
                                  side_effect=spy("note")), \
                mock.patch.object(sing, "mark_agent", side_effect=spy("agent")), \
                mock.patch.object(sing, "move_to_column", side_effect=spy("move")), \
                mock.patch.object(sing, "request", side_effect=spy("req")), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                sing.cmd_done(args)
                code = None
            except SystemExit as e:
                code = e.code
        return code, err.getvalue(), out.getvalue(), calls

    def test_done_on_closed_card_refuses_before_any_write(self):
        code, _err, _out, calls = self._run_done(self.CFG["columns"]["done"])
        self.assertEqual(code, 1, "повторный done по закрытой карте прошёл")
        self.assertEqual(calls, [], f"отказ случился уже ПОСЛЕ записи: {calls}")

    def test_refusal_names_report_and_the_untouched_note(self):
        code, err, _out, _calls = self._run_done(self.CFG["columns"]["done"])
        self.assertEqual(code, 1)
        self.assertIn("Готово", err, "отказ не называет колонку")
        self.assertIn("sing.py report", err,
                      "remediation не названа — agent не знает, чем дописать")
        self.assertIn("не тронута", err)

    def test_done_on_wip_card_still_closes(self):
        """Контроль: штатный путь не задет — результат дописан, карта закрыта."""
        code, err, out, calls = self._run_done(self.CFG["columns"]["wip"])
        self.assertIsNone(code, f"done по карте из wip отказал: {err}")
        for name in ("note", "move", "req"):
            self.assertIn(name, calls, f"штатный путь не доехал: {calls}")
        self.assertIn("закрыта", out)

    def test_plan_refusal_survives_the_column_reuse(self):
        """Карта вне wip без ПЛАНа — прежний отказ, а не новый.

        Граница рефакторинга: `col` снят один раз наверх и переиспользуется;
        сломать переиспользование — и план-проверка начнёт пускать незанятые
        карты (T-fcbdb208).
        """
        code, err, _out, calls = self._run_done(self.CFG["columns"]["todo"],
                                                plan=False)
        self.assertEqual(code, 1)
        self.assertIn("не бралась в работу", err)
        self.assertEqual(calls, [])


class DoneBrokenBindingTest(unittest.TestCase):
    """done с привязкой без колонки под роль — отказ ДО записи (T-93319efe).

    21.11 (ait_manager, scratch-привязка без columns): done дописал РЕЗУЛЬТАТ,
    потом упал с «нет колонки done в привязке»; после починки привязки
    повтор дал дубль блока — чистка руками. Отказ обязан опережать ВСЮ
    запись: ни заметка, ни колонка, ни тег.
    """

    TID = "T-12345678-1234-5678-1234-123456789abc"
    FULL_COLUMNS = {"todo": "KS-P1-TODO", "wip": "KS-P1-WIP",
                    "review": "KS-P1-REVIEW", "done": "KS-P1-DONE"}

    def _run_done(self, cfg, column, review=False):
        task = {"id": self.TID, "title": "zz: done с битой привязкой",
                "projectId": "P-1", "checked": 0,
                "note": sing.note_dump([{"insert": "ПЛАН (agent:zz)\nшаг\n"}])}
        calls = []

        def spy(name):
            def _spied(*args, **kwargs):
                calls.append(name)
            return _spied

        args = argparse.Namespace(id=self.TID, report="результат: замер 42",
                                  no_report=False, review=review,
                                  no_plan=False, agent=None)
        with mock.patch.object(sing, "load_config",
                               return_value=(cfg, None)), \
                mock.patch.object(sing, "assert_task_allowed",
                                  return_value=task), \
                mock.patch.object(sing, "task_column", return_value=column), \
                mock.patch.object(sing, "note_append_fresh",
                                  side_effect=spy("note")), \
                mock.patch.object(sing, "mark_agent", side_effect=spy("agent")), \
                mock.patch.object(sing, "move_to_column", side_effect=spy("move")), \
                mock.patch.object(sing, "request", side_effect=spy("req")), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                sing.cmd_done(args)
                code = None
            except SystemExit as e:
                code = e.code
        return code, err.getvalue(), out.getvalue(), calls

    def test_done_refuses_before_any_write_when_binding_lacks_done_column(self):
        """Ровно кейс 21.11: привязка {projectId, projectTitle}, без columns."""
        code, err, _out, calls = self._run_done(
            {"projectId": "P-1", "projectTitle": "zz"},
            self.FULL_COLUMNS["wip"])
        self.assertEqual(code, 1)
        self.assertIn("нет колонки 'done'", err)
        self.assertEqual(calls, [], "отказ случился уже после записи")

    def test_review_refuses_before_any_write_when_binding_lacks_review_column(self):
        """--review путь той же семьи: цель — review-колонка, её нет."""
        cfg = {"projectId": "P-1",
               "columns": {k: v for k, v in self.FULL_COLUMNS.items()
                           if k != "review"}}
        code, err, _out, calls = self._run_done(
            cfg, self.FULL_COLUMNS["wip"], review=True)
        self.assertEqual(code, 1)
        self.assertIn("нет колонки 'review'", err)
        self.assertEqual(calls, [], "РЕЗУЛЬТАТ дописан до отказа — рецидив 21.11")

    def test_review_of_a_closed_card_still_refused(self):
        """Карта в «Готово» под --review — тот же отказ, что и под done
        (T-2e0394ac): закрытую карту не дописывают ни в каком виде."""
        code, err, _out, calls = self._run_done(
            {"projectId": "P-1", "columns": dict(self.FULL_COLUMNS)},
            self.FULL_COLUMNS["done"], review=True)
        self.assertEqual(code, 1)
        self.assertIn("уже закрыта", err)
        self.assertEqual(calls, [])

    def test_review_on_wip_card_still_works(self):
        """Контроль счастливый путь --review: полная привязка, карта в wip."""
        code, err, out, calls = self._run_done(
            {"projectId": "P-1", "columns": dict(self.FULL_COLUMNS)},
            self.FULL_COLUMNS["wip"], review=True)
        self.assertIsNone(code, f"done --review отказала: {err}")
        for name in ("note", "move"):
            self.assertIn(name, calls, f"путь не доехал: {calls}")
        self.assertNotIn("req", calls, "review не вызывала complete")
        self.assertIn("проверк", out)


if __name__ == "__main__":
    unittest.main()
