"""Команды, которые ПРАВЯТ карточку, на заглушке трекера. Без сети и без токена.

Почему заглушка, а не живой трекер: проверять надо то, ради чего эти команды и
написаны, — что PATCH не задел соседние поля. На живом трекере такой дефект
воспроизводится только настоящей порчей данных: чтобы увидеть «заметка пропала»,
её надо потерять. Здесь сервер можно заставить терять заметку или двигать
карточку по доске — и убедиться, что команда это ЛОВИТ и отказывается, а не
рапортует успехом.

Заглушка отвечает так же, как живой API (замер 2026-09-19, задача zz-regroup):
  · `PATCH {"group": null}` и `{"group": ""}` -> `400 Must start with one of: "Q-"`;
  · `{"group": "Q-нет-такой"}` -> `400 Task group not found`;
  · «вне секций» — это id безымянной служебной fake-группы проекта, а не пусто:
    только что созданная задача уже лежит в ней.

Контрольный красный (обязателен — проверка, которая не краснеет, не проверка):

    git show <base>:scripts/sing.py > /tmp/sing-old.py
    SING_UNDER_TEST=/tmp/sing-old.py python3 -m unittest tests.test_edit

Запуск: tests/run.py fast
"""

import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import support  # noqa: E402
# Набор ключей объекта задачи перечислен ОДИН раз и отдельно от sing.py — там же,
# где стоит контракт машинного вывода. Второй список рядом разошёлся бы с первым.
from test_json import CORE_KEYS  # noqa: E402

SING_UNDER_TEST = os.environ.get("SING_UNDER_TEST") or support.SING

ROOT = "P-root"
PROJ = "P-zz"
OUTSIDE = "P-outside"
# Чужая задача адресуется ПОЛНЫМ UUID: короткий префикс разрешается только
# среди задач привязанного проекта (T-22e9cfc2), до чужого он не доходит.
ALIEN = "T-0badc0de-1234-5678-9abc-def012345678"
COLS = {"todo": "KS-todo", "wip": "KS-wip", "review": "KS-review",
        "done": "KS-done", "blocked": "KS-blocked"}
COL_NAMES = {"KS-todo": "К работе", "KS-wip": "В работе", "KS-review": "На проверке",
             "KS-done": "Готово", "KS-blocked": "Заблокировано"}

FAKE = "Q-fake-zz"          # безымянная служебная группа проекта = «вне секций»
SEC_A = "Q-a"
SEC_B = "Q-b"
NOTE = json.dumps([{"insert": "постановка задачи\n"}], ensure_ascii=False)

PROJECTS = [{"id": ROOT, "title": "ИИ проекты"},
            {"id": PROJ, "title": "zz-edit", "parent": ROOT},
            {"id": OUTSIDE, "title": "чужой проект"}]

# Состояние заглушки: пересобирается перед каждым тестом.
STATE = {}


def reset_state():
    STATE.clear()
    STATE.update({
        "groups": [
            {"id": FAKE, "title": "", "parent": PROJ, "fake": True, "parentOrder": 0},
            {"id": SEC_A, "title": "Раздел A", "parent": PROJ, "parentOrder": 1},
            {"id": SEC_B, "title": "Раздел B", "parent": PROJ, "parentOrder": 2},
            {"id": "Q-fake-outside", "title": "", "parent": OUTSIDE, "fake": True},
        ],
        "tasks": {
            "T-loose": {"id": "T-loose", "title": "вне секций", "projectId": PROJ,
                        "group": FAKE, "checked": 0, "complete": 0, "priority": 1,
                        "parent": "T-родитель", "note": NOTE, "tags": ["TG-a"],
                        "journalDate": None},
            "T-in-a": {"id": "T-in-a", "title": "в разделе A", "projectId": PROJ,
                       "group": SEC_A, "checked": 0, "complete": 0, "priority": 1,
                       "parent": "", "note": NOTE, "tags": [], "journalDate": None},
            # заметка проекта — это задача с isNote (api.md), без связки с доской
            "T-note": {"id": "T-note", "title": "Контекст проекта",
                       "projectId": PROJ, "group": FAKE, "isNote": True,
                       "checked": 0, "complete": 0, "priority": 1, "parent": "",
                       "note": json.dumps([{"insert": "прод через ansible\n"}],
                                          ensure_ascii=False),
                       "tags": [], "journalDate": None},
            ALIEN: {"id": ALIEN, "title": "в чужом проекте",
                    "projectId": OUTSIDE, "group": "Q-fake-outside",
                    "checked": 0, "complete": 0, "priority": 1, "parent": "",
                    "note": NOTE, "tags": [], "journalDate": None},
            "T-jour": {"id": "T-jour", "title": "в дневнике", "projectId": PROJ,
                       "group": FAKE, "checked": 1, "complete": 0, "priority": 1,
                       "parent": "", "note": NOTE, "tags": [],
                       "journalDate": "2026-10-10T12:00:00.000Z"},
            "T-plain": {"id": "T-plain", "title": "вне дневника", "projectId": PROJ,
                        "group": FAKE, "checked": 0, "complete": 0, "priority": 1,
                        "parent": "", "note": NOTE, "tags": [], "journalDate": None},
        },
        "links": {"T-loose": "KS-todo", "T-in-a": "KS-wip"},
        # справочник тегов: по умолчанию один (тег проверяемого агента),
        # тесты докидывают чужие — id тега в заглушке совпадает с именем,
        # если не задано явно
        "tag_defs": [{"id": "TG-a", "title": "agent:zz-one"}],
        "patches": [],          # тела всех PATCH /task — по ним видно, что ушло
        "drop_note": False,     # сервер «теряет» заметку на любом PATCH
        "move_column": False,   # сервер утаскивает карточку в другую колонку
        "ignore_write": False,  # сервер отвечает 200, не применив поле
        "drop_isnote": False,   # сервер теряет признак заметки
        "ignore_unarchive": False,  # сервер отвечает 201, не сняв journalDate
        "next_id": 1,
        # Параллельный писатель: после каждого PATCH заметки чужая полная запись
        # затирает её (last write wins, инцидент 11-11) — проверка, что дописи
        # ловят это по отсутствию собственного маркера (T-1bf1e807).
        "clobber_after_patch": False,
    })


