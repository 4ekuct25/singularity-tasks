"""Живые проверки: настоящий трекер, черновой подпроект на `zz-`, уборка за собой.

Проверяется РЕАЛЬНЫЙ путь — команды запускаются подпроцессом через `scripts/sing.py`,
а не импортированными функциями: соседний путь даёт уверенный, но ложный ответ.
Заодно так проверяются коды выхода и argparse, а именно ими пользуется агент.

⚠️ УБОРКА. Черновой проект удаляется в `addClassCleanup`, зарегистрированном
СРАЗУ после создания, — не в `tearDownClass`. Разница принципиальная: если
`setUpClass` упадёт после создания проекта (например на 429), `tearDownClass`
не вызовется вообще, а зарегистрированная уборка отработает. Ровно так в этой
сессии черновик провисел несколько часов.

Название черновика уникально на прогон (`zz-selftest-<время>-<pid>`): сметать
всё по маске `zz-*` нельзя — рядом живут черновики других сессий.

Запуск: tests/run.py live   (нужен токен и доступ к трекеру)
"""

import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import support  # noqa: E402

AGENT = "zz-tester"
OTHER_AGENT = "zz-other"
# Теги в SingularityApp общие на аккаунт, поэтому пробные тоже убираются за собой.
TEST_TAG_PREFIX = "agent:zz-"

# Один черновой проект на ВЕСЬ модуль, а не на класс: каждый `sing.py` — это
# ещё и запросы к живому API, а create/delete проекта стоит дороже всего.
LIVE = {"sing": None, "zz": None, "proj": None, "cols": None, "workdir": None}


def draft_title():
    return f"zz-selftest-{int(time.time())}-{os.getpid()}"


def setUpModule():
    sing = support.load_sing("sing_live")
    # Проверь саму проверку: быстрая группа выставляет SINGULARITY_API на
    # localhost. Уйти туда живым набором — это позеленеть, ничего не проверив.
    if "127.0.0.1" in sing.API or "localhost" in sing.API:
        raise unittest.SkipTest(f"живые проверки нацелены на заглушку: {sing.API}")
    LIVE["sing"] = sing
    LIVE["zz"] = support.load_tool("zz-project.py")

    title = draft_title()
    try:
        proj, cols = LIVE["zz"].create_draft(sing, title, with_columns=True)
    except SystemExit as e:
        # `request()` на 5xx для POST намеренно не повторяет (повтор создал бы
        # второй проект), поэтому сюда прилетает die(). Переводим на понятный
        # язык: набор не «сломался», трекер отказался писать.
        raise RuntimeError(
            "не удалось завести черновой проект — трекер отказал в записи "
            f"(код {e.code}, причина выше). Обычно это перегруженная очередь "
            "синхронизации: `500 Sync error … number in queue N`. Ничего не "
            "создано и убирать нечего, просто повтори прогон позже.") from e
    # ⚠ запоминаем СРАЗУ: с этой секунды уборка обязана состояться, что бы
    # ни упало ниже. tearDownModule при падении setUpModule не вызывается,
    # поэтому зовём его руками.
    LIVE["proj"], LIVE["cols"] = proj, cols
    print(f"\n  черновой проект: {proj['id']}  {title}", file=sys.stderr)
    try:
        workdir = tempfile.mkdtemp(prefix="zz-selftest-")
        LIVE["workdir"] = workdir
        os.makedirs(os.path.join(workdir, ".agents"))
        with open(os.path.join(workdir, ".agents", "singularity.json"), "w") as f:
            json.dump({"projectId": proj["id"], "projectTitle": title,
                       "columns": cols,
                       "columnNames": dict(sing.DEFAULT_COLUMNS)}, f)
    except BaseException:
        tearDownModule()
        raise


def tearDownModule():
    """Уборка идемпотентна и переживает частичный setUpModule."""
    sing, zz = LIVE.get("sing"), LIVE.get("zz")
    if LIVE.get("workdir"):
        shutil.rmtree(LIVE["workdir"], ignore_errors=True)
        LIVE["workdir"] = None
    if sing and LIVE.get("proj"):
        proj = LIVE["proj"]
        LIVE["proj"] = None
        hit, left = zz.delete_draft(sing, proj["id"])
        print(f"  черновой проект удалён: {hit['id']} "
              f"(черновиков zz-* осталось {left})", file=sys.stderr)
    if sing:
        report_test_tags(sing)


def report_test_tags(sing):
    """Пробные теги `agent:zz-*` убрать НЕЧЕМ — и это не недосмотр, а свойство API.

    `DELETE /tag/{id}` отвечает `500 Sync error`, `PATCH {"removed": true}` тоже не
    проходит (замер и подробности — references/api.md). Поэтому мусор ограничен не
    уборкой, а конструкцией: имена пробных агентов ФИКСИРОВАНЫ, их ровно два, и
    `ensure_tag` переиспользует уже заведённые. Сколько бы раз набор ни прогнали,
    новых строк в общем списке тегов не появится.

    Функция ничего не удаляет молча — она считает и докладывает, чтобы рост
    (признак того, что где-то завелось имя с номером прогона) был виден сразу.
    """
    live = sorted(t["title"] for t in sing.paged("/tag", "tags")
                  if not t.get("removed")
                  and t.get("title", "").startswith(TEST_TAG_PREFIX))
    expected = {f"agent:{AGENT}", f"agent:{OTHER_AGENT}"}
    extra = [t for t in live if t not in expected]
    print(f"  пробных тегов {TEST_TAG_PREFIX}*: {len(live)} "
          f"(удалить их API не даёт — см. references/api.md)"
          + (f"; не от этого набора: {extra}" if extra else ""), file=sys.stderr)


