"""Проба троттлинга в live-блоке tests/run.py (T-9d097eb9). Заглушка, без
токена и без сети.

Проба — subprocess `sing.py projects --json`: один `GET /project`, первая
операция набора (черновой проект создаётся на этой же ручке). Живое 429-окно
в fast не воспроизвести: трекер надо сначала зажать, а выходит он из
состояния десятками минут (references/api.md, замер 11-17). Поэтому `run`
в `live_preflight` инжектится, и здесь застёгиваются РЕШЕНИЯ пробы.

Три решения, каждое можно сломать:

  1. 429 — блок не гоняется: сообщение «окно троттлинга, попробуй позже»
     и без вердикта (слово «регресс*» в нём не должно быть — это развилка,
     а не регрессия);
  2. успех — набор гоняется, вывода пробы нет;
  3. чужой отказ (сеть, 5xx) — проба не решает и продолжает: причину в
     логе назовёт сам набор (env_refusals).

Контрольный красный: мутация live_preflight (поменять решения местами) —
все три теста красные.

Запуск: tests/run.py fast
"""

import io
import os
import sys
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run  # noqa: E402


class _Result:
    def __init__(self, returncode, stderr=""):
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = ""


def _call(returncode, stderr):
    """Прогнать live_preflight с подменой запуска и вернуть (решение, вывод, argv)."""
    argv = []

    def fake_run(cmd, **_kw):
        argv.extend(cmd)
        return _Result(returncode, stderr)

    out = io.StringIO()
    with redirect_stdout(out):
        ok = run.live_preflight(run=fake_run)
    return ok, out.getvalue(), argv


class LivePreflightTest(unittest.TestCase):

    def test_429_skips_the_block_without_a_verdict(self):
        ok, msg, _argv = _call(1,
                               'GET /project -> HTTP 429 (попыток: 4, ждали 0.2 с): '
                               '{"error": "slow down"}\n'
                               '  429: счётчик — на пару (метод, маршрут)...')
        self.assertFalse(ok, "429 — live-блок обязан не запускаться")
        self.assertIn("429", msg, "в отказе не осталось причины")
        self.assertIn("попробуй позже", msg, "не сказано, что делать дальше")
        self.assertIn("вердикта нет", msg,
                      "это развилка: прогон не выполнялся, а не «тесты упали»")
        self.assertNotIn("регресс", msg.lower(),
                         "сообщение отказа называет регрессию — а это развилка")

    def test_success_runs_the_block_silently(self):
        ok, msg, argv = _call(0, "")
        self.assertTrue(ok, "успешная проба не имеет права блокировать набор")
        self.assertEqual(argv,
                         [sys.executable, run.support.SING, "projects", "--json"],
                         "проба — одно лёгкое ЧТЕНИЕ списка проектов, не команда-запись")
        self.assertEqual(msg, "", "на успехе проба молчит")

    def test_other_refusal_continues_and_keeps_the_line(self):
        ok, msg, _argv = _call(1, "Сеть недоступна для GET /project: таймаут\n")
        self.assertTrue(ok, "чужой отказ — не повод не гонять набор")
        self.assertIn("Сеть недоступна", msg, "строка отказа потерялась по дороге")
        self.assertIn("продолжа", msg, "не сказано, что происходит дальше")


if __name__ == "__main__":
    unittest.main()
