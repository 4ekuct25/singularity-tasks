"""Межпроцессный 429-лок: окно доказывается одним 429, повторять в нём нельзя.

Заглушка + подменённые часы, без токена и без сети. Живым прогоном лок
проверить нельзя: надо сначала добить трекер до 429, а восстановление окна
занимает минуты — живая цена проверки неприемлема, поэтому всё решение
проверяется на заглушке, а боевые значения (15 мин, кап 3 ч) — константами.

Пять свойств, каждое из которых можно сломать одной строкой:

  1. первый 429 открывает окно (15 мин, jitter ±10%) и отказывает СВОИМ кодом —
     THROTTLE_RETRIES на 429 не вступают, в трекер ушёл ровно ОДИН запрос;
  2. живой лок — отказ БЕЗ единого запроса (каждый хит подливает в штраф):
     счётчик заглушки не шевелится;
  3. пробой истёкшего окна — сам запрос: 200 снимает лок (следующий эпизод —
     с 15, а не с удвоенного), 429 удваивает (15→30, кап 3 ч);
  4. 429 ВНУТРИ живого окна окно не продлевает — продлевает только 429
     ПОСЛЕ истечения;
  5. SINGULARITY_NO_429_LOCK=1 — старый путь цел: повторами до отказа, код 1,
     файла лока не остаётся (обход — только для замеров).

Битый файл лока — fail-open: сломанный лок не блокирует всё навсегда, работает
старый путь.

Контрольный красный прогон на старом коде (лока в нём нет — каждый тест обязан
покраснеть):

    git show <base>:scripts/sing.py > /tmp/sing-old.py
    SING_UNDER_TEST=/tmp/sing-old.py tests/test_429_lock.py

Запуск: tests/run.py fast
"""

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import support  # noqa: E402

SING_UNDER_TEST = os.environ.get("SING_UNDER_TEST") or support.SING

STATE = {"lock": threading.Lock(), "requests": 0, "always_429": False}


def stub_count():
    with STATE["lock"]:
        return STATE["requests"]


class CountingStub(BaseHTTPRequestHandler):
    """Трекер без счётчиков лимита: либо 200, либо 429 — как наказать.

    Заголовков лимита нет намеренно: лок — отдельный механизм, и чтобы проверка
    не зелёнила от чужого, у заглушки нет ничего, кроме отказа/ответа.
    """

    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        with STATE["lock"]:
            STATE["requests"] += 1
        path = urllib.parse.urlsplit(self.path).path
        if STATE["always_429"]:
            self._send({"statusCode": 429,
                        "message": "ThrottlerException: Too Many Requests"}, 429)
        else:
            self._send({"tasks": [], "pagination": {"total": 0}}, 200)

    def _send(self, payload, code):
        raw = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class FakeClock:
    """Часы вместо модуля `time` внутри sing.

    Осталось только time/sleep — остальное (strftime/localtime в
    lock429_refuse) прокидывается в настоящий модуль: дедлайн в «14:37» обязан
    читаться как настоящее локальное время, а не как артефакт проверки.
    """

    def __init__(self):
        self.slept = []

    def time(self):
        return time.time()

    def sleep(self, seconds):
        self.slept.append(seconds)

    def __getattr__(self, name):
        return getattr(time, name)