class TrackerStub(BaseHTTPRequestHandler):

    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, payload, code=200):
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _page(self, key, items, q):
        off = int(q.get("offset", ["0"])[0])
        want = int(q.get("maxCount", ["200"])[0])
        self._send({key: items[off:off + want], "pagination": {"total": len(items)}})

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        path, q = parts.path, urllib.parse.parse_qs(parts.query)
        if path.startswith("/task/"):
            hit = STATE["tasks"].get(path[len("/task/"):])
            return self._send(hit or {"error": "нет задачи"}, 200 if hit else 404)
        if path == "/task":
            items = [t for t in STATE["tasks"].values()
                     if not q.get("projectId") or t["projectId"] == q["projectId"][0]]
            # Как живой сервер: задачи с `journalDate` (дневник, он же архив) из
            # выборки выпадают, пока их не попросили флагом (api.md). Без этого
            # заглушка отдавала бы дневник всем подряд, и проверка «команда
            # взяла выборку С дневником» зеленела бы на любой выборке.
            if (q.get("includeArchived") or ["false"])[0] != "true":
                items = [t for t in items if not t.get("journalDate")]
            return self._page("tasks", items, q)
        if path == "/project":
            return self._page("projects", PROJECTS, q)
        if path == "/task-group":
            items = [g for g in STATE["groups"]
                     if not q.get("parent") or g["parent"] == q["parent"][0]]
            return self._page("taskGroups", items, q)
        if path == "/kanban-status":
            pid = (q.get("projectId") or [PROJ])[0]
            items = [{"id": cid, "name": name, "projectId": pid}
                     for cid, name in COL_NAMES.items()] if pid == PROJ else []
            return self._page("kanbanStatuses", items, q)
        if path == "/kanban-task-status":
            items = [{"id": f"KTS-{tid}", "taskId": tid, "statusId": sid}
                     for tid, sid in STATE["links"].items()
                     if not q.get("taskId") or tid == q["taskId"][0]]
            return self._page("kanbanTaskStatuses", items, q)
        if path == "/tag":
            return self._page("tags", STATE["tag_defs"], q)
        if path == "/checklist-item":
            return self._page("checklistItems", [], q)
        self._send({"error": f"нет такого пути: {path}"}, 404)

    def do_PATCH(self):
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/kanban-task-status/"):
            # Связка доски: id детерминирован (`KTS-<taskId>`, api.md), поэтому
            # заглушке хватает вытащить taskId из него.
            tid = path[len("/kanban-task-status/KTS-"):]
            STATE["links"][tid] = self._body()["statusId"]
            return self._send({"id": f"KTS-{tid}", "taskId": tid,
                               "statusId": STATE["links"][tid]})
        if not path.startswith("/task/"):
            return self._send({"error": "нет такого пути"}, 404)
        tid = path[len("/task/"):]
        task = STATE["tasks"].get(tid)
        if not task:
            return self._send({"error": "нет задачи"}, 404)
        body = self._body()
        STATE["patches"].append(body)
        if "group" in body:
            # Ровно те отказы, что даёт живой сервер (замер в докстроке модуля).
            if not body["group"]:
                return self._send({"statusCode": 400,
                                   "message": ["Must start with one of: \"Q-\""]}, 400)
            if body["group"] not in {g["id"] for g in STATE["groups"]}:
                return self._send({"statusCode": 400,
                                   "message": "Task group not found"}, 400)
        if not STATE["ignore_write"]:
            task.update(body)
        if STATE["drop_note"]:
            task["note"] = None
        if STATE["move_column"]:
            STATE["links"][tid] = "KS-done"
        if STATE["drop_isnote"]:
            task["isNote"] = False
        if STATE["clobber_after_patch"] and "note" in body:
            task["note"] = json.dumps(
                [{"insert": "чужая полная запись заметки (параллельный писатель)\n"}],
                ensure_ascii=False)
        self._send(task)

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        body = self._body()
        if path == "/task-group":
            gid = f"Q-new{len(STATE['groups'])}"
            STATE["groups"].append({"id": gid, "title": body["title"],
                                    "parent": body["parent"], "parentOrder": 9})
            return self._send({"id": gid})
        if path == "/task":
            tid = f"T-new{STATE['next_id']}"
            STATE["next_id"] += 1
            task = {"id": tid, "checked": 0, "complete": 0, "priority": 1,
                    "parent": "", "tags": [], "journalDate": None, "group": FAKE}
            task.update(body)
            if STATE["drop_note"]:
                task["note"] = None
            STATE["tasks"][tid] = task
            return self._send(task)
        if path == "/kanban-task-status":
            # Живой сервер апсертит связку по taskId (api.md): повторный POST не
            # заводит вторую, а переставляет существующую.
            STATE["links"][body["taskId"]] = body["statusId"]
            return self._send({"id": f"KTS-{body['taskId']}", **body})
        if path.startswith("/task/") and path.endswith("/unarchive"):
            # Живой сервер (замер 10-10): 201, снимает journalDate и checked,
            # канбан-связку не трогает.
            tid = path[len("/task/"):-len("/unarchive")]
            task = STATE["tasks"].get(tid)
            if not task:
                return self._send({"error": "нет задачи"}, 404)
            if not STATE["ignore_unarchive"]:
                task["journalDate"] = None
                task["checked"] = 0
            return self._send(task, 201)
        if path.startswith("/task/") and path.endswith("/complete"):
            # Симметрично /unarchive: 201, ставит отметку «выполнена» (checked) —
            # живой `done` так завершает карту (live-цикл сверяет checked == 1).
            tid = path[len("/task/"):-len("/complete")]
            task = STATE["tasks"].get(tid)
            if not task:
                return self._send({"error": "нет задачи"}, 404)
            if not STATE["ignore_write"]:
                task["checked"] = 1
            return self._send(task, 201)
        self._send({"error": "нет такого пути"}, 404)

    def do_DELETE(self):
        path = urllib.parse.urlsplit(self.path).path
        if not path.startswith("/task/"):
            return self._send({"error": "нет такого пути"}, 404)
        tid = path[len("/task/"):]
        if not STATE["ignore_write"]:
            STATE["tasks"].pop(tid, None)
            STATE["links"].pop(tid, None)
        self._send({"ok": True})