class LiveBase(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.sing, cls.cols = LIVE["sing"], LIVE["cols"]
        cls.proj, cls.workdir = LIVE["proj"], LIVE["workdir"]

    # ------------------------------------------------------------------ помощники

    def cli(self, *argv, expect=0, agent=AGENT):
        """Запустить настоящую команду скилла в привязанном черновом репозитории."""
        env = support.clean_env(SINGULARITY_AGENT=agent)
        p = subprocess.run(
            [sys.executable, support.SING, *argv],
            cwd=self.workdir, env=env, capture_output=True, text=True)
        if expect is not None:
            self.assertEqual(
                p.returncode, expect,
                f"sing.py {' '.join(argv)} -> код {p.returncode}\n"
                f"stdout: {p.stdout}\nstderr: {p.stderr}")
        return p

    def make_task(self, title, column="todo"):
        """Задача напрямую через API — дешевле, чем гонять `add` ради подготовки."""
        t = self.sing.request("POST", "/task",
                              body={"title": title, "projectId": self.proj["id"]})
        if column:
            self.sing.move_to_column(t["id"], self.cols[column])
        return t["id"]

    def column_of(self, task_id):
        """Роль колонки по факту, перечитыванием связки."""
        cid = self.sing.task_column(task_id)
        return next((r for r, v in self.cols.items() if v == cid), cid)

    def note_of(self, task_id):
        return self.sing.note_to_text(
            self.sing.request("GET", f"/task/{task_id}").get("note"))

    def agent_tags(self, task_id):
        task = self.sing.request("GET", f"/task/{task_id}")
        return sorted(t for _, t in self.sing.agent_tags_on(task))

    def checked(self, task_id):
        return int(self.sing.request("GET", f"/task/{task_id}").get("checked") or 0)


class AddTest(LiveBase):

    def test_add_puts_task_in_todo_with_description(self):
        title = "zz: задача из add"
        out = self.cli("add", title, "--note", "критерий: видно на доске").stdout
        tid = out.split(":")[0].strip()
        self.assertTrue(tid.startswith("T-"), out)
        self.assertEqual(self.column_of(tid), "todo")
        self.assertIn("критерий: видно на доске", self.note_of(tid))

    def test_add_refuses_a_second_task_with_the_same_title(self):
        """Оборвавшийся `add` оставлял сироту, агент не смотрел доску и заводил
        дубль. Проверяется и то, что HTML в заголовке не обманывает сравнение."""
        title = "zz: дубль ловится"
        self.make_task(title)
        p = self.cli("add", title, "--no-note", expect=1)
        self.assertIn("уже открыта", p.stderr)

    def test_fuzzy_duplicate_warns_before_the_creation_line(self):
        """Близкий дубль открытого заголовка (переформулировка) — не отказ, а
        предупреждение с названием и полной ссылкой, напечатанное ДО строки
        создания (T-09b1cad9). Формат вывода на моках покрывает
        tests/test_pure.FuzzyAddDupTest; живьём — реальная доска: выборка
        двойников настоящая, и B обязана создаться.

        Пара — перестановка слов плюс замена одного слова; overlap 15/17
        (≈ 0.882) выше всего окна, зажатого fast-тестами (0.79, 0.875], —
        предупреждение сработает при любом пороге в нём.

        Уборка в том же заходе: A и B удаляются и перечитываются.
        """
        title_a = ("zz: переписать строку заметки карточки живого трекера "
                   "на тестовом прогоне, не потеряв форматирования, тегов "
                   "и связки")
        title_b = ("zz: строку заметки карточки живого трекера переписать "
                   "на тестовом прогоне, не потеряв форматирования, тегов "
                   "и метки")
        self.assertFalse(self.sing.same_title(title_a, title_b),
                         "пара обязана быть нечётким дублем, а не точным")
        tid_a = self.make_task(title_a)
        out = self.cli(
            "add", title_b,
            "--note", "критерий: предупреждение со ссылкой до создания").stdout
        created = out.index("создана в колонке")
        warn = out.index("похожая уже открыта")
        self.assertLess(warn, created,
                        "предупреждение после строки успеха читается как отказ")
        self.assertIn(title_a, out[:created], "не названа существующая карточка")
        self.assertIn(f"https://web.singularity-app.com/#/?&id={tid_a}",
                      out[:created], "нет полной ссылки на существующую")
        line = next(s for s in out.splitlines() if "создана в колонке" in s)
        tid_b = line.split(":")[0].strip()
        self.assertTrue(tid_b.startswith("T-"), out)
        self.assertEqual(self.column_of(tid_b), "todo")
        for tid in (tid_a, tid_b):
            self.sing.request("DELETE", f"/task/{tid}")
            self.assertIsNone(self.sing.request("GET", f"/task/{tid}", soft=True),
                               "тестовые данные не убраны")

    def test_add_demands_a_description(self):
        p = self.cli("add", "zz: без описания", expect=1)
        self.assertIn("нужно описание", p.stderr)

    def test_short_deadline_is_accepted_by_the_server(self):
        """Голую дату API отвергает `400`, и `add` падал сырым дампом ответа, не
        создав задачу (T-daa1e87c). Проверяется ФАКТОМ: поле перечитывается из
        трекера, а не берётся из кода ответа — 200 здесь ничего не доказывает.

        Прогонять надо именно живьём: разбор даты можно проверить на заглушке, а
        вот что сервер берёт получившуюся форму — только здесь.

        Дата старта проверяется здесь же, одной задачей: поле у сервера другое,
        а форма даты та же, и лишний `add` на живом прогоне стоит запросов.
        """
        out = self.cli("add", "zz: дедлайн короткой датой",
                       "--note", "критерий: задача создалась",
                       "--deadline", "2026-10-15", "--start", "2026-10-01").stdout
        tid = out.split(":")[0].strip()
        self.assertTrue(tid.startswith("T-"), out)
        saved = self.sing.request("GET", f"/task/{tid}")
        self.assertTrue(saved.get("deadline"), "дедлайн не сохранился, а команда не упала")
        self.assertEqual(saved["deadline"][:10], "2026-10-15",
                         f"календарный день съехал: {saved['deadline']}")
        self.assertTrue(saved.get("start"), "дата старта не сохранилась")
        self.assertEqual(saved["start"][:10], "2026-10-01",
                         f"календарный день съехал: {saved['start']}")
        # доска печатает первые 10 символов — человек должен видеть ту же дату
        self.assertIn("дедлайн=2026-10-15", self.cli("list").stdout)

    def test_full_iso_deadline_is_accepted_as_written(self):
        out = self.cli("add", "zz: дедлайн полным ISO",
                       "--note", "критерий: своя таймзона не потерялась",
                       "--deadline", "2026-10-15T18:00:00+03:00").stdout
        tid = out.split(":")[0].strip()
        saved = self.sing.request("GET", f"/task/{tid}").get("deadline")
        self.assertTrue(saved, "дедлайн не сохранился, а команда не упала")
        self.assertEqual(saved[:10], "2026-10-15", f"день съехал: {saved}")

    def test_broken_deadline_is_refused_before_the_request(self):
        """Отказ обязан быть локальным и внятным: ни дампа ответа API, ни
        задачи-сироты, которую потом никто не найдёт."""
        title = "zz: дедлайн из несуществующей даты"
        p = self.cli("add", title, "--note", "не должна создаться",
                     "--deadline", "2026-02-30", expect=1)
        self.assertIn("--deadline", p.stderr)
        self.assertIn("2026-10-15", p.stderr, "в отказе нет примера формата")
        self.assertNotIn("HTTP 400", p.stderr, "наружу утёк ответ API")
        self.assertNotIn(title, self.cli("board").stdout,
                         "задача всё-таки создалась")


class SetFieldsTest(LiveBase):
    """`--priority`/`--deadline` были только у `add`: у созданной карточки эти поля
    из CLI не менялись, и понизить приоритет можно было либо руками в приложении,
    либо пересозданием — с потерей id, тегов `agent:*` и истории (T-62ba2372).

    Проверяется ФАКТОМ: поле перечитывается из трекера. Ответ `200` тут ничего не
    доказывает — на системных колонках этот же API так и делает."""

    def field(self, task_id, name):
        return self.sing.request("GET", f"/task/{task_id}").get(name)

    def test_priority_changes_on_an_existing_task(self):
        tid = self.make_task("zz: приоритет существующей задачи")
        out = self.cli("set", tid, "--priority", "0").stdout
        self.assertIn("приоритет", out)
        self.assertEqual(self.field(tid, "priority"), 0,
                         "приоритет не записался, а команда не упала")
        line = next(s for s in self.cli("list").stdout.splitlines() if tid in s)
        self.assertIn("[!высокий]", line, "доска показывает прежний приоритет")
        # то же значение второй раз не пишется вовсе: подтверждать перечитыванием
        # там нечего, поле равно ожидаемому и до запроса
        self.assertIn("уже", self.cli("set", tid, "--priority", "0").stdout)
        # и обратно: не разовый эффект, а нормальная правка
        self.cli("set", tid, "--priority", "2")
        self.assertEqual(self.field(tid, "priority"), 2)

    def test_deadline_is_set_and_then_cleared(self):
        """Снятие дедлайна обязано отличаться от «не трогать»: `--deadline ''`
        пишет null, отсутствие флага не отправляет поле вовсе."""
        tid = self.make_task("zz: дедлайн существующей задачи")
        self.cli("set", tid, "--deadline", "2026-10-15")
        self.assertEqual((self.field(tid, "deadline") or "")[:10], "2026-10-15")

        # правка соседнего поля дедлайн не трогает
        self.cli("set", tid, "--priority", "0")
        self.assertEqual((self.field(tid, "deadline") or "")[:10], "2026-10-15",
                         "дедлайн уехал вместе с приоритетом")

        self.cli("set", tid, "--deadline", "")
        self.assertFalse(self.field(tid, "deadline"),
                         "дедлайн не снялся, а команда отчиталась успехом")
        self.assertEqual(self.field(tid, "priority"), 0,
                         "снятие дедлайна задело приоритет")

    def test_start_date_is_written_and_the_queue_obeys_it(self):
        """Живьём проверяется ровно то, чего не видно на заглушке: что СЕРВЕР
        берёт получившуюся форму даты в поле `start` и отдаёт её обратно, а
        карточка при этом остаётся в своей колонке (PATCH `start` связку с доской
        не трогает, api.md). Поведение очереди на этих же данных — рядом, одной
        задачей: живой прогон и так упирается в rate limit.

        A/B/A на одной карточке: дата в будущем -> дата в прошлом -> снятие. Без
        возврата «стало снова видно» пустая выдача ничего не доказывала бы — она
        бывает и от соседней причины.
        """
        future = (datetime.date.today() + datetime.timedelta(days=30)).isoformat()
        past = (datetime.date.today() - datetime.timedelta(days=5)).isoformat()
        tid = self.make_task("zz: дата старта и очередь")
        group = "zz-старт"
        self.cli("groups", "--create", group)
        self.cli("regroup", tid, group)      # своя секция: в очереди одна задача

        out = self.cli("set", tid, "--start", future).stdout
        self.assertEqual((self.field(tid, "start") or "")[:10], future,
                         "сервер не взял дату старта, а команда отчиталась успехом")
        self.assertIn(f"начало {future}", out, "не сказано, что значит эта дата")
        self.assertEqual(self.column_of(tid), "todo",
                         "запись даты старта утащила карточку с доски")

        p = self.cli("next", "--group", group, expect=2)
        self.assertIn(f"начало {future}", p.stdout)
        line = next(s for s in self.cli("board").stdout.splitlines() if tid in s)
        self.assertIn(f"[начало {future}]", line, "доска показала её без пометки")

        # ФОРМА ЭКЗЕМПЛЯРА СЕРИИ. Свои даты скилл пишет полднем UTC, и на них
        # дефект T-d4d2eac7 был не виден. Сгенерированный сервером экземпляр
        # несёт срок ЛОКАЛЬНОЙ полночью в UTC (замер 19.09.2026 на живых
        # карточках `…-20260921`: `start=2026-09-20T21:00:00.000Z` при зоне +03),
        # и срез строки давал предыдущий день — накануне очередь выдавала задачу
        # на сутки раньше срока.
        #
        # ⚠ ОГРАНИЧЕНИЕ, честно: САМ экземпляр серии через API не создать —
        # его порождает сервер по расписанию шаблона, эндпоинта «породи сейчас»
        # нет (`recurrence` пишется в шаблон, а не в экземпляр). Поэтому живьём
        # проверяется то, что проверить можно: сервер принимает и отдаёт ту же
        # форму даты, а очередь и доска на ней называют ТОТ день, что видит
        # человек. Связка «экземпляр целиком» — на заглушке
        # (tests/test_edit.py, SeriesInstanceDateTest), где его можно собрать.
        tomorrow = datetime.date.today() + datetime.timedelta(days=1)
        midnight = support.utc_of_local(tomorrow)
        self.cli("set", tid, "--start", midnight)
        self.assertEqual(self.field(tid, "start"), midnight,
                         "сервер вернул дату в другой записи — сверка ниже "
                         "мерила бы не ту форму")
        p = self.cli("next", "--group", group, expect=2)
        self.assertIn(f"начало {tomorrow.isoformat()}", p.stdout,
                      "очередь назвала день по Гринвичу, а не местный")
        line = next(s for s in self.cli("board").stdout.splitlines() if tid in s)
        self.assertIn(f"[начало {tomorrow.isoformat()}]", line)

        self.cli("set", tid, "--start", past)
        self.assertIn(tid, self.cli("next", "--group", group).stdout,
                      "с прошедшей датой старта задача обязана выдаваться")

        self.cli("set", tid, "--start", "")
        self.assertFalse(self.field(tid, "start"),
                         "дата старта не снялась, а команда отчиталась успехом")

    def test_set_keeps_the_task_intact(self):
        """PATCH с лишним полем стирает состояние. Взятая в работу задача обязана
        остаться взятой: тег держателя, колонка и заметка на месте."""
        tid = self.make_task("zz: правка не ломает задачу")
        self.cli("start", tid, "--plan", "проверяю правку полей")
        self.cli("set", tid, "--priority", "0", "--deadline", "2026-10-15")
        self.assertEqual(self.agent_tags(tid), [f"agent:{AGENT}"])
        self.assertEqual(self.column_of(tid), "wip")
        self.assertIn(f"ПЛАН (agent:{AGENT})", self.note_of(tid))

    def test_refusals_do_not_touch_the_task(self):
        """Отказ обязан быть локальным: ни дампа ответа API, ни половинчатой
        правки. Обе ветки на одной задаче — живой прогон и так упирается в
        rate limit, лишняя пара запросов здесь дороже отдельного теста."""
        tid = self.make_task("zz: отказы правки полей")
        p = self.cli("set", tid, expect=1)
        self.assertIn("нечего менять", p.stderr)

        p = self.cli("set", tid, "--deadline", "завтра", expect=1)
        self.assertIn("--deadline", p.stderr)
        self.assertNotIn("HTTP 400", p.stderr, "наружу утёк ответ API")
        self.assertFalse(self.field(tid, "deadline"))
        self.assertEqual(self.field(tid, "priority") or 1, 1,
                         "отказ всё-таки что-то записал")


class RegroupTest(LiveBase):
    """Перенос между секциями. Живьём проверяется ровно то, чего заглушка знать не
    может: что сервер БЕРЁТ посланное значение и что «вне секций» у него устроено
    так, как мы думаем, — это id безымянной служебной группы, а не пусто."""

    def group_of(self, task_id):
        return self.sing.request("GET", f"/task/{task_id}").get("group")

    def test_task_moves_into_a_section_and_back_outside(self):
        out = self.cli("groups", "--create", "zz-секция").stdout
        gid = out.rsplit("->", 1)[1].strip()
        self.assertTrue(gid.startswith("Q-"), out)
        tid = self.make_task("zz: перенос между секциями")
        loose = self.group_of(tid)
        # у только что созданной задачи group УЖЕ не пуст — это служебная группа
        self.assertTrue(loose, "«вне секций» оказалось пустым — замер устарел")
        self.assertEqual(loose, self.sing.fake_group(self.proj["id"]))

        self.cli("regroup", tid, "zz-секция")
        self.assertEqual(self.group_of(tid), gid,
                         "секция не записалась, а команда отчиталась успехом")
        self.assertIn("уже", self.cli("regroup", tid, "zz-секция").stdout)

        self.cli("regroup", tid, "--clear")
        self.assertEqual(self.group_of(tid), loose,
                         "снятие секции не вернуло задачу в служебную группу")

    def test_regroup_keeps_the_card_intact(self):
        """PATCH с лишним полем стирает состояние: взятая в работу задача обязана
        остаться взятой, с колонкой, тегом держателя и планом в заметке."""
        out = self.cli("groups", "--create", "zz-секция сохранности").stdout
        tid = self.make_task("zz: перенос не ломает карточку")
        self.cli("start", tid, "--plan", "проверяю перенос в секцию")
        self.cli("regroup", tid, "zz-секция сохранности")
        self.assertEqual(self.group_of(tid), out.rsplit("->", 1)[1].strip())
        self.assertEqual(self.column_of(tid), "wip", "карточка уехала по доске")
        self.assertEqual(self.agent_tags(tid), [f"agent:{AGENT}"])
        self.assertIn(f"ПЛАН (agent:{AGENT})", self.note_of(tid))

    def test_unknown_section_is_refused_without_touching_the_task(self):
        tid = self.make_task("zz: перенос в несуществующую секцию")
        was = self.group_of(tid)
        p = self.cli("regroup", tid, "zz-такой секции нет", expect=1)
        self.assertIn("не найдена", p.stderr)
        self.assertNotIn("HTTP 400", p.stderr, "наружу утёк ответ API")
        self.assertEqual(self.group_of(tid), was, "отказ всё-таки что-то записал")


class CycleTest(LiveBase):

    def test_full_cycle_start_report_done(self):
        tid = self.make_task("zz: полный цикл")

        self.cli("start", tid, "--plan", "шаг раз\nшаг два")
        self.assertEqual(self.column_of(tid), "wip")
        self.assertEqual(self.agent_tags(tid), [f"agent:{AGENT}"])
        note = self.note_of(tid)
        self.assertIn(f"ПЛАН (agent:{AGENT})", note)
        self.assertIn("шаг раз", note)

        # держатель обязан быть виден на доске, а не только в карточке
        board = self.cli("board").stdout
        self.assertIn(tid, board)
        self.assertIn(f"@{AGENT}", board)

        self.cli("report", tid, "промежуточный факт")
        self.assertIn("промежуточный факт", self.note_of(tid))

        self.cli("done", tid, "--report", "готово, проверено")
        self.assertEqual(self.column_of(tid), "done")
        self.assertEqual(self.checked(tid), 1)
        self.assertIn(f"РЕЗУЛЬТАТ (agent:{AGENT})", self.note_of(tid))

    def test_second_done_on_a_closed_card_refuses_before_writing(self):
        """Повторный `done` по закрытой карте — отказ ДО записи (T-2e0394ac):
        заметка не тронута, подсказка — на `report`. Рецидив трижды: 10-17
        (четыре РЕЗУЛЬТАТ-блока), 17.11 (bloat в 429-окно), 19.11 (повторный
        done после компакции). Моковое окно — tests/test_done_closed."""
        tid = self.make_task("zz: двойной done")
        self.cli("start", tid, "--plan", "плана на шаг")
        self.cli("done", tid, "--report", "готово, проверено")
        self.assertEqual(self.column_of(tid), "done")
        self.assertEqual(self.checked(tid), 1)
        p = self.cli("done", tid, "--report", "дубль результата", expect=1)
        self.assertIn("уже закрыта", p.stderr)
        self.assertIn("sing.py report", p.stderr)
        note = self.note_of(tid)
        self.assertEqual(note.count(f"РЕЗУЛЬТАТ (agent:{AGENT})"), 1,
                         "дописан второй РЕЗУЛЬТАТ-блок")
        self.assertNotIn("дубль результата", note,
                         "заметка тронута при отказе")

    def test_bare_task_id_in_done_report_gets_a_link(self):
        """Живой путь: голый id задачи в --report не доезжает до карточки
        без ссылки — механизм дописывает её в точке, где текст становится
        заметкой, и предупреждает в stdout (T-87f44fac)."""
        tid = self.make_task("zz: голый id в отчёте")
        twin = self.make_task("zz: дубль для отчёта")
        self.cli("start", tid, "--plan", "проверяю ссылку к id в отчёте")
        out = self.cli("done", tid, "--report",
                       f"дубль карточки {twin} — работа продолжается там").stdout
        self.assertIn(f"https://web.singularity-app.com/#/?&id={twin}",
                      self.note_of(tid), "голый id уехал в карточку без ссылки")
        self.assertIn("без ссылки", out)

    def test_board_and_list_lines_carry_the_web_link(self):
        """Живой вывод: строка задачи в board/list кончается веб-ссылкой на
        карточку — по ней человек открывает задачу из саммари агента
        (10-10, «Ждут от вас» голыми T-id)."""
        tid = self.make_task("zz: ссылка в строке")
        for argv in (("board",), ("list",)):
            out = self.cli(*argv).stdout
            line = next(s for s in out.splitlines() if tid in s)
            self.assertTrue(
                line.endswith("https://web.singularity-app.com/#/?&id=" + tid),
                f"{argv[0]}: строка задачи без ссылки\n{out}")

    def test_start_demands_a_plan(self):
        tid = self.make_task("zz: старт без плана")
        p = self.cli("start", tid, expect=1)
        self.assertIn("нужен план", p.stderr)
        self.assertEqual(self.column_of(tid), "todo", "колонка сдвинулась при отказе")

    def test_done_refuses_a_task_that_was_never_started(self):
        """Обязательность плана держалась только со стороны `start`, и обойти её
        было штатным путём: `done` по задаче из очереди."""
        tid = self.make_task("zz: закрыть не начиная")
        p = self.cli("done", tid, "--report", "как будто сделано", expect=1)
        self.assertIn("не бралась в работу", p.stderr)
        self.assertEqual(self.column_of(tid), "todo")
        self.assertEqual(self.checked(tid), 0)

    def test_second_agent_cannot_take_a_held_task(self):
        """Две сессии над одной задачей — потерянный контекст, а не параллельность."""
        tid = self.make_task("zz: занята другим")
        self.cli("start", tid, "--plan", "первый агент")
        p = self.cli("start", tid, "--plan", "второй агент",
                     agent=OTHER_AGENT, expect=1)
        self.assertIn("уже занята", p.stderr)
        self.assertEqual(self.agent_tags(tid), [f"agent:{AGENT}"],
                         "чужая метка появилась на занятой задаче")

    def test_take_over_moves_the_holder(self):
        """Перехват занятой задачи. Жёсткий assert — T-fc3a3096 закрыта.

        Раньше здесь было три попытки с предупреждением: `--take-over` делал два
        PATCH подряд и судил о результате по немедленному GET, а тот на
        загруженной очереди синхронизации отдаёт ещё старое состояние. Теперь
        перехват — ОДИН PATCH (`set_task_tags`), а подтверждение перечитывается с
        паузой, так что лаг сервера этот путь больше не роняет, и терпимость к
        нему стала бы прикрытием настоящей регрессии.

        ⚠ Живой прогон сам по себе дефект не ловит: на спокойной очереди зеленел
        и старый код. Нагрузку воспроизводит `tests/test_claim.py` на заглушке —
        там же лежит команда контрольного красного прогона.
        """
        tid = self.make_task("zz: перехват")
        self.cli("start", tid, "--plan", "первый агент")
        self.cli("start", tid, "--plan", "перехватываю", "--take-over",
                 agent=OTHER_AGENT)
        self.assertEqual(self.agent_tags(tid), [f"agent:{OTHER_AGENT}"])

    def test_dead_marker_on_a_review_card_does_not_block_start(self):
        """Метка сессии, завершившейся `done --review`, — след, а не захват:
        следующий `start` берёт карту без `--take-over` (T-3ef6b167, фикс
        93cc0bd). Окно на заглушке покрывает tests/test_claim с контролем
        красного; живьём — метка реально висит на карте, и второй агент
        перетягивает карту, сняв мёртвую метку.
        """
        tid = self.make_task("zz: мёртвая метка на проверке")
        self.cli("start", tid, "--plan", "первый агент")
        self.cli("done", tid, "--report", "отправляю на проверку", "--review")
        self.assertEqual(self.column_of(tid), "review")
        self.assertEqual(self.agent_tags(tid), [f"agent:{AGENT}"],
                         "метка завершившейся сессии обязана остаться на карте")
        self.cli("start", tid, "--plan", "второй агент", agent=OTHER_AGENT)
        self.assertEqual(self.column_of(tid), "wip",
                         "карта из «На проверке» обязана уехать в работу")
        self.assertEqual(self.agent_tags(tid), [f"agent:{OTHER_AGENT}"],
                         "мёртвая метка не снята вторым агентом")
        self.sing.request("DELETE", f"/task/{tid}")
        self.assertIsNone(self.sing.request("GET", f"/task/{tid}", soft=True),
                          "тестовые данные не убраны")


class ReturnPathTest(LiveBase):

    def test_release_returns_to_queue_and_drops_the_tag(self):
        """Частичный откат оставляет задачу, которая выглядит занятой, хотя ею
        никто не занят."""
        tid = self.make_task("zz: возврат в очередь")
        self.cli("start", tid, "--plan", "начал и передумал")
        self.cli("release", tid, "--report", "не воспроизводится")
        self.assertEqual(self.column_of(tid), "todo")
        self.assertEqual(self.agent_tags(tid), [])
        self.assertEqual(self.checked(tid), 0)
        self.assertIn("ВОЗВРАТ В ОЧЕРЕДЬ", self.note_of(tid))

    def test_block_records_the_reason(self):
        tid = self.make_task("zz: блокер")
        self.cli("block", tid, "нет доступа к стенду")
        self.assertEqual(self.column_of(tid), "blocked")
        self.assertIn("БЛОКЕР", self.note_of(tid))
        self.assertIn("нет доступа к стенду", self.note_of(tid))
        # тег вешается и здесь: иначе не видно, кто упёрся
        self.assertEqual(self.agent_tags(tid), [f"agent:{AGENT}"])

    def test_done_review_does_not_tick_the_task(self):
        tid = self.make_task("zz: на проверку")
        self.cli("start", tid, "--plan", "сделаю и покажу")
        self.cli("done", tid, "--report", "нужен взгляд человека", "--review")
        self.assertEqual(self.column_of(tid), "review")
        self.assertEqual(self.checked(tid), 0, "review не должен закрывать задачу")
        self.assertIn("НА ПРОВЕРКУ", self.note_of(tid))


class BoardRepairTest(LiveBase):

    def test_task_without_a_column_is_shown_in_todo_and_move_binds_it(self):
        """Задача без связки — норма, а не поломка: так приходит всё, что человек
        завёл в приложении, и приложение показывает её в «Новые». Доска обязана
        показывать то же; `move` при этом создаёт настоящую связку."""
        tid = self.make_task("zz: без связки с колонкой", column=None)
        self.assertIsNone(self.sing.task_column(tid), "связки быть не должно")
        board = self.cli("board").stdout
        self.assertIn(tid, board, "задача без связки пропала с доски")
        self.assertNotIn("ВНЕ КОЛОНОК", board,
                         "задача из приложения — не сирота, пугать поломкой нечем")
        self.assertIn(tid, self.cli("list").stdout,
                      "очередь обязана видеть задачу из приложения")
        self.cli("move", tid, "todo")
        self.assertEqual(self.column_of(tid), "todo")
        self.assertIsNotNone(self.sing.task_column(tid), "move обязан создать связку")

    def test_move_between_system_columns_is_verified_by_fact(self):
        """`change-column` на СИСТЕМНЫХ колонках отвечает 200, ничего не сделав.
        Прогонять надо ту конфигурацию, что в бою: todo/wip/done здесь системные."""
        tid = self.make_task("zz: системные колонки")
        for role in ("wip", "done", "todo"):
            self.cli("move", tid, role)
            self.assertEqual(self.column_of(tid), role,
                             f"перенос в {role} не применился, а команда не упала")

    def test_rm_removes_the_task_for_real(self):
        tid = self.make_task("zz: уборка за собой")
        self.cli("rm", tid, expect=1)                     # без --yes не удаляет
        self.assertIsNotNone(self.sing.request("GET", f"/task/{tid}", soft=True))
        self.cli("rm", tid, "--yes")
        self.assertIsNone(self.sing.request("GET", f"/task/{tid}", soft=True))


class NotesTest(LiveBase):
    """Круг заметки целиком: создана → дописана → перечитана → удалена. Это и есть
    критерий готовности карточки T-ac96c736 — до правок из CLI жил только первый шаг.

    Один тест на весь круг намеренно: каждая команда здесь — запросы к живому
    трекеру, а прогоны подряд он не держит (429)."""

    def test_note_is_created_appended_reread_and_removed(self):
        out = self.cli("notes", "--add", "zz: контекст проекта",
                       "--text", "прод разворачивается через ansible").stdout
        nid = out.split(":")[0].strip()
        self.assertTrue(nid.startswith("T-"), out)
        note = self.sing.request("GET", f"/task/{nid}")
        self.assertTrue(note.get("isNote"), "создана задача, а не заметка")
        self.assertIn("ansible", self.note_of(nid))
        # заметке не место в очереди задач: канбан её не видит
        self.assertNotIn(nid, self.cli("list").stdout)
        self.assertNotIn(nid, self.cli("board").stdout)

        self.cli("notes", "--edit", nid, "--append", "--text", "с 2026-09 — kubernetes")
        text = self.note_of(nid)
        self.assertIn("ansible", text, "дописывание затёрло прежний текст")
        self.assertIn("kubernetes", text)

        shown = self.cli("notes", "--show", nid).stdout
        self.assertIn("kubernetes", shown)
        self.assertIn("zz: контекст проекта", shown)

        # та же правка второй раз: сервер ответит 200, поэтому команда обязана
        # отказать сама, а не отчитаться успехом
        p = self.cli("notes", "--edit", nid, "--text", text.rstrip("\n"), expect=1)
        self.assertIn("текст тот же", p.stderr)

        self.cli("notes", "--rm", nid, expect=1)              # без --yes не удаляет
        self.assertIsNotNone(self.sing.request("GET", f"/task/{nid}", soft=True))
        self.cli("notes", "--rm", nid, "--yes")
        self.assertIsNone(self.sing.request("GET", f"/task/{nid}", soft=True),
                          "заметка осталась, а команда отчиталась успехом")

    def test_notes_refuse_a_task_that_is_not_a_note(self):
        tid = self.make_task("zz: обычная задача, не заметка")
        p = self.cli("notes", "--edit", tid, "--text", "текст", expect=1)
        self.assertIn("не заметка", p.stderr)
        self.assertEqual(self.note_of(tid), "", "отказ всё-таки что-то записал")


class NoteEditLiveTest(LiveBase):
    """Write-путь `note-edit` на живом трекере (T-81fd0ddb): сервер берёт новую
    заметку и отдаёт её побайтово, а бэкап прежней остаётся на диске. На
    заглушке — tests/test_edit.NoteEditTest (там же команда контрольного
    красного); живьём — настоящий PATCH и перечитывание: принимает ли сервер
    посланную форму как есть.

    Один тест на весь путь намеренно: каждая команда здесь — запросы к живому
    трекеру, а прогоны подряд он не держит (429).
    """

    BACKUP_DIR = os.path.expanduser("~/.singularity-note-backups")

    def _sweep_backups(self, tid):
        """Снять только бэкапы ЭТОЙ задачи: каталог общий, чужие файлы не трогать."""
        if not os.path.isdir(self.BACKUP_DIR):
            return
        for name in os.listdir(self.BACKUP_DIR):
            if name.startswith(f"{tid}-"):
                os.remove(os.path.join(self.BACKUP_DIR, name))

    def raw_note(self, tid):
        """Сырая заметка трекера: delta как СТРОКА, а не рендеренный текст (см. api.md)."""
        note = self.sing.request("GET", f"/task/{tid}")["note"]
        if isinstance(note, (list, dict)):
            return json.dumps(note, ensure_ascii=False)
        return note

    def backup_files(self, tid):
        """Бэкап-файлы этой задачи; каталога ещё нет — бэкапов нет."""
        if not os.path.isdir(self.BACKUP_DIR):
            return []
        return [n for n in os.listdir(self.BACKUP_DIR)
                if n.startswith(f"{tid}-")]

    def test_line_rewrite_refusal_and_backup(self):
        note = ("цель: переписать одну строку заметки\n"
                "старая строка\n"
                "контекст: живой трекер")
        out = self.cli("add", "zz: перепись строки заметки",
                       "--note", note).stdout
        line = next(s for s in out.splitlines() if "создана в колонке" in s)
        tid = line.split(":")[0].strip()
        self.assertTrue(tid.startswith("T-"), out)
        self.addCleanup(self._sweep_backups, tid)
        before = self.raw_note(tid)

        # Несуществующий OLD — отказ ДО запроса: ни записи, ни бэкапа
        p = self.cli("note-edit", tid, "нет такой строки", "что угодно", expect=1)
        self.assertIn("не найден", p.stderr)
        self.assertEqual(self.raw_note(tid), before,
                         "отказ всё-таки что-то записал")
        self.assertEqual(self.backup_files(tid), [],
                         "отказ, ничего не сделавший, оставил файл бэкапа")

        # Строка переписана, остаток заметки побайтово тот же
        out = self.cli("note-edit", tid, "старая строка", "новая строка").stdout
        expected = self.sing.note_dump(self.sing.note_replace(
            self.sing.note_ops(before), "старая строка", "новая строка"))
        self.assertEqual(self.raw_note(tid), expected,
                         "остаток заметки изменился — переписывать была только строка")

        # Бэкап в каталоге по умолчанию: один файл, исходная заметка побайтово
        files = sorted(self.backup_files(tid))
        self.assertEqual(len(files), 1, "на одну перепись — ровно один файл бэкапа")
        backup_path = os.path.join(self.BACKUP_DIR, files[0])
        with open(backup_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), before,
                             "бэкап не совпадает с исходной заметкой побайтово")
        self.assertIn(backup_path, out, "человеку не сказали, где бэкап")

        # Уборка в том же заходе: карта удалена и перечитана
        self.sing.request("DELETE", f"/task/{tid}")
        self.assertIsNone(self.sing.request("GET", f"/task/{tid}", soft=True),
                          "тестовые данные не убраны")