class Lock429Test(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), CountingStub)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls._stop)
        base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        with support.env(SINGULARITY_API=base):
            cls.sing = support.load_module("sing_429_lock", SING_UNDER_TEST)
        cls.sing.get_token = lambda: "stub"
        assert cls.sing.API == base, "клиент не нацелился на заглушку"
        if SING_UNDER_TEST != support.SING:
            print(f"\n  ⚠ контрольный прогон: {SING_UNDER_TEST}", file=sys.stderr)

    @classmethod
    def _stop(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        sing = self.sing
        # Лок живёт в $HOME — в тесте у него свой каталог: чужой живой лок
        # (или лок, открытый этим же прогоном другой проверкой) не должен
        # менять вердикт, а тестовый файл не должен уходить в реальный $HOME.
        self.lock_dir = tempfile.mkdtemp(prefix="sing-429lock-")
        self.addCleanup(shutil.rmtree, self.lock_dir, True)
        self.addCleanup(setattr, sing, "LOCK_429_DIR", sing.LOCK_429_DIR)
        self.addCleanup(setattr, sing, "LOCK_429_FILE", sing.LOCK_429_FILE)
        sing.LOCK_429_DIR = self.lock_dir
        sing.LOCK_429_FILE = os.path.join(self.lock_dir, "429-lock.json")
        with STATE["lock"]:
            STATE["requests"] = 0
            STATE["always_429"] = False
        self.clock = FakeClock()
        real_time = sing.time
        sing.time = self.clock
        self.addCleanup(setattr, sing, "time", real_time)
        for k, v in (("NET_BACKOFF", 0.01), ("THROTTLE_RETRIES", 2)):
            self.addCleanup(setattr, sing, k, getattr(sing, k))
            setattr(sing, k, v)
        # Группа fast гоняется под SINGULARITY_NO_429_LOCK=1 (см. run.py),
        # тесты лока — нет: сохраняем и возвращаем, а не вырываем.
        prev = os.environ.get("SINGULARITY_NO_429_LOCK")
        os.environ.pop("SINGULARITY_NO_429_LOCK", None)
        if prev is None:
            self.addCleanup(os.environ.pop, "SINGULARITY_NO_429_LOCK", None)
        else:
            self.addCleanup(os.environ.__setitem__, "SINGULARITY_NO_429_LOCK", prev)

    # --- помощники ---------------------------------------------------------

    def write_lock(self, first_offset, until_offset):
        """Лок на диске напрямую, минуя код: смещения от текущего времени, сек.

        Живой лок: write_lock(-10, 600). Истёкшее окно 15 минут:
        write_lock(-15*60 - 1, -1).
        """
        now = time.time()
        with open(self.sing.LOCK_429_FILE, "w") as f:
            json.dump({"first_ts": now + first_offset,
                       "until_ts": now + until_offset}, f)

    def read_lock(self):
        with open(self.sing.LOCK_429_FILE) as f:
            return json.load(f)

    def do_request(self):
        """Один запрос клиента. (код выхода, stderr): код 0 — запрос прошёл."""
        err = io.StringIO()
        with redirect_stderr(err):
            try:
                self.sing.request("GET", "/task")
                code = 0
            except SystemExit as e:
                code = e.code
        return code, err.getvalue()

    # --- 1. первый 429 открывает окно и отказывает ------------------------

    def test_first_429_opens_window_and_refuses(self):
        with STATE["lock"]:
            STATE["always_429"] = True
        code, err = self.do_request()
        self.assertEqual(code, self.sing.LOCK_429_CODE,
                         f"лок обязан отказывать своим кодом, не кодом расследования:\n{err}")
        self.assertIn("429-окно", err)
        self.assertEqual(stub_count(), 1,
                         "окно доказано — повторные 4x9с подливают в штраф, а не лечат")
        self.assertAlmostEqual(self.read_lock()["until_ts"]
                               - self.read_lock()["first_ts"],
                               15 * 60, delta=15 * 60 * 0.10 + 1,
                               msg="первое окно — 15 минут с jitter ±10%")

    # --- 2. живой лок — отказ до любого запроса ----------------------------

    def test_live_lock_refuses_before_any_request(self):
        self.write_lock(-10, 600)
        code, err = self.do_request()
        self.assertEqual(code, self.sing.LOCK_429_CODE)
        self.assertIn("429-окно", err)
        self.assertIn("мин", err)
        self.assertRegex(err, r"\d{2}:\d{2}", "дедлайн обязан читаться как время")
        self.assertEqual(stub_count(), 0,
                         "на живом окне в трекер не уходит НИ ОДНОГО запроса")

    # --- 3. пробой истёкшего окна -------------------------------------------

    def test_expired_window_probe_200_clears_the_lock(self):
        self.write_lock(-15 * 60 - 1, -1)
        code, err = self.do_request()
        self.assertEqual(code, 0, f"200 на пробое обязан пройти:\n{err}")
        self.assertFalse(os.path.exists(self.sing.LOCK_429_FILE),
                         "эпизод окончен: следующий старт — с 15, а не с удвоенного")

    def test_expired_window_probe_429_doubles_the_window(self):
        self.write_lock(-15 * 60 - 1, -1)
        with STATE["lock"]:
            STATE["always_429"] = True
        code, err = self.do_request()
        self.assertEqual(code, self.sing.LOCK_429_CODE)
        self.assertEqual(stub_count(), 1)
        self.assertAlmostEqual(self.read_lock()["until_ts"]
                               - self.read_lock()["first_ts"],
                               30 * 60, delta=30 * 60 * 0.10 + 1,
                               msg="второе окно — удвоенное, 30 минут ±10%")

    def test_doubling_is_capped_at_max(self):
        self.write_lock(-3 * 3600 - 1, -1)
        with STATE["lock"]:
            STATE["always_429"] = True
        code, err = self.do_request()
        self.assertEqual(code, self.sing.LOCK_429_CODE)
        self.assertAlmostEqual(self.read_lock()["until_ts"]
                               - self.read_lock()["first_ts"],
                               3 * 3600, delta=3 * 3600 * 0.10 + 1,
                               msg="удвоение не проходит кап: 3 часа, а не 6")

    # --- 4. 429 внутри живого окна окно не продлевает -----------------------

    def test_429_inside_live_window_does_not_extend_it(self):
        self.write_lock(-10, 600)
        before = self.read_lock()
        until = self.sing.lock429_mark()
        self.assertEqual(until, before["until_ts"],
                         "429 внутри окна обязан вернуть то же until, а не новый")
        self.assertEqual(self.read_lock(), before,
                         "файл не тронут: продлевает только 429 ПОСЛЕ истечения")

    # --- 5. обход — старый путь цел -----------------------------------------

    def test_override_keeps_the_old_retry_path(self):
        os.environ["SINGULARITY_NO_429_LOCK"] = "1"
        with STATE["lock"]:
            STATE["always_429"] = True
        code, err = self.do_request()
        self.assertNotEqual(code, self.sing.LOCK_429_CODE,
                            "с обходом лок не срабатывает вовсе")
        self.assertNotIn("429-окно", err)
        self.assertIn("429", err, "отказ остаётся отказом, просто старый")
        self.assertEqual(stub_count(), 2,
                         "старый путь: THROTTLE_RETRIES попыток, повторы вступают")
        self.assertFalse(os.path.exists(self.sing.LOCK_429_FILE),
                         "обход не оставляет файлов")

    # --- битый файл — fail-open ---------------------------------------------

    def test_corrupt_lock_file_fails_open(self):
        with open(self.sing.LOCK_429_FILE, "w") as f:
            f.write("{ это не json")
        code, err = self.do_request()
        self.assertEqual(code, 0, f"сломанный лок не должен блокировать навсегда:\n{err}")
        with open(self.sing.LOCK_429_FILE) as f:
            self.assertEqual(f.read(), "{ это не json",
                             "гард не обязан чинить чужой файл — он его просто не видит")


if __name__ == "__main__":
    unittest.main()