class EditBase(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), TrackerStub)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls._stop)
        cls.api = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        cls.repo = tempfile.mkdtemp(prefix="zz-edit-")
        cls.addClassCleanup(shutil.rmtree, cls.repo, True)
        os.makedirs(os.path.join(cls.repo, ".agents"))
        with open(os.path.join(cls.repo, ".agents", "singularity.json"), "w") as f:
            json.dump({"projectId": PROJ, "projectTitle": "zz-edit",
                       "columns": dict(COLS)}, f)
        # Каталог БЕЗ привязки: в нём проверяется ограничение области по самой
        # задаче, а не по конфигу репозитория.
        cls.unbound = tempfile.mkdtemp(prefix="zz-edit-unbound-")
        cls.addClassCleanup(shutil.rmtree, cls.unbound, True)

    @classmethod
    def _stop(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        reset_state()

    def cli(self, *argv, cwd=None, code=0, extra_env=None):
        env = support.clean_env(SINGULARITY_API=self.api,
                                SINGULARITY_TOKEN="stub",
                                SINGULARITY_AGENT="zz-one",
                                SINGULARITY_NO_SYNC_CHECK="1",
                                **(extra_env or {}))
        r = subprocess.run([sys.executable, SING_UNDER_TEST, *argv],
                           cwd=cwd or self.repo, env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, code,
                         f"sing.py {' '.join(argv)} -> {r.returncode}\n"
                         f"stdout: {r.stdout}\nstderr: {r.stderr}")
        return r

    def group_of(self, tid):
        return STATE["tasks"][tid]["group"]


class RegroupTest(EditBase):
    """`--group` был только у `add`: секция задавалась один раз при создании, и
    разложить уже стоящую очередь по разделам было нечем (T-fb720268)."""

    def test_task_moves_into_the_named_section(self):
        r = self.cli("regroup", "T-loose", "Раздел A")
        self.assertEqual(self.group_of("T-loose"), SEC_A,
                         "секция не записалась, а команда отчиталась успехом")
        self.assertIn("вне секций", r.stdout)
        self.assertIn("«Раздел A»", r.stdout)

    def test_section_can_be_named_by_its_id_too(self):
        self.cli("regroup", "T-loose", SEC_B)
        self.assertEqual(self.group_of("T-loose"), SEC_B)

    def test_patch_carries_the_group_and_nothing_else(self):
        """Лишнее поле в PATCH стирает состояние задачи — отсюда и вся проверка."""
        self.cli("regroup", "T-loose", "Раздел A")
        self.assertEqual(STATE["patches"], [{"group": SEC_A}])

    def test_everything_but_the_section_survives(self):
        before = dict(STATE["tasks"]["T-loose"])
        self.cli("regroup", "T-loose", "Раздел A")
        after = STATE["tasks"]["T-loose"]
        for key in ("title", "note", "tags", "parent", "checked", "complete",
                    "journalDate", "projectId"):
            self.assertEqual(after[key], before[key], f"поле {key} уехало")
        self.assertEqual(STATE["links"]["T-loose"], "KS-todo",
                         "перенос в секцию сдвинул карточку по доске")

    def test_clear_returns_the_task_outside_sections(self):
        """«Вне секций» — это id служебной группы, а не null: `PATCH group=null`
        живой сервер отвергает четырёхсотым (замер в докстроке модуля)."""
        r = self.cli("regroup", "T-in-a", "--clear")
        self.assertEqual(self.group_of("T-in-a"), FAKE)
        self.assertEqual(STATE["patches"], [{"group": FAKE}],
                         "в PATCH ушло не id служебной группы")
        self.assertIn("вне секций", r.stdout)

    def test_already_there_writes_nothing(self):
        """No-op обязан быть настоящим: подтверждать перечитыванием тут нечего —
        «поле равно ожидаемому» верно и до записи."""
        r = self.cli("regroup", "T-in-a", "Раздел A")
        self.assertIn("уже", r.stdout)
        self.assertEqual(STATE["patches"], [], "отправлен PATCH на месте no-op")

    def test_clear_is_a_no_op_when_the_task_is_already_loose(self):
        r = self.cli("regroup", "T-loose", "--clear")
        self.assertIn("уже", r.stdout)
        self.assertEqual(STATE["patches"], [])

    def test_unknown_section_is_refused_before_the_request(self):
        p = self.cli("regroup", "T-loose", "Раздела нет", code=1)
        self.assertIn("не найдена", p.stderr)
        self.assertIn("Раздел A", p.stderr, "в отказе нет списка секций")
        self.assertEqual(STATE["patches"], [], "отказ всё-таки что-то записал")
        self.assertEqual(self.group_of("T-loose"), FAKE)

    def test_unknown_section_id_is_refused_too(self):
        """`resolve_group` пропускает любой `Q-…` без проверки: для `add` это
        ошибка сервера при создании, здесь — молча уехавшая карточка."""
        p = self.cli("regroup", "T-loose", "Q-выдуманная", code=1)
        self.assertIn("нет в проекте", p.stderr)
        self.assertEqual(STATE["patches"], [])
        self.assertNotIn("HTTP 400", p.stderr, "наружу утёк ответ API")

    def test_section_and_clear_together_are_refused(self):
        p = self.cli("regroup", "T-loose", "Раздел A", "--clear", code=1)
        self.assertIn("ровно одно", p.stderr)
        self.assertEqual(STATE["patches"], [])

    def test_neither_section_nor_clear_is_refused(self):
        p = self.cli("regroup", "T-loose", code=1)
        self.assertIn("ровно одно", p.stderr)

    def test_task_outside_the_allowed_scope_is_refused(self):
        # Чужая задача — полным UUID: короткий префикс до неё не доходит
        # (разрешается только среди привязанного проекта, T-22e9cfc2).
        p = self.cli("regroup", ALIEN, "Раздел A", cwd=self.unbound, code=1)
        self.assertIn("ЗАПРЕЩЕНО", p.stderr)
        self.assertEqual(STATE["patches"], [])

    # --------------------------------------------- сервер ответил 200, не сделав
    def test_silent_refusal_of_the_server_is_caught(self):
        """Ровно тот случай, ради которого AGENTS.md §4: 200 и ничего не сделано."""
        STATE["ignore_write"] = True
        p = self.cli("regroup", "T-loose", "Раздел A", code=1)
        self.assertIn("не применилась", p.stderr)
        self.assertEqual(self.group_of("T-loose"), FAKE)

    def test_a_lost_note_is_caught(self):
        """Заметка в этом скилле — постановка задачи и вся история отчётов.
        `set` её не стережёт, `regroup` обязан (REGROUP_WATCHED)."""
        STATE["drop_note"] = True
        p = self.cli("regroup", "T-loose", "Раздел A", code=1)
        self.assertIn("задела лишнее", p.stderr)
        self.assertIn("note", p.stderr)

    def test_a_card_dragged_across_the_board_is_caught(self):
        """Секция и колонка ортогональны (api.md). Колонка — не поле задачи, и
        снимком до/после внутри PATCH её не поймать: проверяется связка."""
        STATE["move_column"] = True
        p = self.cli("regroup", "T-loose", "Раздел A", code=1)
        self.assertIn("задел доску", p.stderr)

    # ------------------------------------------------------------ машинный вывод
    def test_json_is_the_reread_card_and_stdout_is_only_json(self):
        r = self.cli("regroup", "T-loose", "Раздел A", "--json")
        try:
            out = json.loads(r.stdout)
        except json.JSONDecodeError as e:
            self.fail(f"stdout не JSON: {e}\n{r.stdout}")
        self.assertEqual((out["group"], out["groupTitle"]), (SEC_A, "Раздел A"))
        self.assertEqual((out["column"], out["columnName"]), ("todo", "К работе"))
        self.assertIn("вне секций", r.stderr, "человеку не осталось ни строки")

    def test_json_of_a_no_op_shows_the_current_section(self):
        r = self.cli("regroup", "T-in-a", "Раздел A", "--json")
        self.assertEqual(json.loads(r.stdout)["groupTitle"], "Раздел A")
        self.assertEqual(STATE["patches"], [])


class NotesTest(EditBase):
    """У `notes` было только создание: долгоживущий контекст, который SKILL.md велит
    читать перед работой, нельзя было ни перечитать по id, ни поправить, ни убрать
    иначе как руками в приложении (T-ac96c736)."""

    def stored(self, tid):
        """Текст заметки так, как он лежит в трекере."""
        raw = STATE["tasks"][tid]["note"]
        ops = json.loads(raw)
        self.assertIsInstance(ops, list,
                              "заметка записана не голым массивом операций — "
                              "приложение покажет сырой JSON вместо текста")
        return "".join(op.get("insert", "") for op in ops
                       if isinstance(op.get("insert"), str))

    def created_id(self, stdout):
        return stdout.split(":")[0].strip()

    # ------------------------------------------------------------------ чтение
    def test_one_note_is_shown_by_id(self):
        r = self.cli("notes", "--show", "T-note")
        self.assertIn("прод через ansible", r.stdout)
        self.assertIn("Контекст проекта", r.stdout)

    def test_show_refuses_a_task_that_is_not_a_note(self):
        p = self.cli("notes", "--show", "T-loose", code=1)
        self.assertIn("не заметка", p.stderr)
        self.assertIn("sing.py show T-loose", p.stderr, "нет подсказки, куда идти")

    def test_listing_still_prints_every_note(self):
        self.assertIn("прод через ansible", self.cli("notes").stdout)

    # -------------------------------------------------------------- создание
    def test_add_creates_a_note_and_rereads_it(self):
        out = self.cli("notes", "--add", "Соглашения",
                       "--text", "не трогать прод по пятницам").stdout
        tid = self.created_id(out)
        self.assertTrue(STATE["tasks"][tid]["isNote"], "создана задача, а не заметка")
        self.assertIn("не трогать прод по пятницам", self.stored(tid))

    def test_add_fails_when_the_server_swallows_the_text(self):
        """Ответ на POST — не доказательство: карточка перечитывается."""
        STATE["drop_note"] = True
        p = self.cli("notes", "--add", "Пропадёт", "--text", "текст", code=1)
        self.assertIn("текст в ней не тот", p.stderr)

    # ---------------------------------------------------------------- правка
    def test_edit_replaces_the_text(self):
        self.cli("notes", "--edit", "T-note", "--text", "прод через kubernetes")
        self.assertEqual(self.stored("T-note").strip(), "прод через kubernetes")
        self.assertEqual([set(b) for b in STATE["patches"]], [{"note"}],
                         "PATCH унёс не только заметку")

    def test_append_keeps_what_was_there(self):
        self.cli("notes", "--edit", "T-note", "--append", "--text", "и ещё вот что")
        text = self.stored("T-note")
        self.assertIn("прод через ansible", text, "дописывание затёрло прежний текст")
        self.assertIn("и ещё вот что", text)

    def test_writing_the_same_text_is_refused(self):
        """Критерий карточки: запись, которая ничего не меняет, обязана ронять
        команду. Подтверждать её нечем — текст равен ожидаемому и до запроса."""
        p = self.cli("notes", "--edit", "T-note", "--text", "прод через ansible",
                     code=1)
        self.assertIn("текст тот же", p.stderr)
        self.assertEqual(STATE["patches"], [], "отказ всё-таки что-то записал")

    def test_edit_without_text_is_refused(self):
        p = self.cli("notes", "--edit", "T-note", code=1)
        self.assertIn("нечего писать", p.stderr)
        p = self.cli("notes", "--edit", "T-note", "--text", "   ", code=1)
        self.assertIn("нечего писать", p.stderr)
        self.assertEqual(STATE["patches"], [])

    def test_silent_refusal_of_the_server_is_caught(self):
        STATE["ignore_write"] = True
        p = self.cli("notes", "--edit", "T-note", "--text", "новый текст", code=1)
        self.assertIn("не применилась", p.stderr)
        self.assertIn("прод через ansible", self.stored("T-note"))

    def test_a_lost_isnote_flag_is_caught(self):
        """Потеряв `isNote`, заметка встанет в очередь задач, и агент попробует её
        «выполнить». PATCH с лишним полем делает это молча."""
        STATE["drop_isnote"] = True
        p = self.cli("notes", "--edit", "T-note", "--text", "новый текст", code=1)
        self.assertIn("задела лишнее", p.stderr)
        self.assertIn("isNote", p.stderr)

    def test_edit_refuses_a_task_that_is_not_a_note(self):
        p = self.cli("notes", "--edit", "T-loose", "--text", "текст", code=1)
        self.assertIn("не заметка", p.stderr)
        self.assertEqual(STATE["patches"], [])

    # -------------------------------------------------------------- удаление
    def test_rm_needs_a_confirmation(self):
        p = self.cli("notes", "--rm", "T-note", code=1)
        self.assertIn("--yes", p.stderr)
        self.assertIn("T-note", STATE["tasks"], "заметка удалена без подтверждения")

    def test_rm_removes_the_note_for_real(self):
        r = self.cli("notes", "--rm", "T-note", "--yes")
        self.assertIn("удалена", r.stdout)
        self.assertNotIn("T-note", STATE["tasks"])

    def test_rm_checks_the_fact_not_the_status_code(self):
        """`200` у этого API успеха не доказывает — и у удаления тоже."""
        STATE["ignore_write"] = True
        p = self.cli("notes", "--rm", "T-note", "--yes", code=1)
        self.assertIn("заметка на месте", p.stderr)

    # ------------------------------------------------------------- остальное
    def test_two_modes_at_once_are_refused(self):
        p = self.cli("notes", "--add", "Раз", "--rm", "T-note", code=1)
        self.assertIn("за раз делается одно", p.stderr)

    def test_append_without_edit_is_refused(self):
        """Молча проигнорированный флаг — это правка, которая «прошла», но никуда."""
        before = len(STATE["tasks"])
        p = self.cli("notes", "--add", "Раз", "--append", "--text", "два", code=1)
        self.assertIn("--append", p.stderr)
        self.assertEqual(len(STATE["tasks"]), before, "заметка всё-таки создалась")

    def test_json_of_the_listing_and_of_one_note(self):
        items = json.loads(self.cli("notes", "--json").stdout)
        self.assertEqual([n["id"] for n in items], ["T-note"])
        self.assertEqual(CORE_KEYS - set(items[0]), set(),
                         "заметка описана не тем же объектом, что задача")
        one = json.loads(self.cli("notes", "--show", "T-note", "--json").stdout)
        for key in sorted(CORE_KEYS):
            self.assertEqual(one[key], items[0][key], f"поле {key} разное")
        self.assertIn("прод через ansible", one["note"])
        self.assertIsNone(one["column"], "заметки на канбане нет")

    def test_json_of_an_edit_is_the_reread_note(self):
        r = self.cli("notes", "--edit", "T-note", "--text", "новый текст", "--json")
        out = json.loads(r.stdout)
        self.assertIn("новый текст", out["note"])
        self.assertIn("переписана", r.stderr, "человеку не осталось ни строки")


class NoteEditTest(EditBase):
    """`note-edit`: переписать строку/блок заметки ЗАДАЧИ in-place, без rm+re-add
    (T-d22670bd). report/done/block только дописывают, а rm+re-add теряет T-id,
    agent-теги и историю отчётов. Критерий карты: строка переписана, остальная
    заметка побайтно неизменна; несуществующий старый текст — отказ без изменения.

    Контрольный красный (обязателен):

        git show <base>:scripts/sing.py > /tmp/sing-old.py
        SING_UNDER_TEST=/tmp/sing-old.py python3 -m unittest tests.test_edit.NoteEditTest
    """

    # Несколько форматов подряд: обычный абзац, разрыв на форматирование,
    # буллит. После замены одной строки всё остальное обязано остаться побайтово.
    NOTE_OPS = [
        {"insert": "постановка задачи\n"},
        {"insert": "старая строка\n"},
        {"insert": "контекст: "},
        {"insert": "жирный кусок", "attributes": {"bold": True}},
        {"insert": "\n"},
        {"insert": "буллитная строка"},
        {"insert": "\n", "attributes": {"list": "bullet"}},
    ]

    def setUp(self):
        super().setUp()
        self.backup_dir = tempfile.mkdtemp(prefix="zz-note-backup-")
        self.addCleanup(shutil.rmtree, self.backup_dir, True)
        STATE["tasks"]["T-loose"]["note"] = json.dumps(
            [dict(op) for op in self.NOTE_OPS], ensure_ascii=False)

    def cli(self, *argv, cwd=None, code=0):
        return super().cli(*argv, cwd=cwd, code=code,
                           extra_env={"SINGULARITY_NOTE_BACKUP_DIR": self.backup_dir})

    def stored_ops(self, tid="T-loose"):
        ops = json.loads(STATE["tasks"][tid]["note"])
        self.assertIsInstance(ops, list,
                              "заметка записана не голым массивом операций — "
                              "приложение покажет сырой JSON вместо текста")
        return ops

    def stored_text(self, tid="T-loose"):
        return "".join(op.get("insert", "") for op in self.stored_ops(tid)
                       if isinstance(op.get("insert"), str))

    def backup_files(self):
        return sorted(os.listdir(self.backup_dir))

    # ------------------------------------------------------------------ успех
    def test_replaces_a_line_and_the_rest_is_byte_identical(self):
        self.cli("note-edit", "T-loose", "старая строка", "новая строка")
        stored = self.stored_ops()
        expected = [dict(op) for op in self.NOTE_OPS]
        expected[1]["insert"] = "новая строка\n"
        self.assertEqual(stored, expected,
                         "остаток заметки изменился — переписывать была только строка")
        self.assertEqual(STATE["patches"],
                         [{"note": json.dumps(expected, ensure_ascii=False)}],
                         "PATCH унёс не только заметку")

    def test_backup_file_holds_the_raw_original_note(self):
        original = STATE["tasks"]["T-loose"]["note"]
        r = self.cli("note-edit", "T-loose", "старая строка", "новая строка")
        files = self.backup_files()
        self.assertEqual(len(files), 1, "на одну перепись — ровно один файл бэкапа")
        with open(os.path.join(self.backup_dir, files[0]), encoding="utf-8") as f:
            self.assertEqual(f.read(), original,
                             "бэкап не совпадает с исходной заметкой побайтово")
        self.assertIn(files[0], r.stdout, "человеку не сказали, где бэкап")

    def test_everything_but_the_edited_line_survives(self):
        before = dict(STATE["tasks"]["T-loose"])
        self.cli("note-edit", "T-loose", "старая строка", "новая строка")
        after = STATE["tasks"]["T-loose"]
        for key in ("title", "tags", "parent", "checked", "complete",
                    "journalDate", "projectId", "group", "priority"):
            self.assertEqual(after[key], before[key], f"поле {key} уехало")
        self.assertEqual(STATE["links"]["T-loose"], "KS-todo",
                         "перепись заметки сдвинула карточку по доске")

    def test_old_text_spanning_ops_is_replaced(self):
        STATE["tasks"]["T-loose"]["note"] = json.dumps(
            [{"insert": "пре "}, {"insert": "жирное", "attributes": {"bold": True}},
             {"insert": " пост"}], ensure_ascii=False)
        self.cli("note-edit", "T-loose", "пре жирное", "новое слово")
        self.assertEqual(self.stored_text(), "новое слово пост",
                         "замена, задевшая несколько ops, потеряла текст")

    def test_multiple_pairs_apply_in_order(self):
        self.cli("note-edit", "T-loose", "старая строка", "средняя строка",
                 "буллитная строка", "переписанный буллит")
        text = self.stored_text()
        self.assertIn("средняя строка\n", text)
        self.assertIn("переписанный буллит\n", text)
        self.assertNotIn("старая строка", text)
        # буллит остался буллитом: заменён только текст, \n с атрибутом цел
        self.assertIn({"insert": "\n", "attributes": {"list": "bullet"}},
                      self.stored_ops())

    # --------------------------------------------------------------- отказы
    def test_missing_old_text_is_refused_without_any_write(self):
        original = STATE["tasks"]["T-loose"]["note"]
        p = self.cli("note-edit", "T-loose", "нет такой строки", "что угодно", code=1)
        self.assertIn("не найден", p.stderr)
        self.assertEqual(STATE["patches"], [], "отказ всё-таки что-то записал")
        self.assertEqual(STATE["tasks"]["T-loose"]["note"], original)
        self.assertEqual(self.backup_files(), [],
                         "отказ, не сделавший ничего, оставил файл бэкапа")

    def test_ambiguous_old_text_is_refused_without_any_write(self):
        STATE["tasks"]["T-loose"]["note"] = json.dumps(
            [{"insert": "дубль\n"}, {"insert": "дубль\n"}], ensure_ascii=False)
        p = self.cli("note-edit", "T-loose", "дубль", "уникально", code=1)
        self.assertIn("встречается в 2 местах", p.stderr)
        self.assertEqual(STATE["patches"], [], "отказ всё-таки что-то записал")

    def test_identical_old_and_new_is_refused(self):
        p = self.cli("note-edit", "T-loose", "старая строка", "старая строка", code=1)
        self.assertIn("одинаковые", p.stderr)
        self.assertEqual(STATE["patches"], [])

    def test_odd_pairs_are_refused(self):
        p = self.cli("note-edit", "T-loose", "старая строка", code=1)
        self.assertIn("пары OLD NEW", p.stderr)
        self.assertEqual(STATE["patches"], [])

    def test_empty_old_is_refused(self):
        p = self.cli("note-edit", "T-loose", "", "новая строка", code=1)
        self.assertIn("пустой", p.stderr)
        self.assertEqual(STATE["patches"], [])

    def test_out_of_scope_task_is_refused(self):
        # Чужая задача — полным UUID: короткий префикс до неё не доходит.
        p = self.cli("note-edit", ALIEN, "старая строка", "новая строка",
                     cwd=self.unbound, code=1)
        self.assertIn("ЗАПРЕЩЕНО", p.stderr)
        self.assertEqual(STATE["patches"], [])

    # --------------------------------------------- сервер ответил 200, не сделав
    def test_silent_refusal_of_the_server_is_caught(self):
        STATE["ignore_write"] = True
        p = self.cli("note-edit", "T-loose", "старая строка", "новая строка", code=1)
        self.assertIn("не применилась", p.stderr)
        self.assertIn("старая строка", self.stored_text())

    def test_a_lost_note_is_caught(self):
        STATE["drop_note"] = True
        p = self.cli("note-edit", "T-loose", "старая строка", "новая строка", code=1)
        self.assertIn("не применилась", p.stderr)

    def test_a_dragged_column_is_caught(self):
        """Колонка — не поле задачи, а отдельная связка: снимком до/после изнутри
        set_task_fields её не поймать (см. test_a_card_dragged_across_the_board_is_caught)."""
        STATE["move_column"] = True
        p = self.cli("note-edit", "T-loose", "старая строка", "новая строка", code=1)
        self.assertIn("задел(а) доску", p.stderr)
        self.assertIn("колонка", p.stderr)


class StartDateTest(EditBase):
    """Дата старта: ЗАПИСЬ и ЧТЕНИЕ обязаны сходиться.

    Читать `start` скилл умел с самого начала — по нему `not_ready_reason`
    решает, что задачу рано брать, — а записать его из CLI было нечем вовсе
    (T-bae724fd). Поэтому проверяется не «поле ушло в запрос», а связка целиком:
    записали дату в будущем -> `next` такую задачу не выдаёт, `board`/`list`
    показывают её с пометкой, `--json` отдаёт `start` и `notReady`. Половина
    этой связки без другой бессмысленна: запись без чтения кладёт поле, которого
    никто не увидит, чтение без записи — то, чем и была команда до правки.
    """

    def setUp(self):
        super().setUp()
        self.future = (datetime.date.today()
                       + datetime.timedelta(days=30)).isoformat()
        self.past = (datetime.date.today()
                     - datetime.timedelta(days=5)).isoformat()

    def start_of(self, tid):
        return STATE["tasks"][tid].get("start")

    def test_add_writes_the_start_date_as_noon_utc(self):
        out = self.cli("add", "задача на потом", "--note", "постановка",
                       "--start", self.future).stdout
        tid = out.split(":")[0]
        self.assertEqual(self.start_of(tid), self.future + "T12:00:00.000Z",
                         "дата старта не записалась, а команда отчиталась успехом")
        self.assertIn(f"начало {self.future}", out,
                      "человеку не сказали, что задача не выдастся до этого дня")

    def test_a_future_start_keeps_the_task_out_of_next(self):
        """Секция здесь — способ оставить в очереди ОДНУ задачу: иначе `next`
        выдаст соседнюю, и «не выдал именно эту» доказано не будет."""
        tid = self.cli("add", "задача на потом", "--note", "постановка",
                       "--group", "Раздел B", "--start",
                       self.future).stdout.split(":")[0]
        p = self.cli("next", "--group", "Раздел B", code=2)
        self.assertIn("брать нельзя", p.stdout)
        self.assertIn(f"начало {self.future}", p.stdout)
        self.assertIn(tid, p.stdout)
        # Контроль: та же задача без даты старта очередью выдаётся — значит
        # пустая выдача выше про дату, а не про секцию.
        self.cli("set", tid, "--start", "")
        self.assertIn(tid, self.cli("next", "--group", "Раздел B").stdout)

    def test_but_it_stays_visible_on_the_board_and_in_the_list(self):
        """Спрятанная карточка выглядит потерянной — режем только на выдаче."""
        tid = self.cli("add", "задача на потом", "--note", "постановка",
                       "--start", self.future).stdout.split(":")[0]
        for argv in (("board",), ("list",)):
            out = self.cli(*argv).stdout
            self.assertIn(tid, out, f"{argv[0]} потерял задачу с датой старта")
            self.assertIn(f"[начало {self.future}]", out,
                          f"{argv[0]} показал её без пометки, как обычную")

    def test_json_carries_the_start_field_and_the_reason(self):
        tid = self.cli("add", "задача на потом", "--note", "постановка",
                       "--start", self.future).stdout.split(":")[0]
        hit = next(t for t in json.loads(self.cli("list", "--json").stdout)
                   if t["id"] == tid)
        self.assertEqual(hit["start"], self.future)
        self.assertEqual(hit["notReady"], f"начало {self.future}")

    def test_set_writes_the_start_date_of_an_existing_task(self):
        self.cli("set", "T-loose", "--start", self.future)
        self.assertEqual(self.start_of("T-loose"), self.future + "T12:00:00.000Z")
        self.assertEqual(STATE["patches"], [{"start": self.future + "T12:00:00.000Z"}],
                         "PATCH обязан нести только названное поле")

    def test_empty_start_clears_it_and_differs_from_not_touching(self):
        self.cli("set", "T-loose", "--start", self.future)
        STATE["patches"].clear()
        out = self.cli("set", "T-loose", "--start", "").stdout
        self.assertEqual(STATE["patches"], [{"start": None}],
                         "пустая строка обязана писать null, а не пропускаться")
        self.assertIsNone(self.start_of("T-loose"))
        self.assertIn("не в будущем", out)

    def test_a_past_start_is_written_but_changes_nothing_for_the_queue(self):
        out = self.cli("set", "T-loose", "--start", self.past).stdout
        self.assertEqual(self.start_of("T-loose"), self.past + "T12:00:00.000Z")
        self.assertIn("не в будущем", out)
        self.cli("next")          # задача по-прежнему выдаётся, код 0

    def test_silent_200_on_the_start_date_is_caught(self):
        """AGENTS.md §4: этот API умеет ответить 200, ничего не сделав."""
        STATE["ignore_write"] = True
        p = self.cli("set", "T-loose", "--start", self.future, code=1)
        self.assertIn("не применилась", p.stderr)
        self.assertIn("дата старта", p.stderr, "не названо поле, которое не записалось")

    def test_broken_start_never_reaches_the_request(self):
        p = self.cli("set", "T-loose", "--start", "2026-02-30", code=1)
        self.assertIn("--start", p.stderr)
        self.assertEqual(STATE["patches"], [], "мусор всё-таки ушёл в трекер")

    def test_start_after_deadline_warns_but_writes(self):
        """Отказ уронил бы законное `set --deadline` из-за старой даты старта —
        поэтому предупреждение, а не отказ; и оно обязано быть заметным."""
        out = self.cli("set", "T-loose", "--start", self.future,
                       "--deadline", self.past).stdout
        self.assertEqual(self.start_of("T-loose"), self.future + "T12:00:00.000Z",
                         "предупреждение не должно отменять запись")
        self.assertIn("позже дедлайна", out)
        self.assertIn(f"--start {self.past}", out, "не подсказано, как поменять местами")

    def test_a_sane_pair_says_nothing_extra(self):
        out = self.cli("set", "T-loose", "--start", self.past,
                       "--deadline", self.future).stdout
        self.assertNotIn("позже дедлайна", out)


class SeriesInstanceDateTest(EditBase):
    """ЭКЗЕМПЛЯР повторяющейся серии, а не обычная задача: у него дата приходит
    не от нас, и приходит в другой форме.

    Замер на живом проекте (19.09.2026, карточки `T-3309e039-…-20260921` и
    `T-efcc60fa-…-20260921`): срок экземпляра лежит в том же `start`, что читает
    `not_ready_reason`, но записан ЛОКАЛЬНОЙ полночью в UTC —
    `2026-09-20T21:00:00.000Z` при зоне +03. Мы свои даты пишем полднем UTC, и
    на них дефект был не виден: `start[:10]` давал верный день. На полуночных —
    предыдущий, и накануне очередь выдавала экземпляр на сутки раньше срока
    (T-d4d2eac7).

    Проверяется вся связка на ОДНОЙ карточке: `next` её не выдаёт, `board` и
    `list` показывают с пометкой того дня, что стоит в суффиксе id, `--json`
    отдаёт ту же дату полем. Порознь любая половина ничего не доказывает.
    """

    def setUp(self):
        super().setUp()
        self.day = datetime.date.today() + datetime.timedelta(days=2)
        self.shown = self.day.isoformat()
        self.tid = "T-серия-" + self.day.strftime("%Y%m%d")
        STATE["tasks"][self.tid] = {
            "id": self.tid, "title": "экземпляр серии", "projectId": PROJ,
            "group": SEC_B, "checked": 0, "complete": 0, "priority": 1,
            "parent": "", "note": NOTE, "tags": [], "journalDate": None,
            # ключевое: ровно та форма, в какой дату отдаёт живой API
            "start": support.utc_of_local(self.day),
            # у экземпляра нет `recurrence` — иначе он скрывался бы как шаблон,
            # и проверка молча меряла бы не то
            "recurrenceGeneratorId": "T-серия",
        }
        STATE["links"][self.tid] = COLS["todo"]

    def test_the_stub_really_holds_an_instance_not_a_template(self):
        """Контроль самой проверки: если бы сюда попал `recurrence`, карточка
        скрывалась бы по другой причине и дата не проверялась бы вовсе."""
        self.assertNotIn("recurrence", STATE["tasks"][self.tid])
        self.assertTrue(STATE["tasks"][self.tid]["start"].endswith("Z"))

    def test_next_does_not_offer_it_before_its_day(self):
        """Секция — способ оставить в очереди ОДНУ задачу: иначе `next` выдаст
        соседнюю, и «не выдал именно эту» доказано не будет."""
        p = self.cli("next", "--group", "Раздел B", code=2)
        self.assertIn("брать нельзя", p.stdout)
        self.assertIn(self.tid, p.stdout)
        self.assertIn(f"начало {self.shown}", p.stdout)

    def test_board_and_list_show_it_with_the_day_from_its_id(self):
        for argv in (("board",), ("list",)):
            out = self.cli(*argv).stdout
            self.assertIn(self.tid, out, f"{argv[0]} потерял экземпляр серии")
            self.assertIn(f"[начало {self.shown}]", out,
                          f"{argv[0]} назвал день по Гринвичу, а не тот, что в id")

    def test_json_carries_the_same_day(self):
        hit = next(t for t in json.loads(self.cli("list", "--json").stdout)
                   if t["id"] == self.tid)
        self.assertEqual(hit["start"], self.shown)
        self.assertEqual(hit["notReady"], f"начало {self.shown}")
        self.assertFalse(hit["recurring"], "экземпляр — не шаблон серии")

    def test_on_its_own_day_it_becomes_ordinary_work(self):
        """Иначе «не выдаётся» доказывало бы лишь то, что экземпляры не берутся
        вообще, — а это уже сломанное правило, а не починенное."""
        STATE["tasks"][self.tid]["start"] = support.utc_of_local(
            datetime.date.today())
        self.assertIn(self.tid, self.cli("next", "--group", "Раздел B").stdout)


class DupCheckTest(EditBase):
    """`add` против уже СДЕЛАННОЙ работы (T-cf565316).

    Двойник искался по `open_tasks()` — среди незакрытых. Закрытая задача с тем
    же заголовком не всплывала (а приложение вдобавок уносит её в дневник, и
    сервер без флага её не отдаёт), поэтому агент заводил сделанное заново, а
    отказ на открытого двойника писал «уже открыта».

    Здесь проверяется целиком та развилка, ради которой правка и делалась:
    открытый двойник — отказ, закрытый — предупреждение И созданная задача,
    экземпляр серии — молчание. Порознь любая половина доказывает не то: «нет
    предупреждения» одинаково выглядит и у починенного молчания на серии, и у
    сломанной проверки.
    """

    ARCHIVED = "уже сделано и в дневнике"
    CLOSED = "уже сделано, дневник ещё не прошёл"
    SERIES = "Выполнить ротацию логов проекта"

    def setUp(self):
        super().setUp()
        # закрыта и унесена в дневник: сервер отдаёт её только по includeArchived
        STATE["tasks"]["T-arch"] = {
            "id": "T-arch", "title": self.ARCHIVED, "projectId": PROJ,
            "group": SEC_A, "checked": 1, "complete": 0, "priority": 1,
            "parent": "", "note": NOTE, "tags": [],
            "journalDate": support.utc_of_local(datetime.date(2026, 9, 14), 10)}
        # закрыта, но проход архивации ещё не случился (на живой доске таких 15
        # из 55): `checked` есть, `journalDate` нет — второе поле не заменяет первое
        STATE["tasks"]["T-closed"] = {
            "id": "T-closed", "title": self.CLOSED, "projectId": PROJ,
            "group": SEC_A, "checked": 1, "complete": 0, "priority": 1,
            "parent": "", "note": NOTE, "tags": [], "journalDate": None,
            "modificatedDate": str(int(
                datetime.datetime(2026, 9, 18, 15, 0).timestamp() * 1000))}
        # экземпляр серии: закрыт, в дневнике и совпадает по заголовку со всеми
        # предыдущими экземплярами — по устройству серии, а не по ошибке
        STATE["tasks"]["T-серия-20260917"] = {
            "id": "T-серия-20260917", "title": self.SERIES, "projectId": PROJ,
            "group": SEC_B, "checked": 1, "complete": 0, "priority": 1,
            "parent": "", "note": NOTE, "tags": [],
            "journalDate": support.utc_of_local(datetime.date(2026, 9, 17), 10),
            "recurrenceGeneratorId": "T-серия"}
        STATE["links"]["T-arch"] = COLS["done"]
        STATE["links"]["T-closed"] = COLS["done"]

    def created(self, title):
        return [t for t in STATE["tasks"].values()
                if t["title"] == title and t["id"].startswith("T-new")]

    def add(self, title, *extra, code=0):
        return self.cli("add", title, "--note", "постановка", *extra, code=code)

    def test_the_stub_hides_the_journal_unless_asked(self):
        """Контроль самой проверки: если заглушка отдаёт дневник и без флага,
        «команда нашла закрытого двойника» не доказывает ровно ничего."""
        import urllib.request
        plain = json.loads(urllib.request.urlopen(
            f"{self.api}/task?projectId={PROJ}&maxCount=200").read())["tasks"]
        withal = json.loads(urllib.request.urlopen(
            f"{self.api}/task?projectId={PROJ}&maxCount=200"
            "&includeArchived=true").read())["tasks"]
        self.assertNotIn("T-arch", [t["id"] for t in plain])
        self.assertIn("T-arch", [t["id"] for t in withal])

    def test_a_task_closed_and_archived_warns_but_is_created(self):
        out = self.add(self.ARCHIVED).stdout
        self.assertIn("уже делали и закрыли", out,
                      "закрытый двойник снова невидим — это и был дефект")
        self.assertIn("T-arch", out)
        self.assertIn("в дневнике с 2026-09-14", out)
        self.assertIn("https://", out, "без ссылки предупреждение не проверить")
        self.assertEqual(len(self.created(self.ARCHIVED)), 1,
                         "предупреждение не должно мешать созданию")

    def test_a_task_closed_but_not_yet_archived_is_found_too(self):
        """«Закрыто» — это `checked` ИЛИ `journalDate`: поле только одно из двух,
        и проверка по любому одному теряет половину случаев."""
        out = self.add(self.CLOSED).stdout
        self.assertIn("T-closed", out)
        self.assertIn("последняя правка 2026-09-18", out)
        self.assertEqual(len(self.created(self.CLOSED)), 1)

    def test_an_open_twin_is_still_a_refusal(self):
        p = self.add("вне секций", code=1)
        self.assertIn("уже открыта", p.stderr)
        self.assertIn("T-loose", p.stderr)
        self.assertEqual(self.created("вне секций"), [],
                         "отказ обязан быть ДО создания")

    def test_a_closed_instance_of_a_series_says_nothing(self):
        out = self.add(self.SERIES).stdout
        self.assertNotIn("уже делали и закрыли", out,
                         "предупреждение на каждом экземпляре серии приучает "
                         "его игнорировать")
        self.assertEqual(len(self.created(self.SERIES)), 1)

    def test_dup_ok_silences_the_warning_as_well(self):
        out = self.add(self.ARCHIVED, "--dup-ok").stdout
        self.assertNotIn("уже делали и закрыли", out)
        self.assertEqual(len(self.created(self.ARCHIVED)), 1)


if __name__ == "__main__":
    unittest.main()


class HumanFacingOutputTest(EditBase):
    """«T-9a8d0419 закрыта» — агент пересказал первую строку вывода, а открыть
    карточку по id человеку нечем (T-815fe8a7). Первая строка — название,
    следом ссылка."""

    def assert_human_facing(self, out, title, tid):
        first = out.splitlines()[0]
        self.assertTrue(first.startswith(f"«{title}»"),
                        f"первая строка начинается не с названия: {first!r}")
        self.assertNotIn(tid, first, "голый id в строке, которую пересказывают человеку")
        self.assertIn(f"https://web.singularity-app.com/#/?&id={tid}", out,
                      "ссылки на карточку нет")

    def test_move_names_the_task_and_links_it(self):
        r = self.cli("move", "T-loose", "wip")
        self.assert_human_facing(r.stdout, "вне секций", "T-loose")

    def test_report_names_the_task_and_links_it(self):
        r = self.cli("report", "T-loose", "промежуточный итог")
        self.assert_human_facing(r.stdout, "вне секций", "T-loose")

    def test_add_prints_the_link(self):
        r = self.cli("add", "zz: ссылка в выводе", "--note", "постановка")
        tid = r.stdout.split(":")[0].strip()
        self.assertIn(f"https://web.singularity-app.com/#/?&id={tid}", r.stdout)


class ReviewStartTest(EditBase):
    """Дата старта на карточке «На проверке» ничего не откладывает: next берёт
    только из очереди (T-53681da4, найдено в multihop на T-cf9a667a)."""

    future = (datetime.date.today() + datetime.timedelta(days=10)).isoformat()

    def test_review_with_future_start_warns(self):
        STATE["tasks"]["T-in-a"]["start"] = f"{self.future}T12:00:00.000Z"
        r = self.cli("done", "T-in-a", "--review", "--report", "на проверку")
        self.assertIn("не сработает", r.stdout)
        self.assertIn(f"--start {self.future}", r.stdout)

    def test_review_without_start_is_silent(self):
        r = self.cli("done", "T-in-a", "--review", "--report", "на проверку")
        self.assertNotIn("не сработает", r.stdout)

    def test_set_start_on_review_card_warns(self):
        STATE["links"]["T-in-a"] = COLS["review"]
        r = self.cli("set", "T-in-a", "--start", self.future)
        self.assertIn("не сработает", r.stdout)

    def test_set_start_in_queue_is_silent(self):
        r = self.cli("set", "T-loose", "--start", self.future)
        self.assertNotIn("не сработает", r.stdout)


class UnarchiveTest(EditBase):
    """`unarchive` — единственный штатный путь вернуть карту из дневника:
    отметка «выполнена» вне «Готово» уносит её в journalDate и прячет из
    представления проекта, а `board` продолжает показывать — ложная «открыта»
    (инцидент 10-10, карта T-0e305f51)."""

    def test_journaled_task_is_restored(self):
        r = self.cli("unarchive", "T-jour")
        task = STATE["tasks"]["T-jour"]
        self.assertIsNone(task["journalDate"],
                          "journalDate не снят, а команда отчиталась успехом")
        self.assertEqual(task["checked"], 0)
        self.assertEqual(STATE["patches"], [],
                         "unarchive не правит поля — PATCH не должен уйти")
        first = r.stdout.splitlines()[0]
        self.assertTrue(first.startswith("«в дневнике»"),
                        f"первая строка начинается не с названия: {first!r}")
        self.assertIn("восстановлена из дневника", r.stdout)
        self.assertIn("отметка «выполнена» снята", r.stdout)
        self.assertIn("https://web.singularity-app.com/#/?&id=T-jour", r.stdout)

    def test_not_in_journal_is_a_noop(self):
        r = self.cli("unarchive", "T-plain")
        self.assertIn("и так не в дневнике", r.stdout)
        self.assertNotIn("восстановлена", r.stdout)
        self.assertEqual(STATE["patches"], [])

    def test_refuses_when_server_does_not_apply(self):
        """Сервер ответил 201, состояние не изменилось — команда обязана упасть,
        а не рапортовать успехом (образец: ignore_write у regroup)."""
        STATE["ignore_unarchive"] = True
        p = self.cli("unarchive", "T-jour", code=1)
        self.assertIn("состояние не изменилось", p.stderr)
        self.assertEqual(STATE["tasks"]["T-jour"]["journalDate"],
                         "2026-10-10T12:00:00.000Z")

    def test_outside_project_is_refused(self):
        # Чужая задача — полным UUID: короткий префикс до неё не доходит.
        p = self.cli("unarchive", ALIEN, code=1)
        self.assertIn("ЗАПРЕЩЕНО", p.stderr)


class QueueAgentTagTest(EditBase):
    """Карта очереди (колонка «Новые», todo) не несёт agent-тегов.

    `report` навешивал метку держателя на любую карту, которой касался, —
    и cron-мониторинг размечал очередь: 10-20, setup-qwencode, 95 из 104 карт
    «Новых» несли agent:claude/agent:qwen (T-27272b82). Доска рендерит тег
    как держателя (@имя слева от карты), и размеченная карта очереди выглядит
    занятой. `set` тегов не трогал и не трогает: set_task_fields пишет только
    названные поля, остальные стережёт и отказывается при чужой правке.

    Контрольный красный (обязателен — проверка, которая не краснеет,
    не проверка):

        git show 9bd9421:scripts/sing.py > /tmp/sing-old.py
        SING_UNDER_TEST=/tmp/sing-old.py python3 -m unittest \
            tests.test_edit.QueueAgentTagTest

    Краснеют ровно два теста про очередь; «занятая карта помечается» и
    «тег остаётся после done» зелёные и на старом коде — они стерегут,
    чтобы правка не ушла дальше очереди.

    Запуск: tests/run.py fast
    """

    def queue_task(self, tid="T-queue", tags=()):
        STATE["tasks"][tid] = {"id": tid, "title": "test: карта очереди",
                               "projectId": PROJ, "group": FAKE,
                               "checked": 0, "complete": 0, "priority": 1,
                               "parent": "", "note": NOTE,
                               "tags": list(tags), "journalDate": None}
        STATE["links"][tid] = COLS["todo"]

    def test_report_on_a_queue_card_adds_no_agent_tag(self):
        """Свежая карта очереди остаётся без метки: на доске у неё нет
        держателя, и очередь не выглядит занятой."""
        self.queue_task()
        self.cli("report", "T-queue", "промежуточный итог")
        self.assertEqual(STATE["tasks"]["T-queue"]["tags"], [],
                         "report навесил agent-тег на карту очереди")

    def test_report_on_a_queue_card_leaves_a_foreign_mark_alone(self):
        """Не вешать — не значит снимать. На момент report карта в очереди
        может быть в окне между claim и переносом `start` (захват идёт ДО
        колонки, см. claim_task): снять «оставшуюся» метку — значит затереть
        свежий чужой захват и отдать задачу двоим."""
        STATE["tag_defs"].append({"id": "TG-x", "title": "agent:zz-other"})
        self.queue_task(tags=["TG-x"])
        self.cli("report", "T-queue", "промежуточный итог")
        self.assertEqual(STATE["tasks"]["T-queue"]["tags"], ["TG-x"],
                         "report тронул чужую метку на карте очереди")

    def test_report_on_a_working_card_still_marks(self):
        """Занятая задача помечается как раньше: на метке держится list --mine."""
        self.cli("report", "T-in-a", "промежуточный итог")
        self.assertEqual(STATE["tasks"]["T-in-a"]["tags"], ["TG-a"],
                         "report не пометил задачу в «В работе»")

    def test_done_keeps_the_agent_tag(self):
        """След «кто сделал» на «Готово» сохранён: done из очереди вешает тег,
        и перенос в «Готово» его не сбрасывает."""
        self.queue_task("T-queuedone")
        STATE["tasks"]["T-queuedone"]["note"] = json.dumps(
            [{"insert": "ПЛАН (agent:zz-one)\n- шаг один\n"}], ensure_ascii=False)
        self.cli("done", "T-queuedone", "--report", "готово, проверено")
        self.assertEqual(STATE["links"]["T-queuedone"], COLS["done"],
                         "карта не в «Готово»")
        self.assertEqual(STATE["tasks"]["T-queuedone"]["tags"], ["TG-a"],
                         "след «кто сделал» не на закрытой карте")


class BareIdLinkTest(EditBase):
    """Голый id задачи в тексте, уходящем в заметку: полный UUID получает
    ссылку в точке, где текст становится заметкой, короткому — предупреждение.
    Механизм, а не память модели (T-87f44fac)."""

    FULL = "T-12345678-1234-5678-1234-56789abcdef0"
    LINK = f"https://web.singularity-app.com/#/?&id={FULL}"

    def test_report_note_carries_the_link(self):
        r = self.cli("report", "T-in-a",
                     f"дубль карточки {self.FULL} — работа продолжается там")
        note = STATE["tasks"]["T-in-a"]["note"]
        self.assertIn(self.LINK, note, "голый id уехал в заметку без ссылки")
        self.assertIn("без ссылки", r.stdout)

    def test_short_prefix_warns_but_is_not_rewritten(self):
        r = self.cli("report", "T-in-a", "дубль T-12345678")
        note = STATE["tasks"]["T-in-a"]["note"]
        self.assertIn("T-12345678", note)
        self.assertNotIn(self.LINK, note)
        self.assertIn("короткий", r.stdout)

    def test_id_already_linked_is_not_touched(self):
        self.cli("report", "T-in-a", f"карточка {self.FULL} ({self.LINK})")
        note = STATE["tasks"]["T-in-a"]["note"]
        self.assertEqual(note.count(self.LINK), 1,
                         "механизм дописал ссылку второй раз")


class NoteConcurrencyTest(EditBase):
    """Дописи в заметку — read-modify-write, и чужая полная запись заметки
    перебивает их (last write wins): инцидент 11-11, два `report` с RC=0
    пропали через минуты (T-1bf1e807). Команды `report`/`done`/`start`
    перечитывают заметку перед PATCH и после записи сверяют СВОЙ маркер:
    маркера нет — явный ⚠ в stderr, но команда успешна (повторять и
    «чинить» работу нечего — надо перепроверить перед закрытием сессии).
    Заметка, упирающаяся в предел записи (~40 КБ, замер 11-15), отклоняется
    локально ДО сетевого вызова (T-5e1f3b63).

    Режим `clobber_after_patch` заглушки моделирует параллельного писателя:
    после каждого PATCH заметки она затирается чужой полной записью.

    Контрольный красный (обязателен — проверка, которая не краснеет,
    не проверка):

        git show 0a94c84:scripts/sing.py > /tmp/sing-old.py
        SING_UNDER_TEST=/tmp/sing-old.py python3 -m unittest \
            tests.test_edit.NoteConcurrencyTest

    Краснеют ⚠-тесты (старый код не верифицирует маркер) и оба теста
    предела (старый код уводит большой PATCH в сеть); «обычная допись
    молчит» зелёный и на старом коде — стережёт от ложных тревог.

    Запуск: tests/run.py fast
    """

    def test_plain_append_is_silent_and_lands(self):
        # «⚠» в stderr бывает и штатно (футер про формат карты) — стережём
        # именно маркерное предупреждение.
        r = self.cli("report", "T-in-a", "промежуточный итог")
        self.assertNotIn("не подтвердился", r.stderr,
                         "ложная тревога на штатной дописи")
        note = STATE["tasks"]["T-in-a"]["note"]
        self.assertIn("промежуточный итог", note)

    def test_list_first_line_append_is_silent(self):
        """Канонический формат скилла: план/отчёт начинается со строки «- ».
        _body_ops уносит list-строку в заметку БЕЗ дефиса, поэтому сырой
        маркер (с дефисом) не находится в перечитанном тексте никогда —
        ложный ⚠ на каждой такой дописи (инцидент 11-17, план, ушедший
        целиком, но «не подтвердившийся»)."""
        r = self.cli("report", "T-in-a",
                     "- references/api.md: новая ловушка\n- второй пункт")
        self.assertNotIn("не подтвердился", r.stderr,
                         "ложная тревога на дописи со строки «- »")
        note = STATE["tasks"]["T-in-a"]["note"]
        self.assertIn("references/api.md", note)
        self.assertIn("второй пункт", note)

    def test_clobbered_list_first_line_still_warns(self):
        """Нормализация маркера не глушит верификацию: настоящий clobber
        на дописи со строки «- » по-прежнему даёт явный ⚠."""
        STATE["clobber_after_patch"] = True
        r = self.cli("report", "T-in-a", "- второй append — его перебили")
        self.assertIn("не подтвердился", r.stderr,
                      "clobber list-дописи прошёл молча")

    def test_clobbered_report_warns_but_still_succeeds(self):
        """Два параллельных append: маркер второго не живёт — команда
        обязана сказать об этом явно, а не рапортовать тихим успехом."""
        STATE["clobber_after_patch"] = True
        r = self.cli("report", "T-in-a", "второй append — его перебили")
        self.assertIn("не подтвердился", r.stderr)
        self.assertIn("last write wins", r.stderr)
        self.assertIn("отчёт дописан", r.stdout,
                      "⚠ не отменяет команду: работа сделана, маркер — нет")

    def test_clobbered_done_warns_but_closes_the_card(self):
        """done — та же гонка, и та же развилка: карта закрывается, а
        про возможную потерю РЕЗУЛЬТАТА — явный ⚠."""
        STATE["clobber_after_patch"] = True
        r = self.cli("done", "T-in-a", "--report", "готово, проверено")
        self.assertEqual(STATE["links"]["T-in-a"], COLS["done"],
                         "⚠ не должен ронять закрытие карты")
        self.assertEqual(STATE["tasks"]["T-in-a"]["checked"], 1)
        self.assertIn("не подтвердился", r.stderr)

    def test_oversized_note_is_refused_before_any_network_write(self):
        STATE["tasks"]["T-loose"]["note"] = json.dumps(
            [{"insert": "x" * 41000}], ensure_ascii=False)
        p = self.cli("report", "T-loose", "ещё строка", code=1)
        self.assertIn("больше предела", p.stderr)
        self.assertIn("40 КБ", p.stderr)
        self.assertEqual(STATE["patches"], [],
                         "отказ обязан быть ДО PATCH: большой запрос ушёл в сеть")
        self.assertIn("x" * 100, STATE["tasks"]["T-loose"]["note"],
                      "отказ не имеет права трогать заметку")

    def test_note_under_the_limit_is_written(self):
        STATE["tasks"]["T-loose"]["note"] = json.dumps(
            [{"insert": "x" * 39000}], ensure_ascii=False)
        self.cli("report", "T-loose", "ещё строка")
        self.assertEqual(len(STATE["patches"]), 1)
        self.assertIn("ещё строка", STATE["tasks"]["T-loose"]["note"])


class NoteUnloadTest(EditBase):
    """`note-unload` — разгрузка большой заметки карты (рецепт 11-15,
    T-7b916cce, как команда — T-e3529fb6): часть строго ДО якоря,
    встречающегося ровно один раз, уходит в заметку проекта (архив),
    на карте остаётся хвост с якоря + маркер и ссылка на архив.

    Срез — по сырым Quill-delta ops, а не по пересобранному тексту:
    форматирование переживает разгрузку (тест 1 — bold-оп в архиве).
    До любой записи — бэкап сырой заметки в SINGULARITY_NOTE_BACKUP_DIR;
    колонка, теги и канбан-связка — watched-guard (снимок колонки
    держит сама команда).

    Контрольный красный (обязателен — проверка, которая не краснеет,
    не проверка):

        git show 0a94c84:scripts/sing.py > /tmp/sing-old.py
        SING_UNDER_TEST=/tmp/sing-old.py python3 -m unittest \
            tests.test_edit.NoteUnloadTest

    Старый код не знает подкоманды: argparse выходит кодом 2, и каждый
    тест краснеет.

    Запуск: tests/run.py fast
    """

    def test_unload_moves_the_head_to_the_project_note(self):
        tmp = tempfile.mkdtemp(prefix="zz-note-backup-")
        self.addCleanup(shutil.rmtree, tmp, True)
        ops = [{"insert": "старая часть\n"},
               {"insert": "жирный архив", "attributes": {"bold": True}},
               {"insert": "\n"},
               {"insert": "Анкер: новый раздел\n"},
               {"insert": "хвост карточки\n"}]
        raw = json.dumps(ops, ensure_ascii=False)
        STATE["tasks"]["T-in-a"]["note"] = raw

        r = self.cli("note-unload", "T-in-a", "--anchor", "Анкер: новый раздел",
                     extra_env={"SINGULARITY_NOTE_BACKUP_DIR": tmp})
        card_raw = json.loads(STATE["tasks"]["T-in-a"]["note"])
        card_text = "".join(o["insert"] for o in card_raw
                            if isinstance(o.get("insert"), str))
        self.assertTrue(card_text.startswith("Анкер: новый раздел"),
                        "на карте должен остаться хвост с якоря")
        self.assertNotIn("старая часть", card_text,
                         "архивная часть не должна остаться на карте")
        self.assertIn("разгружена", card_text, "маркер о разгрузке не записан")
        self.assertIn("T-note", card_text, "ссылки на архив в маркере нет")

        arch_raw = json.loads(STATE["tasks"]["T-note"]["note"])
        arch_text = "".join(o["insert"] for o in arch_raw
                            if isinstance(o.get("insert"), str))
        self.assertIn("Архив заметки T-in-a", arch_text)
        self.assertIn("старая часть\nжирный архив\n", arch_text,
                      "срез до якоря должен уйти в архив целиком, подряд")
        self.assertIn({"insert": "жирный архив", "attributes": {"bold": True}},
                      arch_raw, "форматирование должно пережить разгрузку")

        self.assertEqual(len(STATE["patches"]), 2,
                         "записей ровно две: сначала архив, потом карта")
        self.assertEqual(STATE["links"]["T-in-a"], COLS["wip"],
                         "разгрузка заметки сдвинула карточку по доске")
        self.assertEqual(STATE["tasks"]["T-in-a"]["tags"], [])

        backups = os.listdir(tmp)
        self.assertEqual(len(backups), 1)
        self.assertTrue(backups[0].startswith("T-in-a-"))
        with open(os.path.join(tmp, backups[0]), encoding="utf-8") as f:
            self.assertEqual(f.read(), raw,
                             "бэкап — ровно сырая заметка до PATCH")
        self.assertIn("разгружена", r.stdout)

    def test_missing_anchor_is_refused_before_any_write(self):
        tmp = tempfile.mkdtemp(prefix="zz-note-backup-")
        self.addCleanup(shutil.rmtree, tmp, True)
        before_note = STATE["tasks"]["T-note"]["note"]
        r = self.cli("note-unload", "T-in-a", "--anchor", "якоря тут нет",
                     code=1, extra_env={"SINGULARITY_NOTE_BACKUP_DIR": tmp})
        self.assertIn("не найден", r.stderr)
        self.assertEqual(STATE["patches"], [],
                         "отказ обязан быть ДО PATCH")
        self.assertEqual(STATE["tasks"]["T-note"]["note"], before_note)
        self.assertEqual(os.listdir(tmp), [],
                         "отказ не должен оставлять бэкап")

    def test_non_unique_anchor_is_refused(self):
        STATE["tasks"]["T-in-a"]["note"] = json.dumps(
            [{"insert": "дубль\n"}, {"insert": "дубль\n"}], ensure_ascii=False)
        r = self.cli("note-unload", "T-in-a", "--anchor", "дубль", code=1)
        self.assertIn("местах", r.stderr)
        self.assertEqual(STATE["patches"], [])

    def test_no_project_note_is_refused(self):
        STATE["tasks"]["T-in-a"]["note"] = json.dumps(
            [{"insert": "старое\n"}, {"insert": "Анкер\nхвост\n"}],
            ensure_ascii=False)
        del STATE["tasks"]["T-note"]
        r = self.cli("note-unload", "T-in-a", "--anchor", "Анкер", code=1)
        self.assertIn("нет заметки", r.stderr)
        self.assertIn("notes --add", r.stderr)
        self.assertEqual(STATE["patches"], [])