class NoteUnloadTest(LiveBase):
    """Write-путь `note-unload` на живом трекере: часть заметки ДО якоря
    уходит в заметку проекта (архив), на карте остаётся хвост с маркером и
    ссылкой на архив, колонка не сдвигается, а бэкап исходной заметки
    побайтово лежит на диске. Срез — сырые ops, не «пересборка из текста»:
    list-форматирование обязан пережить его; контрольный красный — мутация
    note_slice (сломать склейку — тест красный).

    Один тест на весь путь намеренно: каждая команда здесь — запросы к живому
    трекеру, а прогоны подряд он не держит (429)."""

    BACKUP_DIR = os.path.expanduser("~/.singularity-note-backups")
    ANCHOR = "Анкер: новый раздел"
    # «- » в тексте заметки _body_ops превращает в list-атрибут: литеральных
    # дефисов в insert не остаётся, поэтому сверки — по тексту без дефисов +
    # по сырым ops (list-атрибут обязан пережить срез).
    HEAD_TEXT = "Цель: live-проверка note-unload\nстарая часть 1\nстарая часть 2"
    NOTE_TEXT = "\n".join(["Цель: live-проверка note-unload", "- старая часть 1",
                           "- старая часть 2", ANCHOR, "хвост карточки",
                           "- хвостовой пункт"])

    def _sweep_backups(self, tid):
        """Снять только бэкапы ЭТОЙ задачи: каталог общий, чужие файлы не трогать."""
        if not os.path.isdir(self.BACKUP_DIR):
            return
        for name in os.listdir(self.BACKUP_DIR):
            if name.startswith(f"{tid}-"):
                os.remove(os.path.join(self.BACKUP_DIR, name))

    def raw_note(self, tid):
        """Сырая заметка трекера: delta как СТРОКА, а не рендеренный текст (см. api.md)."""
        note = self.sing.request("GET", f"/task/{tid}")["note"]
        if isinstance(note, (list, dict)):
            return json.dumps(note, ensure_ascii=False)
        return note

    def test_head_moves_to_archive_tail_stays_column_untouched(self):
        # 1. Заметка проекта — будущий архив
        out = self.cli("notes", "--add", "zz: архив заметок",
                       "--text", "прод через ansible").stdout
        archive_id = out.split(":")[0].strip()
        self.assertTrue(archive_id.startswith("T-"), out)
        self.addCleanup(self.cli, "notes", "--rm", archive_id, "--yes")

        # 2. Карта с заметкой: старая часть + якорь + хвост
        out = self.cli("add", "zz: разгрузка заметки",
                       "--note", self.NOTE_TEXT).stdout
        line = next(s for s in out.splitlines() if "создана в колонке" in s)
        tid = line.split(":")[0].strip()
        self.assertTrue(tid.startswith("T-"), out)
        self.addCleanup(self._sweep_backups, tid)
        before = self.raw_note(tid)
        col_before = self.column_of(tid)

        # 3. Разгрузка в ЯВНЫЙ архив: общий черновик проекта может держать
        #    больше одной заметки, догадываться о ней команде нечего
        p = self.cli("note-unload", tid, "--anchor", self.ANCHOR,
                     "--note-id", archive_id)

        # 4. Карта: начинается с якоря, архивной части нет, маркер со ссылкой
        card_text = self.note_of(tid)
        self.assertTrue(card_text.startswith(self.ANCHOR),
                        f"карта не начинается с якоря: {card_text[:60]!r}")
        self.assertNotIn("старая часть 1", card_text, "архивная часть на карте")
        self.assertIn("разгружена", card_text, "маркера разгрузки на карте нет")
        self.assertIn(archive_id, card_text, "ссылки на архив в маркере нет")

        # 5. Архив: старое содержимое + срез до якоря цел, list-форматирование
        #    пережило срез
        archive = self.sing.request("GET", f"/task/{archive_id}")
        arch_text = self.sing.note_to_text(archive.get("note"))
        self.assertIn(f"Архив заметки {tid}", arch_text, "шапки архива нет")
        self.assertIn("прод через ansible", arch_text,
                      "старое содержимое архива потеряно")
        self.assertIn(self.HEAD_TEXT, arch_text,
                      f"срез до якоря нецел: {arch_text!r}")
        list_attrs = [op.get("attributes", {}).get("list")
                      for op in self.sing.note_ops(archive.get("note"))
                      if isinstance(op, dict)
                      and op.get("attributes", {}).get("list")]
        self.assertEqual(len(list_attrs), 2,
                         f"list-форматирование не пережило срез: {list_attrs}")

        # 6. Колонка не сдвинулась: команда проверяет сама, но факт сверяется
        #    ещё раз перечитыванием
        self.assertEqual(self.column_of(tid), col_before, "колонка сдвинулась")

        # 7. Бэкап: путь напечатан, файл == сырая заметка до PATCH побайтово
        backup_line = next((ln for ln in p.stdout.splitlines()
                            if ln.strip().startswith("бэкап:")), None)
        self.assertIsNotNone(backup_line, "путь бэкапа не напечатан")
        backup_path = backup_line.split("бэкап:", 1)[1].strip()
        with open(backup_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), before,
                             "бэкап не совпадает с исходной заметкой побайтово")

        # Уборка в том же заходе: карта удалена и перечитана
        self.sing.request("DELETE", f"/task/{tid}")
        self.assertIsNone(self.sing.request("GET", f"/task/{tid}", soft=True),
                          "тестовые данные не убраны")


class FreshProjectKanbanTest(LiveBase):
    """СВЕЖИЙ проект, в приложении не открытый и в канбан руками не переключённый:
    `init --apply` обязан разложить роли по СИСТЕМНЫМ колонкам и не завести ни одной
    своей «Новые»/«В работе»/«Готово».

    Замер, из-за которого проверка выглядит именно так (tools/check-kanban-lazy.py):
    у проекта, созданного через API, все три системные колонки есть сразу же — ручное
    переключение режима для этого пути не нужно вовсе. Развернуть канбан за приложение
    скилл всё равно не может (свой id колонке API не даёт, 400), поэтому проверяется
    то, что достижимо: раздвоения доски нет.

    Свой черновик, а не общий: общий заводится `--with-columns`, то есть уже с
    доской, — на нём этот путь не проверишь (проверка, которая не может покраснеть,
    не проверка).
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.title = draft_title() + "-fresh"
        cls.fresh, _ = LIVE["zz"].create_draft(cls.sing, cls.title)
        cls.addClassCleanup(cls._drop)
        cls.dir = tempfile.mkdtemp(prefix="zz-selftest-fresh-")
        cls.addClassCleanup(shutil.rmtree, cls.dir, True)

    @classmethod
    def _drop(cls):
        LIVE["zz"].delete_draft(cls.sing, cls.fresh["id"])

    def _init(self):
        env = support.clean_env(SINGULARITY_AGENT=AGENT)
        p = subprocess.run(
            [sys.executable, support.SING, "init", "--project", self.title,
             "--apply", "--no-tasks"],
            cwd=self.dir, env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0,
                         f"init на свежем проекте отказал\n{p.stdout}\n{p.stderr}")
        return p

    def test_init_on_a_fresh_project_uses_system_columns_and_makes_no_twins(self):
        self._init()
        with open(os.path.join(self.dir, ".agents", "singularity.json")) as f:
            cfg = json.load(f)
        pid = self.fresh["id"]
        for role, suffix in self.sing.SYSTEM_SUFFIX.items():
            self.assertEqual(cfg["columns"][role], f"KS-{pid}{suffix}",
                             f"роль {role} привязана не к системной колонке")
        self.assertIn("review", cfg["columns"])
        self.assertIn("blocked", cfg["columns"])

        board = [s for s in self.sing.project_statuses(pid) if not s.get("removed")]
        names = [s["name"] for s in board]
        twins = sorted({n for n in names if names.count(n) > 1})
        self.assertEqual(twins, [], f"доска раздвоилась: {names}")
        self.assertEqual(len(board), 5, f"колонок {len(board)}, а ролей пять: {names}")

    def test_the_app_adds_no_columns_of_its_own_after_sync(self):
        """Вторая половина критерия: доска не раздваивается ПОСЛЕ того, как до
        проекта дошла синхронизация приложения.

        API на этот вопрос не свидетель: он показывает ровно то, что записал сам
        скилл. Свидетель локальный и независимый — журнал живой базы приложения
        (что оно записало у себя) и его лог синхронизации (что оно получило и что
        отдало в облако). Оба читаются `tools/watch-app-columns.py`, только на
        чтение.

        Замер, из-за которого проверка устроена так (19.09.2026): приложение
        забрало проект через 7 с после `POST /project` — само, без открытия
        проекта в интерфейсе и без переключения режима. Поэтому ждать здесь
        секунды, а не «пока человек откроет».

        Проверка ПРОПУСКАЕТСЯ, а не краснеет, если приложения на машине нет, оно
        не запущено или за отведённое время до проекта не дошло: это состояние
        машины, а не дефект скилла, и зелёный прогон, ничего не проверивший,
        дороже честного пропуска с числом.
        """
        watch = support.load_tool("watch-app-columns.py")
        if not os.path.isdir(watch.LEVELDB_DIR):
            self.skipTest("приложения SingularityApp на этой машине нет")

        self._init()
        pid = self.fresh["id"]
        expected = {f"KS-{pid}{s}" for s in self.sing.SYSTEM_SUFFIX.values()}
        with open(os.path.join(self.dir, ".agents", "singularity.json")) as f:
            expected |= set(json.load(f)["columns"].values())
        self.assertEqual(len(expected), 5, "init завёл не пять колонок")

        deadline, checks, cols = time.time() + 90, 0, {}
        while time.time() < deadline:
            checks += 1
            try:
                _, cols, _ = watch.wal_columns(pid)
            except OSError as exc:                       # база под своим замком
                self.skipTest(f"живая база приложения не читается: {exc}")
            if len(cols) >= len(expected):
                break
            time.sleep(5)
        if len(cols) < len(expected):
            self.skipTest(
                f"за 90 с и {checks} проверок приложение записало у себя "
                f"{len(cols)} колонок проекта из {len(expected)} — "
                "синхронизация до него не дошла, судить о тёзках не по чему")

        names = [v[0] for v in cols.values()]
        twins = sorted({n for n in names if names.count(n) > 1})
        self.assertEqual(twins, [], f"приложение добавило колонки-тёзки: {names}")
        self.assertEqual(
            set(cols), expected,
            "состав колонок в базе приложения разошёлся с тем, что завёл init")

    def test_fresh_project_columns_stand_in_role_order(self):
        """Пять колонок свежего проекта идут todo → wip → review → done → blocked,
        и ни у двух ролей не совпадает `kanbanOrder`.

        Проверка на свежем проекте, а не на общем черновике, потому что дефект
        живёт только здесь: у созданного через API проекта системные колонки
        имеют порядок 1 / 2 / 3, и прежняя формула «середина между wip и done»
        давала `(2 + 3) // 2 = 2` — то же значение, что у «В работе». Замер
        доски, разложенной прежним кодом: 1 / 2 / 2 / 3 / 50003, «На проверке»
        стояла ПЕРЕД «В работе». На давно живущем проекте (порядки 0 / 89583 /
        94791 / 100000) не воспроизводится вовсе — поэтому проверять надо тут.

        Судим по перечитанному состоянию: POST и PATCH этого API отвечают `200`
        эхом того, что им дали, и дробный `kanbanOrder` принимают, молча усекая
        (7,5 → 7).
        """
        self._init()
        with open(os.path.join(self.dir, ".agents", "singularity.json")) as f:
            columns = json.load(f)["columns"]
        board = [s for s in self.sing.project_statuses(self.fresh["id"])
                 if not s.get("removed")]
        by_id = {s["id"]: s for s in board}
        seq = [(role, by_id[columns[role]].get("kanbanOrder") or 0,
                by_id[columns[role]].get("name"))
               for role in self.sing.COLUMN_ORDER]
        shown = ", ".join(f"{r}:{o} «{n}»" for r, o, n in seq)
        orders = [o for _, o, _ in seq]
        self.assertEqual(len(set(orders)), 5, f"порядки колонок совпадают — {shown}")
        self.assertEqual(orders, sorted(orders), f"роли идут не по порядку — {shown}")
        self.assertEqual(
            self.sing.column_order_problems(columns, board), [],
            f"порядок колонок нарушен — {shown}")

    def test_second_init_changes_nothing(self):
        """Повторный `init --apply` не должен добирать доску второй раз."""
        self._init()
        before = {s["id"] for s in self.sing.project_statuses(self.fresh["id"])}
        self._init()
        after = {s["id"] for s in self.sing.project_statuses(self.fresh["id"])}
        self.assertEqual(before, after, "повторный init изменил состав колонок")


class ScopeGuardTest(LiveBase):
    """Ограничение области проверяется по факту на каждой операции, а не один раз
    при привязке. Здесь дёшево: список проектов уже в памятке."""

    def test_root_project_itself_is_not_workable(self):
        root = self.sing.resolve_root()
        with self.assertRaises(SystemExit):
            self.sing.assert_allowed(root["id"])

    def test_unknown_project_is_refused(self):
        with self.assertRaises(SystemExit):
            self.sing.assert_allowed("P-00000000-0000-0000-0000-000000000000")

    def test_task_from_another_project_is_refused(self):
        """`report T-<чужая>` не должен уходить мимо ограничения: проверяется
        проект САМОЙ задачи, а не только привязка репозитория."""
        tid = self.make_task("zz: чужая для другого репо")
        with self.assertRaises(SystemExit):
            self.sing.assert_task_allowed(tid, {"projectId": "P-someone-else"})

    def test_init_refuses_a_project_outside_the_root(self):
        p = self.cli("init", "--project", self.sing.ROOT_PROJECT_TITLE, expect=1)
        self.assertIn("корневой проект", p.stderr.lower())


class AdHocProjectTest(LiveBase):
    """`--project` из каталога БЕЗ привязки — ровно тот случай, ради которого
    флаг заведён (T-11e50aee): дефект соседнего проекта надо было куда-то
    записать, а подходящего репозитория под рукой не оказалось.

    Каталог здесь настоящий и пустой: привязки в нём нет и появиться не должна.
    """

    def setUp(self):
        self.foreign = tempfile.mkdtemp(prefix="zz-noconfig-")
        self.addCleanup(shutil.rmtree, self.foreign, ignore_errors=True)
        self.assertIsNone(self.sing.find_config(self.foreign),
                          "каталог для проверки обязан быть без привязки")

    def here(self, *argv, expect=0):
        """Команда из каталога без привязки — не из чернового репозитория."""
        p = subprocess.run(
            [sys.executable, support.SING, *argv],
            cwd=self.foreign, env=support.clean_env(SINGULARITY_AGENT=AGENT),
            capture_output=True, text=True)
        self.assertEqual(p.returncode, expect,
                         f"sing.py {' '.join(argv)} -> код {p.returncode}\n"
                         f"stdout: {p.stdout}\nstderr: {p.stderr}")
        return p

    def test_without_the_flag_there_is_nowhere_to_write(self):
        """Исходный дефект: из непривязанного каталога карточку завести нечем."""
        p = self.here("add", "zz: некуда записать", "--no-note", expect=1)
        self.assertIn("не привязан", p.stderr)

    def test_add_lands_in_the_addressed_project_and_leaves_no_binding(self):
        title = "zz: заведено по --project"
        out = self.here("add", title, "--note", "критерий: карточка в соседнем проекте",
                        "--project", self.proj["id"]).stdout
        tid = out.split(":")[0].strip()
        self.assertTrue(tid.startswith("T-"), out)
        self.addCleanup(self.sing.request, "DELETE", f"/task/{tid}")
        task = self.sing.request("GET", f"/task/{tid}")
        self.assertEqual(task["projectId"], self.proj["id"],
                         "задача ушла не в адресованный проект")
        self.assertEqual(self.column_of(tid), "todo",
                         "колонку чужой доски скилл обязан найти сам")
        self.assertIsNone(self.sing.find_config(self.foreign),
                          "--project записал привязку — это переключение, а не адресация")

    def draft_name(self):
        """Название черновика берём из списка проектов — из того же источника,
        по которому флаг ищет проект, а не из ответа на его создание."""
        hit = next((p for p in self.sing.all_projects()
                    if p["id"] == self.proj["id"]), None)
        self.assertIsNotNone(hit, "черновик не виден в списке проектов")
        return hit["title"]

    def test_board_by_title_says_out_loud_that_the_project_is_foreign(self):
        out = self.here("board", "--project", self.draft_name()).stdout
        self.assertIn(self.proj["id"], out)
        self.assertIn("ЧУЖОЙ ПРОЕКТ", out,
                      "чужую доску легко принять за свою — пометка обязательна")

    def test_root_project_is_refused(self):
        p = self.here("list", "--project", self.sing.ROOT_PROJECT_TITLE, expect=1)
        self.assertIn("корневой", p.stderr)

    def test_project_outside_the_root_is_refused(self):
        """Настоящий проект аккаунта вне «ИИ проекты»: отказ обязан работать на
        живых данных, а не только на заглушке."""
        projects = self.sing.all_projects()
        root = self.sing.resolve_root(projects)
        scope = {p["id"] for p in self.sing.projects_in_scope(projects)}
        outside = [p for p in projects
                   if p["id"] not in scope and p["id"] != root["id"]]
        if not outside:
            self.skipTest("в аккаунте нет проектов вне области — отказ покрыт fast")
        p = self.here("list", "--project", outside[0]["id"], expect=1)
        self.assertIn("ЗАПРЕЩЕНО", p.stderr)

    def test_taking_work_from_a_foreign_project_is_not_offered(self):
        """Решение, а не недоделка: читать чужую доску можно, брать оттуда
        задачу в работу из чужого репозитория — нет."""
        p = self.here("next", "--project", self.draft_name(), expect=2)
        self.assertIn("unrecognized arguments", p.stderr)


class UnarchiveLiveTest(LiveBase):
    """`unarchive` на живом трекере: полный круг archive → unarchive сверяется
    перечитыванием полей, а не кодом ответа (инцидент 10-10: единственный путь
    восстановить живую карту, унесённую в дневник)."""

    def test_archive_then_unarchive_roundtrip(self):
        tid = self.make_task("zz: архив — разархив")
        self.sing.request("POST", f"/task/{tid}/archive")
        saved = self.sing.request("GET", f"/task/{tid}")
        self.assertTrue(saved.get("journalDate"), "archive не записал journalDate")
        self.assertEqual(self.checked(tid), 1)
        out = self.cli("unarchive", tid).stdout
        self.assertIn("восстановлена из дневника", out)
        self.assertIn("отметка «выполнена» снята", out)
        saved = self.sing.request("GET", f"/task/{tid}")
        self.assertFalse(saved.get("journalDate"))
        self.assertEqual(self.checked(tid), 0)
        # канбан-связка цела: карта вернулась в колонку, из которой ушла
        self.assertEqual(self.column_of(tid), "todo")

    def test_unarchive_outside_journal_is_a_noop(self):
        tid = self.make_task("zz: вне дневника")
        out = self.cli("unarchive", tid).stdout
        self.assertIn("и так не в дневнике", out)
        self.assertFalse(
            self.sing.request("GET", f"/task/{tid}").get("journalDate"))


class PrefixResolveLiveTest(LiveBase):
    """Короткий префикс id задачи (T-22e9cfc2) на живом трекере: fast покрывает
    матчинг на моках, здесь — реальные id сервера и полный цикл команд. UUID
    генерирует сервер, поэтому неоднозначность строится гарантированно:
    17 задач > 16 первых hex-символов (принцип голубков)."""

    def _delete_tasks(self, tids):
        for tid in tids:
            self.sing.request("DELETE", f"/task/{tid}")
            self.assertIsNone(
                self.sing.request("GET", f"/task/{tid}", soft=True),
                "тестовые данные не убраны")

    def test_unambiguous_prefix_resolves_in_show_report_start_release(self):
        tids = [self.make_task(f"zz: префикс live {n}") for n in range(3)]
        ref = tids[0][:10]  # T- + 8 hex
        self.assertEqual(sum(1 for t in tids if t.startswith(ref)), 1,
                         "предпосылка: префикс уникален")
        p = self.cli("show", ref)
        self.assertIn(f"разрешено как {tids[0]}", p.stderr)
        self.cli("report", ref, "live-проверка префикса")
        self.assertIn("live-проверка префикса", self.note_of(tids[0]))
        p = self.cli("start", ref, "--plan", "план на коротком префиксе")
        self.assertIn(f"разрешено как {tids[0]}", p.stderr)
        self.assertEqual(self.column_of(tids[0]), "wip")
        self.assertIn(f"agent:{AGENT}", self.agent_tags(tids[0]))
        p = self.cli("release", ref)
        self.assertIn(f"разрешено как {tids[0]}", p.stderr)
        self.assertEqual(self.column_of(tids[0]), "todo")
        self.assertNotIn(f"agent:{AGENT}", self.agent_tags(tids[0]))
        self._delete_tasks(tids)

    def test_ambiguous_and_unknown_prefixes_refuse(self):
        tids = [self.make_task(f"zz: префикс номер {n}") for n in range(1, 18)]
        ids = [t["id"] for t in self.sing.board_tasks(self.proj["id"])
               if t.get("id")]
        counts = {}
        for i in ids:
            counts[i[2]] = counts.get(i[2], 0) + 1
        c = next(k for k in sorted(counts) if counts[k] >= 2)
        pref = "T-" + c
        cands = [i for i in sorted(ids) if i.startswith(pref)]
        self.assertGreaterEqual(len(cands), 2, "голубки: 17 задач, 16 hex")
        p = self.cli("show", pref, expect=1)
        self.assertIn(f"подходит {len(cands)} задач", p.stderr)
        for i in cands[:2]:
            self.assertIn(i, p.stderr)
        self.assertIn("sing.py list", p.stderr)
        miss = next("T-" + a + b
                    for a in "0123456789abcdef" for b in "0123456789abcdef"
                    if not any(i.startswith("T-" + a + b) for i in ids))
        p = self.cli("show", miss, expect=1)
        self.assertIn("задача не найдена среди задач привязанного проекта",
                      p.stderr)
        self.assertIn("нужен полный id", p.stderr)
        p = self.cli("show", tids[0])
        self.assertNotIn("разрешено как", p.stderr)
        self._delete_tasks(tids)


if __name__ == "__main__":
    unittest.main()
