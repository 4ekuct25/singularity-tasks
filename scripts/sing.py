#!/usr/bin/env python3
"""CLI поверх SingularityApp REST API v2 для агентской работы с задачами.

Только stdlib. Прокси берётся из HTTP(S)_PROXY (urllib делает это сам).

Токен ищется по порядку:
  1. $SINGULARITY_TOKEN
  2. macOS Keychain: security find-generic-password -s singularity-app -a rest-token
  3. ~/.claude/.singularity-token (chmod 600)
Отказ Keychain (sandbox, замок, не-macOS) от отсутствия записи отличается по stderr,
а не по коду возврата: он у обоих случаев 44 (см. classify_keychain).

Привязка репозитория к проекту трекера ищется в <repo>/.agents/singularity.json,
затем .claude/singularity.json, затем в корне (секретов не содержит, коммитится).

Внутри репозитория-эталона самого скилла start и done дополнительно сверяют
установленные копии с деревом (локально, без сети) и молчат, если всё совпадает.
Отключается на запуск: SINGULARITY_NO_SYNC_CHECK=1.
"""

import argparse
import datetime
import email.utils
import http.client
import json
import os
import random
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = os.environ.get("SINGULARITY_API", "https://api.singularity-app.com/v2")
CONFIG_NAME = "singularity.json"

NET_TIMEOUT = 45
NET_RETRIES = 3        # только для GET: повтор POST создаёт второй объект
NET_BACKOFF = 1.5      # секунды, множатся на номер попытки

# Отказ отказу рознь. 429 сервер отдаёт, ОТКАЗАВШИСЬ обслужить запрос: он не выполнен,
# поэтому повтор безопасен для любого метода, включая POST. 5xx же означает «принял и
# сломался» — запрос мог примениться, и повторять его можно только там, где повтор
# ничего не создаёт, то есть на GET.
HTTP_THROTTLED = 429
HTTP_RETRY_5XX = (500, 502, 503, 504)
THROTTLE_RETRIES = 4      # попыток на 429 — для любого метода
RETRY_AFTER_CAP = 30      # секунды: потолок ОДНОЙ паузы, даже если Retry-After больше
RETRY_WAIT_BUDGET = 90    # секунды: потолок суммарного ожидания на один запрос

# Жёсткое ограничение области работы: агент имеет дело ТОЛЬКО с подпроектами внутри
# этого проекта. Сам корень рабочим проектом быть не может. Намеренно константа, а не
# настройка окружения — иначе ограничение обходится одной переменной.
ROOT_PROJECT_TITLE = "ИИ проекты"

# Логические роли колонок -> названия по умолчанию в трекере.
DEFAULT_COLUMNS = {
    "todo": "К работе",
    "wip": "В работе",
    "review": "На проверке",
    "done": "Готово",
    "blocked": "Заблокировано",
}
COLUMN_ORDER = ["todo", "wip", "review", "done", "blocked"]

# Роль, в которой закрытая задача — аномалия, а не содержимое: очередь
# (next/ready) её не выдаёт, а счётчик колонки доска показывала (T-50a3e7d1).
# «Готово» не в списке: закрытые там положены, и их доска продолжает показывать.
QUEUE_ROLES = ("todo", "wip")

# Системные колонки проекта имеют детерминированный id KS-<projectId>-<SUFFIX>
# и материализуются сервером лениво — в свежесозданном проекте GET их ещё не
# отдаёт. Переиспользуем их, иначе на доске появятся дубли.
SYSTEM_SUFFIX = {"todo": "-TODO", "wip": "-IN-PROGRESS", "done": "-DONE"}

# Системные колонки идут с большим шагом (0 / ~50000 / ~100000), и сервер их
# позиции пересчитывает. Поэтому порядок своих колонок считаем от фактических
# соседей, а не по фиксированным числам.
COLUMN_ORDER_HINT = {"todo": 0, "wip": 50000, "review": 75000,
                     "done": 100000, "blocked": 150000}

# Шаг, которым колонка отодвигается от левого соседа, когда середины между
# соседями не существует. Тем же шагом двигаются те, кому не хватило места
# справа (см. plan_column_orders). Число крупное намеренно: после раздвижки
# между соседями снова есть куда вставить колонку, и следующий `init` ничего
# не двигает.
COLUMN_ORDER_GAP = 50000


AGENT_TAG_PREFIX = "agent:"


# Запасной признак — каталог копии, из которой запущен скрипт: когда дерево
# процессов прочитать не удалось (см. AGENT_BY_PROCESS). Свои копии остались у
# Claude и Antigravity; codex/opencode/qwen читают общую ~/.agents/skills и
# здесь оставлены для старых раскладок. Каталог надёжнее переменных окружения:
# у большинства инструментов «свои» переменные (GEMINI_API_KEY, CODEX_*) — это
# конфиг, который может быть выставлен где угодно, а не метка «работаю я».
AGENT_BY_SKILL_DIR = (
    (os.path.join(".claude", "skills", "singularity-tasks"), "claude"),
    (os.path.join(".codex", "skills", "singularity-tasks"), "codex"),
    (os.path.join(".config", "opencode", "skills", "singularity-tasks"), "opencode"),
    (os.path.join(".gemini", "config", "skills", "singularity-tasks"), "antigravity"),
    (os.path.join(".qwen", "skills", "singularity-tasks"), "qwen"),
)

# Запуск не из каталога скилла (из репозитория-эталона, из worktree) путь не
# опознаёт. Тогда — по метке хозяина сессии; надёжна только там, где инструмент
# ставит её сам, а не просит пользователя.
AGENT_BY_ENV = (
    ("CLAUDECODE", "claude"),
    ("CLAUDE_CODE_SESSION_ID", "claude"),
)


# Главный признак — ближайший предок-инструмент в дереве процессов. Копия скилла
# общая (~/.agents/skills читают Codex, Qwen и OpenCode), поэтому по пути копии
# этих троих не различить. Переменные окружения не годятся: они НАСЛЕДУЮТСЯ —
# внутри OpenCode и Qwen, запущенных из сессии Claude, стоят CLAUDECODE и
# AI_AGENT=claude-code (замер 2026-10-04). Предок однозначен, и ближайший из
# известных — тот, кто нас запустил: codex внутри claude опознаётся как codex.
# Сверяется путь к исполняемому файлу, а не имя процесса: бинарник Claude CLI
# назван номером версии (~/.local/share/claude/versions/2.1.283). Путь берётся
# через libproc, а не `ps`: sandbox Codex запрещает запуск `ps`
# (PermissionError), а proc_pidpath там работает.
AGENT_BY_PROCESS = (
    (re.compile(r"/claude/versions/[^/]+$|/claude\.app/Contents/MacOS/claude$|/claude$"),
     "claude"),
    (re.compile(r"/codex$"), "codex"),
    (re.compile(r"/opencode$"), "opencode"),
    (re.compile(r"/qwen-code/"), "qwen"),
    (re.compile(r"/Antigravity( IDE)?\.app/|/agy$"), "antigravity"),
)
PROCESS_DEPTH = 16


def _exe_and_parent(pid):
    """(путь к исполняемому файлу, pid родителя); None там, где узнать не вышло."""
    if sys.platform == "darwin":
        import ctypes
        lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        buf = ctypes.create_string_buffer(4096)
        n = lib.proc_pidpath(pid, buf, 4096)
        path = buf.value.decode("utf-8", "replace") if n > 0 else None
        # PROC_PIDTBSDINFO = 3, struct proc_bsdinfo — 136 байт, pbi_ppid по смещению 16
        info = ctypes.create_string_buffer(136)
        n = lib.proc_pidinfo(pid, 3, 0, info, 136)
        ppid = int.from_bytes(info.raw[16:20], "little") if n > 0 else None
        return path, ppid
    try:
        path = os.readlink(f"/proc/{pid}/exe")
    except OSError:
        path = None
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            ppid = int(f.read().rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        ppid = None
    return path, ppid


def process_ancestors(pid=None):
    """Пути исполняемых файлов предков, от ближайшего. Сбой — пустой список:
    определение агента не должно ронять команду."""
    out, seen = [], set()
    try:
        pid = os.getppid() if pid is None else pid
        for _ in range(PROCESS_DEPTH):
            if not pid or pid <= 1 or pid in seen:
                break
            seen.add(pid)
            path, pid = _exe_and_parent(pid)
            if path:
                out.append(path)
    except Exception:  # noqa: BLE001 — среда без libproc/proc, чужая ОС
        pass
    return out


def agent_by_process(ancestors=None):
    """(имя, путь предка) по ближайшему известному предку или (None, None)."""
    for path in (process_ancestors() if ancestors is None else ancestors):
        for rx, name in AGENT_BY_PROCESS:
            if rx.search(path):
                return name, path
    return None, None


def detect_agent():
    """Под каким инструментом идёт запуск. None — опознать не удалось."""
    name, _ = agent_by_process()
    if name:
        return name
    here = os.path.realpath(__file__)
    for marker, name in AGENT_BY_SKILL_DIR:
        if os.sep + marker + os.sep in here:
            return name
    for var, name in AGENT_BY_ENV:
        if os.environ.get(var):
            return name
    return None


def agent_name(cfg=None, override=None):
    """Кто сейчас работает.

    Имя определяется САМО — руками задавать не нужно и не надо: забытый
    `export` означал бы, что все агенты подписываются одинаково, а на метке
    «кто взял задачу» держится защита от гонки. Явные способы оставлены для
    проверок и нестандартных запусков и идут первыми: определение по каталогу
    запуска — это догадка по среде, и перебивать ею то, что человек задал
    руками, нельзя.
    """
    return (override or os.environ.get("SINGULARITY_AGENT")
            or (cfg or {}).get("agent") or detect_agent() or "claude").strip()


def find_tag(title):
    """Только поиск — на чтении теги не заводим."""
    for t in paged("/tag", "tags"):
        if not t.get("removed") and t["title"].strip().lower() == title.strip().lower():
            return t["id"]
    return None


def ensure_tag(title, color=None):
    """Найти тег по названию или завести. Теги в аккаунте общие, не по проектам."""
    found = find_tag(title)
    if found:
        return found
    body = {"title": title}
    if color:
        body["color"] = color
    return request("POST", "/tag", body=body)["id"]


def mark_agent(task_id, cfg=None, override=None):
    """Пометить задачу своим agent-тегом.

    Вешается на КАЖДОЙ команде, меняющей задачу, а не только в `start`: иначе
    задача, закрытая напрямую через `done`, остаётся без следа о том, кто её сделал.
    Исключение — `report` по карте в очереди: он идёт через `mark_agent_off_queue`
    и метку не вешает (очередь не должна выглядеть занятой).
    """
    who = agent_name(cfg, override)
    add_task_tag(task_id, ensure_tag(AGENT_TAG_PREFIX + who))
    return who


def task_in_queue(task_id, task, cfg=None):
    """Лежит ли задача в очереди — колонке todo СВОЕГО проекта.

    Колонка — по канбан-связке с доской проекта (см. board_links), не по полю
    задачи: в самом объекте задачи колонки нет. Id очереди — из привязки; у
    `report` привязки может не быть (он работает и без неё), тогда раскладка
    берётся с фактической доски проекта. На доске нет роли todo — очереди нет,
    и «в очереди» задача быть не может.
    """
    pid = (task or {}).get("projectId") or task_project(task_id)
    columns = (cfg or {}).get("columns") or {}
    if not columns.get("todo"):
        columns = project_columns(pid)
    todo = columns.get("todo")
    return bool(todo) and task_column(task_id, pid) == todo


def mark_agent_off_queue(task_id, task, cfg=None, override=None):
    """report: agent-метка — только если карта уже вне очереди.

    Карта в колонке «Новые» (todo) не несёт agent-тегов: доска рендерит тег
    как держателя (@имя слева от карты), и размеченная карта очереди выглядит
    занятой (10-20, setup-qwencode: 95 из 104 карт «Новых» несли
    agent:claude/agent:qwen, навешенные `report` cron-мониторинга).
    Метку на такой карте НЕ снимаем: `start` вешает её ДО переноса в «В работе»
    (см. claim_task), и в этом окне тег на карте очереди — свежий захват, а не
    остаток; снять его — значит затереть чужой claim и отдать задачу двоим.
    done/block метку не теряют: к их моменту карта уже вне очереди, и след
    «кто сделал» на «Готово» сохранён. `set` тегов не вешал и не вешает.
    """
    if task_in_queue(task_id, task, cfg):
        return None
    return mark_agent(task_id, cfg, override)


CLAIM_SETTLE = 1.5    # сколько ждать встречный захват, прежде чем считать задачу своей


def agent_tags_on(task):
    """Какие agent-теги висят на задаче: [(tag_id, 'agent:имя'), ...]."""
    titles = {t["id"]: t["title"] for t in paged("/tag", "tags")}
    return [(x, titles.get(x, x)) for x in (task.get("tags") or [])
            if titles.get(x, "").startswith(AGENT_TAG_PREFIX)]


def claim_task(task_id, cfg, override=None, take_over=False):
    """Захватить задачу так, чтобы её не забрал одновременно второй агент.

    Compare-and-swap этот API не умеет, поэтому захват оптимистичный: пометились
    → подождали → перечитали → разошлись по детерминированному правилу. Гонка
    воспроизводится (`tools/check-claim-race.py`): два `start` по одной задаче
    давали то два тега на доске, то — хуже — два кода 0 при одном уцелевшем теге,
    когда чтение-запись `tags` затирала чужую пометку. Второй агент при этом
    считал задачу своей, а доска показывала первого.

    Захват идёт ДО переноса колонки: проигравший не должен успеть подвинуть доску.

    Чужая метка — не всегда живой захват. Держатель — только карта в wip (и в
    todo в окне claim, когда метку вешают ДО переноса колонки). На карте в
    review/done чужой agent-тег — след сессии, что отправила её на проверку /
    закрыла: сессия над картой больше не работает. Такой след не блокирует
    новый start — иначе каждая карта завершившегося сабагента требовала бы
    ручной --take-over (карта T-3ef6b167: трижды за сессию на setup-qwencode).
    """
    who = agent_name(cfg, override)
    my_title = AGENT_TAG_PREFIX + who
    task = request("GET", f"/task/{task_id}")
    foreign = [(tid, t) for tid, t in agent_tags_on(task) if t != my_title]
    if foreign and not take_over:
        # Чужая метка блокирует только живой захват: карта в wip, либо в todo
        # в окне claim (метку вешают до переноса колонки). На review/done
        # метка — мёртвый след завершившейся сессии, не захват: отказываться
        # не за что, перехват идёт без --take-over.
        cols = (cfg or {}).get("columns") or {}
        stale = {c for c in (cols.get("review"), cols.get("done")) if c}
        col = task_column(task_id, task.get("projectId")) if stale else None
        if col not in stale:
            role = next((r for r, c in cols.items() if c == col), col)
            where = f"  Карта в колонке {role}.\n" if col else ""
            die(f"{task_id}: задача уже занята — "
                f"{', '.join(t for _, t in foreign)}.\n"
                f"{where}"
                "  Две сессии над одной задачей — это потерянный контекст, а не "
                "параллельная работа.\n"
                f"  Взять всё равно (снимет чужие метки): sing.py start {task_id} "
                "--take-over ...")
    # ⚠ Снять чужое и поставить своё — ОДНИМ PATCH, а не двумя.
    # Двумя было так: `tags=[]`, потом `tags=[мой]`. Между ними задача висит
    # вообще без agent-метки, то есть выглядит свободной; а если второй PATCH
    # не подтвердится, она такой и остаётся — исход хуже честного отказа.
    # `tags` перезаписывается целиком, поэтому окна можно не иметь вовсе:
    # сервер либо применит новый список (чужого нет, мой есть), либо не
    # применит ничего (чужой на месте) — промежуточного состояния не бывает.
    # Отсюда же ответ на «что делать с уже снятой чужой меткой»: её нечего
    # возвращать. Компенсация была бы вторым запросом, который тоже может не
    # дойти, и дырку она не закрывает, а удваивает.
    set_task_tags(task_id, add=[ensure_tag(my_title)],
                  drop=[tid for tid, _ in foreign], soft=True)
    time.sleep(CLAIM_SETTLE)

    fresh = request("GET", f"/task/{task_id}")
    marks = agent_tags_on(fresh)
    titles = [t for _, t in marks]
    if my_title not in titles:
        # чужой PATCH tags затёр мою пометку: чтение-записью иначе и не бывает.
        # Сюда же попадает запись, так и не доехавшая из очереди синхронизации, —
        # различать их незачем: исход один и тот же, задача не моя.
        die(f"{task_id}: захват не удержался — моей метки на задаче нет"
            + (f" (сейчас {', '.join(titles)})" if titles else "")
            + ".\n  Задачу взял другой агент либо запись не применилась. "
            "Возьми следующую: sing.py next")
    if len(titles) > 1:
        # встречный захват. Правило одно у всех, поэтому победитель ровно один
        winner = min(titles)
        if winner != my_title:
            for tid, t in marks:
                if t == my_title:
                    drop_task_tag(task_id, tid)
            die(f"{task_id}: встречный захват, задача уходит к {winner}.\n"
                "  Свою метку снял. Возьми следующую: sing.py next")
        for tid, t in marks:
            if t != my_title:
                # чужую метку не снимаю: проигравший снимет её сам, а если он
                # умер — останется след, по которому видно, что тут была гонка
                print(f"  ⚠ встречный захват {t}: задача осталась за {my_title}")
    return who


# Сервер кладёт запись в очередь синхронизации и отвечает РАНЬШЕ, чем применит
# её: на загруженной очереди немедленный GET после PATCH отдаёт ещё старый
# список тегов. Одно чтение поэтому не способно отличить «сервер ещё не
# применил» от «сервер не применил» — оно одинаково видит старое в обоих
# случаях. Различает их только время: не применённое не появится и потом.
# Та же болячка лечилась в `tools/zz-project.py` (delete_draft после DELETE).
TAG_SETTLE_TRIES = 4     # перечитываний подтверждения, включая немедленное
TAG_SETTLE_PAUSE = 1.0   # пауза между ними

# Повторного PATCH здесь намеренно НЕТ. Запись не теряется — она отстаёт;
# а повтор в этом месте переписал бы встречный захват и сломал правило
# «победитель ровно один» (см. claim_task): затёртая метка обязана остаться
# затёртой, иначе оба агента решат, что задача их.


def set_task_tags(task_id, add=(), drop=(), soft=False):
    """Переписать теги задачи ОДНИМ PATCH и подтвердить перечитыванием.

    True — записали и подтвердили, False — писать было нечего.
    Не подтвердилось за отведённые перечитывания: `die`, а при `soft=True` —
    None. Докладывать об успехе по коду 200 этому API нельзя (AGENTS.md §4).
    """
    drop, add = set(drop), [t for t in add]
    task = request("GET", f"/task/{task_id}")
    tags = list(task.get("tags") or [])
    target = [t for t in tags if t not in drop]
    for t in add:
        if t not in target:
            target.append(t)
    if target == tags:
        return False

    # Перечитать НЕПОСРЕДСТВЕННО перед записью и подмешать чужие метки,
    # появившиеся после первого чтения. Список тегов правится чтением-записью,
    # compare-and-swap этот API не умеет: между GET и PATCH другой агент успевает
    # добавить свою метку, и запись старым списком её стирает. Так и пропали
    # 16 меток из 23 при параллельной работе — молча, потому что проверка ниже
    # смотрела только на СВОИ теги (`want <= actual`) и чужую потерю не видела.
    latest = list(request("GET", f"/task/{task_id}").get("tags") or [])
    for t in latest:
        if t not in target and t not in drop:
            target.append(t)
    keep = {t for t in latest if t not in drop}
    request("PATCH", f"/task/{task_id}", body={"tags": target})

    want = set(add)
    for attempt in range(1, TAG_SETTLE_TRIES + 1):
        actual = set(request("GET", f"/task/{task_id}").get("tags") or [])
        lost = keep - actual
        if lost and attempt == TAG_SETTLE_TRIES:
            die(f"{task_id}: запись тегов потеряла чужие метки {sorted(lost)}.\n"
                "  Скорее всего их добавил другой агент между чтением и записью, и "
                "это потеря следа «кто взял задачу».\n"
                "  Но отсюда это неотличимо от отставшей очереди трекера: повтори "
                "команду — метки вернулись значит очередь, нет значит потеря.")
        if want <= actual and not (drop & actual) and not lost:
            return True
        if attempt < TAG_SETTLE_TRIES:
            time.sleep(TAG_SETTLE_PAUSE)
    if soft:
        return None
    die(f"{task_id}: правка тегов не применилась за {TAG_SETTLE_TRIES} "
        f"перечитываний ({TAG_SETTLE_PAUSE * (TAG_SETTLE_TRIES - 1):.0f} с) — "
        f"у задачи теги {sorted(actual)}, ожидались {sorted(set(target))}.\n"
        "  Причин две, и отсюда они неразличимы: очередь синхронизации трекера "
        "ещё не применила запись, либо сервер принял её и не применил.\n"
        "  Различает повтор: та же команда прошла — была очередь; упала снова — "
        "смотри задачу в трекере.")


def drop_task_tag(task_id, tag_id):
    """Снять тег, не тронув остальные, и убедиться, что он снят."""
    return set_task_tags(task_id, drop=[tag_id])


def add_task_tag(task_id, tag_id):
    """Добавить тег, не затирая уже висящие, и убедиться, что он применился."""
    return set_task_tags(task_id, add=[tag_id])


def plan_column_orders(mapping, statuses, to_create):
    """Раскладка `kanbanOrder` пяти ролей: куда поставить новые колонки и кого
    подвинуть, чтобы роли шли todo → wip → review → done → blocked.

    Возвращает `(orders, moves)`: `orders` — {роль: kanbanOrder} для ролей из
    `to_create`, `moves` — [(id колонки, новый kanbanOrder)] для уже живущих
    колонок, которым иначе не хватило бы места справа. Функция чистая: никуда
    не ходит, применяет результат вызывающий.

    ⚠️ Середины между соседями может не быть. `kanbanOrder` — **целое** поле:
    дробное значение API принимает с `200` и даже возвращает его в ответе на
    PATCH, но при перечитывании оно усечено (замер: 7,5 → 7; 7,4 → 7). Поэтому
    «поставить посередине» работает только там, где между соседями есть целое
    число, а у свежего проекта системные колонки идут 1 / 2 / 3 — между «В
    работе» (2) и «Готово» (3) места нет вовсе, и прежняя формула
    `(wip + done) // 2` давала ровно порядок «В работе»: колонка «На проверке»
    вставала ПЕРЕД ней.

    Значит, единственный способ — раздвигать соседей, а не искать несуществующую
    середину. Двигать их можно: PATCH `kanbanOrder` применяется и к СИСТЕМНЫМ
    колонкам (замер на живом проекте: «В работе» 2 → 50000, перечитано фактом).

    Колонки вне пяти ролей (чужие, заведённые человеком) не трогаются и в
    раскладке не участвуют: скилл отвечает за порядок своих ролей, а не за всю
    доску.
    """
    live = {s["id"]: (s.get("kanbanOrder") or 0) for s in statuses}
    # слот роли: живая колонка с её порядком, создаваемая колонка (None) — либо
    # роли в раскладке нет вовсе (её колонка не живёт и не создаётся сейчас:
    # в такую дырку ставить нечего, и место под неё не резервируется).
    slots = []
    for role in COLUMN_ORDER:
        cid = mapping.get(role)
        if cid is not None and role not in to_create and cid in live:
            slots.append((role, cid, live[cid]))
        elif role in to_create:
            slots.append((role, None, None))

    orders, moves = {}, []
    prev = None  # порядок предыдущей роли — уже с учётом сделанных сдвигов
    for i, (role, cid, order) in enumerate(slots):
        if cid is None:
            if prev is None:
                # соседей слева нет вовсе (ни одной живой роли) — фиксированная подсказка
                value = COLUMN_ORDER_HINT.get(role, 0)
            else:
                nxt = next((o for _, c, o in slots[i + 1:] if c is not None), None)
                if nxt is not None and nxt - prev >= 2:
                    value = (prev + nxt) // 2     # место есть — встаём посередине
                else:
                    value = prev + COLUMN_ORDER_GAP   # места нет — раздвигаем правых
            orders[role] = value
            prev = value
        elif prev is not None and order <= prev:
            value = prev + COLUMN_ORDER_GAP
            moves.append((cid, value))
            prev = value
        else:
            prev = order
    return orders, moves


def column_order_problems(mapping, statuses):
    """Чем доска не соответствует контракту: роли строго по возрастанию порядка.

    Проверка факта, а не кода ответа (AGENTS.md §4): и POST, и PATCH на этом API
    отвечают `200` с тем телом, что им дали, поэтому судить о порядке можно
    только по перечитанному состоянию.
    """
    live = {s["id"]: s for s in statuses if not s.get("removed")}
    problems, prev = [], None
    for role in COLUMN_ORDER:
        cid = mapping.get(role)
        col = live.get(cid)
        if not col:
            continue
        order = col.get("kanbanOrder") or 0
        if prev is not None and order <= prev[1]:
            problems.append(
                f"роль {role} «{col.get('name')}» стоит {order}, "
                f"а {prev[0]} — {prev[1]}: {'то же место' if order == prev[1] else 'левее'}")
        prev = (role, max(order, prev[1]) if prev else order)
    return problems


def system_status_id(project_id, role):
    suffix = SYSTEM_SUFFIX.get(role)
    return f"KS-{project_id}{suffix}" if suffix else None


# --------------------------------------------------------------------------- токен


TOKEN_FILE = "~/.claude/.singularity-token"

# Четыре исхода чтения Keychain. Три последних раньше сливались в один диагноз
# «Токен не найден» — и человек шёл пересоздавать токен вместо того, чтобы дать
# среде доступ.
KC_OK = "ok"                    # запись прочитана
KC_ABSENT = "absent"            # Keychain отвечает, записи в нём нет
KC_DENIED = "denied"            # до Keychain не достучались: sandbox, замок, отказ
KC_NO_SECURITY = "no-security"  # утилиты `security` нет вовсе — не macOS

# ⚠️ Замерено, а не взято из документации (числа — в JOURNAL.md).
# Под sandbox (`sandbox-exec` с `deny mach-lookup com.apple.SecurityServer` —
# ровно то, что делает Codex) `security find-generic-password` отвечает ТЕМ ЖЕ
# кодом возврата 44 и ТОЙ ЖЕ строкой «could not be found in the keychain», что и
# при реально отсутствующей записи. Различает случаи только ЛИШНЯЯ строка перед
# ней — «SecKeychainSearchCreateFromAttributes: One or more parameters passed to
# a function were not valid»: поиск не смог даже начаться.
# Поэтому решение принимается по составу stderr, а не по коду возврата: гейт на
# коде возврата здесь в принципе не умеет покраснеть.
KC_NOT_FOUND_MARK = "could not be found in the keychain"


def classify_keychain(returncode, stdout, stderr):
    """«Записи нет» против «Keychain недоступен» — по составу stderr.

    Чистая функция: сама никуда не ходит, поэтому и проверяется без Keychain.
    """
    if returncode == 0 and (stdout or "").strip():
        return KC_OK
    errs = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    # «Записи нет» — это РОВНО строки про ненайденный элемент и ничего кроме.
    # Любая другая строка означает, что поиск не состоялся.
    if [ln for ln in errs if KC_NOT_FOUND_MARK not in ln]:
        return KC_DENIED
    if errs:
        return KC_ABSENT
    # Ошибка без единого слова на stderr — например, процесс убит песочницей.
    # Это не «записи нет»: об отсутствии записи `security` всегда говорит вслух.
    return KC_ABSENT if returncode == 0 else KC_DENIED


def read_keychain_token():
    """(токен|None, статус). Наружу токен отдаётся только вызывающему get_token."""
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", "singularity-app",
             "-a", "rest-token", "-w"],
            capture_output=True, text=True, timeout=10,
        )
    except FileNotFoundError:
        return None, KC_NO_SECURITY
    except (OSError, subprocess.SubprocessError):
        # Сюда же таймаут: залоченный Keychain ждёт диалога разблокировки,
        # которого в неинтерактивной среде никто не увидит (проверено — висит).
        return None, KC_DENIED
    status = classify_keychain(out.returncode, out.stdout, out.stderr)
    return (out.stdout.strip() if status == KC_OK else None), status


# Короткая строка — для doctor, развёрнутая — для отказа. Ни та ни другая не
# печатает сам токен и не предлагает «положить токен в переменную»: подсказка,
# уводящая секрет в окружение и историю шелла, — не безопасное действие.
KC_DIAGNOSIS = {
    KC_ABSENT: (
        "записи в Keychain нет",
        "Создай токен на https://me.singularity-app.com (раздел API) и положи:\n"
        "  security add-generic-password -s singularity-app -a rest-token -w\n"
        "Значение у -w опущено намеренно: токен спросят скрытым вводом, и он не\n"
        "попадёт в историю шелла.",
    ),
    KC_DENIED: (
        "Keychain не отвечает — доступ закрыт средой, а не запись отсутствует",
        "Это типичная картина в sandbox (Codex, sandbox-exec): песочница закрывает\n"
        "доступ к com.apple.SecurityServer, и `security` отвечает тем же кодом 44,\n"
        "что и при отсутствующей записи. Запись при этом, скорее всего, на месте —\n"
        "НЕ пересоздавай токен, он не виноват.\n"
        "Что сделать:\n"
        "  1. Проверь среду: `security list-keychains`. Список keychain'ов —\n"
        "     доступ есть, дело в записи; ошибка SecKeychainCopySearchList —\n"
        "     доступа нет, дело в среде.\n"
        "  2. Дай среде доступ к Keychain (запуск без sandbox либо с разрешением\n"
        "     на securityd) или выполни команду вне ограниченной среды.\n"
        "  3. Если Keychain просто заперт — разблокируй его:\n"
        "     `security unlock-keychain` (пароль спросят скрытым вводом).",
    ),
    KC_NO_SECURITY: (
        "утилиты `security` в системе нет — Keychain здесь недоступен в принципе",
        "Похоже, это не macOS. Положи токен в файл " + TOKEN_FILE + " с правами 600\n"
        "(`chmod 600`) — скилл читает его следом за Keychain.",
    ),
}


def token_problem(status):
    """Текст отказа: заголовок по факту, а не общее «Токен не найден»."""
    short, advice = KC_DIAGNOSIS.get(status, KC_DIAGNOSIS[KC_ABSENT])
    return f"Токен не прочитан: {short}.\n{advice}"


def token_source():
    """Откуда берётся токен — БЕЗ самого токена. (источник|None, статус Keychain)."""
    if os.environ.get("SINGULARITY_TOKEN"):
        return "переменная окружения SINGULARITY_TOKEN", None
    tok, status = read_keychain_token()
    if tok:
        return "macOS Keychain (singularity-app / rest-token)", status
    if os.path.exists(os.path.expanduser(TOKEN_FILE)):
        return f"файл {TOKEN_FILE}", status
    return None, status


def get_token():
    tok = os.environ.get("SINGULARITY_TOKEN")
    if tok:
        return tok.strip()
    tok, status = read_keychain_token()
    if tok:
        return tok
    path = os.path.expanduser(TOKEN_FILE)
    if os.path.exists(path):
        with open(path) as f:
            return f.read().strip()
    die(token_problem(status))


# --------------------------------------------------------------------------- HTTP


def die(msg, code=1):
    print(msg, file=sys.stderr)
    sys.exit(code)


# --------------------------------------------------------------------- счётчики лимита
#
# Сервер называет остаток лимита САМ — но только в успешном ответе. На каждом `200`
# лежат шесть заголовков: `X-RateLimit-{Limit,Remaining,Reset}-short` (100 запросов,
# окно 60 с) и то же с `-long` (1000 запросов, окно 3600 с). `Reset` — СКОЛЬКО СЕКУНД
# осталось до сброса окна, и он тикает: замер 19.09 — 17 с, через 6 секунд 11 с.
# На самом `429` заголовков нет вовсе, поэтому учёт строится по успехам ДО отказа.
#
# Счётчик свой у каждой пары (МЕТОД, шаблон маршрута) — это замерено, а не выведено
# из документации, которой нет (числа — в references/api.md).
RATE_RESERVE = 2       # запросов бакета, которые не тратим: остаток — оценка, а не истина
RATE_WAIT_CAP = 65     # секунды: потолок ОДНОЙ упреждающей паузы (минутное окно + запас)
# `Reset` приходит ЦЕЛЫМИ секундами, то есть уже округлён — и, судя по наблюдаемым
# значениям, вниз. Проснуться на долю секунды раньше сброса значит получить ровно
# тот `429`, которого пауза и должна была избежать, поэтому к паузе добавляется
# запас чуть больше секунды. Цена ошибки несимметрична: лишняя секунда сна дешевле
# отказа команды.
RATE_WAIT_PAD = 1.5

# Сегмент пути, который на самом деле идентификатор: `T-<uuid>`, `KS-P-<uuid>-TODO`,
# числовой id. Короткий буквенный префикс до дефиса отличает их от имён ручек
# (`kanban-status`, `checklist-item` — префикс длиннее пяти букв).
_ID_SEGMENT = re.compile(r"^\d+$|^[A-Za-z]{1,5}-[0-9A-Za-z-]{8,}$")

# Что известно про каждый бакет, по последнему ответу сервера. Состояние живёт в
# ПРОЦЕССЕ и умирает вместе с командой — см. rate_pause про то, почему этого хватает
# и почему числа всё равно остаются оценкой.
_RATE = {}
_RATE_WARNED = set()


def rate_bucket(method, path):
    """Ключ счётчика: метод + шаблон маршрута, без query.

    Две РАЗНЫЕ задачи по id идут одним счётчиком (замер: 92 → 91 → 90 подряд),
    `GET /task` — другой (в ту же секунду 98), `POST /task` — третий (99 при
    минутном окне, только что открытом). Поэтому id из пути вычищается, а метод
    в ключ входит.

    Идентификатором считается сегмент вида `T-<uuid>` — короткий префикс и
    длинный хвост; выдуманный короткий `T-1` под правило не подходит, живые id
    трекера подходят все. Ошибки тут несимметричны, и опасная — именно эта:
    НЕ распознанный id дробит один серверный счётчик на много клиентских, каждый
    выглядит почти полным, и упреждение не сработает вовсе. Обратная ошибка
    (принять имя ручки за id) всего лишь склеит разные счётчики в один — оценка
    станет пессимистичнее. Поэтому форма ключа закреплена проверкой
    (`tests/test_limits.py`), а не «и так видно».
    """
    parts = ["{id}" if _ID_SEGMENT.match(seg) else seg for seg in path.split("/")]
    return f"{method} {'/'.join(parts)}"


def rate_note(bucket, headers):
    """Запомнить, что сервер сказал про остаток. Нет заголовков — состояние не трогаем.

    Отсутствие заголовков — это не «лимита нет», а «в этом ответе про него не
    сказано»: ровно так выглядит `429`. Затирать им прежнее знание нельзя.
    """
    if not headers:
        return None
    seen = {}
    for window in ("short", "long"):
        try:
            limit = int(headers.get(f"X-RateLimit-Limit-{window}"))
            left = int(headers.get(f"X-RateLimit-Remaining-{window}"))
            reset = float(headers.get(f"X-RateLimit-Reset-{window}"))
        except (TypeError, ValueError):
            continue
        seen[window] = {"limit": limit, "left": left, "reset_at": time.time() + reset}
    if not seen:
        return None
    _RATE.setdefault(bucket, {}).update(seen)
    return _RATE[bucket]


def rate_spend(bucket):
    """Свой запрос списать СРАЗУ, не дожидаясь ответа.

    Ответ может не принести заголовков (`429`, обрыв сети) — и тогда без этого
    списания остаток остался бы прежним, то есть скилл считал бы, что запас цел,
    ровно в тот момент, когда он кончился.
    """
    st = _RATE.get(bucket)
    if not st:
        return
    now = time.time()
    for window, data in st.items():
        if now < data["reset_at"]:
            data["left"] = max(0, data["left"] - 1)


def rate_known(bucket, window, now=None):
    """Остаток бакета в окне или None, если окно уже сброшено (знание протухло)."""
    data = (_RATE.get(bucket) or {}).get(window)
    if not data:
        return None
    if (time.time() if now is None else now) >= data["reset_at"]:
        return None
    return data


def rate_pause(bucket, sleep=None, out=None):
    """Притормозить ПЕРЕД запросом, если минутное окно ручки на исходе.

    Цель — не доводить до `429`, а не лучше из него выходить: в самом отказе
    сервер не говорит ничего, ждать там по-прежнему приходится вслепую
    (THROTTLE_RETRIES, Accepted — см. references/api.md).

    Три честных ограничения, которые здесь не замаскированы:

    * **Остаток — оценка, а не истина.** Известен он по СВОЕМУ последнему ответу
      этой ручки, а счётчик общий на токен: параллельные сессии (их тут бывает
      несколько) тратят тот же лимит и в наших числах не видны. Поэтому
      напечатанный остаток — потолок: на сервере его не больше, а может быть и
      меньше. Отсюда `RATE_RESERVE`: тормозим, не досчитав до нуля.
    * **Состояние живёт в процессе.** Одна команда агента — один процесс, и
      знание с ней умирает; помогает это там, где запросы идут очередью внутри
      одной команды (выборка страницами, живой набор тестов ~300 запросов).
      Разделяемого файла намеренно нет: он добавил бы гонку между сессиями и
      протухание, а оценкой остался бы всё равно.
    * **Часовое окно пережидать нельзя.** До его сброса бывает 50 минут; спать
      столько бессмысленно, поэтому про него только предупреждение.

    Выключается на запуск: `SINGULARITY_NO_RATE_WAIT=1` (нужен, чтобы замерить
    поведение БЕЗ упреждения — контрольный красный прогон).
    """
    out = out or sys.stderr
    if os.environ.get("SINGULARITY_NO_RATE_WAIT"):
        return 0.0
    now = time.time()
    long_left = rate_known(bucket, "long", now)
    if long_left and long_left["left"] <= RATE_RESERVE and bucket not in _RATE_WARNED:
        _RATE_WARNED.add(bucket)
        print(f"⚠ {bucket}: часовой счётчик почти исчерпан ({long_left['left']} из "
              f"{long_left['limit']}), сброс через {(long_left['reset_at'] - now) / 60:.0f} мин. "
              "Столько не жду — дальше возможен 429.", file=out)
    short = rate_known(bucket, "short", now)
    if not short or short["left"] > RATE_RESERVE:
        return 0.0
    wait = min(short["reset_at"] - now + RATE_WAIT_PAD, RATE_WAIT_CAP)
    if wait <= 0:
        return 0.0
    print(f"⏳ {bucket}: осталось {short['left']} из {short['limit']} в минутном окне — "
          f"жду {wait:.1f} с до сброса, чтобы не упереться в 429.", file=out)
    # `time.sleep` берётся в момент вызова, а не в сигнатуре: значение по умолчанию
    # связалось бы при импорте, и подменённые в проверках часы (tests/test_limits.py)
    # молча не работали бы — проверка спала бы по-настоящему либо врала.
    (sleep or time.sleep)(wait)
    # После сна прежние числа — прошлое окно. Новые принесёт первый же ответ;
    # до него остаток считается неизвестным, а не «полным».
    (_RATE.get(bucket) or {}).pop("short", None)
    return wait


def rate_report():
    """Остаток по ручкам, которые трогал ЭТОТ запуск: [(бакет, строка), …]."""
    lines, now = [], time.time()
    for bucket in sorted(_RATE):
        parts = []
        for window, human in (("short", "минута"), ("long", "час")):
            data = rate_known(bucket, window, now)
            if not data:
                parts.append(f"{human} — окно сброшено")
                continue
            left_s = data["reset_at"] - now
            when = f"{left_s:.0f} с" if left_s < 120 else f"{left_s / 60:.0f} мин"
            parts.append(f"{human} {data['left']}/{data['limit']} (сброс через {when})")
        lines.append((bucket, "   ".join(parts)))
    return lines


# --------------------------------------------------------------------- межпроцессный 429-лок
#
# Очередь внутри ОДНОЙ команды упреждает (rate_pause), но счётчик общий на
# ТОКЕН: параллельные сессии тратят его же и в цифрах процесса не видны.
# Замер 16.11 21:01–22:15Z: ~56 бессмысленных 429-хитов от одних лишь двух
# суб-сессий подпитывали штрафное окно, росвшее 42 мин — 7 ч (T-d158f17a).
# Лок делает окно видимым ВСЕМ процессам токена: любой 429 (любая ручка)
# пишет файл, следующий процесс отказывается ДО запроса — без 4×9 с и без
# новых хитов, которые окно продлевают.
#
# Форма файла: {"first_ts": …, "until_ts": …}. Первое окно 15 мин (минимум
# из наблюдаемых), каждый 429 ПОСЛЕ истечения — удвоение (15→30→60), кап 3 ч:
# наблюдаемый максимум 7 ч, и кап держит человека в контуре — дольше ждать
# слепым нельзя. Jitter ±10% при записи: параллельные процессы, проснувшиеся
# одновременно, не должны будить друг друга одним и тем же дедлайном.
#
# В момент истечения — ОДИН пробой на ручку: 200 → снять лок (эпизод окончен,
# следующий начнётся с 15, а не с удвоенного), 429 → удвоить и отказ. Лок
# консервативный намеренно: 200 на одной паре не доказывает восстановление
# другой, но пропускать окно и подливать в штраф — дороже лишней 15-минутной
# паузы.
LOCK_429_DIR = os.path.expanduser("~/.config/singularity-tasks")
LOCK_429_FILE = os.path.join(LOCK_429_DIR, "429-lock.json")
LOCK_429_FIRST = 15 * 60        # первое окно, сек
LOCK_429_MAX = 3 * 3600         # кап удвоения, сек
LOCK_429_JITTER = 0.10          # ±10% при записи
LOCK_429_CODE = 75              # свой код: «окно, повторять нельзя» — не ошибка для расследования

# Строка, по которой run.py (preflight и env_refusals) отличает лок от HTTP 429:
# первое слово отказа. Не переименовывать — набор краснеет, а не перестанет молчать.
LOCK_429_MARK = "429-окно"


def lock429_read():
    """Содержимое лока или None. Битый файл — None (fail-open): сломанный лок
    не должен блокировать всё навсегда, а без лока работает старый путь."""
    try:
        with open(LOCK_429_FILE) as f:
            data = json.load(f)
        return data if (float(data["first_ts"]), float(data["until_ts"])) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def lock429_write(first_ts, until_ts):
    """Атомарная запись: tmp + rename, чтобы соседний процесс не прочёл полфайла."""
    try:
        os.makedirs(LOCK_429_DIR, exist_ok=True)
        tmp = f"{LOCK_429_FILE}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump({"first_ts": first_ts, "until_ts": until_ts}, f)
        os.replace(tmp, LOCK_429_FILE)
    except OSError:
        pass  # лок — оптимизация отказа, не критичный путь


def lock429_clear():
    try:
        os.remove(LOCK_429_FILE)
    except OSError:
        pass


def lock429_refuse(until_ts):
    now = time.time()
    mins = max(1, int(round((until_ts - now) / 60)))
    when = time.strftime("%H:%M", time.localtime(until_ts))
    die(f"{LOCK_429_MARK} (межпроцессный лок): сервер не отвечает до {when} "
        f"({mins} мин); повторять нельзя — каждый 429 продлевает штрафное окно.\n"
        f"  осознанно обойти (замеры): SINGULARITY_NO_429_LOCK=1",
        code=LOCK_429_CODE)


def lock429_mark():
    """Получен 429: отметить окно. Возвращает новый until_ts (None — лок выключен).

    Живой лок не трогает: окно уже открыто, и 429 внутри него его не продлевает
    (продлевает только 429 ПОСЛЕ истечения — это и есть удвоение). Длительность
    берётся из истёкшего окна: 15→30→60, кап 3 ч, jitter ±10%.
    """
    if os.environ.get("SINGULARITY_NO_429_LOCK"):
        return None
    now = time.time()
    old = lock429_read()
    if old and now < old["until_ts"]:
        return old["until_ts"]
    duration = LOCK_429_FIRST
    if old:
        duration = min((old["until_ts"] - old["first_ts"]) * 2.0, LOCK_429_MAX)
    duration *= 1.0 + random.uniform(-LOCK_429_JITTER, LOCK_429_JITTER)
    lock429_write(now, now + duration)
    return now + duration


def lock429_guard():
    """Перед ПЕРВОЙ попыткой: живой лок — отказ без единого запроса.

    Возвращает True, если запрос, который пойдёт, — пробой истёкшего окна
    (200 снимет лок, 429 удвоит). Лок выключен или файла нет — False.
    """
    if os.environ.get("SINGULARITY_NO_429_LOCK"):
        return False
    lock = lock429_read()
    if not lock:
        return False
    if time.time() < lock["until_ts"]:
        lock429_refuse(lock["until_ts"])
    return True


# В standalone-сборках Python (uv / python-build-standalone) на macOS OpenSSL по умолчанию
# читает /private/etc/ssl/cert.pem (~123 CA), где отсутствуют новые корневые сертификаты
# вроде GlobalSign Root R46, которым подписан api.singularity-app.com. При отсутствии явного
# SSL_CERT_FILE / SSL_CERT_DIR догружаем актуальный CA-бандл поверх системного, не ослабляя
# проверку сертификатов (CERT_REQUIRED + check_hostname).
EXTRA_CA_BUNDLES = (
    "/opt/homebrew/etc/ca-certificates/cert.pem",
    "/usr/local/etc/ca-certificates/cert.pem",
    "/opt/local/share/curl/curl-ca-bundle.crt",
)
_SSL_CTX_CACHE = {}


def build_ssl_context(env=None, ca_bundles=EXTRA_CA_BUNDLES):
    """SSLContext с полной проверкой TLS; на macOS догружает актуальный CA-бандл, если не задан env."""
    env = os.environ if env is None else env
    cert_file = env.get("SSL_CERT_FILE")
    cert_dir = env.get("SSL_CERT_DIR")
    if cert_file or cert_dir:
        # Явный выбор среды (прокси, sandbox, тест) не перебиваем и не смешиваем с другими бандлами.
        return ssl.create_default_context(
            cafile=cert_file or None,
            capath=cert_dir or None,
        )
    key = (sys.platform, tuple(ca_bundles))
    cached = _SSL_CTX_CACHE.get(key)
    if cached is not None:
        return cached
    ctx = ssl.create_default_context()
    if sys.platform == "darwin":
        loaded = False
        for bundle in ca_bundles:
            if os.path.isfile(bundle):
                ctx.load_verify_locations(cafile=bundle)
                loaded = True
                break
        if not loaded:
            try:
                import certifi
            except ImportError:
                pass
            else:
                where = certifi.where()
                if where and os.path.isfile(where):
                    ctx.load_verify_locations(cafile=where)
    _SSL_CTX_CACHE[key] = ctx
    return ctx


def request(method, path, query=None, body=None, soft=False):
    """soft=True — вернуть None вместо выхода при HTTP-ошибке."""
    url = API + path
    if query:
        clean = {k: v for k, v in query.items() if v is not None}
        if clean:
            url += "?" + urllib.parse.urlencode(clean)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + get_token())
    if data:
        req.add_header("Content-Type", "application/json")

    def retry_after(headers):
        """Retry-After: число секунд ИЛИ HTTP-дата. Нет/мусор -> None."""
        raw = headers.get("Retry-After") if headers else None
        if not raw:
            return None
        raw = raw.strip()
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
        stamp = email.utils.parsedate_tz(raw)
        if not stamp:
            return None
        # mktime_tz даёт UTC-эпоху, time.time() — тоже: часовой пояс уже учтён
        return max(0.0, email.utils.mktime_tz(stamp) - time.time())

    # Повторяем только то, что безопасно повторить. GET идемпотентен по определению;
    # POST/PATCH — нет (повтор `POST /task` создаст второй объект), поэтому сетевой
    # обрыв и 5xx на них отдаём вызывающему, который перечитывает состояние сам.
    # Наблюдали, как цепочка из восьми `add` порвалась на `POST /kanban-task-status:
    # timed out` и оставила задачу без колонки — тайм-ауты здесь штатный режим.
    idempotent = method == "GET"
    net_attempts = NET_RETRIES if idempotent else 1
    bucket = rate_bucket(method, path)
    attempt, waited = 0, 0.0
    post_expiry_probe = False
    while True:
        attempt += 1
        # Упреждающая пауза идёт ДО отправки и только когда счётчик этой ручки на
        # исходе: на ровном месте она не срабатывает — обычная команда тратит
        # единицы запросов на бакет, а порог стоит в двух от сотни.
        #
        # Только на ПЕРВОЙ попытке и мимо RETRY_WAIT_BUDGET — это два разных
        # механизма, и смешивать их нельзя. После `429` сервер не сообщает ничего
        # (заголовков в отказе нет), остаток мы к тому моменту только списываем
        # вслепую — и пауза на каждой из четырёх попыток превратила бы один запрос
        # в четыре минуты сна вместо внятного отказа за 9 с.
        if attempt == 1:
            # Лок проверяется ПЕРВЫМ: на живом окне и спать, и слать запрос —
            # подливать в штраф. Пробой истёкшего окна — это сам запрос.
            post_expiry_probe = lock429_guard()
            rate_pause(bucket)
        rate_spend(bucket)
        try:
            with urllib.request.urlopen(
                req, timeout=NET_TIMEOUT, context=build_ssl_context()
            ) as resp:
                # 200 на пробое истёкшего окна: эпизод окончен — следующий
                # начнётся с 15 мин, а не с удвоенного.
                if post_expiry_probe:
                    lock429_clear()
                    post_expiry_probe = False
                rate_note(bucket, resp.headers)
                raw = resp.read().decode()
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            # На 429 заголовков нет — rate_note такой ответ не учитывает и прежнее
            # знание не затирает; на прочих ошибках они бывают и годятся.
            rate_note(bucket, e.headers)
            detail = e.read().decode(errors="replace")[:500]
            if e.code == HTTP_THROTTLED:
                # 429 — сервер ОТКАЗАЛСЯ обслужить запрос, то есть не выполнил его.
                # Это единственный класс отказа, где повтор безопасен для любого
                # метода: второго объекта он создать не мог.
                #
                # Межпроцессный лок включён — окно ДОКАЗАНО открытым, и каждый
                # дальнейший хит подливает в штраф (замер 16.11: ~56 хитов от двух
                # суб-сессий, окно росло до 7 ч): отказываем сразу с новым дедлайном,
                # THROTTLE_RETRIES на 429 не вступают. Старый путь с повторами —
                # только под SINGULARITY_NO_429_LOCK=1 (замеры), где mark() — no-op.
                until = lock429_mark()
                if until is not None:
                    lock429_refuse(until)
                # Сколько ждать — говорит сервер (Retry-After), а не мы;
                # своя пауза только если он молчит.
                limit, pause = THROTTLE_RETRIES, retry_after(e.headers)
                if pause is None:
                    pause = NET_BACKOFF * attempt
            elif e.code in HTTP_RETRY_5XX and idempotent:
                # 5xx — запрос мог быть выполнен до сбоя, поэтому повтор только GET
                limit, pause = NET_RETRIES, NET_BACKOFF * attempt
            else:
                limit, pause = 1, 0.0
            budget_left = RETRY_WAIT_BUDGET - waited
            if attempt < limit and budget_left > 0:
                # потолки — чтобы команда не висела: сервер может попросить
                # Retry-After: 3600, и столько ждать бессмысленно
                pause = min(pause, RETRY_AFTER_CAP, budget_left)
                time.sleep(pause)
                waited += pause
                continue
            if soft:
                # Открытый HTTPError (file-like) без close даёт GC
                # ResourceWarning на каждый soft-404 — шум в выводе live-прогонов.
                e.close()
                return None
            if e.code == 401:
                die("401 Unauthorized: токен недействителен или ему не хватает прав.")
            spent = (f" (попыток: {attempt}, ждали {waited:.1f} с)"
                     if attempt > 1 else "")
            # 5xx у не-GET: запрос мог примениться на сервере до сбоя. Голый отказ
            # толкает агента повторить команду, а повторный POST /task — это дубль,
            # поэтому сообщение велит сначала перечитать состояние. 429 — наоборот:
            # сервер отказался ОБСЛУЖИТЬ запрос (не выполнял его), повтор безопасен
            # без перечитывания, а вместо него отказ обязан сказать, какой счётчик
            # выгорел и что при этом работает (инцидент 17.11: шесть board красные
            # на GET /kanban-task-status, голый отказ стоил ps-разбора).
            hint = ""
            if e.code == HTTP_THROTTLED:
                hint = ("\n  429: счётчик — на пару (метод, маршрут), но он общий "
                        "на токен (все процессы/сессии на нём): 100/мин, 1000/час. "
                        "У других пар свой бюджет: show (GET /task, выборка по "
                        "проекту), doctor — бери ту, что не названа строкой выше. "
                        "Отказ до выполнения — повтор после окна, перечитывать "
                        "состояние не нужно.")
            elif not idempotent and e.code in HTTP_RETRY_5XX:
                hint = ("\n  5xx: изменение могло примениться. Перед повтором "
                        "перечитай состояние (board/show). Слепой повтор запрещён.")
            die(f"{method} {path} -> HTTP {e.code}{spent}: {detail}{hint}")
        except (urllib.error.URLError, TimeoutError,
                http.client.HTTPException) as e:
            # URLError покрывает только установку соединения и отправку запроса:
            # urlopen заворачивает в неё OSError из h.request(). Всё, что случилось
            # ПОСЛЕ отправки, прилетает как есть, мимо неё: сервер принял соединение
            # и молчит — read-timeout из getresponse()/read() голым TimeoutError
            # (с 3.10 socket.timeout — его псевдоним); оборвал ответ — RemoteDisconnected
            # или IncompleteRead из http.client. Для вызывающего это тот же сетевой
            # сбой, что и обрыв, и вести себя должен так же — иначе пользователь
            # получает traceback вместо сообщения.
            #
            # Шире брать нельзя. OSError — общий предок URLError, HTTPError, TimeoutError
            # и всего несетевого разом: except OSError проглотил бы и то, что обязано
            # падать. HTTPException же из другой иерархии и HTTPError ему не родня,
            # так что HTTP-ответы по-прежнему разбирает ветка выше.
            reason = getattr(e, "reason", e)     # .reason есть только у URLError
            if not isinstance(reason, ssl.SSLCertVerificationError) and attempt < net_attempts:
                pause = NET_BACKOFF * attempt
                time.sleep(pause)
                waited += pause
                continue
            if soft:
                return None
            msg = (f"Сеть недоступна для {method} {path}: {reason}"
                   + (f" (попыток: {attempt})" if attempt > 1 else ""))
            if isinstance(reason, ssl.SSLCertVerificationError):
                msg += ("\n  TLS-проверка не прошла: проверь CA-бандл "
                        "(brew install ca-certificates), переменную SSL_CERT_FILE "
                        "или запуск через /usr/bin/python3.")
            die(msg)


PAGE_SIZE = 200          # окно одного запроса
PAGE_HARD_CAP = 50000    # предохранитель: сервер, игнорирующий offset, не должен крутить вечно


# Недоборы выборки за этот процесс: (путь, обещано, собрано). Строка в stderr
# годится человеку, но команде, сводящей несколько выборок в одну таблицу
# (`ready`), нужно ЗНАТЬ, какая строка таблицы построена на неполных данных, —
# иначе недобор по одному проекту молча превращается в «готовых задач нет».
UNDERFILLED = []


def paged(path, key, query=None, limit=None, page=PAGE_SIZE):
    """Собрать ВСЕ страницы списка.

    `limit=None` — без потолка: выборка идёт до пустой страницы. Прежний
    потолок в 1000 по умолчанию молча резал хвост — на проекте в 1150 задач
    board показывал «1000», и отличить это от правды было невозможно.
    `limit` остался для тех, кому хватает первой страницы (doctor).

    Два правила, за которые заплачено замером на живом API:

    * **offset шагает по ЗАПРОШЕННОМУ окну, а не по числу отданных строк.**
      Сервер при выборке задач post-фильтрует уже отобранные строки (см.
      references/api.md), и `count` выходит меньше `maxCount`. Шаг по
      `len(batch)` тогда сдвигает окно внахлёст: строки повторяются, хвост
      не доезжает.
    * **Выход — по пустой странице, а не по `offset >= total`.** `total`
      считается сервером до post-фильтра, поэтому как условие остановки он
      ненадёжен; здесь он нужен только чтобы заметить недобор. Цена честности —
      один лишний запрос на вызов.
    """
    items, seen, offset, total = [], set(), 0, None
    q = dict(query or {})
    while True:
        want = page if limit is None else min(page, limit - len(items))
        if want <= 0:
            break
        q.update({"maxCount": want, "offset": offset, "paginationData": "true"})
        resp = request("GET", path, query=q)
        batch = resp.get(key) or []
        pg = resp.get("pagination") or {}
        if pg.get("total") is not None:
            total = pg["total"]
        fresh = 0
        for it in batch:
            ident = it.get("id") if isinstance(it, dict) else None
            if ident is not None:
                if ident in seen:
                    continue           # окна могут перекрыться — дубли не копим
                seen.add(ident)
            items.append(it)
            fresh += 1
        if not batch:
            break
        if fresh == 0:
            # страница непустая, но вся из уже виденного: окно стоит на месте.
            # Считать предохранителем число СОБРАННЫХ объектов тут нельзя — при
            # дедупликации оно перестаёт расти, и цикл становится вечным.
            die(f"GET {path}: сервер вернул страницу целиком из уже полученных "
                f"объектов на offset={offset} — окно не двигается. Прерываю.")
        offset += want
        if limit is None and total is not None and len(items) >= total:
            break     # собрали ровно столько, сколько обещал сервер — добор не нужен
        if len(items) >= PAGE_HARD_CAP:
            die(f"GET {path}: выборка перевалила {PAGE_HARD_CAP} объектов. "
                "Прерываю, чтобы не крутить вечно.")
    if limit is None and total is not None and len(items) < total:
        # молчаливый недобор — ровно та ошибка, из-за которой правилась эта функция
        UNDERFILLED.append((path, total, len(items)))
        print(f"⚠ GET {path}: сервер обещал {total} объектов, собрано {len(items)}. "
              "Выборка неполная — выводы по ней делать нельзя.", file=sys.stderr)
    return items


IN_LIST_MAX = 100


def in_list(path, key, param, values):
    """in-list-запрос при серверном лимите 100 значений.

    Живой замер 28.11: список >100 -> HTTP 400
    «Filter in-list cannot contain more than 100 values». Список режется на
    батчи по IN_LIST_MAX, результат — объединение. Батчи не пересекаются: у
    строки ровно одно значение фильтра (её statusId/taskId), дубли на стыках
    исключены, paged() к тому же дедуплицирует по id.
    """
    values = sorted(values)
    if len(values) <= IN_LIST_MAX:
        return paged(path, key, {param: ",".join(values)})
    items = []
    for i in range(0, len(values), IN_LIST_MAX):
        items.extend(paged(path, key,
                           {param: ",".join(values[i:i + IN_LIST_MAX])}))
    return items


# --------------------------------------------------------------------------- конфиг репо


_PROJECTS_CACHE = []


def all_projects():
    """Список проектов на процесс. Памятка не для скорости ради скорости:
    `assert_allowed` зовётся на каждой команде, а `show` звал его дважды — два
    одинаковых `/project` из трёх запросов, и каждый мог упасть в таймаут."""
    if not _PROJECTS_CACHE:
        _PROJECTS_CACHE.extend(p for p in paged("/project", "projects")
                               if not p.get("removed"))
    return _PROJECTS_CACHE


def forget_projects():
    """Сбросить памятку. Обязательна после создания проекта: иначе проверка
    области ищет свежесозданный проект в списке, снятом до его появления."""
    _PROJECTS_CACHE.clear()


def resolve_root(projects=None):
    projects = projects if projects is not None else all_projects()
    hits = [p for p in projects
            if p.get("title", "").strip().lower() == ROOT_PROJECT_TITLE.strip().lower()]
    if not hits:
        die(f"Корневой проект «{ROOT_PROJECT_TITLE}» не найден в аккаунте. "
            "Работать не с чем: скилл ограничен его подпроектами.")
    if len(hits) > 1:
        die(f"В аккаунте несколько проектов «{ROOT_PROJECT_TITLE}» — неясно, какой корневой.")
    return hits[0]


def project_chain(project_id, projects):
    """Цепочка от проекта вверх к корню дерева. Защищена от циклов."""
    by_id = {p["id"]: p for p in projects}
    chain, cur, seen = [], by_id.get(project_id), set()
    while cur and cur["id"] not in seen:
        seen.add(cur["id"])
        chain.append(cur)
        cur = by_id.get(cur.get("parent"))
    return chain


def assert_allowed(project_id, what="проект"):
    """Пускать только к подпроектам ROOT_PROJECT_TITLE. Сам корень — не рабочий проект."""
    projects = all_projects()
    root = resolve_root(projects)
    chain = project_chain(project_id, projects)
    if not chain:
        die(f"{what} {project_id} не найден в аккаунте.")
    if project_id == root["id"]:
        die(f"«{root['title']}» — корневой проект, работать в нём напрямую нельзя. "
            "Задачи ведутся в его подпроектах.")
    if not any(p["id"] == root["id"] for p in chain):
        path = " → ".join(p.get("title", "?") for p in reversed(chain))
        die(f"ЗАПРЕЩЕНО: {what} «{chain[0].get('title')}» лежит вне «{root['title']}».\n"
            f"  фактический путь: {path}\n"
            f"  скилл работает только с подпроектами «{root['title']}».")
    return chain[0]


def projects_in_scope(projects=None):
    """Подпроекты корня области. Сам корень в список не входит — в нём не работают.

    Единственное место, где считается «что вообще разрешено»: и `init`, и разовая
    адресация `--project` ищут проект ТОЛЬКО здесь, поэтому тёзка снаружи области
    не должен даже находиться по имени.
    """
    projects = projects if projects is not None else all_projects()
    root = resolve_root(projects)
    return [p for p in projects
            if p["id"] != root["id"]
            and any(x["id"] == root["id"] for x in project_chain(p["id"], projects))]


def match_projects(ref, allowed):
    """Проекты под ссылку «название | часть названия | P-id». Список, а не один:
    неоднозначность обязана дойти до человека, а не решаться за него.

    Точное совпадение названия важнее подстроки — иначе «tasks» выбирало бы сразу
    и «tasks», и «singularity-tasks», то есть однозначный запрос выглядел бы
    неоднозначным.
    """
    ref = (ref or "").strip()
    if ref.startswith("P-"):
        return [p for p in allowed if p["id"] == ref]
    exact = [p for p in allowed
             if p.get("title", "").strip().lower() == ref.lower()]
    if exact:
        return exact
    return [p for p in allowed if ref.lower() in p.get("title", "").lower()]


# Скилл раскатывается в Claude Code, Codex, OpenCode, Antigravity и Qwen Code,
# привязка репозитория не должна жить в каталоге одного из них. Новые репозитории
# получают нейтральный `.agents/`, старый `.claude/` продолжает читаться.
CONFIG_LOCATIONS = [
    os.path.join(".agents", CONFIG_NAME),
    os.path.join(".claude", CONFIG_NAME),
    CONFIG_NAME,
]


def find_config(start=None):
    d = os.path.abspath(start or os.getcwd())
    while True:
        for rel in CONFIG_LOCATIONS:
            p = os.path.join(d, rel)
            if os.path.exists(p):
                return p
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def load_config(required=True, check_scope=True):
    p = find_config()
    if not p:
        if required:
            die("Репозиторий не привязан к проекту трекера.\n"
                "Запусти: sing.py init --project \"<название проекта>\"")
        return None, None
    with open(p) as f:
        cfg = json.load(f)
    # Ограничение области действует на каждую операцию, а не только на привязку:
    # конфиг мог быть отредактирован руками или прийти из чужого репозитория.
    if check_scope:
        assert_allowed(cfg["projectId"], "привязанный проект")
    return cfg, p


def project_columns(project_id, statuses=None):
    """Роли -> колонки по ФАКТИЧЕСКОЙ доске проекта, ничего в нём не создавая.

    Нужна для разовой адресации `--project`: у соседнего проекта файла привязки
    здесь нет, и раскладку колонок приходится узнавать по его доске. Порядок тот
    же, что у `init`: сначала системная колонка проекта (её id детерминирован,
    см. SYSTEM_SUFFIX), затем колонка с названием по умолчанию.

    Роль, которой на доске не нашлось, в ответ НЕ ПОПАДАЕТ — придумать колонку
    значило бы молча положить задачу не туда. Отказ выдаст col_id, и он назовёт
    проект: `--project` читает чужую доску, а не чинит её.
    """
    statuses = project_statuses(project_id) if statuses is None else statuses
    live = [s for s in statuses if not s.get("removed")]
    ids = {s["id"] for s in live}
    by_name = {}
    for s in live:
        by_name.setdefault((s.get("name") or "").strip().lower(), s["id"])
    mapping = {}
    for role in COLUMN_ORDER:
        sys_id = system_status_id(project_id, role)
        if sys_id and sys_id in ids:
            mapping[role] = sys_id
            continue
        hit = by_name.get(DEFAULT_COLUMNS[role].strip().lower())
        if hit:
            mapping[role] = hit
    return mapping


def config_for_project(ref):
    """Привязка НА ОДНУ КОМАНДУ по `--project <название|P-id>`. Диск не трогается.

    Это адресация, а не переключение репозитория: файл привязки не читается и не
    переписывается, следующая команда снова работает со своим проектом.

    Ограничение области от этого не слабеет, а проверяется дважды: искать можно
    только среди подпроектов ROOT_PROJECT_TITLE (projects_in_scope), и найденное
    ещё раз проходит assert_allowed — область считается по адресуемому проекту,
    а не по тому, в каком каталоге запущена команда.
    """
    projects = all_projects()
    hits = match_projects(ref, projects_in_scope(projects))
    if len(hits) > 1:
        die(f"--project «{ref}»: подходит несколько проектов:\n  " +
            "\n  ".join(f"{p['id']}  {p['title']}" for p in hits))
    if not hits:
        # Отказ обязан отличать «вне области» от «нет такого»: иначе запрет
        # выглядит как опечатка, и его повторяют, подбирая написание.
        needle = (ref or "").strip().lower()
        outside = [p for p in projects
                   if p["id"] == (ref or "").strip()
                   or p.get("title", "").strip().lower() == needle]
        if outside:
            assert_allowed(outside[0]["id"], "проект --project")  # назовёт путь
        die(f"--project «{ref}»: среди подпроектов «{ROOT_PROJECT_TITLE}» такого нет.\n"
            "  что есть: sing.py projects")
    target = hits[0]
    assert_allowed(target["id"], "проект --project")
    return {"projectId": target["id"], "projectTitle": target.get("title"),
            "columns": project_columns(target["id"]), "adhoc": ref}


def command_config(args):
    """Откуда команда берёт проект: привязка репозитория или разовый `--project`.

    Одна точка на все команды, умеющие адресовать соседний проект, — чтобы
    правило «`--project` ничего не пишет на диск» не приходилось повторять
    (и однажды забыть) в каждой из них.
    """
    ref = getattr(args, "project", None)
    if ref:
        return config_for_project(ref), None
    return load_config()


def save_config(cfg, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")


# --------------------------------------------------------------------------- note (delta)


# Заметка хранится как Quill-delta, но приложение ждёт ГОЛЫЙ МАССИВ операций
# `[{"insert": "..."}]`, а не объект `{"ops": [...]}`. Объект оно разобрать не
# может и показывает карточку с сырым JSON вместо текста. Проверено по локальной
# базе приложения: 698 из 704 заметок — массивы, остальные legacy-текст.
def note_ops(note):
    """Разобрать поле note в список операций. Понимает все три встречающиеся формы."""
    if not note:
        return []
    if isinstance(note, list):
        return note
    try:
        d = json.loads(note)
    except (json.JSONDecodeError, TypeError):
        return [{"insert": str(note)}]          # старый простой текст
    if isinstance(d, list):
        return d                                 # правильная форма
    if isinstance(d, dict) and isinstance(d.get("ops"), list):
        return d["ops"]                          # объект-обёртка, читаем но не пишем
    return [{"insert": str(note)}]


def note_to_text(note):
    return "".join(op.get("insert", "") for op in note_ops(note)
                   if isinstance(op, dict) and isinstance(op.get("insert"), str))


# Картинка и файл в заметке — встраиваемый объект `{"image"|"file": {fileId, fileName}}`.
# note_to_text их выбрасывает (на нём держатся сверки записи), и агент видел на месте
# скриншота пустую строку. Скачать файл REST-токеном нельзя: ручки для файлов в API нет,
# приложение берёт их из S3 ключами аккаунта. Остаётся локальный кэш десктопа:
# files/<4 последних символа id>/<FL-id>/<имя> — замер 2026-10-06, 66 из 66 каталогов;
# картинки приложение качает само (64 из 65), прочие файлы — только открытые (1 из 11).
APP_FILES_DIR = os.path.expanduser(
    "~/Library/Containers/ru.sibirix.singularitydesktop/Data/Library/"
    "Application Support/SingularityApp/files")
NOTE_FILE_KINDS = {"image": "картинка", "file": "файл"}


def note_embed(ins):
    """Встроенный файл одной операции: kind, fileId, fileName, путь в кэше (или None)."""
    if not isinstance(ins, dict):
        return None
    for kind in NOTE_FILE_KINDS:
        obj = ins.get(kind)
        if not isinstance(obj, dict) or not obj.get("fileId"):
            continue
        fid, name = obj["fileId"], obj.get("fileName") or ""
        folder = os.path.join(APP_FILES_DIR, fid[-4:], fid)
        path = None
        if name and os.path.isfile(os.path.join(folder, name)):
            path = os.path.join(folder, name)
        elif os.path.isdir(folder):              # имя разошлось — в каталоге один файл
            found = [f for f in os.listdir(folder) if os.path.isfile(os.path.join(folder, f))]
            path = os.path.join(folder, found[0]) if len(found) == 1 else None
        return {"kind": kind, "fileId": fid, "fileName": name, "path": path}
    return None


def note_files(note):
    """Все встроенные в заметку картинки и файлы, по порядку."""
    return [f for op in note_ops(note) if isinstance(op, dict)
            for f in [note_embed(op.get("insert"))] if f]


def note_to_display(note):
    """Заметка для чтения: текст плюс пометка на месте каждой картинки/файла."""
    parts = []
    for op in note_ops(note):
        ins = op.get("insert") if isinstance(op, dict) else None
        f = note_embed(ins)
        if isinstance(ins, str):
            parts.append(ins)
        elif f:
            where = f["path"] or "нет в кэше десктопа — открой карточку в приложении"
            parts.append(f"[{NOTE_FILE_KINDS[f['kind']]}: {f['fileName'] or f['fileId']} → {where}]")
    return "".join(parts)


def note_dump(ops):
    return json.dumps(ops, ensure_ascii=False)


# Форматирование карточки — не украшение: отчёт из пяти фактов подряд читается как
# стена текста. Словарь взят не из документации Quill, а из локальной базы самого
# приложения — то, что оно пишет само, оно гарантированно и рисует:
#   на тексте:            bold, italic, link, singularityBackgroundAttribute
#   на переводе строки:   list=bullet|ordered|checked|unchecked, header=2|3, align, indent
# Блочный атрибут в Quill вешается на "\n", а не на текст строки — отсюда две разные
# ветки ниже. Перепутать легко, и приложение тогда покажет абзац без списка.
def _body_ops(text):
    """Текст в операцию: строки, начинающиеся с «- » или «* », становятся списком.

    Голый полный id задачи получает ссылку (linkify_bare_task_ids): карточку
    читает человек, и голый id открыть нечем."""
    text = linkify_bare_task_ids(text)[0]
    ops = []
    for line in text.split("\n"):
        stripped = line.lstrip()
        if stripped[:2] in ("- ", "* "):
            ops.append({"insert": stripped[2:]})
            ops.append({"insert": "\n", "attributes": {"list": "bullet"}})
        else:
            ops.append({"insert": line + "\n"})
    return ops


# Порог «стены» в символах. 400 — не круглое число из головы: замер по живым
# карточкам проекта (tools/note-format-audit.py, снапшот 2026-09-19) дал 76 записей
# агентов, из них 68 (89%) без единого маркера списка и 38 (50%) — сплошным абзацем
# длиннее 400 символов в ОДНУ строку, медиана РЕЗУЛЬТАТа 1205 символов. Ниже этого
# порога записи в выборке читаются и без списка.
WALL_CHARS = 400


def wall_warning(text, what="запись"):
    """Предупреждение, если текст уедет в карточку стеной. Иначе None.

    Стена — абзац длиннее WALL_CHARS, в котором нет ни одной строки списка.
    Проверяется САМЫЙ ДЛИННЫЙ абзац, а не вся длина: отчёт из шести строк по
    сто символов читается, а один абзац на шестьсот — нет.

    Намеренно предупреждение, а не отказ: агент в середине работы не должен
    упираться в гейт из-за косметики — потерянная команда дороже некрасивой
    карточки. Но и молчать нельзя: правило, которое негде увидеть в момент
    записи, вспоминается уже после того, как стена уехала на доску.

    Формулировка несёт пометку «не отказ: команда выполнена» — это не
    косметика. На хвосте вывода add подсказка «Первая строка — итог…» по
    форме неотличима от die-отказа, и агент 27.10 прочёл её как отказ:
    повторил add и почти завёл дубль (T-12a7842d).
    """
    body = (text or "").strip()
    if not body:
        return None
    lines = body.split("\n")
    if any(line.lstrip()[:2] in ("- ", "* ") for line in lines):
        return None
    longest = max(len(line.strip()) for line in lines)
    if longest <= WALL_CHARS:
        return None
    return ("⚠ предупреждение о формате (не отказ: команда выполнена, текст "
            "сохранён в карточку):\n"
            f"  в карточку ушла стена ({what}): абзац {longest} символов, "
            "ни одной строки списка.\n"
            "  Первая строка — итог одной фразой, дальше факты с числами, "
            "каждый с новой строки и с «- »:\n"
            "  скилл превращает такие строки в маркированный список, а сплошной "
            "абзац человек у доски не читает.")


def warn_wall(text, what="запись"):
    """Напечатать предупреждение о стене, если оно есть. Никогда не роняет команду."""
    msg = wall_warning(text, what)
    if msg:
        print(msg)


# Голый id задачи в тексте для человека — id без ссылки, и открыть его нечем.
# Тот же паттерн, что «стена»: правило есть, а вспоминается уже после того, как
# id уехал в карточку. Механизм: полный UUID без ссылки получает ссылку в
# единой точке, где текст становится заметкой (linkify в _body_ops); короткому
# префиксу — только предупреждение: ссылку из него не построить.
# У экземпляра серии id = id шаблона + «-ГГГГММДД» (ops.md «Повторяющиеся
# серии»): весь токен — ОДИН id, и ссылка дописывается ПОСЛЕ суффикса (ведёт на
# инстанс, не на шаблон). Без опционального суффикса паттерн матчил базовый
# UUID внутри и вставлял ссылку СРЕДИ id (05.12, multihop: «T-…(url)…-20261130»).
TASK_ID_FULL_RE = re.compile(
    r"(?<![\w-])T-[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?:-[0-9]{8})?")
TASK_ID_SHORT_RE = re.compile(r"(?<![\w-])T-[0-9a-f]{8}(?![0-9a-f-])")
_URL_SPAN_RE = re.compile(r"https?://\S+")
LINKED_HOST = "web.singularity-app.com"


def _bare_id_occurrences(text):
    """(вид, старт, конец, id) по каждому id в тексте без ссылки.

    Вид — «full» (ссылку можно дописать) или «short» (нельзя — только
    предупреждение). Id не считается голым, если он внутри URL (это и есть
    ссылка, ?&id=…) или за ним вплотную (через пробел и/или скобку) идёт
    ссылка на LINKED_HOST — агент уже поставил ссылку рядом.
    """
    text = text or ""
    spans = [(m.start(), m.end()) for m in _URL_SPAN_RE.finditer(text)]

    def has_link(s, e):
        if any(u <= s and e <= v for u, v in spans):
            return True
        m = re.match(r"\s*\(?\s*(https?://\S*)", text[e:])
        return bool(m and LINKED_HOST in m.group(1))

    for rx, kind in ((TASK_ID_FULL_RE, "full"), (TASK_ID_SHORT_RE, "short")):
        for m in rx.finditer(text):
            if not has_link(*m.span()):
                yield (kind, m.start(), m.end(), m.group(0))


def bare_task_ids(text):
    """(полные, короткие) — голые id задач в тексте. См. _bare_id_occurrences."""
    full = [t for k, _, _, t in _bare_id_occurrences(text) if k == "full"]
    short = [t for k, _, _, t in _bare_id_occurrences(text) if k == "short"]
    return tuple(full), tuple(short)


def linkify_bare_task_ids(text):
    """За каждым голым полным id дописать ссылку: T-… (https://web.…&id=T-…).

    Возвращает (новый текст, сколько переписано). Короткие префиксы не
    переписываются — ссылку из них не построить, про них предупреждает
    warn_bare_ids.
    """
    text = text or ""
    out, pos, n = [], 0, 0
    for kind, s, e, tid in _bare_id_occurrences(text):
        if kind != "full":
            continue
        out.append(text[pos:s])
        out.append(f"{tid} ({task_link(tid)})")
        pos = e
        n += 1
    out.append(text[pos:])
    return "".join(out), n


def warn_bare_ids(text, what="запись"):
    """Напечатать предупреждение о голых id задач. Никогда не роняет команду.

    Полные UUID уже спасены (linkify_bare_task_ids в точке, где текст
    становится заметкой), поэтому предупреждение — агенту: писать ссылки
    сразу и про короткие префиксы, которые механизм не чинит.
    """
    full, short = bare_task_ids(text)
    if full:
        print(f"⚠ {what}: {len(full)} id задач без ссылки — текст заметки "
              "дополнен ссылками. Пиши со ссылкой сразу.")
    for tid in short:
        print(f"⚠ {what}: короткий id {tid} — ссылку из него не построить, "
              "человеку нечем открыть. Полный UUID — в строке board/list.")


def note_append(note, text, label=None):
    """Дописать абзац, приведя заметку к формату, который понимает приложение.

    label — подпись вроде «ПЛАН (agent:qwen)»: пишется жирным отдельной операцией,
    чтобы в карточке было видно границу между записями, а не сплошной текст.
    """
    ops = note_ops(note)
    if ops:
        tail = ops[-1].get("insert") if isinstance(ops[-1], dict) else None
        sep = "\n" if isinstance(tail, str) and tail.endswith("\n") else "\n\n"
        ops.append({"insert": sep})
    if label:
        ops.append({"insert": label, "attributes": {"bold": True}})
        ops.append({"insert": ": "})
    ops.extend(_body_ops(text))
    return note_dump(ops)


# Предел записи сырой Quill-delta заметки (замер 11-15, T-7b916cce): 44269B →
# HTTP 500, 41489B → 200. Держимся в стороне от порога 41,5–44,6 КБ.
NOTE_SIZE_LIMIT = 40960
# Перечитывания пост-верификации маркера: очередь синхронизации живого трекера
# догоняет запись за секунды (те же порядки, что у циклов подтверждения полей).
NOTE_VERIFY_TRIES = 3
NOTE_VERIFY_PAUSE = 1.0


def note_append_fresh(task_id, text, label=None, what="запись"):
    """Дописать в заметку карты, защищаясь от параллельной записи (T-1bf1e807).

    Инцидент 11-11: два `report` вернули RC=0 и пропали — чужая полная запись
    заметки (другая сессия или web-UI) перебила read-modify-write, последний
    писатель победил. Три защиты:

    1. Заметка перечитывается непосредственно ПЕРЕД PATCH, а не на старте
       команды: между стартом и записью в заметку могли дописать другие.
    2. Итоговая заметка проверяется по размеру ДО сетевого вызова (T-5e1f3b63):
       выше NOTE_SIZE_LIMIT сервер ответит 500 и потеряет запись, поэтому
       отказ локальный — до запроса.
    3. После PATCH сверяется СОБСТВЕННЫЙ маркер — первая непустая строка
       дописанного текста (list-строка — БЕЗ ведущего «- »/«* », как её
       рендерит _body_ops: дефис в заметке не живёт, и сырой маркер с ним
       в перечитанном тексте никогда не находится — ложный ⚠, инцидент
       11-17): его нет в перечитанной заметке после NOTE_VERIFY_TRIES
       перечитываний — явный ⚠ в stderr, но команда успешна (RC=0):
       перебить дописанное могла параллельная полная запись, и верное
       действие — перепроверить через `show` перед закрытием сессии, а не
       молчать об этом.
    """
    fresh = request("GET", f"/task/{task_id}")
    new_note = note_append(fresh.get("note"), text, label=label)
    size = len(new_note.encode())
    if size > NOTE_SIZE_LIMIT:
        die(f"{task_id}: заметка после дописи — {size} байт, больше предела "
            f"записи ~40 КБ (замер 11-15: 44269B → HTTP 500, 41489B → 200).\n"
            "  Разгрузи заметку, прежде чем дописывать: рецепт «Разгрузить "
            "большую заметку» в SKILL.md — старая часть в заметку проекта "
            "(архив), на карте остаётся хвост + маркер + ссылка.")
    request("PATCH", f"/task/{task_id}", body={"note": new_note})
    marker = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    # Та же нормализация, что в _body_ops: list-строка уезжает в заметку
    # без дефиса, и маркер обязан совпадать с рендеренным текстом.
    if marker[:2] in ("- ", "* "):
        marker = marker[2:]
    if not marker:
        return
    for _ in range(NOTE_VERIFY_TRIES):
        fresh = request("GET", f"/task/{task_id}")
        if marker in note_to_text(fresh.get("note") or ""):
            return
        time.sleep(NOTE_VERIFY_PAUSE)
    print(f"⚠ {task_id}: {what} не подтвердился в заметке после записи — "
          f"параллельная полная запись заметки могла перебить дописанное "
          "(last write wins, инцидент 11-11). Перед закрытием сессии "
          "перепроверь запись через `show`.", file=sys.stderr)


def note_replace(ops, old, new):
    """Новые ops, в которых ОДНО вхождение old заменено на new. Иначе None.

    Поиск идёт по тексту заметки — той же склейке строковых insert, что печатает
    note_to_text и видит человек в карточке. Вхождение может заходить на несколько
    ops (строка, разбитая форматированием): затронутые ops пересобираются — первый
    несёт префикс + новый текст (атрибуты сохраняет), последний — суффикс, средние
    выбрасываются. Всё остальное — включая встроенные картинки/файлы и атрибуты —
    остаётся побайтово.

    Возвращает None, если old встречается не ровно 1 раз: замена «по первому
    вхождению» при двух и больше угадывала бы, какую строку человек имел в виду.
    """
    text = note_to_text(ops)
    if text.count(old) != 1:
        return None
    start, end = text.index(old), text.index(old) + len(old)
    out, pos = [], 0
    for op in ops:
        ins = op.get("insert") if isinstance(op, dict) else None
        if not isinstance(ins, str):
            out.append(op)                        # встройка/файл: текста нет, как есть
            continue
        seg_start, seg_end = pos, pos + len(ins)
        pos = seg_end
        if seg_end <= start or seg_start >= end:
            out.append(op)                        # вне вхождения
            continue
        attrs = {k: v for k, v in op.items() if k != "insert"}
        starts_here = seg_start <= start < seg_end
        ends_here = seg_start < end <= seg_end
        prefix = ins[:start - seg_start] if starts_here else ""
        suffix = ins[end - seg_start:] if ends_here else ""
        if starts_here:
            merged = prefix + new + (suffix if ends_here else "")
            if merged:
                out.append(_note_op(merged, attrs))
        elif suffix:
            out.append(_note_op(suffix, attrs))
    return out


def _note_op(insert, attrs):
    """Оп Quill-delta: insert первым (порядок ключей — как в ops приложения)."""
    op = {"insert": insert}
    op.update(attrs)
    return op


def note_slice(ops, offset):
    """Разрезать ops на (до offset, с offset) по СКЛЕЁННОМУ тексту заметки.

    Тот же принцип, что у note_replace: позиция считается по склейке строковых
    insert, а встройка/файл текстовой ширины не имеет и лежит в потоке на одной
    позиции — offset в неё «попасть» не может. Встройка уходит влево, только
    если точка разреза после её позиции, иначе — вправо. Возвращает два списка
    ops; что склейка их текстов равна исходной, проверяет вызывающий.
    """
    left, right = [], []
    pos = 0
    for op in ops:
        ins = op.get("insert") if isinstance(op, dict) else None
        if not isinstance(ins, str):
            (left if pos < offset else right).append(op)
            continue
        seg_start, seg_end = pos, pos + len(ins)
        pos = seg_end
        if seg_end <= offset:
            left.append(op)
        elif seg_start >= offset:
            right.append(op)
        else:
            cut = offset - seg_start
            attrs = {k: v for k, v in op.items() if k != "insert"}
            if ins[:cut]:
                left.append(_note_op(ins[:cut], attrs))
            if ins[cut:]:
                right.append(_note_op(ins[cut:], attrs))
    return left, right


def write_note_backup(task_id, note):
    """Сырая заметка до переписи — в файл, путь которого печатает команда.

    Откат переписи — повторная запись этого файла (содержимое — ровно то, что
    сервер отдавал до PATCH, в той же форме). Каталог переопределяется
    SINGULARITY_NOTE_BACKUP_DIR (тесты; по умолчанию ~/.singularity-note-backups).
    """
    directory = os.environ.get("SINGULARITY_NOTE_BACKUP_DIR") \
        or os.path.expanduser("~/.singularity-note-backups")
    os.makedirs(directory, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    path = os.path.join(directory, f"{task_id}-{stamp}.json")
    with open(path, "w", encoding="utf-8") as f:
        f.write(note if isinstance(note, str) else json.dumps(note, ensure_ascii=False))
    return path


# --------------------------------------------------------------------------- канбан


def project_statuses(project_id):
    return paged("/kanban-status", "kanbanStatuses", {"projectId": project_id})


def task_links(task_id, include_removed=False):
    q = {"taskId": task_id}
    if include_removed:
        q["includeRemoved"] = "true"
    return paged("/kanban-task-status", "kanbanTaskStatuses", q)


def task_project(task_id):
    return request("GET", f"/task/{task_id}").get("projectId")


_PROJECT_STATUS_IDS = {}


def project_status_ids(project_id):
    """id колонок проекта — множеством, с памяткой на процесс.

    Системные колонки добавляются по детерминированному id, даже если GET их
    ещё не отдал: в проекте, заведённом в приложении, список колонок бывает
    пустым до первой синхронизации (см. references/api.md).
    """
    if project_id not in _PROJECT_STATUS_IDS:
        ids = {s["id"] for s in project_statuses(project_id) if not s.get("removed")}
        ids.update(system_status_id(project_id, role) for role in SYSTEM_SUFFIX)
        _PROJECT_STATUS_IDS[project_id] = ids
    return _PROJECT_STATUS_IDS[project_id]


def board_links(task_id, project_id=None, include_removed=False):
    """Связки задачи, относящиеся к доске ЕЁ проекта.

    Связка у задачи не одна. Кроме колонки своего проекта бывает связка с
    системной доской «Сегодня»: псевдопроект `P-TODAY` со своими колонками,
    id связки `KTS-<taskId>-TODAY`. Брать первую попавшуюся нельзя — по живому
    аккаунту таких связок половина, и все они у задач, лежащих в обычных
    проектах. Поэтому связка выбирается по принадлежности её `statusId`
    колонкам нужного проекта, как это делает column_map().

    Живые связки идут первыми: помеченная удалённой — след снесённой колонки,
    воскресить её PATCH-ем всё равно нельзя.
    """
    project_id = project_id or task_project(task_id)
    own = project_status_ids(project_id) if project_id else set()
    links = [l for l in task_links(task_id, include_removed=include_removed)
             if l.get("statusId") in own]
    return sorted(links, key=lambda l: bool(l.get("removed")))


def task_column(task_id, project_id=None):
    """Колонка задачи на доске её проекта. None — задача вне колонок.

    project_id можно передать, чтобы не ходить за проектом задачи ещё раз;
    без него проект берётся из самой задачи.
    """
    live = [l for l in board_links(task_id, project_id) if not l.get("removed")]
    return live[0]["statusId"] if live else None


def move_to_column(task_id, status_id, fatal=True, project_id=None):
    """Идемпотентно поставить задачу в колонку и УБЕДИТЬСЯ, что она там.

    POST /task/{id}/change-column не используется намеренно: на системных
    колонках проекта он отвечает 200, но связку не меняет. Правим связку сама.

    Id связки детерминирован (`KTS-<taskId>`), поэтому повтор здесь безопасен —
    в отличие от `POST /task`. Ради этого и повторяем: таймаут ровно на этом
    запросе оставлял задачу вообще без колонки.

    ⚠ Правится только связка доски СВОЕГО проекта. PATCH по первой попавшейся
    снял бы задачу с доски «Сегодня» — это порча данных пользователя, а не
    косметика: связка там одна и переезжает целиком.

    fatal=False — вернуть None вместо die: вызывающий сам решит, что сказать
    (например, `add` обязан назвать уже созданный T-id, иначе его не найти).
    """
    project_id = project_id or task_project(task_id)
    if task_column(task_id, project_id) == status_id:
        return "уже в колонке"
    action = None
    for attempt in range(1, NET_RETRIES + 1):
        link = next(iter(board_links(task_id, project_id, include_removed=True)), None)
        if link and not link.get("removed"):
            request("PATCH", f"/kanban-task-status/{link['id']}",
                    body={"statusId": status_id}, soft=True)
            action = "перемещена"
        else:
            # связки нет или она помечена удалённой (колонку снесли) — заводим заново
            request("POST", "/kanban-task-status",
                    body={"taskId": task_id, "statusId": status_id}, soft=True)
            action = "привязана к колонке"
        if task_column(task_id, project_id) == status_id:
            return action
        if attempt < NET_RETRIES:
            time.sleep(NET_BACKOFF * attempt)
    actual = task_column(task_id, project_id)
    if not fatal:
        return None
    if status_id not in {s["id"] for s in project_statuses(project_id)
                         if not s.get("removed")}:
        # Целевой колонки нет в live-списке проекта: сервер не отдаёт её, и
        # PATCH/POST связки отвечают 400 «Kanban status not found» (soft=True
        # глотает его — отсюда «перенос не применился»). Другой класс отказа,
        # чем сетевое окно и троттлинг: повторами не лечится. Механизм из
        # инцидента 10-23: все колонки проекта отсутствуют в облаке
        # (GET /kanban-status?projectId= пуст, все id — 404); ремонт —
        # синхронизация приложения, не ожидание.
        die(f"{task_id}: перенос не применился за {NET_RETRIES} попытки — "
            f"колонка осталась {actual}. Целевая колонка отсутствует в списке "
            f"колонок проекта (сервер не отдаёт её: 400 «Kanban status not "
            f"found») — это не троттлинг и не сетевое окно, повторять "
            f"бесполезно. Вероятно, колонки проекта пропали из облака: "
            f"проверить sing.py doctor; ремонт — синхронизация приложения, "
            f"открыть проект в приложении SingularityApp.")
    die(f"{task_id}: перенос не применился за {NET_RETRIES} попытки — колонка "
        f"осталась {actual}. Состояние трекера не изменилось так, как ожидалось.\n"
        f"  починить вручную: sing.py move {task_id} <роль>")


def dead_role_targets(project_id, mapping, old_cfg, live_statuses):
    """(role, old_id, new_id или None) — роли, чья колонка из СТАРОЙ привязки
    пропала из трекера, а в новой раскладке для роли колонка есть (уже живёт —
    new_id, либо будет создана этим прогоном — None, так в сухом прогоне).

    Связка переживает удаление колонки (references/api.md, инцидент 10-24:
    16 связок на 14 проектах остались на мёртвых id): пока её не перевели,
    карты роли стоят на мёртвом id и board кладёт их в «Новые». Условие
    перевода — старый id мёртв: живые колонки и связки на них не трогаем.
    Привязка другого проекта — другое дело: те чужие колонки и чужие задачи.
    """
    if not old_cfg or old_cfg.get("projectId") != project_id:
        return []
    live_ids = {s["id"] for s in live_statuses}
    old_columns = old_cfg.get("columns") or {}
    return [(role, old_columns[role], mapping.get(role))
            for role in COLUMN_ORDER
            if old_columns.get(role) and old_columns[role] not in live_ids]


def rebind_role_links(role, old_id, new_id):
    """Перевести связки мёртвой колонки роли на её новую колонку.

    Живую связку правит PATCH; помеченную removed (колонку снесли штатно,
    приложением) PATCH не воскрешает (references/api.md) — её связку заводят
    заново POST-ом, как это делает move_to_column: связка у задачи одна и её
    id детерминирован (KTS-<taskId>), повтор POST безопасен.
    После записи — перечитать ВСЕ связки и сверить: у каждой затронутой задачи
    живая связка на new_id, живых связок на мёртвом id не осталось.
    """
    links = paged("/kanban-task-status", "kanbanTaskStatuses", {})
    stuck_live = [l for l in links
                  if not l.get("removed") and l.get("statusId") == old_id]
    stuck_removed = [l for l in links
                     if l.get("removed") and l.get("statusId") == old_id]
    if not stuck_live and not stuck_removed:
        print(f"роль {role}: связок на мёртвой колонке {old_id} нет — "
              "переводить нечего")
        return
    for l in stuck_live:
        request("PATCH", f"/kanban-task-status/{l['id']}",
                body={"statusId": new_id})
    for l in stuck_removed:
        request("POST", "/kanban-task-status",
                body={"taskId": l["taskId"], "statusId": new_id})
    affected = {l["taskId"] for l in stuck_live + stuck_removed}
    after = paged("/kanban-task-status", "kanbanTaskStatuses", {})
    by_task = {}
    for l in after:
        if not l.get("removed") and l.get("taskId") in affected:
            by_task.setdefault(l["taskId"], set()).add(l.get("statusId"))
    bad = [t for t in sorted(affected) if new_id not in by_task.get(t, set())]
    if bad:
        die(f"роль {role}: после перевода {len(bad)} задач не на {new_id}: "
            f"{', '.join(bad)}. Привязка НЕ записана — повтори init, он "
            f"повторит перевод; вручную: PATCH /kanban-task-status/<id "
            f'связки> {{"statusId": "{new_id}"}}')
    how = []
    if stuck_live:
        how.append(f"{len(stuck_live)} через PATCH")
    if stuck_removed:
        how.append(f"{len(stuck_removed)} заново (POST)")
    print(f"роль {role}: {len(affected)} задач переведены со мёртвой колонки "
          f"{old_id} на {new_id} ({', '.join(how)}; сверено перечитыванием)")


# Полный id задачи — T- + UUID (36 символов). Короткий префикс — то, как id
# цитируют в заголовках и отчётах — сервер не понимает (404, неотличимый от
# сбоя), поэтому разрешается заранее, в main(), а не на лету (см.
# resolve_task_id). Остальные формы (KTS-/Q-/P- и т.п.) сюда не ходят: команды
# принимают только id задачи.
FULL_TASK_ID = re.compile(
    r"^T-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
    r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def resolve_task_id(ref):
    """Короткий префикс id задачи разрешить среди задач привязанного проекта.

    Полный UUID (T- + 36 символов) ходит как есть — без доп. запроса. Короткий
    префикс матчится по задачам проекта из привязки: одно совпадение — оно,
    несколько — отказ со списком кандидатов, ноль — отказ с подсказкой взять
    полный id из list. Область — только привязанный проект (AGENTS.md §3):
    коротким id не достучаться до задачи другого проекта, а репозиторий
    без привязки короткой id не разрешит вовсе.
    """
    if FULL_TASK_ID.match(ref):
        return ref
    cfg, _ = load_config(required=False)
    project_id = (cfg or {}).get("projectId")
    if not project_id:
        die(f"{ref}: короткий id разрешается только среди задач привязанного "
            "проекта, а репозиторий не привязан.\n"
            "  привязка: sing.py init --project \"<название>\" · "
            "полный id: sing.py list")
    low = ref.casefold()
    hits = [t for t in board_tasks(project_id)
            if (t.get("id") or "").casefold().startswith(low)]
    if not hits:
        die(f"{ref}: задача не найдена среди задач привязанного проекта.\n"
            "  нужен полный id — sing.py list")
    if len(hits) > 1:
        lines = "\n".join(f"    {t['id']}  {t.get('title', '')}" for t in hits)
        die(f"{ref}: префиксу подходит {len(hits)} задач:\n{lines}\n"
            "  уточни префикс или возьми полный id — sing.py list")
    full = hits[0]["id"]
    print(f"{ref}: разрешено как {full}  {hits[0].get('title', '')}",
          file=sys.stderr)
    return full


def assert_task_allowed(task_id, cfg=None, fallback=False):
    """Задача обязана лежать в проекте, разрешённом ограничением области.

    Команды принимают T-id с рук, поэтому проверять надо саму задачу, а не только
    привязку репозитория: иначе `report T-<чужая>` уйдёт мимо ограничения.

    `fallback=True` — прочитать задачу в обход троттлинга ручки `/task/{id}`
    (`get_task_data`). Включается ТОЛЬКО у команд, которые дальше ничего не
    пишут, и это не вкусовщина, а разбор последствий:

    * `show` при обходе работает вместо того, чтобы отказать. Ровно этого не
      хватало в инциденте 18.09: после серии прогонов `show` отвечал `429`
      сорок две минуты, а выборка по проекту всё это время работала.
    * Пишущей команде (`done`, `block`, `report`, `move`, `set`…) обход
      сделал бы ХУЖЕ. Сейчас она упирается в `429` здесь — до первой записи,
      и это чистый отказ: в трекере не изменилось ничего. С обходом она
      прошла бы проверку и умерла дальше, на подтверждении записи, которое
      читает ту же зажатую ручку, — но уже ПОСЛЕ `PATCH` заметки. Получилась
      бы наполовину закрытая задача (отчёт в карточке есть, колонка не
      двинулась), а повторять такой `done` надо с `--no-report`, иначе отчёт
      задвоится. Отказ раньше первой записи дешевле отказа посередине.
    """
    task = get_task_data(task_id) if fallback \
        else request("GET", f"/task/{task_id}")
    pid = task.get("projectId")
    if not pid:
        die(f"{task_id}: задача вне проекта (входящие), работать с ней скилл не будет.")
    if cfg and pid != cfg.get("projectId"):
        die(f"ЗАПРЕЩЕНО: {task_id} лежит в проекте {pid}, а репозиторий привязан "
            f"к {cfg['projectId']}.")
    assert_allowed(pid, "проект задачи")
    return task


def col_id(cfg, role):
    """id колонки под роль — или отказ.

    Асимметрия с `board` намеренная и одинаково честная: команда, которая двигает
    задачу (`start`, `move`, `next`, `list`), без колонки сделать нечего — она
    отказывает; `board` только читает и обязан показать остальную доску, поэтому
    помечает роль и идёт дальше. Чего быть не должно ни там, ни там — молчаливая
    подмена содержимого (см. board_layout).
    """
    cid = (cfg.get("columns") or {}).get(role)
    if not cid:
        if cfg.get("adhoc"):
            # Совет «init --apply» здесь был бы вредным: он привязал бы ТЕКУЩИЙ
            # репозиторий к чужому проекту, то есть сделал не то, о чём просили.
            die(f"В проекте «{cfg.get('projectTitle')}» нет колонки под роль '{role}'.\n"
                f"  искали системную колонку проекта и колонку «{DEFAULT_COLUMNS[role]}».\n"
                "  --project читает чужую доску как есть и ничего в ней не создаёт;\n"
                "  разложить колонки по ролям может только init — из того репозитория,\n"
                "  которому этот проект принадлежит.")
        die(f"В привязке ({find_config() or CONFIG_NAME}) нет колонки '{role}'.\n"
            "  посмотреть целиком: sing.py doctor  ·  починить: sing.py init --apply")
    return cid


# --------------------------------------------------------------------------- задачи


def fetch_tasks(project_id, include_archived=False):
    q = {"projectId": project_id, "includeAllRecurrenceInstances": "true"}
    if include_archived:
        # Без флага сервер сам не отдаёт задачи с journalDate — клиентского
        # фильтра мало, выборку надо расширять запросом.
        q["includeArchived"] = "true"
    return paged("/task", "tasks", q)


def get_task_data(task_id):
    """Задача по id, устойчиво к троттлингу ИМЕННО ручки `GET /task/{id}`.

    Лимит трекера считается ПО РУЧКЕ, и сервер сам это показывает: на каждом
    успешном ответе лежат `X-RateLimit-*-short` (100 запросов / 60 с) и
    `-long` (1000 / ~25 мин), у каждой ручки — свой счётчик. Замер 19.09:
    ровно 100 ответов `200` на `GET /task/{id}`, 101-й — `429`, и в ту же
    секунду `GET /task?projectId=…` отвечает `200` со своим счётчиком 99, а
    `GET /project` — `200`. Отсюда обход: ту же задачу отдаёт выборка по
    проекту, и это НЕ бедный суррогат — сверка на живой задаче дала 39 ключей
    против 39, ни одного расхождения в значениях, а правка `priority` стала
    видна обеим ручкам одновременно (один и тот же `modificatedDate`).

    Цена обхода честная: `GET /task/{id}` — 0,15 с и 5,5 КБ, выборка по
    проекту в 62 задачи — 0,65 с и 743 КБ (на проекте в 1150 задач это уже
    ~6 запросов и десятки мегабайт). Поэтому обход — запасной путь, а не
    основной: сначала всегда прямое чтение.

    Три свойства, за которые здесь отвечает именно такой порядок:

    * **Отказ остаётся отказом.** Не нашли ни там, ни там — последним
      действием идёт ЖЁСТКИЙ `GET /task/{id}`, и наружу выходит настоящая
      ошибка сервера (`429`, `404`, `401`) со своим текстом. `soft`-режима у
      этой функции намеренно нет: он превратил бы «не смогли прочитать» в
      `None`, а вызывающий код читает `(… or {}).get("tags")` как «тегов
      нет» — и молча теряет чужие метки вместо отказа.
    * **Область не расширяется.** Выборка идёт только по ПРИВЯЗАННОМУ
      проекту, поэтому запасным путём не может прийти задача, которую
      ограничение области (AGENTS.md §3) не пропустило бы: чужая задача в
      выборку не попадает, и наружу выходит ошибка, а не карточка.
    * **Обход не годится там, где дальше идёт запись.** Подробности —
      в `assert_task_allowed`.
    """
    task = request("GET", f"/task/{task_id}", soft=True)
    if task:
        return task
    # check_scope=False намеренно: область проверяет вызывающий (assert_task_allowed),
    # а здесь лишняя проверка стоила бы ещё одного обхода дерева проектов — по той
    # самой сети, которая уже отказывает.
    cfg, _ = load_config(required=False, check_scope=False)
    pid = (cfg or {}).get("projectId")
    if pid:
        match = next((t for t in fetch_tasks(pid, include_archived=True)
                      if t.get("id") == task_id), None)
        if match:
            return match
    return request("GET", f"/task/{task_id}")


# `journalDate` ≠ удаление. Проверено на живом API:
#   POST /task/{id}/archive   -> journalDate=<время>, checked=1, removed=false,
#                                deleteDate=null, связка с колонкой цела;
#   POST /task/{id}/unarchive -> journalDate=null и checked обратно в 0;
#   DELETE /task/{id}         -> removed=true, journalDate не трогается;
#   deleteDate (корзина)      -> задача выпадает из выборки, но removed=false.
# Выборку по умолчанию сервер режет по обоим признакам, но разными флагами:
# архив возвращает `includeArchived=true`, удалённое и корзину — `includeRemoved=true`.
# Поэтому «в дневнике» — это закрытая, живая задача, а не удалённая.
def live_tasks(project_id):
    """Всё, с чем можно РАБОТАТЬ: не удалено и не унесено в дневник.

    Умышленно строгая: её читают open_tasks, next и list — брать в работу
    задачу, которую приложение уже унесло в дневник, нельзя.
    """
    return [t for t in fetch_tasks(project_id)
            if not t.get("removed") and not t.get("journalDate")
            and not t.get("deleteDate") and not t.get("isNote")]


def board_tasks(project_id):
    """То же плюс унесённое в дневник — для board.

    Доска показывает историю: закрытая задача, которую приложение унесло в
    дневник, обязана остаться в «Готово», иначе агент не видит сделанного и
    заводит его заново. Удалённое и корзина (removed / deleteDate) не в счёт.
    """
    return [t for t in fetch_tasks(project_id, include_archived=True)
            if not t.get("removed") and not t.get("deleteDate")
            and not t.get("isNote")]


def open_tasks(project_id):
    return [t for t in live_tasks(project_id) if int(t.get("checked") or 0) == 0]


def column_map(project_id, statuses=None, links=None):
    """taskId -> statusId для проекта.

    Без фильтра эндпоинт отдаёт связки ВСЕГО аккаунта (замер 26.11: 2870
    связок = 15 запросов), и мы отбираем свои по statusId. ⚠️ `?projectId=` он
    НЕ поддерживает: возвращает пустой список, а не отказ, — фильтр, которого
    нет, выглядит как «связок нет». С 26.11 вместо этого — `statusId.in` по id
    колонок проекта (замер live: 77 связок за 1 запрос, совпадение с полным
    сканом точное; проба .qwen/tmp/probe-statusid-result.txt). Мёртвые связки
    этим фильтром невидимы (их statusId не в живых колонках) — на них
    dead_link_check() по задачам без живой связки.

    statuses/links — уже полученные колонки проекта и связки аккаунта. Раз
    связки общие на аккаунт, команде, обходящей несколько проектов (`ready`),
    незачем тянуть их заново на каждый: один запрос вместо N.
    """
    statuses = project_statuses(project_id) if statuses is None else statuses
    mine = {s["id"] for s in statuses}
    if links is None:
        links = ([] if not mine else in_list(
            "/kanban-task-status", "kanbanTaskStatuses",
            "statusId.in", mine))
    return {link["taskId"]: link["statusId"]
            for link in links
            if not link.get("removed") and link.get("statusId") in mine}


def dead_board_links(links, own_status_ids):
    """{taskId: statusId} — канбан-связки, чья колонка исчезла из трекера.

    Другой случай, чем «связки нет»: задача из приложения вообще не имеет
    канбан-связки и легитимно лежит в «Новые» (см. effective_column). Здесь
    связка ЕСТЬ, но указывает на колонку, которой больше нет в живых колонках
    проекта — инцидент 10-23: проект пересоздан в облаке, а связки смотрят на
    колонки прежнего воплощения. Такие задачи не должны попадать в очередь
    (T-ec4c39e1, поймано 10-24: заблокированная карта стояла в [todo]).

    Канбан-связка имеет детерминированный id `KTS-<taskId>`; связка системной
    доски «Сегодня» — `KTS-<taskId>-TODAY`, и она канбан-связкой не является.
    Удалённые (removed) связки в счёт не идут. Связки чужих проектов в результат
    попасть могут (эндпоинт общий на аккаунт) — вызывающий смотрит только свои
    задачи, поэтому это безвредно.
    """
    own = set(own_status_ids)
    return {l["taskId"]: l["statusId"]
            for l in links
            if not l.get("removed") and l.get("statusId") not in own
            and l.get("id") == f"KTS-{l['taskId']}"}


def dead_link_check(tasks, cmap, own_status_ids):
    """dead_board_links поверх ФИЛЬТРОВАННОГО скана (statusId.in), 26.11.

    Фильтр по живым колонкам не видит мёртвых связок — их statusId в живых
    колонках нет, и в отфильтрованный ответ они не попадают. Канбан-связка
    имеет детерминированный id `KTS-<taskId>`, поэтому подозрительных — задачи
    без живой связки в cmap — проверяем поимённо: ОДИН запрос `taskId.in` на
    всех (замер live 26.11: отвечает 200 со связками перечисленных задач,
    на несуществующем id — пусто; TODAY-связки отсекает id-паттерн
    dead_board_links). Бывает, что таких задач нет вообще — тогда запросов
    ноль.
    """
    missing = [t["id"] for t in tasks if t["id"] not in cmap]
    if not missing:
        return {}
    links = in_list("/kanban-task-status", "kanbanTaskStatuses",
                    "taskId.in", missing)
    return dead_board_links(links, own_status_ids)


# Голый `T-...` человеку бесполезен: открыть его нечем. Форматов два, оба
# подтверждены — веб-адрес прислал пользователь, схему нашли в бандле приложения
# (`singularityapp://?&page=any&id=${n}`, зарегистрирована в его Info.plist).
#
# Основной — веб: он кликается в любом чате и терминале и открывается с телефона.
# Схема `singularityapp://` работает только там, где стоит десктоп-приложение, и
# во многих интерфейсах вообще не кликабельна, поэтому её печатает только `show`.
TASK_LINK_WEB = "https://web.singularity-app.com/#/?&id={}"
TASK_LINK_APP = "singularityapp://?&page=any&id={}"

# Где ищется десктоп-приложение. Критерий — бандл на диске, а не обработчик
# схемы в LaunchServices: регистрация переживает удаление приложения в Корзину
# (10-17), и по ней схема выглядела бы рабочей, а клик давал диалог macOS
# «no application set to open the URL». Переменная — для тестов.
APP_PATHS = "/Applications/SingularityApp.app" + os.pathsep + "~/Applications/SingularityApp.app"


def app_installed():
    paths = os.environ.get("SINGULARITY_APP_PATHS", APP_PATHS).split(os.pathsep)
    return any(os.path.isdir(os.path.expanduser(p)) for p in paths if p)


def task_link(task_id):
    return TASK_LINK_WEB.format(task_id)


def task_link_app(task_id):
    """Схема — только если приложение стоит: иначе открыть её нечем."""
    return TASK_LINK_APP.format(task_id) if app_installed() else None


# «Была ли показана строка карты в человекочитаемом выводе этой команды» — main()
# по флагу допечатывает на stderr напоминание про «название + ссылка» (11-05: голые
# T-id из памяти уходили в чат, хотя каждая строка вывода несла название и ссылку).
# Ставят флаг brief() (строки board/ready/list/next/show), task_head() (отпечат
# команд-изменений) и отпечат `add` — ровно команды, чей вывод агент пересказывает.
_CARD_SHOWN = False


def mark_card_shown():
    global _CARD_SHOWN
    _CARD_SHOWN = True


def task_head(task_id, task):
    """Первая строка отчёта команды — название карточки, а не её id.

    Агент пересказывает человеку первую строку вывода, и «T-9a8d0419 закрыта»
    ему ничего не говорит: открыть карточку по id нечем. Поэтому строка
    начинается с названия, а ссылка (id в ней есть) — следом.
    """
    mark_card_shown()
    return f"«{task.get('title') or task_id}»"


def prio_of(t):
    """0 = высокий, поэтому `or 1` тут нельзя — ноль ложный."""
    p = t.get("priority")
    return 1 if p is None else int(p)


# Полдень UTC, а не полночь. Дата без времени — это КАЛЕНДАРНЫЙ день, и он не
# должен съезжать при переводе в зону: полночь по Москве — это 21:00 предыдущих
# суток по UTC. Полдень UTC держит тот же календарный день при сдвиге от -11:59
# до +11:59, то есть всюду, кроме крайних UTC+12…+14 (Новая Зеландия, Фиджи,
# Кирибати) — там в приложении дата покажется следующим днём. Единой точки,
# верной для всех зон, не существует: их диапазон 26 часов шире суток.
#
# Это защита на ЗАПИСИ и только на наших датах. Чужие (приложение и генератор
# серий пишут локальной полночью) защищены на ЧТЕНИИ — `local_date`, см. её
# docstring: срез строки там давал предыдущий день.
DATE_ONLY_TIME = "T12:00:00.000Z"
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Полный ISO-8601: дата, T или пробел, время, обязательная явная зона (Z или ±HH:MM).
# Дробная часть не фиксирована — в базе живут формы с 6, 3 и 0 знаками (api.md).
_ISO_DT_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?(\.\d+)?"
    r"(Z|[+-]\d{2}:?\d{2})$", re.I)

DATE_HELP = (
    "дата 2026-10-15 (станет полднем UTC того же дня) либо полный ISO-8601 "
    "с явной таймзоной: 2026-10-15T18:00:00.000Z, 2026-10-15T18:00:00+03:00")

START_HELP = ("дата старта: раньше неё задача не выдаётся в next, но с доски не "
              "пропадает — " + DATE_HELP)


def parse_date(raw, field="--deadline"):
    """Привести дату к тому виду, который API принимает, ЛИБО объяснить отказ.

    Разбор один на все датные поля задачи: `deadline` и `start` сервер принимает
    в одном и том же виде (api.md), и второй парсер означал бы два набора правил
    дополнения и два текста отказа, расходящихся с первой же правкой. Имя поля
    приходит параметром — только ради текста отказа.

    Голую дату `2026-10-15` сервер отвечает `400` — и это была не косметика: `add`
    падал сырым дампом ответа API, задача не создавалась (T-daa1e87c). Справка при
    этом обещала «ISO-дату», то есть ровно ту форму, которую сервер не берёт.

    Разбор здесь, ДО запроса: непонятный формат обязан ловиться локально, с
    примером в тексте, а не превращаться в дамп чужого ответа. Календарная
    корректность (`2026-02-30`, `2026-13-01`) проверяется тем же разбором —
    регулярка её не видит, а сервер видит и отвечает тем же 400.

    Возвращает строку для тела запроса; `None` — только для пустого ввода
    (`--deadline ''` = снять дедлайн), и отличать «снять» от «не трогать» обязан
    вызывающий, по `is None` самого аргумента.
    """
    raw = (raw or "").strip()
    if not raw:
        return None

    def bad(why):
        die(f"{field}: {why}\n  ожидается: {DATE_HELP}\n  получено: {raw}")

    if _DATE_ONLY_RE.match(raw):
        y, m, d = (int(x) for x in raw.split("-"))
        try:
            datetime.date(y, m, d)
        except ValueError as e:
            bad(f"такой даты нет в календаре ({e})")
        return raw + DATE_ONLY_TIME

    hit = _ISO_DT_RE.match(raw)
    if not hit:
        if re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d", raw):
            bad("нет таймзоны — сервер берёт только время с явной зоной "
                "(Z или ±HH:MM)")
        bad("не похоже ни на дату, ни на ISO-8601 datetime")
    y, m, d, hh, mm, ss, frac, zone = hit.groups()
    try:
        datetime.datetime(int(y), int(m), int(d), int(hh), int(mm), int(ss or 0))
    except ValueError as e:
        bad(f"такой даты/времени нет в календаре ({e})")
    if zone.upper() != "Z":
        off_h, off_m = int(zone[1:3]), int(zone[-2:])
        if off_h > 14 or off_m > 59:
            bad(f"таймзона {zone} вне диапазона ±14:00")
    # Полный ISO отдаём КАК ПРИСЛАЛИ: явная зона — это осознанный выбор автора,
    # и нормализовать её в UTC значило бы молча подменить то, что он написал.
    return raw


def date_instant(raw):
    """Датное поле задачи (`deadline`, `start`) как МОМЕНТ времени;
    `None` — пусто или не разбирается.

    Сверять сохранённое строкой нельзя: одно и то же время записывается
    по-разному (замер, api.md: в базе живут формы с 6, 3 и 0 знаками дробной
    части). Сегодня сервер отдаёт строку байт в байт как прислана — проверено
    на живом API, `+03:00` вернулся `+03:00`, — но подтверждение правки обязано
    переживать нормализацию зоны, иначе безобидное `18:00+03:00` -> `15:00Z`
    выглядело бы как «поле не изменилось» и роняло команду на ровном месте.
    """
    hit = _ISO_DT_RE.match((raw or "").strip())
    if not hit:
        return None
    y, m, d, hh, mm, ss, frac, zone = hit.groups()
    try:
        moment = datetime.datetime(int(y), int(m), int(d), int(hh), int(mm),
                                   int(ss or 0),
                                   int(float(frac or 0) * 1_000_000))
    except ValueError:
        return None
    if zone.upper() == "Z":
        shift = datetime.timedelta(0)
    else:
        sign = -1 if zone[0] == "-" else 1
        shift = sign * datetime.timedelta(hours=int(zone[1:3]),
                                          minutes=int(zone[-2:]))
    return moment.replace(tzinfo=datetime.timezone.utc) - shift


def local_date(raw):
    """Датное поле задачи как КАЛЕНДАРНАЯ ДАТА в зоне этой машины (ГГГГ-ММ-ДД).

    ⚠️ Срезать строку (`raw[:10]`) нельзя — это дата по UTC, а не та, которую
    человек видит в карточке. Замер по живой базе приложения (19.09.2026,
    2088 задач с `start`): 970 из них стоят ровно на `21:00:00Z` — это полночь
    по Москве (+03), то есть приложение хранит выбранный человеком ДЕНЬ как
    его локальную полночь в UTC. Срез такой строки даёт ПРЕДЫДУЩИЙ день.

    Чем это обошлось (T-d4d2eac7). Экземпляр повторяющейся серии несёт дату в
    том же `start`: у карточки `…-20260921` там `2026-09-20T21:00:00.000Z`.
    Срез давал `2026-09-20`, поэтому доска писала «начало 2026-09-20» на задаче
    21 сентября, а 20-го сравнение `start > today` становилось ложным и `next`
    выдавал её за сутки до срока — ровно «задача из будущего». Замер по той же
    базе: у 914 экземпляров серии из 967 суффикс id (`-ГГГГММДД`, день
    генерации) совпадает с ЛОКАЛЬНОЙ датой `start` и лишь у 4 — с UTC-датой.
    То есть локальная дата и есть то, что имеет в виду и человек, и приложение.

    Мы сами пишем дату полднем UTC (`DATE_ONLY_TIME`) именно чтобы день не
    съезжал; эта функция — та же защита на ЧТЕНИИ, в том числе для дат, которые
    писали не мы.

    Непонятную строку не выдумываем: возвращаем прежний срез — хуже, чем было,
    от этого не станет. Пусто -> None.
    """
    moment = date_instant(raw)
    if moment is None:
        return (raw or "").strip()[:10] or None
    return moment.astimezone().date().isoformat()


def field_applied(name, task, want):
    """Поле задачи в трекере уже равно тому, что мы хотим записать?

    Сверка по СМЫСЛУ поля, а не по «== из словаря»: у приоритета отсутствие
    значения означает «обычный» (`prio_of`), у датных полей сравниваются моменты
    времени, а не строки.
    """
    if name == "priority":
        return prio_of(task) == int(want)
    if name in ("deadline", "start"):
        return date_instant(task.get(name)) == date_instant(want)
    if name == "note":
        # Сверять дельту строкой нельзя: одна и та же заметка записывается
        # разными операциями (а сервер вправе их нормализовать). Значение имеет
        # текст, его человек и читает в карточке.
        return note_to_text(task.get("note")) == note_to_text(want)
    return task.get(name) == want


def field_show(name, value):
    """Значение поля так, как его читает человек."""
    if name == "priority":
        return prio_label(int(value)) if value is not None else "—"
    if name == "note":
        text = note_to_text(value).strip()
        return (f"«{text[:60]}…»" if len(text) > 60 else f"«{text}»") if text else "—"
    return value or "—"


# Имена полей в выводе — человеческие, в теле запроса — те, что понимает API.
FIELD_TITLES = {"priority": "приоритет", "deadline": "дедлайн", "group": "секция",
                "note": "заметка", "start": "дата старта"}


def start_after_deadline(task):
    """Старт позже дедлайна? Возвращает пару дат для сообщения, иначе `None`.

    Сочетание осмысленного смысла не имеет: до даты старта очередь задачу не
    выдаёт (`not_ready_reason`), а к этому дню дедлайн уже прошёл — то есть
    карточка просрочена раньше, чем её вообще можно взять. Обычно это описка
    (перепутанные флаги).

    И всё же это ПРЕДУПРЕЖДЕНИЕ, а не отказ. `set` меняет одно поле, второе
    лежит в трекере: отказ уронил бы законное `set --deadline` из-за старой даты
    старта — человек двигает дедлайн ближе именно потому, что срочно, и чинить
    ему в этот момент предлагалось бы не то. Данные при этом не портятся:
    очередь ведёт себя предсказуемо (не выдаёт до старта), просрочка видна на
    доске. Поэтому — заметная строка и ни одного заблокированного сценария.
    """
    s, d = date_instant(task.get("start")), date_instant(task.get("deadline"))
    if s and d and s > d:
        # Даты — локальные (`local_date`): текст предупреждения предлагает
        # готовую команду `set --start … --deadline …`, и UTC-срез подставил бы
        # в неё день, которого человек в карточке не видел.
        return local_date(task.get("start")), local_date(task.get("deadline"))
    return None


def warn_start_after_deadline(task, out=None):
    """Печатает предупреждение по ФАКТУ записанного — из перечитанной задачи,
    а не из того, что мы отправляли (AGENTS.md §4)."""
    hit = start_after_deadline(task)
    if hit:
        print(f"  ⚠ старт {hit[0]} позже дедлайна {hit[1]}: до {hit[0]} очередь "
              f"задачу не выдаст (next пропустит её как «начало {hit[0]}»), "
              "а дедлайн к этому дню уже пройдёт.\n"
              "    Если флаги перепутаны — поменяй местами: "
              f"sing.py set {task.get('id')} --start {hit[1]} --deadline {hit[0]}",
              file=out or sys.stdout)

def warn_review_start(task, out=None):
    """Дата старта на карточке «На проверке» ничего не отложит: `next` берёт только
    из очереди. Наблюдали в multihop (T-cf9a667a): карточку отправили на проверку
    со стартом 10.10, на который была назначена следующая работа, — 10.10 её никто
    бы не подхватил."""
    later = starts_later(task)
    if later:
        print(f"  ⚠ дата старта {later} на карточке «На проверке» не сработает: next "
              "берёт только из очереди и эту карточку не выдаст.\n"
              "    Работа на эту дату — отдельной карточкой: "
              f"sing.py add \"...\" --note \"...\" --start {later}",
              file=out or sys.stdout)


# Что сверяется до и после ЛЮБОЙ правки полей (`set_task_fields`): PATCH с лишним
# полем стирает состояние задачи, и ловится это только снимком. Команды со своим
# набором дополняют этот — `REGROUP_WATCHED`, `NOTE_WATCHED`.
SET_WATCHED = ("title", "checked", "journalDate", "complete", "projectId")


def project_groups(project_id):
    """Секции проекта. У каждого проекта есть безымянная fake-группа — она не секция."""
    return [g for g in paged("/task-group", "taskGroups", {"parent": project_id})
            if not g.get("removed") and not g.get("fake") and (g.get("title") or "").strip()]


def fake_group(project_id):
    """id безымянной служебной группы проекта — то самое «вне секций».

    «Вне секций» — это НЕ `null`: замер на живой задаче (2026-09-19) показал, что
    только что созданная задача уже лежит в `group=Q-…` служебной группы, а
    `PATCH {"group": null}` и `{"group": ""}` сервер отвергает — `400 Must start
    with one of: "Q-"`. Поэтому снятие секции = запись сюда этого id.

    Вычислять его нельзя (api.md): `Q-<projectId>` совпадает лишь у 9 служебных
    групп из 56, остальные — обычные `Q-<uuid>`. Только чтение списка.
    """
    hit = next((g for g in paged("/task-group", "taskGroups", {"parent": project_id})
                if not g.get("removed")
                and (g.get("fake") or not (g.get("title") or "").strip())), None)
    return hit["id"] if hit else None


def resolve_group(project_id, ref, create=False):
    if not ref:
        return None
    if ref.startswith("Q-"):
        return ref
    groups = project_groups(project_id)
    hit = next((g for g in groups
                if g["title"].strip().lower() == ref.strip().lower()), None)
    if hit:
        return hit["id"]
    if create:
        return request("POST", "/task-group",
                       body={"title": ref, "parent": project_id})["id"]
    known = ", ".join(f"«{g['title']}»" for g in groups) or "нет ни одной"
    die(f"Секция «{ref}» не найдена. Есть: {known}.\n"
        f"Завести: sing.py groups --create \"{ref}\"")


def project_notes(project_id):
    return [t for t in fetch_tasks(project_id)
            if t.get("isNote") and not t.get("removed") and not t.get("deleteDate")]


# В заголовке может лежать HTML: отправленное `banlist-ufm-cft.md` наблюдалось в
# базе как <a href="http://banlist-ufm-cft.md">…</a>. Это НЕ REST — пять проб через
# API вернули заголовки байт в байт; автолинковку делает клиент приложения при
# синхронизации, уже после создания. Поэтому сверять сразу после записи бесполезно:
# чистим на показе, чтобы HTML не лез в доску и в списки.
# Разворачиваем ТОЛЬКО ссылку, а не любые угловые скобки: в заголовках этого
# проекта `<details>` и `<ac:structured-macro>` — осмысленный текст задачи, и
# общий стрип тегов их съедал, превращая заголовок в «Live-check FR12:  → expand».
_LINK_RE = re.compile(r'<a\s[^>]*>(.*?)</a>', re.I | re.S)


def plain(s):
    return _LINK_RE.sub(r"\1", s or "")


PRIORITY_NAMES = {0: "высокий", 1: "обычный", 2: "низкий"}


def prio_label(p):
    """Метка приоритета для человека. «!» у высокого — чтобы он был виден в списке."""
    name = PRIORITY_NAMES.get(p, "?")
    return "!" + name if p == 0 else name


def brief(t, extra=""):
    mark_card_shown()
    # Дедлайн — тот же класс, что и `start`: приложение пишет его локальной
    # полночью (замер: `21:00:00Z` и `20:59:59Z` в живой базе), и UTC-срез
    # показывал бы предыдущий день. Дата берётся локальная — см. `local_date`.
    dl = f" дедлайн={local_date(t['deadline'])}" if t.get("deadline") else ""
    # Ссылка — в самой строке, в конце: вывод читающих команд пересказывают в
    # саммари человеку, и перевод id→ссылка, который делала модель, — ровно то,
    # что срывалось (10-10, саммари «Ждут от вас» голыми T-id). Хвост строки —
    # формат для разбора не ломает: id по-прежнему в начале.
    return (f"{t['id']}  [{prio_label(prio_of(t))}]{dl}  "
            f"{plain(t.get('title', ''))}{extra}  {task_link(t['id'])}")


# --------------------------------------------------------------------------- машинный вывод

# `--json` — один формат на все команды, которые что-то показывают.
#
# Чем обошлось его отсутствие (T-16593b9c, перенос backlog): сверить 30 созданных
# карточек с доской было нечем, и сверку писали регексом по человекочитаемому
# выводу — по префиксу `T-` и метке `[обычный]`. Такой парсер ломается от любой
# косметической правки формата, причём молча: выдаёт «не найдено 0» вместо отказа.
#
# Отсюда три правила, которые держат этот вывод пригодным для машины:
#   * объект задачи одинаков ВЕЗДЕ (task_json) — разный набор ключей у `list` и
#     `show` означал бы, что парсер всё равно пишется под конкретную команду;
#   * ключи присутствуют всегда, даже пустые — «то есть, то нет» заставляет
#     проверять каждое обращение;
#   * в stdout только JSON. Все предупреждения и подсказки уходят в stderr:
#     одна человеческая строка сверху — и `json.loads` падает на всём выводе.


def json_out(payload):
    """Единственная точка печати машинного вывода — чтобы форма была одна."""
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def tag_titles(tasks):
    """id тега -> заголовок, одним запросом на всю показываемую выборку.

    Справочник тегов в аккаунте один, у задачи лежат только их id. Если тегов нет
    ни на одной задаче — запроса не будет вовсе: доска нового проекта не должна
    дорожать ради колонки, которая всё равно окажется пустой.
    """
    if not any(t.get("tags") for t in tasks):
        return {}
    return {tg["id"]: (tg.get("title") or "") for tg in paged("/tag", "tags")}


def task_tags(task, titles):
    """Теги задачи ЗАГОЛОВКАМИ, по алфавиту. Неизвестный id остаётся id-ом:
    молча потерять чужой тег дороже, чем показать его сырым."""
    return sorted(titles.get(x, x) for x in (task.get("tags") or []))


def group_titles(project_id):
    """id секции -> название. Запрос делается только ради `--json`."""
    return {g["id"]: g["title"] for g in project_groups(project_id)}


def checklist_json(items):
    """Чек-лист машинно: номер тот же, что в выводе `show`/`next` (см. checklist_items)."""
    return [{"n": n, "id": c.get("id"), "title": plain(c.get("title", "")),
             "done": item_done(c)} for n, c in enumerate(items, 1)]


def task_json(task, role=None, column_name=None, tags=(), group_title=None,
              open_children=0, not_ready=None, **extra):
    """Задача одним и тем же объектом во всех командах с `--json`.

    Каждая пометка, которую человек видит текстом, здесь — отдельное поле, иначе
    машинный вывод беднее человеческого и парсить всё равно приходится строки:

        ✓                    -> done            (в дневнике)      -> journal
        [отложена]           -> deferred        [начало ГГГГ-ММ-ДД] -> start
        [ждёт подзадач: N]   -> openChildren    ⚠ ВНЕ КОЛОНОК     -> column: null
        повторяющаяся        -> recurring

    `notReady` — та же причина словами, ровно как её печатает `next`; поля рядом
    позволяют не разбирать её текст.

    `column` — РОЛЬ скилла (todo/doing/…), а не название колонки в трекере:
    название человек меняет в приложении, роль — контракт скилла. Название лежит
    рядом, в `columnName`.
    """
    prio = prio_of(task)
    # «Ничего нет» в машинном выводе выглядит одинаково — `null`. API отдаёт
    # отсутствующего родителя пустой строкой (замер на живой задаче: parent=""),
    # и отличать `""` от `null` пришлось бы каждому, кто это читает.
    empty = lambda v: v or None          # noqa: E731 — короче именованной функции
    d = {
        "id": task.get("id"),
        "title": plain(task.get("title", "")),
        "column": role,
        "columnName": column_name,
        "project": task.get("projectId"),
        # id группы отдаётся как есть; groupTitle=None при непустом group значит
        # безымянную fake-группу проекта, то есть «вне секций» (см. project_groups)
        "group": empty(task.get("group")),
        "groupTitle": group_title,
        "tags": list(tags),
        "priority": prio,
        "priorityName": PRIORITY_NAMES.get(prio, "?"),
        "deadline": empty(task.get("deadline")),
        "done": int(task.get("checked") or 0) == 1,
        "journal": bool(task.get("journalDate")),
        "deferred": bool(task.get("deferred")),
        # Ровно та дата, что стоит в пометке `[начало ГГГГ-ММ-ДД]` и по которой
        # решает `next` (локальная, не UTC-срез) — иначе машинный вывод спорил
        # бы с человеческим и с поведением очереди.
        "start": local_date(task.get("start")),
        "openChildren": open_children,
        "recurring": task.get("recurrence") is not None,
        "notReady": not_ready,
        "parent": empty(task.get("parent")),
        "url": task_link(task.get("id")),
    }
    d.update(extra)
    return d


# --------------------------------------------------------------------------- команды


# Название пробной задачи для `doctor --write`. Говорит само за себя: если уборка
# всё-таки не отработает, человек увидит на доске не загадочный «test», а объяснение.
PROBE_TITLE = "sing.py doctor --write: проба записи (удаляется сразу)"
PROBE_MARK = "проба записи doctor --write"


def _check(results, label, ok, detail=""):
    """Записать и напечатать результат одного шага пробы."""
    results.append((label, bool(ok)))
    print(f"  {'✓' if ok else '✗'} {label:<22} {detail}")
    return bool(ok)


def doctor_write_steps(cfg, results, probe):
    """Шаги пробы записи. Каждый шаг проверяется ПЕРЕЧИТЫВАНИЕМ состояния.

    HTTP-код здесь ничего не доказывает: этот API умеет ответить 200, ничего не
    сделав (`change-column` на системных колонках — ровно такой случай).
    """
    created = request("POST", "/task", body={"title": PROBE_TITLE,
                                             "projectId": cfg["projectId"]})
    probe["task"] = (created or {}).get("id")
    tid = probe["task"]
    back = request("GET", f"/task/{tid}", soft=True) if tid else None
    if not _check(results, "POST /task",
                  back and back.get("projectId") == cfg["projectId"]
                  and back.get("title") == PROBE_TITLE,
                  f"{tid} создана и перечитана в проекте" if back
                  else "задача не создалась — прав на запись нет"):
        return

    request("PATCH", f"/task/{tid}",
            body={"note": note_append(back.get("note"), PROBE_MARK)})
    note = note_to_text((request("GET", f"/task/{tid}", soft=True) or {}).get("note"))
    _check(results, "PATCH /task", PROBE_MARK in note,
           "заметка записалась и прочиталась обратно" if PROBE_MARK in note
           else "заметка не изменилась (ответ мог быть 200)")

    # todo -> wip -> todo: move_to_column сам перечитывает связку и падает,
    # если перенос не применился, — SystemExit ловится уровнем выше.
    pid = cfg["projectId"]
    move_to_column(tid, col_id(cfg, "todo"), project_id=pid)
    move_to_column(tid, col_id(cfg, "wip"), project_id=pid)
    move_to_column(tid, col_id(cfg, "todo"), project_id=pid)
    _check(results, "канбан-связка", task_column(tid) == col_id(cfg, "todo"),
           "todo → wip → todo, колонка перечитана после каждого шага")

    item = request("POST", "/checklist-item",
                   body={"parent": tid, "title": PROBE_MARK, "parentOrder": 0})
    probe["item"] = (item or {}).get("id")
    listed = [c["id"] for c in paged("/checklist-item", "checklistItems", {"parent": tid})
              if not c.get("removed")]
    _check(results, "чек-лист", probe["item"] and probe["item"] in listed,
           f"пункт {probe['item']} создан и виден в задаче" if probe["item"] in listed
           else "пункт не появился в задаче")

    request("POST", f"/task/{tid}/complete")
    checked_on = int((request("GET", f"/task/{tid}", soft=True) or {}).get("checked") or 0)
    request("POST", f"/task/{tid}/uncomplete")
    checked_off = int((request("GET", f"/task/{tid}", soft=True) or {}).get("checked") or 0)
    _check(results, "complete/uncomplete", checked_on == 1 and checked_off == 0,
           f"checked {checked_on} → {checked_off}")


def doctor_write_cleanup(results, probe):
    """Убрать пробу и УБЕДИТЬСЯ, что её больше нет. Вызывается всегда, из finally."""
    if probe.get("item"):
        request("DELETE", f"/checklist-item/{probe['item']}", soft=True)
    tid = probe.get("task")
    if not tid:
        return
    request("DELETE", f"/task/{tid}", soft=True)
    left = request("GET", f"/task/{tid}", soft=True)
    gone = left is None or left.get("removed") or left.get("deleteDate")
    _check(results, "уборка пробы", gone,
           "DELETE /task, задача больше не отдаётся — доска как была" if gone
           else f"ПРОБА ОСТАЛАСЬ НА ДОСКЕ: {tid} — удалить руками")


def doctor_write(cfg):
    """`--write`: честно проверить права на запись, а не только на чтение.

    Токен может быть read-only, и тогда всё ломается позже — на первом `start`,
    посреди работы. Проба живёт секунды и удаляется в том же заходе.
    """
    print("\nПрава на ЗАПИСЬ (--write): пробная задача создаётся и удаляется здесь же")
    results, probe = [], {"task": None, "item": None}
    try:
        doctor_write_steps(cfg, results, probe)
    except SystemExit:
        # die() уже написал причину в stderr; прерываться нельзя — надо убрать пробу
        _check(results, "проба записи", False, "прервана ошибкой API (сообщение выше)")
    except Exception as e:                       # уборка важнее красивого traceback
        _check(results, "проба записи", False, f"прервана: {type(e).__name__}: {e}")
    finally:
        doctor_write_cleanup(results, probe)
    ok = sum(1 for _, good in results if good)
    if ok == len(results):
        print(f"✓ токен умеет писать: {ok} из {len(results)} проверок")
        return
    failed = ", ".join(label for label, good in results if not good)
    die(f"✗ запись прошла {ok} из {len(results)} проверок; не прошли: {failed}\n"
        "  Права токена правятся только пересозданием токена "
        "(me.singularity-app.com → API).")


def cmd_doctor(args):
    # Источник токена называется ДО запроса к API. Иначе единственным, что видит
    # человек в ограниченной среде, остаётся отказ get_token — и «Keychain закрыт
    # песочницей» неотличимо от «токена нет». Сам токен не печатается.
    src, status = token_source()
    if src is None:
        die(token_problem(status))
    print(f"✓ токен: {src}")
    if status in (KC_DENIED, KC_NO_SECURITY):
        # Токен взялся из запасного источника, а Keychain при этом молчит:
        # без этой строки расхождение всплывёт только на чужой машине.
        print(f"  ⚠ Keychain недоступен: {KC_DIAGNOSIS[status][0]}")
    projects = paged("/project", "projects", limit=5)
    print(f"✓ токен рабочий, доступно проектов (первая страница): {len(projects)}")
    cfg, path = load_config(required=False)
    if not cfg:
        print("· репозиторий не привязан — запусти init")
        if getattr(args, "write", False):
            die("Проверять запись негде: проба создаётся в привязанном проекте.", 2)
        return
    print(f"✓ привязка: {path}")
    print(f"  проект: {cfg.get('projectTitle')} ({cfg['projectId']})")
    statuses = [s for s in project_statuses(cfg["projectId"]) if not s.get("removed")]
    live = {s["id"]: s["name"] for s in statuses}
    for role in COLUMN_ORDER:
        cid = (cfg.get("columns") or {}).get(role)
        # Два разных диагноза, и путать их дорого: «пропала в трекере» отправляет
        # искать, кто удалил колонку, хотя в привязке её id не было никогда —
        # колонка при этом может спокойно жить на доске (её видно в board,
        # в блоке «КОЛОНКИ МИМО ПРИВЯЗКИ»).
        if not cid:
            print(f"  ✗ {role:8} -> НЕТ В ПРИВЯЗКЕ — роли нет в {CONFIG_NAME}")
            continue
        mark = "✓" if cid in live else "✗"
        print(f"  {mark} {role:8} -> {live.get(cid, 'КОЛОНКА ПРОПАЛА В ТРЕКЕРЕ')}")
    # Связки на колонку, исчезнувшую из трекера: такие задачи не в «Новые» и
    # next их не выдаёт — доска показывает их отдельно (T-ec4c39e1).
    # Таблица связок общая на аккаунт, а dead_board_links отбирает только по
    # колонкам: без пересечения с задачами проекта в счёт попали бы живые
    # связки ВСЕХ остальных проектов (T-7232ff76: 1392 вместо 0 в wt_manager).
    links = paged("/kanban-task-status", "kanbanTaskStatuses", {})
    own_tasks = {t["id"] for t in board_tasks(cfg["projectId"])}
    dead = {tid: cid for tid, cid in dead_board_links(
        links, {s["id"] for s in statuses}).items() if tid in own_tasks}
    if dead:
        print(f"  ⚠ мёртвых связок: {len(dead)} — канбан-связка смотрит на колонку, "
              "которой больше нет в трекере."
              "\n     такие задачи не в «Новые» и не выдаются next; доска их помечает."
              "\n     починить: sing.py move <id> <роль>")
    used_ids = set((cfg.get("columns") or {}).values())
    # Проверка по именам ловит «В работе» ×2, но пропускает главный случай: своя
    # «К работе» и системная «Новые» — тот же смысл, разные имена. Поэтому судим
    # по роли: системная колонка роли живёт, а скилл под эту роль взял другую.
    suspect = {}
    for role, suf in SYSTEM_SUFFIX.items():
        sys_id = f"KS-{cfg['projectId']}{suf}"
        if sys_id in live and (cfg.get("columns") or {}).get(role) != sys_id:
            suspect[role] = sys_id
    seen = {}
    for cid, name in live.items():
        seen.setdefault(name.strip().lower(), []).append(cid)
    dups = {n: ids for n, ids in seen.items() if len(ids) > 1}
    if suspect or dups:
        print("  ⚠ доска раздвоена: рядом с колонками скилла живут системные.")
        for role, sys_id in sorted(suspect.items()):
            print(f"      роль {role:8} скилл держит {(cfg.get('columns') or {}).get(role)}"
                  f" «{live.get((cfg.get('columns') or {}).get(role))}», "
                  f"а системная {sys_id} «{live[sys_id]}» стоит рядом")
        for name, ids in dups.items():
            for cid in ids:
                mark = " (используется скиллом)" if cid in used_ids else ""
                print(f"      одинаковое имя «{name}»: {cid}{mark}")
        print("      системные колонки удалить нельзя — чинится переездом задач на "
              "них и удалением своих (см. README, раздел про раздвоенную доску).")
    # Порядок колонок виден только по числам: имена на доске те же, а роли идут
    # не подряд. Доски, разложенные прежними версиями скилла на свежем проекте,
    # живут именно так — «На проверке» стоит на месте «В работе».
    order_problems = column_order_problems(cfg.get("columns") or {}, statuses)
    if order_problems:
        print("  ⚠ порядок колонок нарушен: роли идут не todo → wip → review → done → blocked.")
        for p in order_problems:
            print(f"      {p}")
        print("      чинится повторным init --apply: он раздвигает соседей "
              f"шагом {COLUMN_ORDER_GAP} и ставит роли по порядку.")
    try:
        if getattr(args, "write", False):
            doctor_write(cfg)
    finally:
        # Именно finally: когда проба записи упала на `429`, остаток по ручкам —
        # первое, что объясняет причину. Потерять его вместе с выходом нельзя.
        doctor_limits()


def doctor_limits():
    """Остаток лимита по ручкам — из ответов, которые doctor и так сделал.

    Ни одного запроса ради самого учёта: числа приходят заголовками на каждом
    успешном ответе. Поэтому и список ручек тут ровно тот, куда doctor сходил.

    Оговорка в шапке не украшение: счётчик общий на токен, и параллельные
    сессии тратят его молча. Наше число — потолок (на сервере не больше,
    может быть меньше), а не остаток «на самом деле».
    """
    lines = rate_report()
    if not lines:
        return
    print("\nОстаток лимита по ручкам (100 запросов в минуту и 1000 в час НА РУЧКУ).")
    print("  Числа — из ответов этого запуска; счётчик общий на токен, параллельные")
    print("  сессии тратят его тоже, поэтому это потолок, а не точный остаток.")
    for bucket, text in lines:
        print(f"  {bucket:<28} {text}")


def cmd_projects(args):
    projects = all_projects()
    root = resolve_root(projects)
    items = [p for p in projects
             if p["id"] != root["id"]
             and any(x["id"] == root["id"] for x in project_chain(p["id"], projects))]
    if args.json:
        # Раньше здесь печатался сырой ответ API — полсотни служебных полей, из
        # которых осмысленны четыре, и ни одного вычисленного (глубина, архив).
        # Машинный вывод обязан быть контрактом скилла, а не транзитом чужой схемы:
        # поля API меняются на их стороне и молча ломают того, кто их читал.
        json_out([{"id": p["id"], "title": p.get("title", ""),
                   "parent": p.get("parent"),
                   "depth": max(len(project_chain(p["id"], projects)) - 2, 0),
                   "archived": bool(p.get("journalDate"))}
                  for p in sorted(items, key=lambda x: x.get("title", ""))])
        return
    print(f"Доступные проекты — только внутри «{root['title']}» ({root['id']}):")
    for p in sorted(items, key=lambda x: x.get("title", "")):
        arch = " (архив)" if p.get("journalDate") else ""
        depth = len(project_chain(p["id"], projects)) - 2
        print(f"  {'  ' * max(depth, 0)}{p['id']}  {p.get('title', '')}{arch}")
    hidden = len(projects) - len(items) - 1
    if hidden > 0:
        print(f"\nСкрыто вне области действия скилла: {hidden}")


def plan_columns(project_id, names, existing, own_columns, plan):
    """Разложить роли по колонкам проекта: что переиспользовать, что создать.

    Считается ТОЛЬКО когда проект уже существует — id системных колонок выводится
    из id проекта, и до его создания их не от чего вычислять.
    """
    by_id = {s["id"]: s for s in existing}
    mapping, to_create, missing_system = {}, [], []
    for role in COLUMN_ORDER:
        want = names[role]
        # 1) системная колонка проекта — приоритет, даже если GET её ещё не отдал
        sys_id = system_status_id(project_id, role)
        sys_col = by_id.get(sys_id)
        if sys_id and not sys_col:
            # список мог её не отдать — спрашиваем напрямую по id
            sys_col = request("GET", f"/kanban-status/{sys_id}", soft=True)
        # 2) иначе колонка с нужным названием
        hit = next((s for s in existing
                    if s["name"].strip().lower() == want.strip().lower()), None)
        if sys_col:
            mapping[role] = sys_id
            plan.append(f"ИСПОЛЬЗОВАТЬ системную колонку «{sys_col.get('name')}» (роль {role})")
        elif hit:
            mapping[role] = hit["id"]
            plan.append(f"ИСПОЛЬЗОВАТЬ колонку «{hit['name']}» (роль {role})")
        else:
            if sys_id:
                missing_system.append(role)
            to_create.append((role, want))
            plan.append(f"СОЗДАТЬ колонку «{want}» (роль {role})")

    # Системные колонки (todo/wip/done) появляются не всегда сразу: в проекте,
    # заведённом в приложении и пока пустом, их нет — а через минуту клиент их
    # досоздаёт. Если сейчас создать свои, доска раздвоится: наблюдали на живой
    # сессии — init в 14:17:34 создал пять колонок, приложение в 14:18:17 добавило
    # свои три, и на доске стало две «В работе» и две «Готово» с одинаковым порядком.
    #
    # Сделать это автоматически нельзя, и это ЗАМЕРЕНО, а не предположено
    # (tools/check-kanban-lazy.py, разбор — references/api.md):
    #   · POST /kanban-status со своим `id` -> 400 «property id should not exist»:
    #     занять детерминированный KS-<pid>-TODO заранее невозможно;
    #   · POST /kanban-task-status на несуществующую колонку -> 400 «Kanban status
    #     not found»: отложенная привязка «id запишем, колонки появятся потом» даёт
    #     нерабочую доску, а не терпеливую;
    #   · DELETE системной колонки -> 403 «Cannot delete default columns»: ошибку
    #     потом не убрать.
    # Значит, единственная защита — не начинать. Зато у проекта, созданного через
    # API (в том числе самим `init --apply`), все три системные колонки есть сразу,
    # и ручное переключение режима не нужно вовсе — это и есть короткий путь.
    if missing_system and not own_columns:
        die("Канбан проекта ещё не развёрнут: системных колонок "
            + ", ".join(f"«{names[r]}» ({r})" for r in missing_system) + " нет.\n"
            "  Создать свои поверх — значит получить доску-двойник: приложение "
            "досоздаст системные позже (замер: через 43 с), и они встанут рядом "
            "с одинаковыми именами.\n"
            "  Развернуть их за тебя нельзя, это замер, а не осторожность: свой id "
            "колонке API не даёт (400 «property id should not exist»), ссылка на "
            "ещё не созданную колонку отвергается (400 «Kanban status not found»), "
            "а системную колонку не удалить (403 «Cannot delete default columns»).\n"
            "  Что делать — любое из двух:\n"
            "    · пусть проект заведёт сам init: у созданного через API все три "
            "системные колонки есть сразу, режим руками переключать не надо —\n"
            f'        sing.py init --project "<название нового проекта>" --apply\n'
            "    · открой ЭТОТ проект в приложении (или заведи в нём любую задачу), "
            "дай синхронизироваться и повтори init.\n"
            "  Осознанно хочешь свои колонки вместо системных — явно: --own-columns.")
    return mapping, to_create


def _git_out(root, *args):
    """Вывод git-команды строкой или None, если git не ответил."""
    try:
        r = subprocess.run(["git", "-C", root, *args],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    out = (r.stdout or "").strip()
    return out or None


def git_main_worktree(path="."):
    """Корень ОСНОВНОГО рабочего дерева репозитория и признак worktree.

    Возвращает `(root, is_linked_worktree)`; `(None, False)` — если это не git.

    В подключённом worktree `--show-toplevel` отдаёт каталог самого worktree, а он
    называется по ВЕТКЕ (`.claude/worktrees/se-aeza-timeout-963b4c`), а не по
    репозиторию. Поймано на живой сессии: `init` в worktree репозитория multihop
    напечатал план «СОЗДАТЬ проект se-aeza-timeout-963b4c», хотя проект multihop
    существовал и привязаться надо было к нему.

    Основное дерево считается от ОБЩЕГО служебного каталога (`--git-common-dir`):
    у подключённого worktree он указывает на `<основное дерево>/.git`, тогда как
    `--git-dir` — на `<общий>/worktrees/<имя>`. Совпали — мы в основном дереве.
    """
    root = os.path.abspath(path)
    top = _git_out(root, "rev-parse", "--show-toplevel")
    if not top:
        return None, False
    common = _git_out(root, "rev-parse", "--git-common-dir")
    git_dir = _git_out(root, "rev-parse", "--git-dir")
    if not common or not git_dir:
        return top, False
    # git печатает пути относительно своего cwd, а это `root` из-за `-C`
    common_abs = os.path.realpath(os.path.join(root, common))
    git_abs = os.path.realpath(os.path.join(root, git_dir))
    if common_abs == git_abs:
        return top, False
    # `<основное дерево>/.git` -> основное дерево; голый `repo.git` -> `repo`
    base = os.path.basename(common_abs)
    if base == ".git":
        return os.path.dirname(common_abs), True
    if base.endswith(".git"):
        return common_abs[: -len(".git")].rstrip(os.sep), True
    return common_abs, True


def repo_project_name(path="."):
    """Имя проекта по умолчанию — имя каталога репозитория.

    Спрашивать его у человека незачем: в подавляющем большинстве случаев проект
    называется как репозиторий, а промпт, где надо что-то подставить руками,
    подставляют неправильно или забывают.

    В git worktree берётся имя ОСНОВНОГО рабочего дерева: имя каталога worktree —
    это имя ветки, и проект по нему получился бы одноразовым (см.
    `git_main_worktree`).
    """
    root = os.path.abspath(path)
    main, _ = git_main_worktree(root)
    if main:
        root = main
    return os.path.basename(root.rstrip(os.sep))


def is_git_repo(path="."):
    """Проверить, является ли путь частью git-репозитория."""
    root = os.path.abspath(path)
    res = subprocess.run(["git", "-C", root, "rev-parse", "--is-inside-work-tree"],
                         capture_output=True, text=True)
    return res.returncode == 0 and res.stdout.strip() == "true"


def has_logs_or_journal(path="."):
    """Проверить, есть ли в каталоге журнал решений (JOURNAL.md) или файлы логов."""
    root = os.path.abspath(path)
    if os.path.exists(os.path.join(root, "JOURNAL.md")) or os.path.exists(os.path.join(root, "logs")):
        return True
    try:
        for item in os.listdir(root):
            if item.endswith(".log") or item.endswith("_LOG.md"):
                return True
    except OSError:
        pass
    return False


DEFAULT_PROJECT_TASKS = [
    {
        "title": "Удалить влитые и устаревшие ветки в локальном и удалённом репозитории",
        "column": "todo",
        "git_only": True,
        "note": (
            "Что сделать:\n"
            "1. Проверить статус веток через git branch -a и их смерженность с main.\n"
            "2. Удалить смерженные локальные ветки через git branch -d.\n"
            "3. Удалить смерженные удаленные ветки через git push origin --delete (если есть).\n"
            "4. Если ветка не смержена, но устарела/брошена — согласовать или удалить через -D.\n\n"
            "Критерий готовности:\n"
            "git branch -a содержит только ветку main (и актуальные рабочие ветки при их наличии)."
        ),
    },
    {
        "title": "Выполнить ротацию логов проекта",
        "column": "todo",
        "logs_or_git": True,
        "note": (
            "Что сделать:\n"
            "1. Проверить размер и дату записей в логах и журнале проекта (JOURNAL.md, каталоги logs/ и runtime-логи).\n"
            "2. Для разросшихся текстовых логов/журнала перенести устаревшие записи (старше 7-14 дней) в архивные файлы (например, по неделям/месяцам в archive/).\n"
            "3. Для файлов, в которые пишет работающий процесс, применять copy-truncate (не mv), чтобы не сломать запись в дескриптор открытого файла.\n"
            "4. Убедиться, что основной файл содержит только актуальный контекст, а архивные записи сохранены без потерь.\n\n"
            "Критерий готовности:\n"
            "Размер основного лога/журнала уменьшен до актуального окна, старые записи сохранены в архиве, активные процессы продолжают писать без сбоев."
        ),
    },
]


def plan_default_tasks(existing_tasks, is_git, has_logs=True, no_tasks=False):
    """Определить список обязательных задач для проекта.

    Идемпотентно: если задача с таким заголовком уже есть в проекте (открыта,
    закрыта или оформлена шаблоном повторяющейся серии), она не дублируется.
    Задачи с git_only=True создаются только в git-репозиториях.
    Задачи с logs_or_git=True создаются, если есть git или логи/журнал.
    """
    if no_tasks:
        return [], []
    plan_lines = []
    to_create = []
    for tdef in DEFAULT_PROJECT_TASKS:
        title = tdef["title"]
        if tdef.get("git_only") and not is_git:
            continue
        if tdef.get("logs_or_git") and not (is_git or has_logs):
            continue
        already = any(same_title(t.get("title"), title) for t in existing_tasks)
        if already:
            plan_lines.append(f"ПРОПУСТИТЬ задачу «{title}» (уже есть в проекте)")
        else:
            plan_lines.append(f"СОЗДАТЬ задачу «{title}» (роль {tdef['column']})")
            to_create.append(tdef)
    return plan_lines, to_create


# Правило «работа идёт по доске» кладётся в правила самого репозитория: агент,
# зашедший в него, должен узнать о доске оттуда, а не от человека в каждом промпте.
# AGENTS.md читают Codex, OpenCode, Antigravity и Qwen; Claude Code читает CLAUDE.md,
# поэтому рядом заводится заглушка-ссылка — но ТОЛЬКО если её ещё нет: чужие правила
# перезаписывать нельзя.
AGENTS_MARK = "<!-- singularity-tasks: работа по доске -->"


def agents_rule_text(project_title, cfg_path, repo_root):
    rel = os.path.relpath(cfg_path, repo_root)
    return f"""{AGENTS_MARK}
## Задачи — на доске трекера

Работа в этом репозитории ведётся по доске SingularityApp, проект «{project_title}»
(привязка — `{rel}`). Правила и команды — в скилле `singularity-tasks`, его `SKILL.md`.

- До любых правок — `sing.py board`. Работа берётся из очереди: `next` → `start --plan`
  → … → `done --report`. Задача не отражена на доске — её как будто не было.
- Работа не из очереди (нашёл попутно, попросили в чате) — сначала `add` с описанием,
  потом `start`. Заводить задачу задним числом поздно: в очереди могла уже лежать
  карточка ровно про это, с готовой постановкой.
- Не заканчивать сессию с задачей в колонке «В работе».
"""


def ensure_agents_rule(repo_root, project_title, cfg_path, apply=False, plan=None):
    """Прописать правило в AGENTS.md репозитория. Идемпотентно.

    Возвращает список сделанного (или запланированного). Существующий текст не
    трогает — дописывает в конец; повторный запуск ничего не добавляет.
    """
    done = []
    agents = os.path.join(repo_root, "AGENTS.md")
    block = agents_rule_text(project_title, cfg_path, repo_root)
    have = ""
    if os.path.exists(agents):
        with open(agents, encoding="utf-8") as f:
            have = f.read()
    if AGENTS_MARK not in have:
        done.append(("ДОПИСАТЬ правило работы по доске в " if have else
                     "СОЗДАТЬ ") + agents)
        if apply:
            with open(agents, "a", encoding="utf-8") as f:
                f.write(("\n" if have and not have.endswith("\n") else "") +
                        ("\n" if have else "") + block)
            with open(agents, encoding="utf-8") as f:
                if AGENTS_MARK not in f.read():
                    die(f"{agents}: правило не записалось.")

    claude = os.path.join(repo_root, "CLAUDE.md")
    if not os.path.exists(claude):
        done.append(f"СОЗДАТЬ {claude} — заглушка @AGENTS.md (Claude Code читает её)")
        if apply:
            with open(claude, "w", encoding="utf-8") as f:
                f.write("@AGENTS.md\n")
    elif "AGENTS.md" not in open(claude, encoding="utf-8").read():
        # чужой файл не трогаем: там могут быть правила, которые не наши
        done.append(f"⚠ {claude} существует и не ссылается на AGENTS.md — "
                    "Claude Code правило про доску не увидит, поправьте руками")
    if plan is not None:
        plan.extend(d for d in done)
    return done


def refuse_guessed_project(title, root_title):
    """Единственный текст отказа «проект по угаданному имени не создаю».

    Один текст на оба режима намеренно: сухой прогон и `--apply` обязаны говорить
    одно и то же. Разошлись они ровно потому, что жили в разных местах.
    """
    return (f"Проекта «{title}» в «{root_title}» нет, а имя я угадал по "
            "каталогу репозитория.\n"
            "  Создавать проект по догадке не буду — назови явно:\n"
            f'    sing.py init --project "{title}" --apply\n'
            "  Либо укажи существующий: sing.py projects")


def cmd_init(args):
    """По умолчанию — сухой прогон: показывает план, ничего не меняет."""
    guessed = not args.project
    if guessed:
        # Уже привязанный репозиторий: проект берём из привязки, а не из имени
        # каталога. Каталог и проект называются одинаково не всегда, и повторный
        # init (например, чтобы дописать правило в AGENTS.md) не должен уводить
        # репозиторий на другой проект или упираться в «проекта нет».
        bound = find_config(os.path.abspath(args.path))
        if bound and bound.startswith(os.path.abspath(args.path) + os.sep):
            with open(bound, encoding="utf-8") as f:
                known = json.load(f)
            args.project = known.get("projectId") or known.get("projectTitle") or ""
            guessed = not args.project
            if args.project:
                print(f"Репозиторий уже привязан — беру проект из {os.path.relpath(bound, args.path)}: "
                      f"«{known.get('projectTitle') or args.project}»")
        if not args.project:
            args.project = repo_project_name(args.path)
            _, in_worktree = git_main_worktree(os.path.abspath(args.path))
            if in_worktree:
                print(f"Проект не указан, и это git worktree — имя беру по основному "
                      f"рабочему дереву: «{args.project}» "
                      f"(каталог worktree назван по ветке, проект по нему был бы лишним)")
            else:
                print(f"Проект не указан — беру имя репозитория: «{args.project}»")
    projects = all_projects()
    root = resolve_root(projects)
    # искать только среди подпроектов корня — тёзка снаружи не должен даже находиться
    allowed = projects_in_scope(projects)
    matches = match_projects(args.project, allowed)
    if len(matches) > 1:
        die("Под запрос подходит несколько проектов:\n  " +
            "\n  ".join(f"{p['id']}  {p['title']}" for p in matches))
    target = matches[0] if matches else None
    if not target and args.project.startswith("P-"):
        assert_allowed(args.project, "проект")  # выдаст внятный отказ

    if not target:
        # тёзка корня сломал бы resolve_root — второй проект с тем же названием
        if args.project.strip().lower() == root["title"].strip().lower():
            die(f"«{root['title']}» — корневой проект области. Ни работать в нём, ни "
                "заводить проект с таким же названием нельзя: по названию ищется сам корень.")
        # проект с таким названием есть, но вне области — это отказ, а не повод
        # создать одноимённый внутри
        outside = [p for p in projects
                   if p.get("title", "").strip().lower() == args.project.strip().lower()]
        if outside:
            assert_allowed(outside[0]["id"], "проект")

    # Привязка к существующему проекту — рутина; создание нового в трекере человека
    # рутиной не является. По УГАДАННОМУ имени не создаём: иначе опечатка в имени
    # каталога или запуск не в том месте тихо заводят лишний проект. Проверено на
    # себе: повторный `init --apply` без --project из каталога проверки создал в
    # трекере проект «init-proba» вместе с колонками.
    #
    # Отказ считается ДО плана и печатается в обоих режимах из одного текста: раньше
    # сухой прогон обещал «СОЗДАТЬ проект», а `--apply` по тому же вводу отказывал, —
    # план, расходящийся с поведением, читают как разрешение (поймано в worktree
    # репозитория multihop). Заодно это экономит запросы: колонки и задачи
    # несуществующего проекта спрашивать не у кого.
    if not target and guessed:
        if not args.apply:
            print("\nПлан (ничего не изменено, добавь --apply):")
            print(f"  · ОТКАЗАТЬСЯ создавать проект «{args.project}»: "
                  "имя угадано по каталогу, --apply его не создаст")
            print("  Дальше не произойдёт ничего: без проекта нет ни колонок, "
                  "ни привязки, ни обязательных задач.")
            print(refuse_guessed_project(args.project, root["title"]), file=sys.stderr)
            return
        die(refuse_guessed_project(args.project, root["title"]))

    plan = []
    if not target:
        plan.append(f"СОЗДАТЬ проект «{args.project}» внутри «{root['title']}»")
        existing = []
    else:
        print(f"Проект: {target['title']} ({target['id']})")
        existing = [s for s in project_statuses(target["id"]) if not s.get("removed")]
        if existing:
            print("Колонки в трекере: " + ", ".join(s["name"] for s in existing))

    names = dict(DEFAULT_COLUMNS)
    if args.columns:
        names.update(json.loads(args.columns))

    if target:
        mapping, to_create = plan_columns(target["id"], names, existing,
                                          args.own_columns, plan)
    else:
        # Проекта ещё нет — системные id считать не от чего. Раскладку колонок
        # определяем ПОСЛЕ создания: иначе создаются все пять, а сервер отдаёт
        # свои три сразу же, и новый проект рождается с раздвоенной доской.
        mapping, to_create = {}, []
        plan.append("РАЗОБРАТЬ колонки после создания проекта "
                    "(системные становятся известны только тогда)")

    # уже привязанный репозиторий переписываем на месте, новый получает
    # нейтральный `.agents/` — он общий для всех пяти инструментов
    # ВНИМАНИЕ: не `root` — это имя занято проектом-корнем области, и его затирание
    # ломало создание нового проекта ниже (`root["id"]` по строке пути → TypeError).
    repo_root = os.path.abspath(args.path)
    cfg_path = find_config(repo_root)
    if not cfg_path or not cfg_path.startswith(repo_root + os.sep):
        cfg_path = os.path.join(repo_root, CONFIG_LOCATIONS[0])
    # Старая привязка — единственный источник id пропавших колонок: ниже
    # save_config её перезапишет, и роль с мёртвой колонкой станет неотличима
    # от роли, которой колонки никогда не было (инцидент 10-24).
    old_cfg = None
    if os.path.exists(cfg_path):
        with open(cfg_path, encoding="utf-8") as f:
            old_cfg = json.load(f)
    plan.append(f"ЗАПИСАТЬ {cfg_path}")
    ensure_agents_rule(repo_root, (target or {}).get("title") or args.project,
                       cfg_path, apply=False, plan=plan)

    is_git = is_git_repo(repo_root)
    has_logs = has_logs_or_journal(repo_root)
    existing_tasks = board_tasks(target["id"]) if target else []
    tasks_plan, tasks_to_create = plan_default_tasks(
        existing_tasks, is_git, has_logs=has_logs, no_tasks=getattr(args, "no_tasks", False))
    plan.extend(tasks_plan)

    if target:
        for role, old_id, new_id in dead_role_targets(target["id"], mapping,
                                                      old_cfg, existing):
            where = (f"на живую {new_id}" if new_id
                     else "на колонку, которую init создаст")
            plan.append(f"ПЕРЕПРИВЯЗАТЬ связки роли {role} со мёртвой колонки "
                        f"{old_id} {where}")

    if not args.apply:
        print("\nПлан (ничего не изменено, добавь --apply):")
        for line in plan:
            print("  · " + line)
        return

    if not target:
        created = request("POST", "/project",
                          body={"title": args.project, "parent": root["id"]})
        target = created.get("project", created)
        forget_projects()
        assert_allowed(target["id"], "созданный проект")
        print(f"создан проект {target['id']} внутри «{root['title']}»")
        # только теперь системные колонки существуют и имеют вычислимый id
        after = [s for s in project_statuses(target["id"]) if not s.get("removed")]
        lines = []
        mapping, to_create = plan_columns(target["id"], names, after,
                                          args.own_columns, lines)
        for line in lines:
            print("  · " + line)
    fresh = [s for s in project_statuses(target["id"]) if not s.get("removed")]
    live_names = {s["id"]: s.get("name") for s in fresh}
    orders, moves = plan_column_orders(mapping, fresh, [r for r, _ in to_create])
    # Сначала раздвинуть, потом вставлять: иначе новая колонка на мгновение
    # встаёт на чужое место, и доска в приложении успевает это показать.
    for cid, order in moves:
        request("PATCH", f"/kanban-status/{cid}", body={"kanbanOrder": order})
        print(f"подвинута колонка «{live_names.get(cid, cid)}» -> порядок {order}")
    for role, want in to_create:
        st = request("POST", "/kanban-status",
                     body={"name": want, "projectId": target["id"],
                           "kanbanOrder": orders.get(role, COLUMN_ORDER_HINT.get(role, 0))})
        mapping[role] = st["id"]
        print(f"создана колонка «{want}» -> {st['id']}")

    # Перечитать и сверить: этот API отвечает `200` и эхом того, что ему дали,
    # даже когда записал другое (дробный `kanbanOrder` — ровно такой случай).
    if moves or to_create:
        problems = column_order_problems(mapping, project_statuses(target["id"]))
        if problems:
            die("Порядок колонок на доске не тот, что записывался:\n"
                + "".join(f"  · {p}\n" for p in problems)
                + "  Колонки созданы, но привязка НЕ записана — на доске роли идут не по\n"
                  "  порядку todo → wip → review → done → blocked. Проверь проект в\n"
                  "  трекере и повтори init: он двигает колонки повторно.")

    # Связка переживает удаление колонки — без перевода карты пропавших ролей
    # остались бы на мёртвом id (board положил бы их в «Новые»). До save_config
    # намеренно: привязку не записали — повторный init повторит перевод (старый
    # id ещё в привязке, колонка найдётся по имени или в привязке).
    if target:
        now = [s for s in project_statuses(target["id"]) if not s.get("removed")]
        for role, old_id, new_id in dead_role_targets(target["id"], mapping,
                                                      old_cfg, now):
            if new_id:
                rebind_role_links(role, old_id, new_id)

    cfg = {
        "projectId": target["id"],
        "projectTitle": target.get("title"),
        "columns": mapping,
        "columnNames": names,
    }
    save_config(cfg, cfg_path)
    print(f"записан {cfg_path}")
    for line in ensure_agents_rule(repo_root, target.get("title") or args.project,
                                   cfg_path, apply=True):
        print("  " + line)

    if not getattr(args, "no_tasks", False) and tasks_to_create:
        fresh_tasks = board_tasks(target["id"])
        for tdef in tasks_to_create:
            if any(same_title(t.get("title"), tdef["title"]) for t in fresh_tasks):
                continue
            body = {
                "title": tdef["title"],
                "projectId": target["id"],
                "note": note_append(None, tdef["note"]),
            }
            t = request("POST", "/task", body=body)
            tid = t["id"]
            role = tdef["column"]
            cid = mapping.get(role)
            if cid:
                move_to_column(tid, cid, fatal=False, project_id=target["id"])
            print(f"создана обязательная задача «{tdef['title']}» ({tid}) в роли {role}")


# Потолок ширины колонки «кто держит»: одно неудачно длинное имя агента не
# должно сдвинуть всю доску вправо. Длиннее — обрезается многоточием.
HOLDER_COL_MAX = 16


def board_holders(tasks, titles=None):
    """taskId -> «@имя» держателя по тегам `agent:*` (несколько — через запятую).

    Справочник тегов берётся одним запросом (tag_titles) и может быть передан
    готовым: `board --json` разворачивает те же теги полностью, и ходить за ними
    второй раз незачем.
    """
    titles = tag_titles(tasks) if titles is None else titles
    holders = {}
    for t in tasks:
        who = sorted(titles[x][len(AGENT_TAG_PREFIX):] for x in (t.get("tags") or [])
                     if titles.get(x, "").startswith(AGENT_TAG_PREFIX))
        if who:
            holders[t["id"]] = "@" + ",".join(who)
    return holders


def board_pad(holders):
    """Форматтер левой колонки доски: фиксированная ширина, метка ПЕРЕД задачей.

    Держатель печатается слева, а не в хвосте строки, именно из-за длины
    заголовков: в хвосте метка у каждой строки вставала бы в своё место, и
    «кто занят» пришлось бы вычитывать построчно вместо взгляда вдоль колонки.
    Ширина считается по тому, что реально печатается (а не по всем задачам
    проекта), и ограничена HOLDER_COL_MAX.

    Тегов на доске нет — колонки нет: вывод байт в байт совпадает с прежним.
    """
    if not holders:
        return lambda who: "  "
    width = min(max(len(v) for v in holders.values()), HOLDER_COL_MAX)

    def pad(who):
        if not who:
            return "  " + " " * width + "  "
        if len(who) > width:
            who = who[:width - 1] + "…"
        return f"  {who:<{width}}  "

    return pad


UNBOUND_COLUMN = "колонки нет в привязке"


def board_layout(cfg, by_col, statuses, limit):
    """Разложить задачи по ролям: (роль, id колонки, название, все, показываемые).

    Чистая — сети не трогает, поэтому проверяется без токена.

    Роль, которой нет в привязке, получает cid=None и ЗАВЕДОМО ПУСТОЙ список.
    Раньше здесь стояло `by_col.get(cid)`, а `by_col[None]` — это задачи ВНЕ
    колонок: доска печатала их под каждой непривязанной ролью, то есть показывала
    то, чего на доске нет, да ещё и повторно (T-278ad639). Пустой список — не
    утверждение «задач нет»: задачи под эту роль могут стоять в живой колонке,
    которую привязка потеряла, и тогда их видно в блоке «КОЛОНКИ МИМО ПРИВЯЗКИ».
    """
    layout = []
    for role in COLUMN_ORDER:
        cid = (cfg.get("columns") or {}).get(role)
        items = by_col.get(cid, []) if cid else []
        shown = items
        if role == "done":  # закрытых копится много — показываем свежие
            shown = sorted(items, key=lambda t: t.get("modificatedDate") or "",
                           reverse=True)[:limit]
        name = statuses.get(cid, "?") if cid else UNBOUND_COLUMN
        layout.append((role, cid, name, items, sorted(shown, key=prio_of)))
    return layout


def task_closed(task):
    """Закрыта (checked=1) или унесена в дневник (journalDate): приложение её
    из активных списков унесло, и очередь её не выдаёт. Тот же признак, что в
    `loose` у `cmd_board` и в `effective_column`."""
    return int(task.get("checked") or 0) == 1 or bool(task.get("journalDate"))


def split_closed_in_queue(by_col, cfg):
    """Закрытые задачи в колонках очереди (QUEUE_ROLES) — аномалия, не содержимое.

    Очередь такие задачи не считает — `pool_from` идёт по открытым, — а счётчик
    колонки на доске их считал: «Новые — 1» при пустой очереди (T-50a3e7d1;
    живой случай 20.09 — экземпляр серии закрыт и в дневнике, связка на TODO).
    Выносит их из колонок в список аномалий [(роль, id колонки, задача)],
    который доска печатает предупреждением с командой починки.

    Закрытые в «Готово» не трогает: там они положены. Роль без колонки в
    привязке не трогает: про её колонку доска не знает ничего. Мутит `by_col`
    на месте и возвращает его с аномалиями.
    """
    anomalies = []
    for role in QUEUE_ROLES:
        cid = (cfg.get("columns") or {}).get(role)
        if not cid or cid not in by_col:
            continue
        kept, gone = [], []
        for t in by_col[cid]:
            (gone if task_closed(t) else kept).append(t)
        if gone:
            by_col[cid] = kept
            anomalies.extend((role, cid, t) for t in gone)
    return by_col, anomalies


def cmd_board(args):
    cfg, _ = command_config(args)
    statuses_list = project_statuses(cfg["projectId"])
    statuses = {s["id"]: s["name"] for s in statuses_list}
    tasks = board_tasks(cfg["projectId"])
    # Project-scoped скан (26.11): statusId.in вместо всего аккаунта — 15
    # запросов свелось к 1. Мёртвые связки в фильтре невидимы: поимённый
    # dead-check по задачам без живой связки (T-ec4c39e1), диагностический
    # полный скан остался в doctor.
    cmap = column_map(cfg["projectId"], statuses=statuses_list)
    dead = dead_link_check(tasks, cmap, {s["id"] for s in statuses_list})
    by_col = {}
    for t in tasks:
        by_col.setdefault(effective_column(t, cmap, cfg, dead), []).append(t)
    # Закрытая задача со связкой на колонку очереди — аномалия, а не содержимое:
    # очередь её не выдаёт (pool_from по открытым), и счётчик «Новые» обязан
    # равняться очереди (T-50a3e7d1). Выносим её из колонок — ниже напечатается
    # предупреждением с командой починки.
    by_col, closed_queue = split_closed_in_queue(by_col, cfg)
    closed_tasks = [t for _role, _cid, t in closed_queue]
    # Связка есть, а колонка, на которую она смотрит, исчезла из трекера: такие
    # задачи не в «Новые» и не в очереди — показываем отдельно (T-ec4c39e1,
    # инцидент 10-23: проект пересоздан в облаке, связки смотрят на старые колонки).
    dead_tasks = [t for t in tasks if t["id"] in dead]

    # Раскладку считаем до печати: и теги, и ширина колонки держателя должны
    # опираться на то, что реально попадёт на экран, а не на весь проект —
    # иначе скрытые под --limit закрытые задачи раздвигали бы доску.
    layout = board_layout(cfg, by_col, statuses, args.limit)
    # задачу из дневника «вне колонок» показывать незачем: она закрыта и унесена
    # приложением, а не потеряна — сирота, которую надо чинить, выглядит иначе
    loose = [t for t in by_col.get(None, [])
             if int(t.get("checked") or 0) == 0 and not t.get("journalDate")]
    known = set((cfg.get("columns") or {}).values())
    extra = {cid: name for cid, name in statuses.items() if cid not in known}
    titles = tag_titles([t for *_, shown in layout for t in shown]
                        + loose + closed_tasks + dead_tasks)

    # Счёт подзадач нужен обоим выводам: человеческий помечает «пока брать
    # нельзя» ровно тем же текстом, что машинный кладёт в notReady.
    kids = open_children_counts(tasks)

    if args.json:
        gnames = group_titles(cfg["projectId"])

        def one(t, role, column_name):
            n = kids.get(t["id"], 0)
            return task_json(t, role=role, column_name=column_name,
                             tags=task_tags(t, titles),
                             group_title=gnames.get(t.get("group")),
                             open_children=n,
                             not_ready=not_ready_reason(t, open_children=n))

        json_out({
            # adhoc — тот же признак «доска чужая», что в человеческом выводе стоит
            # предупреждением: машинный вывод не должен быть беднее человеческого.
            # null — доска своего репозитория, строка — как её адресовали в --project.
            "project": {"id": cfg["projectId"], "title": cfg.get("projectTitle"),
                        "adhoc": cfg.get("adhoc")},
            # Роль без колонки: count=null, а не 0. «0» читалось бы как «в колонке
            # пусто», а про непривязанную роль доска не знает ничего — ровно то
            # различие, ради которого в человеческом выводе там нет счётчика.
            # name берётся из statuses, а не из раскладки: там у пропавшей в
            # трекере колонки стоит человеческое «?», а машине нужен null
            "columns": [{"role": role, "id": cid, "name": statuses.get(cid),
                         "bound": bool(cid),
                         "count": len(items) if cid else None,
                         "tasks": [one(t, role, statuses.get(cid)) for t in shown]}
                        for role, cid, name, items, shown in layout],
            "looseTasks": [one(t, None, None) for t in loose],
            # Та же форма объекта, что и в колонках, но notReady=None: причина
            # «пока брать нельзя» у закрытой задачи бессмысленна (то же правило,
            # что в `list`). Счётчики колонок эти задачи уже не содержат.
            "closedInQueue": [task_json(t, role=role, column_name=statuses.get(cid),
                                        tags=task_tags(t, titles),
                                        group_title=gnames.get(t.get("group")),
                                        open_children=kids.get(t["id"], 0),
                                        not_ready=None)
                               for role, cid, t in closed_queue],
            # Задача, чья связка смотрит на исчезнувшую колонку: к роли не
            # относится (column=None), id мёртвой колонки — отдельным полем.
            # В счётчиках колонок эти задачи не участвуют.
            "deadColumnTasks": [task_json(t, role=None, column_name=None,
                                          tags=task_tags(t, titles),
                                          group_title=gnames.get(t.get("group")),
                                          open_children=kids.get(t["id"], 0),
                                          not_ready=None,
                                          deadColumn=dead.get(t["id"]))
                                 for t in dead_tasks],
            "unboundRoles": [role for role, cid, *_ in layout if not cid],
            "unknownColumns": [{"id": cid, "name": name,
                                "count": len(by_col.get(cid, []))}
                               for cid, name in sorted(extra.items(),
                                                       key=lambda x: x[1])],
        })
        return

    holders = board_holders([t for *_, shown in layout for t in shown]
                            + loose + closed_tasks + dead_tasks, titles)
    pad = board_pad(holders)

    # Чужую доску обязательно называть чужой: без пометки агент принимает её за
    # доску своего репозитория и берёт задачу «из очереди», которая не его.
    print(f"{cfg.get('projectTitle')} ({cfg['projectId']})"
          + (f"\n⚠ ЧУЖОЙ ПРОЕКТ — показан по --project «{cfg['adhoc']}»; "
             "привязка репозитория не менялась.\n"
             "  брать отсюда задачу в работу нельзя: start/next работают только "
             "с привязанным проектом." if cfg.get("adhoc") else ""))

    # Плохие новости — вперёд. Сирота без колонки и лишние колонки печатались
    # последними и ничем не выделялись: на живой сессии агент не заметил ни того,
    # ни другого за шесть вызовов подряд и завёл дубль задачи.
    #
    # Роль без колонки — первой: пока привязка неполная, доска неполна целиком,
    # и половину команд (start/next/list/move) она всё равно не пустит.
    # Диагноз «пропала в трекере» или «никогда не привязывали» ставит doctor —
    # здесь только факт и ссылка на него.
    unbound = [role for role, cid, *_ in layout if not cid]
    if unbound:
        print(f"\n⚠ РОЛЕЙ БЕЗ КОЛОНКИ — {len(unbound)} ({', '.join(unbound)}): "
              "привязка неполная, задачи по этим ролям доска не покажет."
              "\n  разобраться: sing.py doctor  ·  починить: sing.py init --apply")
    if loose:
        # Сюда попадает только то, что не показывает и приложение: задача без
        # связки и без колонки-роли `todo` в привязке. Раньше блок ловил ещё и
        # обычные задачи из приложения — и пугал поломкой там, где её нет.
        print(f"\n⚠ ВНЕ КОЛОНОК — {len(loose)}: задача есть, на доске её не видно."
              "\n  почини: sing.py move <id> <роль>")
        for t in loose:
            print(pad(holders.get(t["id"])) + brief(t))
    if closed_queue:
        # Закрытая задача, чья связка осталась на колонке очереди: очередь её не
        # выдаёт, счётчик колонки её больше не считает — остаются факт и починка
        # (T-50a3e7d1). Образец блока — «ВНЕ КОЛОНОК» выше.
        print(f"\n⚠ ЗАКРЫТЫЕ В ОЧЕРЕДИ — {len(closed_queue)}: задача закрыта, а связка "
              "осталась на колонке очереди."
              "\n  почини: sing.py move <id> done")
        for _role, _cid, t in closed_queue:
            print(pad(holders.get(t["id"])) + brief(t))
    if dead_tasks:
        # Связка есть, а колонка, на которую она смотрит, исчезла из трекера
        # (инцидент 10-23: проект пересоздан в облаке). В «Новые» такие задачи
        # не попадают и next их не выдаёт — остаются факт и починка (T-ec4c39e1).
        print(f"\n⚠ СВЯЗКИ НА МЁРТВЫЕ КОЛОНКИ — {len(dead_tasks)}: связка смотрит на "
              "колонку, которой больше нет в трекере."
              "\n  задача не в «Новые» и не выдаётся next; почини: sing.py move <id> <роль>")
        for t in dead_tasks:
            print(pad(holders.get(t["id"])) + brief(t))
    if extra:
        print(f"\n⚠ КОЛОНКИ МИМО ПРИВЯЗКИ — {len(extra)}: доска шире, чем знает скилл."
              "\n  разобраться: sing.py doctor")
        for cid, name in sorted(extra.items(), key=lambda x: x[1]):
            print(f"  {cid}  «{name}»  задач={len(by_col.get(cid, []))}")

    for role, cid, name, items, shown in layout:
        if not cid:
            # Счётчика намеренно нет: «— 0» читалось бы как «в колонке пусто», а
            # про колонку, которой нет в привязке, доска не знает ничего.
            print(f"\n[{role}] {name} — sing.py doctor")
            continue
        print(f"\n[{role}] {name} — {len(items)}"
              + (f" (показаны {len(shown)})" if len(shown) < len(items) else ""))
        for t in shown:
            closed = int(t.get("checked") or 0) == 1
            done = " ✓" if closed else ""
            # в дневнике = приложение унесло закрытую задачу из активного списка;
            # на доске она остаётся, но в самом приложении её там уже не видно
            done += " (в дневнике)" if t.get("journalDate") else ""
            # Пометка «пока брать нельзя» — та же, что у `list` и в notReady.
            # Без неё доска молчала о том, чего `next` не выдаст: задача с датой
            # старта в будущем выглядела обычной, и агент видел «очередь пуста»
            # при непустой колонке, не понимая, почему (у закрытых причина
            # бессмысленна — там её нет, как и в `list`).
            reason = None if closed else not_ready_reason(
                t, open_children=kids.get(t["id"], 0))
            print(pad(holders.get(t["id"])) + brief(t) + done
                  + (f"  [{reason}]" if reason else ""))


def open_children_counts(tasks):
    """Сколько НЕзакрытых подзадач у каждой задачи. Считается из уже полученной
    выборки — отдельного запроса на это не делаем."""
    counts = {}
    for t in tasks:
        parent = t.get("parent")
        if parent and int(t.get("checked") or 0) == 0:
            counts[parent] = counts.get(parent, 0) + 1
    return counts


def starts_later(task, today=None):
    """Дата старта задачи ещё не наступила -> сама дата (ГГГГ-ММ-ДД), иначе None.

    Одна точка сравнения на весь скилл: её читает и очередь (`not_ready_reason`),
    и команды записи (`add`/`set`), объясняя человеку, почему только что
    заведённая задача не выдаётся. Своё сравнение в каждом месте разъехалось бы с
    очередью — и сообщение противоречило бы поведению.

    `start` приходит полным ISO со временем — сравниваем календарные даты, иначе
    «сегодня, но позже» выглядит как будущее и задача не берётся весь день.

    Дата берётся ЛОКАЛЬНАЯ (`local_date`), а не срез UTC-строки: приложение
    хранит выбранный день как локальную полночь, и срез сдвигал сравнение на
    сутки назад — задача выдавалась за день до своего срока. Подробности замера
    — в `local_date`.
    """
    start = local_date(task.get("start"))
    today = today or datetime.date.today().isoformat()
    return start if start and start > today else None


def not_ready_reason(task, today=None, open_children=0):
    """Почему задачу нельзя брать ПРЯМО СЕЙЧАС, хотя она в очереди. None — можно.

    Это решения человека, принятые в приложении: «отложить» и «начать такого-то
    числа». Игнорировать их нельзя — очередь, выдающая отодвинутое, перестаёт быть
    очередью. Но и прятать такие задачи с доски нельзя: исчезнувшая карточка
    выглядит как потерянная, поэтому режем только на выдаче (`next`), а `board` и
    `list` их показывают с пометкой.
    """
    # `is not None`, а не проверка на истинность: пустой словарь ложный, и шаблон
    # с пустым правилом прошёл бы мимо — та же ловушка, что с приоритетом 0.
    # У обычной задачи API ключ не отдаёт вовсе (проверено на живом проекте).
    if task.get("recurrence") is not None:
        # Шаблон повторяющейся серии — не задача, а правило её порождения.
        # Закрыть его как обычную задачу значит тронуть всю серию. Экземпляры
        # серии (`recurrenceGeneratorId`) — наоборот, обычная работа, и когда их
        # срок пришёл, они берутся как всё остальное.
        return "повторяющаяся: это шаблон серии, а не задача"
    if task.get("deferred"):
        return "отложена"
    start = starts_later(task, today)
    if start:
        return f"начало {start}"
    if open_children:
        # Родитель — это его подзадачи. Взять его раньше них значит либо сделать
        # их работу мимо доски, либо закрыть заголовок, под которым осталось
        # незакрытое. Сами подзадачи при этом берутся как обычные задачи.
        return f"ждёт подзадач: {open_children}"
    return None


def effective_column(task, cmap, cfg, dead=None):
    """Колонка задачи так, как её видит ПРИЛОЖЕНИЕ.

    Задача, заведённая в приложении, приходит без `kanban-task-status` — связку
    создаёт только наш `add`. Приложение при этом показывает её в «Новые»
    (проверено на канбане проекта: задача без связки лежит там рядом с
    привязанной). Значит и очередь обязана: иначе агент говорит «очередь пуста»
    при непустом проекте, а человек видит свои задачи на доске.

    «Связки нет» и «связка на мёртвую колонку» — разные случаи (T-ec4c39e1):
    `dead` — карта dead_board_links(): связка есть, а колонка исчезла из
    трекера. Такой задаче «Новые» не положены — вернём id мёртвой колонки,
    чтобы ни одна очередь её не забрала, а доска показала её отдельно.

    Закрытые и унесённые в дневник исключение: в «Новые» их не показывает и
    приложение.
    """
    linked = cmap.get(task["id"])
    if linked:
        return linked
    if dead is not None:
        dead_link = dead.get(task["id"])
        if dead_link:
            return dead_link
    if int(task.get("checked") or 0) == 1 or task.get("journalDate"):
        return None
    return (cfg.get("columns") or {}).get("todo")


def _pick_pool(cfg, role, include_done=False, group=None, ready_only=False,
               reasons=None, children=None):
    """include_done — для просмотра; `next` обязан брать только незакрытые.

    Просмотр берёт ту же выборку, что и `board` (board_tasks): приложение уносит
    закрытые задачи в дневник, проставляя `journalDate`, и без этого флага
    «Готово» у `list` пустела на глазах — 13 карточек вместо 53, при живых
    задачах в колонке. Выдача задачи (`next`) по-прежнему идёт от open_tasks:
    брать в работу унесённое в дневник нельзя.

    ready_only — убрать отложенные, запланированные на будущее и ждущие своих
    подзадач (см. not_ready_reason). Включается только для выдачи задачи, не для
    показа. reasons — если передан словарь, заполняется {id задачи: причина};
    children — тем же способом {id задачи: сколько незакрытых подзадач}. Оба
    словаря заполняются из УЖЕ полученной выборки, лишних запросов не будет.
    """
    cid = col_id(cfg, role)
    statuses = project_statuses(cfg["projectId"])
    source = board_tasks(cfg["projectId"]) if include_done else open_tasks(cfg["projectId"])
    # Project-scoped скан (26.11): statusId.in вместо всего аккаунта (15
    # запросов → 1). Связки на мёртвые колонки из очереди исключаются, а не
    # падают в «Новые» (T-ec4c39e1): в фильтре они невидимы, поэтому —
    # поимённый dead-check по задачам без живой связки, один запрос taskId.in.
    cmap = column_map(cfg["projectId"], statuses=statuses)
    dead = dead_link_check(source, cmap, {s["id"] for s in statuses})
    gid = resolve_group(cfg["projectId"], group) if group else None
    return pool_from(source, cmap, cfg, cid, gid=gid, ready_only=ready_only,
                     reasons=reasons, children=children, dead=dead)


def pool_from(source, cmap, cfg, cid, gid=None, ready_only=False,
              reasons=None, children=None, dead=None):
    """Очередь колонки из УЖЕ полученной выборки — без единого запроса.

    Вынесено из `_pick_pool`, чтобы «готова к взятию» считалась в одном месте:
    её читают и `next` (один проект), и `ready` (все проекты области). Свой
    фильтр в `ready` однажды разошёлся бы с очередью — а ровно так и ошибался
    ручной обход досок до этой команды: отсеивал отодвинутые, но не закрытые,
    и выдавал задачу из дневника за готовую.

    dead — карта dead_board_links(): задача, чья связка смотрит на исчезнувшую
    колонку, не встаёт в НИЧЬЮ очередь (T-ec4c39e1); без этого аргумента она
    бы прошла по ветке effective_column «связки нет» и оказалась в «Новые».
    """
    pool = [t for t in source if effective_column(t, cmap, cfg, dead) == cid]
    if gid:
        pool = [t for t in pool if t.get("group") == gid]
    # «Ждёт подзадачу» считается только по живым подзадачам: унесённая в дневник
    # закрыта и никого не держит, а по checked её не отличить — приложение
    # архивирует и невыполненные, когда архивируют весь проект.
    kids = open_children_counts([t for t in source if not t.get("journalDate")])
    if children is not None:
        children.update({t["id"]: kids.get(t["id"], 0) for t in pool})
    if reasons is not None:
        for t in pool:
            r = not_ready_reason(t, open_children=kids.get(t["id"], 0))
            if r:
                reasons[t["id"]] = r
    if ready_only:
        pool = [t for t in pool
                if not not_ready_reason(t, open_children=kids.get(t["id"], 0))]
    return sorted(pool, key=queue_key)


def queue_key(t):
    """Порядок очереди: приоритет -> дедлайн -> возраст. Один на `next` и `ready`."""
    return (prio_of(t), t.get("deadline") or "9999", t.get("createdDate") or "")


def cmd_groups(args):
    cfg, _ = load_config()
    if args.create:
        gid = resolve_group(cfg["projectId"], args.create, create=True)
        if not args.json:
            print(f"секция «{args.create}» -> {gid}")
            return
        # С --json создание не отчитывается строкой, а ПЕРЕЧИТЫВАЕТ список: и
        # stdout остаётся чистым JSON, и созданная секция подтверждается фактом,
        # а не кодом ответа (AGENTS.md §4).
        print(f"секция «{args.create}» -> {gid}", file=sys.stderr)
    groups = project_groups(cfg["projectId"])
    if not groups and not args.json:
        print("Секций нет — задачи лежат в проекте без разбиения.")
        return
    counts = {}
    for t in open_tasks(cfg["projectId"]):
        counts[t.get("group")] = counts.get(t.get("group"), 0) + 1
    if args.json:
        # «Секций нет» машине не сообщение, а пустой список: отдельная ветка с
        # человеческой фразой на месте JSON — ровно тот случай, когда парсер
        # падает на редком состоянии проекта.
        json_out({
            "groups": [{"id": g["id"], "title": g["title"],
                        "openTasks": counts.get(g["id"], 0)}
                       for g in sorted(groups, key=lambda x: x.get("parentOrder") or 0)],
            "outsideGroups": counts.get(None, 0)
            + sum(v for k, v in counts.items()
                  if k and k not in {g["id"] for g in groups}),
        })
        return
    for g in sorted(groups, key=lambda x: x.get("parentOrder") or 0):
        print(f"{g['id']}  открытых={counts.get(g['id'], 0):<3} «{g['title']}»")
    loose = counts.get(None, 0) + sum(v for k, v in counts.items()
                                      if k and k not in {g["id"] for g in groups})
    if loose:
        print(f"{'вне секций':<41}открытых={loose}")


# Заметка — это задача с `isNote=true` (api.md), поэтому её id такой же `T-…`, и
# правится она тем же `PATCH /task`. Сверяемое при правке шире, чем у `set`: у
# заметки нет колонки, зато есть признак `isNote` — потеряв его, заметка встанет
# в очередь задач, и агент попробует её «выполнить».
NOTE_WATCHED = SET_WATCHED + ("isNote", "parent", "group")


def note_task(note_id, cfg=None):
    """Заметка по id — с проверкой области и того, что это действительно заметка."""
    t = assert_task_allowed(note_id, cfg)
    if not t.get("isNote"):
        die(f"{note_id}: это задача, а не заметка проекта.\n"
            f"  карточка: sing.py show {note_id}")
    if t.get("removed") or t.get("deleteDate"):
        die(f"{note_id}: заметка удалена — читать и править нечего.")
    return t


def note_json(note, group_title=None, tags=()):
    """Заметка тем же объектом, что и задача: формат один на все команды.

    Заметка и есть задача (`isNote`), просто не попавшая на канбан, — отсюда
    `column: null`. Отдельная форма объекта заставила бы вызывающего писать
    разбор под каждую команду, от чего `--json` и уходил.
    """
    return task_json(note, tags=tags, group_title=group_title,
                     note=note_to_display(note.get("note")), files=note_files(note.get("note")),
                     appUrl=task_link_app(note["id"]))


def notes_out(args, payload, lines):
    """Человеку — строки, машине — JSON; и то и другое ровно в свой поток.

    Под `--json` человеческие строки не исчезают, а уходят в stderr: в stdout
    должен разбираться JSON ЦЕЛИКОМ, одна строка сверху — и вызывающий получает
    исключение вместо данных.
    """
    out = sys.stderr if args.json else sys.stdout
    for line in lines:
        print(line, file=out)
    if args.json:
        json_out(payload)


def cmd_notes(args):
    """Заметки проекта: показать, создать, дописать, переписать, удалить.

    Раньше здесь было только создание (`--add/--text`): долгоживущий контекст,
    который SKILL.md велит читать перед работой, нельзя было ни поправить, ни
    убрать иначе как руками в приложении (T-ac96c736). Контекст, который агент не
    может сопровождать, расходится с реальностью — ровно тот класс расхождений,
    против которого написан весь скилл.
    """
    cfg, _ = load_config()
    pid = cfg["projectId"]
    modes = [f"--{m}" for m in ("add", "show", "edit", "rm") if getattr(args, m)]
    if len(modes) > 1:
        die(f"{', '.join(modes)} — это разные действия, за раз делается одно.")
    # Молча проигнорированный флаг — это правка, которая «прошла», но не туда:
    # `--append` без `--edit` выглядел бы как дописывание, а был бы ничем.
    if args.append and not args.edit:
        die("--append дописывает в СУЩЕСТВУЮЩУЮ заметку и работает только с --edit.\n"
            "  sing.py notes --edit <T-id> --append --text \"...\"")

    if args.show:
        n = note_task(args.show, cfg)
        text = note_to_display(n.get("note")).strip()
        notes_out(args, note_json(n, group_titles(pid).get(n.get("group")))
                  if args.json else None,
                  [f"=== {n['id']}  {n.get('title', '')}", text or "(пусто)",
                   f"  {task_link(n['id'])}"])
        return

    if args.rm:
        n = note_task(args.rm, cfg)
        title = n.get("title", "")
        if not args.yes:
            die(f"{args.rm}: «{title}»\n"
                "  удаление необратимо — подтверди явно: "
                f"sing.py notes --rm {args.rm} --yes")
        request("DELETE", f"/task/{args.rm}")
        # Факт, а не код ответа: этот API умеет ответить 200, ничего не сделав.
        if request("GET", f"/task/{args.rm}", soft=True) is not None:
            die(f"{args.rm}: сервер ответил, но заметка на месте — не удалена.")
        notes_out(args, note_json(n) if args.json else None,
                  [f"{args.rm}: заметка удалена — {title}"])
        return

    if args.edit:
        n = note_task(args.edit, cfg)
        if not (args.text or "").strip():
            die(f"{args.edit}: нечего писать — нужен --text с непустым текстом.\n"
                f"  переписать:  sing.py notes --edit {args.edit} --text \"...\"\n"
                f"  дописать:    sing.py notes --edit {args.edit} --append --text \"...\"\n"
                f"  удалить:     sing.py notes --rm {args.edit} --yes")
        body = (note_append(n.get("note"), args.text) if args.append
                else note_dump(_body_ops(args.text)))
        # Запись, которая ничего не меняет, обязана падать, а не рапортовать
        # успехом: подтверждать её нечем — «текст равен ожидаемому» верно и до
        # запроса, и сервер на повторную запись тем же значением отвечает 200
        # (замер). Молчаливое «ок» здесь и есть способ не заметить, что правка
        # ушла не туда.
        if field_applied("note", n, body):
            die(f"{args.edit}: текст тот же — правка ничего не изменит.\n"
                "  Проверить, что в заметке сейчас: "
                f"sing.py notes --show {args.edit}")
        was = len(note_to_text(n.get("note")))
        _, fresh = set_task_fields(args.edit, {"note": body}, n, watched=NOTE_WATCHED)
        text = note_to_text(fresh.get("note"))
        notes_out(args,
                  note_json(fresh, group_titles(pid).get(fresh.get("group")))
                  if args.json else None,
                  [f"{args.edit}: заметка {'дополнена' if args.append else 'переписана'}"
                   f" — было {was} символов, стало {len(text)}",
                   f"  {task_link(args.edit)}"])
        warn_bare_ids(args.text, "заметка")
        return

    if args.add:
        n = request("POST", "/task",
                    body={"title": args.add, "projectId": pid, "isNote": True,
                          "note": note_append(None, args.text or "")})
        # Перечитывание, а не ответ на POST: созданная заметка обязана быть
        # заметкой и нести тот текст, который просили (AGENTS.md §4).
        fresh = note_task(n["id"], cfg)
        if not field_applied("note", fresh, note_append(None, args.text or "")):
            die(f"{n['id']}: заметка создана, но текст в ней не тот, что отправлен"
                f" — {field_show('note', fresh.get('note'))}.\n"
                f"  дописать: sing.py notes --edit {n['id']} --append --text \"...\"")
        notes_out(args,
                  note_json(fresh, group_titles(pid).get(fresh.get("group")))
                  if args.json else None,
                  [f"{n['id']}: заметка создана — {args.add}",
                   f"  {task_link(n['id'])}"])
        warn_bare_ids(args.text or "", "заметка")
        return

    notes = project_notes(pid)
    if args.json:
        gnames = group_titles(pid)
        json_out([note_json(n, gnames.get(n.get("group"))) for n in notes])
        return
    if not notes:
        print("Заметок в проекте нет.")
        return
    for n in notes:
        print(f"\n=== {n['id']}  {n.get('title', '')}")
        body = note_to_display(n.get("note")).strip()
        if body:
            print(body)


def cmd_next(args):
    cfg, _ = load_config()
    kids = {}
    pool = _pick_pool(cfg, args.column, group=args.group, ready_only=True,
                      children=kids)
    if not pool:
        # Пустая очередь под --json — это `null` в stdout и объяснение в stderr:
        # код возврата 2 остаётся, но вывод не перестаёт быть JSON. Пустой stdout
        # заставил бы вызывающего отличать «нечего брать» от сбоя парсера.
        out = sys.stderr if args.json else sys.stdout
        reasons = {}
        everything = _pick_pool(cfg, args.column, group=args.group, reasons=reasons)
        held = [(t, reasons[t["id"]]) for t in everything if t["id"] in reasons]
        if held:
            # «очередь пуста» здесь было бы неправдой: задачи есть, их отодвинул человек
            print(f"Свободных задач нет: все {len(held)} пока брать нельзя.", file=out)
            for t, r in held[:5]:
                print(f"  {t['id']}  [{r}]  {t.get('title', '')}", file=out)
        else:
            print("Свободных задач нет.", file=out)
        if args.json:
            json_out(None)
        sys.exit(2)
    t = pool[0]
    if args.json:
        # Раньше здесь печатался сырой объект API: ни колонки, ни названий тегов
        # (только их id), зато полсотни служебных полей. Теперь — тот же объект,
        # что у show/list/board, плюс заметка и чек-лист: `next --json` для того и
        # зовут, чтобы решить по задаче, не ходя за ней вторым запросом.
        titles = tag_titles([t])
        statuses = {s["id"]: s["name"] for s in project_statuses(cfg["projectId"])}
        json_out(task_json(
            t, role=args.column, column_name=statuses.get(col_id(cfg, args.column)),
            tags=task_tags(t, titles),
            group_title=group_titles(cfg["projectId"]).get(t.get("group")),
            open_children=kids.get(t["id"], 0),
            note=note_to_display(t.get("note")), files=note_files(t.get("note")),
            checklist=checklist_json(checklist_items(t["id"])),
            appUrl=task_link_app(t["id"])))
        return
    print(brief(t))
    note = note_to_display(t.get("note"))
    if note:
        print("\n--- заметка ---\n" + note)
    print_checklist(checklist_items(t["id"]))
    # Веб-ссылка уже в строке задачи (brief); отдельной строкой не печатаем.
    print(f"\nВзять в работу: sing.py start {t['id']} --plan \"...\"")


# Причина «пока брать нельзя» -> короткий вид для сводки. Текст причины один
# (not_ready_reason), здесь он только группируется: «начало 2026-09-28» и
# «начало 2026-10-05» — одна и та же причина с разными датами.
HELD_KINDS = (("начало", "с датой начала"), ("отложена", "отложены"),
              ("повторяющаяся", "шаблоны серий"), ("ждёт подзадач", "ждут подзадач"))


def held_kind(reason):
    return next((label for prefix, label in HELD_KINDS if reason.startswith(prefix)),
                reason)


def queue_breakdown(queue):
    """Состав очереди по ПРОИСХОЖДЕНИЮ карточки — поле `queueBreakdown` у `ready`.

    Другой разрез, чем `held`: `held` объясняет, почему карточку сейчас нельзя
    взять, а breakdown — откуда она взялась. Предсгенерированные экземпляры
    серий раздувают сырой счётчик (живой снимок 30.09: 79 = 60 экземпляров
    еженедельной серии + 18 отдельных + 1 шаблон при готовых 2), и без
    разбиения «очередь 79» читается как объём работы.

    Классификация — по `references/api.md`: шаблон несёт `recurrence`
    (проверяется `is not None`: пустой `{}` — тоже шаблон), экземпляр —
    непустой `recurrenceGeneratorId` (у обычной задачи API отдаёт пустую
    строку), всё остальное — отдельная карточка. Разбиение покрывает всю
    очередь, включая готовые: экземпляр с наступившей датой остаётся
    `seriesInstances` и может быть `ready` одновременно. Инвариант: сумма
    трёх счётчиков — `len(queue)`.
    """
    counts = {"individual": 0, "seriesInstances": 0, "seriesTemplates": 0}
    for t in queue:
        if t.get("recurrence") is not None:
            counts["seriesTemplates"] += 1
        elif t.get("recurrenceGeneratorId"):
            counts["seriesInstances"] += 1
        else:
            counts["individual"] += 1
    return counts


def ready_board(project, cfg, links):
    """Одна строка сводки `ready`: готовые к взятию и чем занята остальная доска.

    Готовность — ровно та же, что у `next` (pool_from поверх открытых задач),
    поэтому первая задача проекта здесь и `next` в его репозитории совпадают.
    Запросов на проект два: колонки и задачи; связки приходят снаружи, они
    общие на аккаунт.
    """
    pid = project["id"]
    before = len(UNDERFILLED)
    statuses = project_statuses(pid)
    columns = (cfg or {}).get("columns") or project_columns(pid, statuses)
    pcfg = {"projectId": pid, "columns": columns}
    cmap = column_map(pid, statuses=statuses, links=links)
    # Задача, чья связка смотрит на исчезнувшую колонку, не в очереди — то же
    # правило, что у next (T-ec4c39e1); связки общие на аккаунт, допзапросов нет.
    dead = dead_board_links(links, {s["id"] for s in statuses})
    tasks = board_tasks(pid)
    row = {"id": pid, "title": project.get("title", ""), "bound": bool(cfg),
           "complete": len(UNDERFILLED) == before, "hasQueue": "todo" in columns,
           "unboundRoles": [r for r in COLUMN_ORDER if r not in columns],
           "counts": {}, "queue": 0,
           "queueBreakdown": {"individual": 0, "seriesInstances": 0,
                              "seriesTemplates": 0},
           "held": {}, "nextStart": None,
           "ready": [], "kids": {},
           "todoName": next((x.get("name") for x in statuses
                             if x["id"] == columns.get("todo")), None)}
    for role in ("wip", "review", "blocked"):
        if role in columns:
            row["counts"][role] = sum(
                1 for t in tasks
                if effective_column(t, cmap, pcfg, dead) == columns[role])
    if "todo" not in columns:
        return row
    live = [t for t in tasks
            if not t.get("journalDate") and int(t.get("checked") or 0) == 0]
    reasons, kids = {}, {}
    queue = pool_from(live, cmap, pcfg, columns["todo"], reasons=reasons,
                      children=kids, dead=dead)
    row["queue"] = len(queue)
    row["queueBreakdown"] = queue_breakdown(queue)
    row["kids"] = kids
    row["ready"] = [t for t in queue if t["id"] not in reasons]
    for r in reasons.values():
        kind = held_kind(r)
        row["held"][kind] = row["held"].get(kind, 0) + 1
    starts = [local_date(t.get("start")) for t in queue
              if reasons.get(t["id"], "").startswith("начало")]
    row["nextStart"] = min(starts) if starts else None
    return row


def cmd_ready(args):
    """Где есть что брать: готовые к взятию задачи по всем подпроектам области.

    Раньше на этот вопрос отвечали обходом `board --project` по каждому проекту
    и разбором его вывода — и дважды ошиблись: разбор отсеивал отодвинутые, но
    не закрытые (задача из дневника вышла «готовой»), а дедлайн читал срезом
    UTC. Здесь фильтр общий с `next` (pool_from), а недобор выборки не
    пропадает в stderr, а помечает строку сводки.
    """
    projects = all_projects()
    scope = sorted(projects_in_scope(projects), key=lambda x: x.get("title", ""))
    archived = [p for p in scope if p.get("journalDate")]
    scope = [p for p in scope if not p.get("journalDate")]
    bound, _ = load_config(required=False, check_scope=False)
    bound_id = (bound or {}).get("projectId")

    before = len(UNDERFILLED)
    links = paged("/kanban-task-status", "kanbanTaskStatuses", {})
    links_complete = len(UNDERFILLED) == before
    rows, failed = [], []
    for p in scope:
        try:
            row = ready_board(p, bound if p["id"] == bound_id else None, links)
        except SystemExit:
            # Отказ по одному проекту не должен съедать сводку по остальным. Текст
            # отказа die() уже напечатал в stderr; здесь только строка на месте
            # проекта, чтобы он не пропал из таблицы молча.
            failed.append(p)
            rows.append({"id": p["id"], "title": p.get("title", ""),
                         "bound": p["id"] == bound_id, "error": True})
            continue
        row["complete"] = row["complete"] and links_complete
        rows.append(row)

    ok = [r for r in rows if not r.get("error")]
    total = sum(len(r["ready"]) for r in ok)
    trusted = links_complete and not failed and all(r["complete"] for r in ok)

    if args.json:
        titles = tag_titles([t for r in ok for t in r["ready"]])
        out = []
        for r in rows:
            if r.get("error"):
                out.append({"id": r["id"], "title": r["title"], "bound": r["bound"],
                            "error": True})
                continue
            gnames = group_titles(r["id"]) if r["ready"] else {}
            out.append({
                "id": r["id"], "title": r["title"], "bound": r["bound"],
                "complete": r["complete"], "error": False,
                "hasQueue": r["hasQueue"], "unboundRoles": r["unboundRoles"],
                "queue": r["queue"],
                "queueBreakdown": r["queueBreakdown"],
                "readyCount": len(r["ready"]),
                "held": r["held"], "nextStart": r["nextStart"],
                "counts": r["counts"],
                "ready": [task_json(t, role="todo", column_name=r["todoName"],
                                    tags=task_tags(t, titles),
                                    group_title=gnames.get(t.get("group")),
                                    open_children=r["kids"].get(t["id"], 0))
                          for t in r["ready"]]})
        json_out({"total": total, "complete": trusted,
                  "archivedSkipped": len(archived), "projects": out})
        sys.exit(0 if trusted else 1)

    with_ready = [r for r in ok if r["ready"]]
    print(f"Готово к взятию: {total} на {len(with_ready)} из {len(scope)} досок "
          f"(подпроекты «{ROOT_PROJECT_TITLE}»)")
    if not links_complete:
        print("⚠ НЕПОЛНАЯ ВЫБОРКА связок с колонками — колонки задач по всем "
              "проектам могут быть неверны, числам ниже не верить.")

    def tail(r):
        """Хвост строки проекта: чем занята доска кроме очереди, и пометки."""
        names = {"wip": "в работе", "review": "на проверке", "blocked": "заблокировано"}
        busy = " · ".join(f"{names[k]} {n}" for k, n in r["counts"].items() if n)
        # todo без колонки называется в самой строке — здесь только остальные роли
        lost = [x for x in r["unboundRoles"] if x != "todo"]
        parts = [x for x in (busy,
                             "нет колонок: " + ", ".join(lost) if lost else "",
                             "← этот репозиторий" if r["bound"] else "",
                             "" if r["complete"] else "⚠ НЕПОЛНАЯ ВЫБОРКА") if x]
        return "  (" + "; ".join(parts) + ")" if parts else ""

    for r in with_ready:
        print(f"\n{r['title']} — {len(r['ready'])}{tail(r)}")
        for t in r["ready"][:args.limit]:
            print("  " + brief(t))
        if len(r["ready"]) > args.limit:
            print(f"  … и ещё {len(r['ready']) - args.limit} (--limit)")

    empty = [r for r in rows if r.get("error") or not r["ready"]]
    if empty:
        print("\nБез готовых:")
        width = max(len(r["title"]) for r in empty)
        for r in empty:
            if r.get("error"):
                why = "⚠ ОШИБКА чтения доски — причина выше в stderr"
            elif not r["hasQueue"]:
                why = "нет колонки очереди (роль todo) — очередь не определить"
            elif not r["queue"]:
                why = "очередь пуста"
            else:
                held = ", ".join(f"{k} {n}" for k, n in r["held"].items())
                soon = f"; ближайшее начало {r['nextStart']}" if r["nextStart"] else ""
                why = f"в очереди {r['queue']}, брать нельзя: {held}{soon}"
            print(f"  {r['title']:<{width}}  {why}{'' if r.get('error') else tail(r)}")
    if archived:
        print(f"\nАрхивных подпроектов пропущено: {len(archived)}")
    if not trusted:
        print("\n⚠ Сводка неполная: см. пометки выше. Повторить команду — "
              "недобор обычно разовый.", file=sys.stderr)
        sys.exit(1)


# --------------------------------------------------------------------------- сироты
#
# Открытая карта без kanban-task-status-связки (сирота) не лежит ни в одной
# колонке: на одной доске её выдаёт пометка `⚠ ВНЕ КОЛОНОК`, но доска показывает
# один проект. Рекуррентные серии приложения создаются без связки, поэтому
# сироты нарастают на всех досках за раз (29.10: 102 из 1032 открытых).
# Скан — только чтение. `--bind` привязывает кандидатов к «Новые» ЕГО проекта:
# карты между колонками не двигает, не закрывает, теги/заметки/даты не трогает.
# Семантика перенесена с проверенных на живом API скриптов 29.10
# (.qwen/tmp/orphan-bind-20261029/scan.py + bind_one.py).

ORPHAN_TODO_NAME = "Новые"
# Карты пользовательского списка — не кандидаты на bind, отдельная категория
# в отчёте.
ORPHAN_USER_LIST_PREFIXES = ("T-0d4984b3", "T-3d4419ef", "T-9fb5c97f", "T-a9d0c392")
ORPHAN_BIND_ATTEMPTS = 3
ORPHAN_PACE_SCAN = 0.5    # с между проектами: выборка каждого — несколько запросов
ORPHAN_PACE_BIND = 1.5    # с между картами: ~4 запроса на карту, троттл по ручке
ORPHAN_BIND_SETTLE = 0.5  # с после POST до перечитывания связки


def orphan_todo_status(pid, statuses):
    """Колонка «Новые» проекта: (id, state).

    ok — единственная «Новые» среди живых колонок; id-only — таких колонок
    нет, но жив системная KS-<pid>-TODO (у проекта из приложения список
    колонок бывает пустым до первой синхронизации); split — «Новых» несколько,
    к какой привязывать неясно; missing — ни той, ни другой.
    """
    live = [s for s in statuses if not s.get("removed")]
    novos = [s for s in live if s.get("name") == ORPHAN_TODO_NAME]
    if len(novos) == 1:
        return novos[0]["id"], "ok"
    if len(novos) > 1:
        return None, "split"
    st = request("GET", f"/kanban-status/KS-{pid}-TODO", soft=True)
    if st and not st.get("removed"):
        return st["id"], "id-only"
    return None, "missing"


def orphan_classify(task, tagmap):
    """Категория сироты: (категория, agent-теги).

    user-list (id из пользовательского списка) проверяется до agent-тега:
    более специфичное правило побеждает. Обе категории — «не трогать»,
    различие только в отчёте.
    """
    names = sorted({tagmap.get(x, x) for x in task.get("tags") or []})
    agent = [n for n in names if n.startswith(AGENT_TAG_PREFIX)]
    if any(task["id"].startswith(x) for x in ORPHAN_USER_LIST_PREFIXES):
        return "user-list", agent
    if agent:
        return "agent", agent
    return "bind", agent


def orphan_scan(projects, links, tagmap):
    """Скан сирот по подпроектам: (rows, orphans, offproject).

    Открытая карта — семантика board (board_tasks): либо живая связка на
    живую колонку СВОЕГО проекта, либо loose (не выполнена, не в дневнике).
    Сирота — открытая карта без живой kanban-task-status-связки ВООБЩЕ (ни на
    свой проект, ни на «Сегодня», ни на мёртвую колонку). Связки берутся на
    весь аккаунт: GET /kanban-task-status не поддерживает ?projectId=.
    offproject — открытая карта, чьи живые связки смотрят только на колонки
    не своего проекта: инцидент, а не сирота.
    """
    by_task = {}
    for l in links:
        if not l.get("removed") and l.get("taskId"):
            by_task.setdefault(l["taskId"], []).append(l.get("statusId"))
    linked_any = set(by_task)
    rows, orphans, offproject = [], [], []
    for i, p in enumerate(projects):
        if i:
            time.sleep(ORPHAN_PACE_SCAN)
        pid = p["id"]
        tasks = board_tasks(pid)
        statuses = project_statuses(pid)
        todo, todo_state = orphan_todo_status(pid, statuses)
        own = {c["id"] for c in statuses if not c.get("removed")}
        open_ids = set()
        for t in tasks:
            if any(s in own for s in by_task.get(t["id"], [])):
                open_ids.add(t["id"])
            elif int(t.get("checked") or 0) == 0 and not t.get("journalDate"):
                open_ids.add(t["id"])
        proj_orphans, off_n = [], 0
        for t in tasks:
            if t["id"] not in open_ids:
                continue
            if t["id"] in linked_any:
                if not any(s in own for s in by_task.get(t["id"], [])):
                    off_n += 1
                    offproject.append({"task": t, "project": p})
                continue
            cat, agent = orphan_classify(t, tagmap)
            proj_orphans.append({"task": t, "project": p, "category": cat,
                                 "agentTags": agent})
        orphans.extend(proj_orphans)
        rows.append({"project": p, "open": len(open_ids),
                     "orphans": len(proj_orphans), "todo": todo,
                     "todoState": todo_state, "offproject": off_n})
    return rows, orphans, offproject


def orphan_bind_one(o, tagmap, todo_by_pid):
    """Одна карта: пре-чек → POST /kanban-task-status → перечитывание связки.

    Повтор POST безопасен: id связки детерминирован KTS-<taskId>, повтор
    апсертит, вторую связку не заводит (references/api.md). Слепый POST без
    пре-чека запрещён: карта не читается или перестала быть сиротой (проект
    сменился, agent-тег, живая связка, закрыта/дневник) — skip/failed без
    POST. Успех — ТОЛЬКО по перечитыванию: API умеет ответить 200, ничего
    не сделав (change-column, инцидент 10-23).
    """
    task, p = o["task"], o["project"]
    pid = p["id"]
    todo, todo_state = todo_by_pid[pid]
    rec = {"task": task["id"]}
    if todo is None:
        rec.update(result="skip",
                   reason=f"нет колонки «{ORPHAN_TODO_NAME}» ({todo_state})")
        return rec
    last_err = None
    for attempt in range(1, ORPHAN_BIND_ATTEMPTS + 1):
        task_now = request("GET", f"/task/{task['id']}", soft=True)
        if task_now is None:
            rec.update(result="failed", attempts=attempt,
                       reason="карта не читается — POST без пре-чека")
            return rec
        if task_now.get("projectId") != pid:
            rec.update(result="skip",
                       reason=f"проект сменился: {task_now.get('projectId')}")
            return rec
        names = sorted({tagmap.get(x, x) for x in task_now.get("tags") or []})
        agent = [n for n in names if n.startswith(AGENT_TAG_PREFIX)]
        if agent:
            rec.update(result="skip",
                       reason="agent-тег: " + ", ".join(agent))
            return rec
        if int(task_now.get("checked") or 0) == 1 or task_now.get("journalDate"):
            rec.update(result="skip", reason="закрыта или унесена в дневник")
            return rec
        links = paged("/kanban-task-status", "kanbanTaskStatuses",
                      {"taskId": task["id"]})
        live = [l for l in links if not l.get("removed")]
        if live:
            rec.update(result="skip",
                       reason="живая связка уже есть: " +
                       ", ".join(sorted({str(l.get("statusId")) for l in live})))
            return rec
        try:
            request("POST", "/kanban-task-status",
                    body={"taskId": task["id"], "statusId": todo})
            last_err = None
        except SystemExit:
            last_err = "POST отказал (текст в stderr выше)"
        time.sleep(ORPHAN_BIND_SETTLE)
        links2 = paged("/kanban-task-status", "kanbanTaskStatuses",
                       {"taskId": task["id"]})
        live2 = [l for l in links2 if not l.get("removed")]
        if any(l.get("statusId") == todo for l in live2):
            rec.update(result="bound", statusId=todo, attempt=attempt)
            return rec
        if attempt < ORPHAN_BIND_ATTEMPTS:
            time.sleep(5 if last_err else 2 * attempt)
    rec.update(result="failed", attempts=ORPHAN_BIND_ATTEMPTS,
               reason=f"связка не появилась за {ORPHAN_BIND_ATTEMPTS} попытки "
                      "(по перечитыванию)"
                      + (f"; {last_err}" if last_err else ""))
    return rec


def cmd_orphan(args):
    """Сироты по всем подпроектам: открытые карты без живой kanban-связки.

    Скан только читает. `--bind` привязывает кандидатов к «Новые» их проекта
    (см. orphan_bind_one). Код 3 — неполная выборка: выводы из скана делать
    нельзя, привязка на неполной выборке не выполняется вовсе.
    """
    projects = all_projects()
    scope = sorted(projects_in_scope(projects), key=lambda x: x.get("title", ""))
    archived = [p for p in scope if p.get("journalDate")]
    scope = [p for p in scope if not p.get("journalDate")]
    bound, _ = load_config(required=False, check_scope=False)
    bound_id = (bound or {}).get("projectId")

    before = len(UNDERFILLED)
    links = paged("/kanban-task-status", "kanbanTaskStatuses", {})
    live_n = sum(1 for l in links if not l.get("removed"))
    tagmap = {t["id"]: (t.get("title") or "") for t in paged("/tag", "tags")}
    rows, orphans, offproject = orphan_scan(scope, links, tagmap)
    underfilled = len(UNDERFILLED) > before

    cats = {"bind": [], "user-list": [], "agent": []}
    for o in orphans:
        cats[o["category"]].append(o)

    open_total = sum(r["open"] for r in rows)
    print(f"Сироты: открыты {open_total} на {len(rows)} досках "
          f"(подпроекты «{ROOT_PROJECT_TITLE}»), "
          f"связок живых {live_n} из {len(links)}")
    for r in rows:
        mark = "  ← этот репозиторий" if r["project"]["id"] == bound_id else ""
        print(f"  {r['project'].get('title', '')}: open={r['open']} "
              f"orphans={r['orphans']}  todo={r['todoState']}{mark}")
    if orphans:
        labels = {"bind": "кандидаты на привязку",
                  "user-list": "пользовательский список",
                  "agent": "agent-тег"}
        for cat in ("bind", "user-list", "agent"):
            if not cats[cat]:
                continue
            print(f"  {labels[cat]}: {len(cats[cat])}")
            for o in cats[cat]:
                extra = "  (" + ", ".join(o["agentTags"]) + ")" \
                    if o["agentTags"] else ""
                print(f"    {o['task']['id']}  [{o['project'].get('title', '')}]  "
                      f"{o['task'].get('title')}{extra}")
    else:
        print("  сирот нет: у каждой открытой карты живая kanban-связка")
    print(f"ИТОГО: открытых {open_total}, сирот {len(orphans)} "
          f"(bind {len(cats['bind'])} · user-list {len(cats['user-list'])} · "
          f"agent {len(cats['agent'])}); вне своих колонок: {len(offproject)}")
    if archived:
        print(f"Архивных подпроектов пропущено: {len(archived)}")
    if underfilled:
        die("Неполная выборка (⚠ в stderr выше) — выводы из скана делать нельзя"
            + (", привязка не выполнена." if args.bind else "."), 3)

    if args.bind:
        todo_by_pid = {r["project"]["id"]: (r["todo"], r["todoState"])
                       for r in rows}
        print(f"\nПривязка к «{ORPHAN_TODO_NAME}»: кандидатов {len(cats['bind'])}")
        results = []
        for i, o in enumerate(cats["bind"]):
            if i:
                time.sleep(ORPHAN_PACE_BIND)
            rec = orphan_bind_one(o, tagmap, todo_by_pid)
            results.append(rec)
            if rec["result"] == "bound":
                detail = f" (попытка {rec['attempt']})"
            else:
                detail = f" — {rec['reason']}"
            print(f"  {rec['task']}  {rec['result']}"
                  f"  [{o['project'].get('title', '')}]{detail}")
        n_bound = sum(1 for r in results if r["result"] == "bound")
        n_fail = sum(1 for r in results if r["result"] == "failed")
        skips = {}
        for r in results:
            if r["result"] == "skip":
                skips[r["reason"]] = skips.get(r["reason"], 0) + 1
        print(f"СВОДКА: привязано {n_bound} / пропущено {len(skips)} / "
              f"не удалось {n_fail} из {len(results)}")
        for reason, n in sorted(skips.items(), key=lambda x: (-x[1], x[0])):
            print(f"  пропуск: {reason} — {n}")
        if n_fail:
            sys.exit(1)


def cmd_list(args):
    cfg, _ = command_config(args)
    if cfg.get("adhoc"):
        # Под --json пометка уходит в stderr: в stdout только JSON.
        print(f"# {cfg.get('projectTitle')} ({cfg['projectId']}) — чужой проект "
              f"по --project, только чтение",
              file=sys.stderr if args.json else sys.stdout)
    reasons, kids = {}, {}
    pool = _pick_pool(cfg, args.column, include_done=True, group=args.group,
                      reasons=reasons, children=kids)
    if args.mine:
        tag_id = find_tag(AGENT_TAG_PREFIX + agent_name(cfg, args.agent))
        pool = [t for t in pool if tag_id and tag_id in (t.get("tags") or [])]
    titles = tag_titles(pool)
    if args.json:
        statuses = {s["id"]: s["name"] for s in project_statuses(cfg["projectId"])}
        cname = statuses.get(col_id(cfg, args.column))
        gnames = group_titles(cfg["projectId"])
        json_out([task_json(
            t, role=args.column, column_name=cname, tags=task_tags(t, titles),
            group_title=gnames.get(t.get("group")),
            open_children=kids.get(t["id"], 0),
            # причина «пока брать нельзя» у закрытой задачи бессмысленна — то же
            # правило, что и в человеческом выводе строкой ниже
            not_ready=(reasons.get(t["id"])
                       if int(t.get("checked") or 0) == 0 else None))
            for t in pool])
        return
    for t in pool:
        marks = task_tags(t, titles)
        extra = "  " + " ".join("#" + s for s in marks) if marks else ""
        if int(t.get("checked") or 0) == 1:
            extra += " ✓"
        # та же пометка, что на доске: задача жива, просто приложение унесло её
        # в дневник (архив) и в самом приложении в колонке её уже не видно
        if t.get("journalDate"):
            extra += " (в дневнике)"
        reason = reasons.get(t["id"])
        if reason and int(t.get("checked") or 0) == 0:
            extra += f"  [{reason}]"
        print(brief(t, extra))


def cmd_whoami(args):
    cfg, _ = load_config(required=False)
    who = agent_name(cfg, args.agent)
    print(f"агент: {who}\nтег:   {AGENT_TAG_PREFIX}{who}")
    # порядок веток обязан совпадать с agent_name(), иначе источник назван не тот
    by_proc, proc_path = agent_by_process()
    src = ("--agent" if args.agent else
           "$SINGULARITY_AGENT" if os.environ.get("SINGULARITY_AGENT") else
           "singularity.json" if (cfg or {}).get("agent") else
           f"определено по процессу-предку ({proc_path})" if by_proc else
           f"определено по каталогу запуска ({os.path.realpath(__file__)})"
           if detect_agent() and any(os.sep + m + os.sep in os.path.realpath(__file__)
                                     for m, _ in AGENT_BY_SKILL_DIR) else
           "определено по метке сессии инструмента" if detect_agent() else
           "значение по умолчанию")
    print(f"откуда: {src}")


def cmd_show(args):
    cfg, _ = load_config(required=False)
    # fallback=True — `show` ничего не пишет, и читать карточку он обязан даже
    # когда ручка `/task/{id}` зажата лимитом (см. assert_task_allowed).
    t = assert_task_allowed(args.id, cfg, fallback=True)
    # Колонка и теги — не украшение: по карточке не было видно ни где задача на
    # доске, ни держит ли её уже другой агент, а инструментов над этим трекером пять.
    cid = task_column(args.id, t.get("projectId"))
    roles = {v: k for k, v in (cfg or {}).get("columns", {}).items()}
    names = {s["id"]: s["name"] for s in project_statuses(t["projectId"])}
    where = "ВНЕ КОЛОНОК ⚠" if not cid else f"{names.get(cid, cid)} [{roles.get(cid, 'мимо привязки')}]"
    titles = tag_titles([t])
    marks = " ".join("#" + s for s in task_tags(t, titles))

    if args.json:
        # Подзадачи считаются по выборке проекта — тем же счётом, что у board и
        # list. Лишний запрос здесь только под --json: `show` без него за всем
        # проектом не ходит, а поле openChildren, которое иногда 0 «потому что не
        # считали», хуже отсутствующего.
        kids = open_children_counts(live_tasks(t["projectId"])).get(args.id, 0)
        json_out(task_json(
            t, role=roles.get(cid), column_name=names.get(cid) if cid else None,
            tags=task_tags(t, titles),
            group_title=group_titles(t["projectId"]).get(t.get("group")),
            open_children=kids,
            not_ready=not_ready_reason(t, open_children=kids),
            note=note_to_display(t.get("note")), files=note_files(t.get("note")),
            checklist=checklist_json(checklist_items(args.id)),
            appUrl=task_link_app(args.id)))
        return

    print(brief(t))
    # Веб-ссылка уже в строке задачи (brief); остаётся только десктоп-схема —
    # её печатает один `show`, и только когда приложение установлено. id берём
    # из API, а не из аргумента: он обязан совпасть со ссылкой в строке выше.
    app = task_link_app(t["id"])
    if app:
        print(f"  {app}")
    print("проект:", t.get("projectId"), "| выполнена:", t.get("checked"))
    print("колонка:", where, ("| теги: " + marks) if marks else "| тегов нет")
    note = note_to_display(t.get("note"))
    if note:
        print("\n--- заметка ---\n" + note)
    # Чек-лист `show` не показывал вовсе, хотя `next` показывал: карточка,
    # открытая по T-id, выглядела как задача без шагов — и прогресс внутри
    # задачи был не виден ровно там, где его смотрят.
    print_checklist(checklist_items(args.id))


def cmd_start(args):
    cfg, _ = load_config()
    task = assert_task_allowed(args.id, cfg)
    if not args.plan and not args.no_plan:
        die(f"{args.id}: нужен план — что собираешься сделать, в двух-трёх пунктах.\n"
            f"  sing.py start {args.id} --plan \"итог одной фразой\n"
            "- шаг с проверяемым признаком\n"
            "- шаг с проверяемым признаком\"\n"
            "Пункты с новой строки и с «- » — в карточке это маркированный список.\n"
            "Задача на одно движение и планировать нечего — явно: --no-plan.")
    # Захват — первым действием: проигравший гонку не должен успеть подвинуть доску.
    who = claim_task(args.id, cfg, args.agent, take_over=args.take_over)
    res = move_to_column(args.id, col_id(cfg, "wip"), project_id=cfg["projectId"])
    if args.plan:
        # план пишем после захвата: если задачу перехватили, план не мусорит в чужой карточке
        note_append_fresh(args.id, args.plan,
                          label=f"ПЛАН ({AGENT_TAG_PREFIX}{who})", what="план")
    print(f"{task_head(args.id, task)} — {res} (в работе), тег {AGENT_TAG_PREFIX}{who}"
          + (", план записан" if args.plan else ", без плана")
          + f"\n  {task_link(args.id)}")
    if args.plan:
        warn_wall(args.plan, "план")
        warn_bare_ids(args.plan, "план")


def cmd_release(args):
    """Вернуть задачу в очередь: снять свой тег, отметку выполнения и колонку.

    Полный откат взятия задачи. Частичный откат (вернул колонку, забыл тег)
    оставляет на доске задачу, которая выглядит занятой, хотя ею никто не занят.
    """
    cfg, _ = load_config()
    task = assert_task_allowed(args.id, cfg)
    if args.report:
        request("PATCH", f"/task/{args.id}",
                body={"note": note_append(task.get("note"), args.report,
                                          label="ВОЗВРАТ В ОЧЕРЕДЬ")})
    if int(task.get("checked") or 0) == 1:
        request("POST", f"/task/{args.id}/uncomplete")
    who = agent_name(cfg, args.agent)
    tag_id = find_tag(AGENT_TAG_PREFIX + who)
    dropped = drop_task_tag(args.id, tag_id) if tag_id else False
    move_to_column(args.id, col_id(cfg, "todo"), project_id=cfg["projectId"])
    print(f"{task_head(args.id, task)} — возвращена в очередь"
          + (f", тег {AGENT_TAG_PREFIX}{who} снят" if dropped else "")
          + f"\n  {task_link(args.id)}")
    if args.report:
        warn_bare_ids(args.report, "возврат в очередь")


def cmd_report(args):
    cfg, _ = load_config(required=False)
    t = assert_task_allowed(args.id, cfg)
    note_append_fresh(args.id, args.text, what="отчёт")
    mark_agent_off_queue(args.id, t, cfg, getattr(args, "agent", None))
    print(f"{task_head(args.id, t)} — отчёт дописан в заметку\n  {task_link(args.id)}")
    warn_wall(args.text, "запись")
    warn_bare_ids(args.text, "запись")


def cmd_done(args):
    cfg, _ = load_config()
    task = assert_task_allowed(args.id, cfg)
    # Пре-условия — до любой записи: с битой привязкой (нет колонки под
    # роль) done не должен дописывать РЕЗУЛЬТАТ и потом падать на col_id
    # (21.11: scratch-привязка без columns — дубль РЕЗУЛЬТАТ, чистка руками).
    role = "review" if args.review else "done"
    target = col_id(cfg, role)
    col = task_column(args.id, cfg["projectId"])
    # Повторный `done` по закрытой карте ничего не закрывает (карта уже в
    # «Готово» и `complete` уже вызван): он только дописывает ЕЩЁ ОДИН
    # РЕЗУЛЬТАТ-блок в заметку (рецидивы 10-17, 17.11, 19.11). Отказ — до
    # любой записи: заметка не тронута, remediation — `report`.
    if col == col_id(cfg, "done"):
        die(f"{args.id}: карта уже закрыта — стоит в колонке «Готово», "
            "повторный done не дописывает результат, заметка не тронута.\n"
            f"  дописать итог: sing.py report {args.id} \"...\"\n"
            "  открыть заново: вернуть карту в «В работе» (move) и пройти "
            "done ещё раз")
    if not args.report and not args.no_report:
        die(f"{args.id}: нужен результат — что сделано, чем проверено, каким коммитом.\n"
            f"  sing.py done {args.id} --report \"итог одной фразой\n"
            "- что изменено: файл, поведение\n"
            "- чем проверено: числа, а не «ок»\n"
            "- коммит: <хеш>\"\n"
            "Факты — отдельными строками с «- »: в карточке это маркированный список,\n"
            "а сплошной абзац человек у доски не читает.\n"
            "Карточка без результата бесполезна: через неделю неясно, что именно закрыли.\n"
            "Совсем нечего написать — явно: --no-report.")
    # Обязательность плана держалась только со стороны `start`, и обойти её было
    # штатным путём: `done` по задаче из очереди закрывал её с РЕЗУЛЬТАТОМ, но
    # вообще без ПЛАНА. Наблюдали на живой сессии — карточка T-fcbdb208.
    if not args.no_plan and "ПЛАН (" not in note_to_text(task.get("note")):
        if col != col_id(cfg, "wip"):
            die(f"{args.id}: задача не бралась в работу — ни ПЛАНа в карточке, ни "
                "колонки «в работе».\n"
                f"  сначала: sing.py start {args.id} --plan \"...\"\n"
                "Задача на одно движение и планировать нечего — явно: --no-plan.")
    if args.report:
        label = "НА ПРОВЕРКУ" if args.review else "РЕЗУЛЬТАТ"
        who = agent_name(cfg, getattr(args, "agent", None))
        note_append_fresh(args.id, args.report,
                          label=f"{label} ({AGENT_TAG_PREFIX}{who})",
                          what="результат")
    mark_agent(args.id, cfg, getattr(args, "agent", None))
    move_to_column(args.id, target, project_id=cfg["projectId"])
    if not args.review:
        request("POST", f"/task/{args.id}/complete")
    print(f"{task_head(args.id, task)} — "
          f"{'отправлена на проверку' if args.review else 'закрыта'}\n"
          f"  {task_link(args.id)}")
    if args.review:
        warn_review_start(task)
    if args.report:
        warn_wall(args.report, "результат")
        warn_bare_ids(args.report, "результат")


def cmd_block(args):
    cfg, _ = load_config()
    t = assert_task_allowed(args.id, cfg)
    request("PATCH", f"/task/{args.id}",
            body={"note": note_append(t.get("note"), args.reason, label="БЛОКЕР")})
    mark_agent(args.id, cfg, getattr(args, "agent", None))
    move_to_column(args.id, col_id(cfg, "blocked"), project_id=cfg["projectId"])
    print(f"{task_head(args.id, t)} — заблокирована, причина записана в заметку\n"
          f"  {task_link(args.id)}")
    warn_wall(args.reason, "причина блокировки")
    warn_bare_ids(args.reason, "причина блокировки")


def cmd_note_edit(args):
    """Переписать строку/блок заметки задачи in-place, без rm+re-add.

    report/done/block только дописывают, а rm+re-add теряет T-id, agent-теги
    и историю отчётов. Здесь — замена ОДНОГО вхождения пары OLD NEW (пары можно
    несколько, применяются последовательно), бэкап заметки в файл, PATCH только
    заметки и подтверждение перечитыванием. Колонка, теги и канбан-связка не
    трогаются — команда падает, если что-то из них поехало.
    """
    cfg, _ = load_config(required=False)
    task = assert_task_allowed(args.id, cfg)
    raw = args.pairs
    if len(raw) < 2 or len(raw) % 2 != 0:
        die(f"{args.id}: нужны пары OLD NEW — минимум одна, число парных аргументов "
            "чётное.\n"
            f"  sing.py note-edit {args.id} \"старый текст\" \"новый текст\"")
    pairs = list(zip(raw[0::2], raw[1::2]))

    ops = note_ops(task.get("note"))
    new_ops = ops
    for old, new in pairs:
        if not old:
            die(f"{args.id}: OLD пустой — искать нечего.\n"
                f"  sing.py note-edit {args.id} \"старый текст\" \"новый текст\"")
        if old == new:
            die(f"{args.id}: OLD и NEW одинаковые — заметка не изменится, "
                "правки не будет.")
        result = note_replace(new_ops, old, new)
        if result is None:
            count = note_to_text(new_ops).count(old)
            if count == 0:
                die(f"{args.id}: старый текст не найден в заметке — изменять "
                    "нечего, запись не отправлялась.\n"
                    f"  что сейчас в заметке: sing.py show {args.id}")
            die(f"{args.id}: старый текст встречается в {count} местах — "
                "нельзя понять, какую строку менять. Сделай OLD длиннее, "
                "чтобы встречался ровно один раз.")
        new_ops = result

    # Запись, которая ничего не меняет, обязана падать, а не рапортовать
    # успехом (та же логика, что в `notes --edit`): «текст равен ожидаемому»
    # верно и до запроса, а сервер на повторную запись отвечает 200.
    if note_to_text(new_ops) == note_to_text(task.get("note")):
        die(f"{args.id}: заметка не изменится — старые и новые тексты дают "
            "тот же текст, запись не отправлялась.")

    backup_path = write_note_backup(args.id, task.get("note"))
    col_before = task_column(args.id, task.get("projectId"))
    _, fresh = set_task_fields(args.id, {"note": note_dump(new_ops)}, task,
                               watched=NOTE_WATCHED)
    # Колонка — не поле задачи, а отдельная связка: снимком до/после изнутри
    # set_task_fields её не поймать (см. cmd_regroup).
    col_after = task_column(args.id, task.get("projectId"))
    if col_before != col_after:
        die(f"{args.id}: перепись заметки задел(а) доску — колонка была "
            f"{col_before}, стала {col_after}.\n"
            "  Меняться должна только заметка: проверь задачу в трекере.")

    was = len(note_to_text(task.get("note")))
    now = len(note_to_text(fresh.get("note")))
    print(f"{args.id}: заметка переписана на месте — "
          f"{len(pairs)} замен(а), было {was} символов, стало {now}")
    print(f"  бэкап: {backup_path}")
    print(f"  {task_link(args.id)}")


def cmd_note_unload(args):
    """Разгрузить большую заметку карты (рецепт 11-15, T-7b916cce — как команда).

    report перестаёт писаться, когда сырая Quill-delta заметки упирается в
    предел записи (~40 КБ, замер в references/api.md). Вместо «пересобрать из
    текста» (теряет форматирование) — slice сырых ops по текстовому offset:
    всё ДО якоря (строго одного вхождения) уходит в заметку проекта (архив),
    на карте остаётся хвост с якоря + маркер и ссылка на архив.

    Данные не теряются: срезы — сырые ops (жирное/ссылки/встройки сохраняются),
    до любой записи — побайто-сверка «архив+хвост == исходная», бэкап сырой
    заметки в файл. Колонка, теги и канбан-связка не трогаются: `set_task_fields`
    с watched-guard плюс снимок колонки до/после (колонка — отдельная связка,
    полем PATCH она не является).
    """
    cfg, _ = load_config()
    pid = cfg["projectId"]
    task = assert_task_allowed(args.id, cfg)
    note = task.get("note")
    if not note:
        die(f"{args.id}: заметка пуста — разгружать нечего.")
    text = note_to_text(note)
    count = text.count(args.anchor)
    if count == 0:
        die(f"{args.id}: якорь «{args.anchor}» не найден в заметке — "
            "запись не отправлялась.\n"
            f"  что сейчас в заметке: sing.py show {args.id}")
    if count > 1:
        die(f"{args.id}: якорь встречается в {count} местах — непонятно, где "
            "разрезать. Сделай якорь длиннее, чтобы встречался ровно один раз.")
    offset = text.index(args.anchor)
    if offset == 0:
        die(f"{args.id}: якорь в самом начале заметки — архив будет пустым, "
            "разгрузка ничего не изменит.")
    archive_ops, tail_ops = note_slice(note_ops(note), offset)
    # Побайто, ДО любой записи: склейка архива и хвоста == исходный текст.
    if note_to_text(archive_ops) + note_to_text(tail_ops) != text:
        die(f"{args.id}: срез заметки не сходится с исходным текстом — "
            "внутренний сбой note_slice, запись не отправлялась.")

    if args.note_id:
        archive_note = note_task(args.note_id, cfg)
        if archive_note.get("projectId") != pid:
            die(f"{args.note_id}: это заметка другого проекта — архив туда не "
                "попадёт в представление привязанного.")
    else:
        notes = sorted(project_notes(pid), key=lambda t: t["id"])
        if not notes:
            die(f"{args.id}: у проекта нет заметки, куда положить архив.\n"
                "  создай: sing.py notes --add \"Архив заметок\"")
        if len(notes) > 1:
            known = "\n  ".join(f"{n['id']}  {n.get('title', '')}" for n in notes)
            die(f"{args.id}: у проекта {len(notes)} заметки — не знаю, куда "
                f"архивировать.\n  {known}\n"
                "  выбери явно: sing.py note-unload "
                f"{args.id} --anchor \"...\" --note-id <T-…>")
        archive_note = notes[0]

    date = time.strftime("%Y-%m-%d", time.gmtime())
    a_ops = note_ops(archive_note.get("note"))
    if a_ops:
        tail = a_ops[-1].get("insert") if isinstance(a_ops[-1], dict) else None
        sep = "\n" if isinstance(tail, str) and tail.endswith("\n") else "\n\n"
        a_ops.append({"insert": sep})
    a_ops.append({"insert": f"Архив заметки {args.id} — {date}",
                  "attributes": {"bold": True}})
    a_ops.append({"insert": ": заметка разгружена, на карте остался хвост. "
                             f"Карточка: {task_link(args.id)}\n"})
    a_ops.extend(archive_ops)
    new_archive = note_dump(a_ops)

    c_ops = list(tail_ops)
    if c_ops:
        tail = c_ops[-1].get("insert") if isinstance(c_ops[-1], dict) else None
        sep = "\n" if isinstance(tail, str) and tail.endswith("\n") else "\n\n"
        c_ops.append({"insert": sep})
    c_ops.append({"insert": f"⚠ Заметка разгружена {date}: часть до якоря → "
                  f"архив в заметке проекта ({task_link(archive_note['id'])})."})
    new_card = note_dump(c_ops)

    for what, dumped in (("архив", new_archive), ("карта", new_card)):
        if len(dumped.encode()) > NOTE_SIZE_LIMIT:
            die(f"{args.id}: итоговая заметка ({what}) — {len(dumped.encode())} "
                f"байт, больше предела записи ~40 КБ — разгрузка остановлена "
                "до записи.")

    backup_path = write_note_backup(args.id, note)
    # Сначала архив, потом карта: если вторая запись не дойдёт, данные уже в
    # архиве, а карта ещё несёт всю заметку — потери нет ни в каком исходе.
    set_task_fields(archive_note["id"], {"note": new_archive},
                    archive_note, watched=NOTE_WATCHED)
    col_before = task_column(args.id, pid)
    _, fresh_card = set_task_fields(args.id, {"note": new_card}, task,
                                    watched=SET_WATCHED)
    col_after = task_column(args.id, pid)
    if col_before != col_after:
        die(f"{args.id}: разгрузка заметки задел(а) доску — колонка была "
            f"{col_before}, стала {col_after}.\n"
            "  Меняться должна только заметка: проверь задачу в трекере.")

    print(f"{args.id}: заметка разгружена — было {len(text)} символов, на карте "
          f"осталось {len(note_to_text(fresh_card.get('note')))} (хвост + маркер)")
    print(f"  архив: {len(note_to_text(archive_ops))} символов → заметка проекта "
          f"{archive_note['id']} ({task_link(archive_note['id'])})")
    print(f"  бэкап: {backup_path}")
    print(f"  {task_link(args.id)}")


def cmd_unarchive(args):
    """Восстановить карту из дневника: journalDate=null, checked=0.

    Приложение уносит карту в дневник при отметке «выполнена» и прячет её из
    представления проекта, тогда как `board` продолжает показывать её в колонке
    — ложная «открыта» (инцидент 10-10, карта T-0e305f51). Единственный штатный
    путь вернуть живую карту — эта команда; без переписывания полей (PATCH не
    шлёт), канбан-связка не трогается.
    """
    cfg, _ = load_config()
    t = assert_task_allowed(args.id, cfg)
    if not t.get("journalDate"):
        print(f"{task_head(args.id, t)} — и так не в дневнике (journalDate пуст), "
              f"нечего делать\n  {task_link(args.id)}")
        return
    had_mark = int(t.get("checked") or 0) == 1
    request("POST", f"/task/{args.id}/unarchive")
    fresh = request("GET", f"/task/{args.id}")
    if fresh.get("journalDate") or int(fresh.get("checked") or 0) != 0:
        die(f"{args.id}: сервер ответил, но состояние не изменилось "
            f"(journalDate={fresh.get('journalDate')!r}, "
            f"checked={fresh.get('checked')!r}).\n"
            f"  Повторить: sing.py unarchive {args.id}")
    tail = ", отметка «выполнена» снята" if had_mark else ""
    print(f"{task_head(args.id, t)} — восстановлена из дневника{tail}"
          f"\n  {task_link(args.id)}")


def same_title(a, b):
    """Сравнение заголовков «на глаз»: без HTML, регистра и лишних пробелов.

    HTML тут не теория: клиент приложения оборачивает похожее на домен в <a href>,
    и после синхронизации тот же самый заголовок перестаёт совпадать побайтно.
    """
    norm = lambda s: " ".join(plain(s or "").split()).strip().lower()
    return norm(a) == norm(b)


def closed_mark(task):
    """Чем датировать «эту задачу уже закрывали»: даты закрытия у задачи НЕТ.

    Замер по живой доске (19.09, 60 карточек): у всех 55 закрытых `complete` = 0,
    `completeLast` = None — момент закрытия трекер не хранит вовсе. Следа два, и
    оба косвенные: `journalDate` — когда приложение унесло карточку в дневник
    (медиана задержки после закрытия 23 минуты, но бывает и 284 суток, см.
    references/api.md), `modificatedDate` — последняя правка (epoch мс строкой),
    у закрытой задачи это обычно её же `done --report`.

    Поэтому фраза называет ИСТОЧНИК даты, а не выдаёт её за дату закрытия:
    ошибиться в такой мелочи здесь значит соврать в единственном факте, ради
    которого предупреждение и читают.
    """
    if task.get("journalDate"):
        return f"в дневнике с {local_date(task['journalDate'])}"
    try:
        day = datetime.datetime.fromtimestamp(
            int(task.get("modificatedDate")) / 1000).date().isoformat()
    except (TypeError, ValueError):
        return "когда закрыта — трекер не говорит"
    return f"последняя правка {day}"


def dup_twins(tasks, title):
    """Двойники по заголовку среди задач проекта: (открытые, закрытые).

    На вход идёт ДОСКА ЦЕЛИКОМ (board_tasks), включая унесённое в дневник:
    открытые здесь — это ровно прежний open_tasks (не закрыта и не в дневнике),
    а закрытые раньше не искались вовсе.

    Закрытая — это `checked=1` ИЛИ `journalDate`, одного поля мало. Приложение
    уносит закрытое в дневник не сразу (на этой доске 40 закрытых карточек с
    `journalDate` и 15 без него), а архивируя проект целиком, уносит и
    невыполненное — тогда `journalDate` есть, а `checked` нет.

    Повторяющаяся серия закрытым двойником НЕ считается — ни шаблон
    (`recurrence`), ни порождённые им экземпляры (`recurrenceGeneratorId`).
    Экземпляр совпадает по заголовку с каждым предыдущим ПО УСТРОЙСТВУ серии:
    на этой доске все три группы одинаковых заголовков — серии (6, 2 и 2
    карточки), то есть предупреждение срабатывало бы только на них и всегда. А
    предупреждение, которое срабатывает всегда, перестают читать — вместе с тем
    единственным случаем, ради которого оно написано.

    Открытый экземпляр серии двойником остаётся: его не надо заводить заново,
    он уже стоит на доске, и прежний отказ здесь — правильный ответ.
    """
    open_twins, done_twins = [], []
    for t in tasks:
        if not same_title(t.get("title"), title):
            continue
        if int(t.get("checked") or 0) == 1 or t.get("journalDate"):
            if t.get("recurrence") is None and not t.get("recurrenceGeneratorId"):
                done_twins.append(t)
        else:
            open_twins.append(t)
    return open_twins, done_twins


# Нечёткий дубль: та же работа в других словах. Нормализованное точное
# совпадение его пропускает — инциденты 10-18 и 10-28: три параллельные
# карточки на один долг «windows-нога + issue/PR» и две на один долг
# «MEMORY.md сверх лимита» — заголовки различались словами, а работа была
# одна, и доска приняла её несколько раз.
#
# Механизм чисто лексический, без моделей: Jaccard по МНОЖЕСТВУ токенов
# нормализованного заголовка. Порог подобран замером на живой доске
# (setup-qwencode, 2026-10-29, 152 открытые карточки, 6178 пересекающихся
# пар): наибольший overlap легитимных серий — «Прогнать Windows-ногу PR
# #14335 …» vs «…#15815 …» (0.79), «Upstream …#11791 (RU-explain): снять
# патч» vs «…#11847 (RU-recap) …» (0.73), пары «мониторить» не выше 0.55.
# 0.85 не срабатывает ни на одну из них (запас 0.06) и ловит
# близкие переформулировки: перестановка слов, пунктуационные варианты
# («issue/pr» vs «issue+pr» — точный дубль их не видит), замена одного слова
# в длинном заголовке.
#
# Полная парафразировка (другие глаголы, overlap 0.47–0.77 — фактические
# пары инцидента 10-18) лежит в диапазоне легитимных серий и лексической
# метрикой от них не отделяется: её ловит правило «перед add сверить доску
# по теме», fuzzy — последний рубеж против близкого дубля, а не замена ему.
FUZZY_TITLE_THRESHOLD = 0.85

_TITLE_TOKEN_RE = re.compile(r"[a-zа-яё0-9]+")


def title_tokens(s):
    """Множество токенов нормализованного заголовка.

    Та же нормализация, что в same_title (без HTML, регистра и лишних
    пробелов), плюс разбивка на всё, что не буква и не цифра: «issue+pr»
    и «issue и pr» дают одно множество, хотя побайтовым сравнением
    заголовков они различаются.
    """
    return set(_TITLE_TOKEN_RE.findall(
        " ".join(plain(s or "").split()).strip().lower()))


def fuzzy_title_overlap(a, b):
    """Насколько заголовки — одна работа в разных словах: Jaccard по
    множествам токенов (0..1). 1.0 — одно и то же множество слов в другом
    порядке; 0 — общих токенов нет."""
    ta, tb = title_tokens(a), title_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def fuzzy_twins(tasks, title):
    """Близкие дубли заголовка среди ОТКРЫТЫХ карточек проекта.

    Только открытые: закрытый близкий дубль — законная повторяемая работа
    (как и точный), а открытый ТОЧНЫЙ дубль уже отвергает dup_twins — до
    fuzzy проверки дело не доходит. Близкий — предупреждение, а не отказ:
    похожий заголовок не доказательство той же работы, и ложный отказ
    блокировал бы легитимную близкую карточку; решение создать — за
    человеком.

    Повторяющиеся серии исключены — как в закрытом двойнике: экземпляр серии
    по устройству совпадает с соседями, и предупреждение, срабатывающее на
    каждом, перестают читать.
    """
    out = []
    for t in tasks:
        if int(t.get("checked") or 0) == 1 or t.get("journalDate"):
            continue
        if t.get("recurrence") is not None or t.get("recurrenceGeneratorId"):
            continue
        if same_title(t.get("title"), title):
            continue
        if fuzzy_title_overlap(t.get("title"), title) >= FUZZY_TITLE_THRESHOLD:
            out.append(t)
    return out


def cmd_add(args):
    cfg, _ = command_config(args)
    # Наблюдение с живой сессии: из 11 вызовов `add` ни один не пришёл с --note,
    # и вся очередь встала на доску голыми заголовками. Пользователь это увидел
    # как «в карточках нет описания» — описание не потерялось, его не писали.
    # План и результат обязательны, а постановка задачи была необязательной:
    # именно её читает человек, решая, браться ли.
    if not args.note and not args.no_note:
        die(f"«{args.title}»: нужно описание — что сделать и как понять, что готово.\n"
            f"  sing.py add \"...\" --note \"...\"\n"
            "Заголовок на доске виден целиком, карточка нужна ради подробностей:\n"
            "цель (должно X, сейчас Y), контекст (файлы, образец), границы (что не\n"
            "трогать), критерий готовности. Заголовок исчерпывает задачу —\n"
            "явно: --no-note.")
    # Механизм под правило «доска — первое действие»: само правило кодом не
    # подпирается, а вот его следствие — да. На живой сессии оборвавшийся `add`
    # оставил задачу без колонки, агент не посмотрел доску и создал её заново —
    # T-07bd60fd и T-3874bba6 с побайтно одинаковым заголовком.
    if not args.dup_ok:
        # Выборка — доска ЦЕЛИКОМ, включая дневник, и одна на обе проверки.
        # Раньше здесь стоял open_tasks(), и уже сделанная работа была невидима:
        # агент заводил её заново, а отказ так и писал «уже открыта» (T-cf565316).
        # `init` свою защиту от дублей всегда строил на board_tasks — `add`
        # оставался единственным местом, где выборка обрывалась на открытых.
        # Цена та же: все проверки — один GET /task (замер 19.09: add — 8 запросов
        # до правки и 8 после, 60 задач проекта против окна в 200).
        board = board_tasks(cfg["projectId"])
        twins, done_twins = dup_twins(board, args.title)
        if twins:
            cmap = column_map(cfg["projectId"])
            roles = {v: k for k, v in (cfg.get("columns") or {}).items()}
            lines = "\n".join(
                f"    {t['id']}  [{roles.get(cmap.get(t['id']), 'вне колонок')}]"
                for t in twins)
            die(f"Такая задача уже открыта — {len(twins)} шт.:\n{lines}\n"
                "  Продолжить её, а не заводить вторую: sing.py show <id>\n"
                "  Задача «вне колонок» — это оборвавшийся add, чинится: "
                "sing.py move <id> todo\n"
                "  Нужны две задачи с одним заголовком — явно: --dup-ok.")
        if done_twins:
            # Предупреждение, а не отказ: повторяемая работа законна (ротация
            # журнала, чистка веток — такие карточки на этой доске есть), и
            # отказ на неё научил бы жать --dup-ok не глядя, то есть выключать
            # заодно и защиту от открытого двойника. Печатается ДО создания:
            # упади POST — факт «это уже делали» всё равно уже сказан.
            lines = "\n".join(f"    {t['id']}  {closed_mark(t)}\n"
                              f"      {task_link(t['id'])}" for t in done_twins)
            print(f"  ⚠ такое уже делали и закрыли — {len(done_twins)} шт. "
                  f"(задача всё равно создаётся):\n{lines}\n"
                  "    повторяемая работа — так и надо; та же самая — прервись и "
                  "прочитай,\n    чем она кончилась: sing.py show <id>  ·  "
                  "заглушить проверку целиком: --dup-ok")
        near = fuzzy_twins(board, args.title)
        if near:
            # Предупреждение, а не отказ: см. fuzzy_twins — похожий заголовок
            # не доказательство той же работы. Печатается ДО создания, как
            # предупреждение о закрытом двойнике: упади POST — факт «похожая
            # уже открыта» всё равно уже сказан.
            lines = "\n".join(
                f"    {t['id']}  «{plain(t.get('title'))}»\n"
                f"      {task_link(t['id'])}" for t in near)
            print(f"  ⚠ похожая уже открыта — {len(near)} шт. "
                  f"(задача всё равно создаётся):\n{lines}\n"
                  "    та же работа в другой формулировке — прервись и "
                  "продолжи ту: sing.py show <id>\n"
                  "    разные задачи — продолжай · заглушить проверку "
                  "целиком: --dup-ok")
    body = {"title": args.title, "projectId": cfg["projectId"]}
    if args.note:
        body["note"] = note_append(None, args.note)
    if args.parent:
        assert_task_allowed(args.parent, cfg)
        body["parent"] = args.parent
    if args.group:
        body["group"] = resolve_group(cfg["projectId"], args.group, create=args.new_group)
    if args.priority is not None:
        body["priority"] = args.priority
    if args.deadline:
        body["deadline"] = parse_date(args.deadline)
    if args.start:
        body["start"] = parse_date(args.start, "--start")
    t = request("POST", "/task", body=body)
    tid = t["id"]
    # Задача уже создана. Всё, что упадёт дальше, обязано назвать её id: без него
    # сироту не найти — на доске она проваливается в «вне колонок», и агент просто
    # создаёт задачу заново. Ровно так на живой сессии появился дубль.
    if move_to_column(tid, col_id(cfg, args.column), fatal=False,
                      project_id=cfg["projectId"]) is None:
        die(f"{tid}: СОЗДАНА, но осталась без колонки (сеть не дала привязать).\n"
            f"  задача существует, повторный add сделает дубль — почини её:\n"
            f"    sing.py move {tid} {args.column}")
    # Строка успеха — ПЕРВАЯ в выводе после создания: агент читает вывод сверху,
    # и первое «⚠» (поле не взято, стена в заметке) читается как ОТКАЗ — 27.10
    # подсказка о формате заметки заставила агента повторить add, почти заведя
    # дубль (T-12a7842d). Все предупреждения — после строки «создана».
    mark_card_shown()
    print(f"{tid}: создана в колонке '{args.column}' — {args.title}")
    if not cfg.get("adhoc"):
        print(f"  {task_link(tid)}")
    # Сервер в ответе на POST отдаёт созданный объект — это готовое свидетельство
    # того, что поле он взял, и стоит оно ноль лишних запросов. Молча проглоченный
    # `priority`/`deadline` выглядел бы как успех: задача создана, поле пустое.
    # Не `die`: задача уже существует, ронять команду здесь значит толкать на
    # повторный add и дубль. Поэтому — предупреждение и готовая починка.
    dropped = [k for k in ("priority", "deadline", "start")
               if k in body and not field_applied(k, t, body[k])]
    if dropped:
        fix = " ".join(f"--{k} '{body[k]}'" for k in dropped)
        print(f"  ⚠ трекер не взял {', '.join(FIELD_TITLES[k] for k in dropped)} — "
              f"дописать: sing.py set {tid} {fix}")
    later = starts_later(t) if body.get("start") else None
    if later:
        # Задача создана «на будущее» — сказать это сразу. Иначе агент, заведя
        # карточку, не найдёт её в `next` и решит, что `add` не сработал.
        print(f"  начало {later}: до этого дня очередь её не выдаст, "
              "на доске она видна с пометкой")
    warn_start_after_deadline(t)
    if cfg.get("adhoc"):
        # Задача уехала в соседний проект: из этого репозитория её больше ничем
        # не открыть (show/report сверяют проект задачи с привязкой), поэтому
        # ссылка обязана быть в выводе — иначе карточку не найти.
        print(f"  проект «{cfg.get('projectTitle')}» ({cfg['projectId']}) — "
              "по --project, привязка репозитория не менялась\n"
              f"  {task_link(tid)}")
    if args.note:
        warn_wall(args.note, "постановка")
        warn_bare_ids(args.note, "постановка")


def cmd_move(args):
    """Поставить задачу в колонку, ничего больше не трогая.

    Нужна для починки: задача без колонки (упал `add`) видна только в разделе
    «вне колонок», а вернуть её было нечем — `release` заодно снимает теги и
    отметку выполнения, то есть чинит не то.
    """
    cfg, _ = load_config()
    task = assert_task_allowed(args.id, cfg)
    res = move_to_column(args.id, col_id(cfg, args.column), project_id=cfg["projectId"])
    print(f"{task_head(args.id, task)} — {res} — {args.column}\n  {task_link(args.id)}")


def rename_task(task_id, new_title, task=None):
    """Сменить заголовок и подтвердить ПЕРЕЧИТЫВАНИЕМ, вернув сохранённый.

    Возвращает (старый, сохранённый). Сохранённый может отличаться от
    отправленного: клиент приложения нормализует заголовки при синхронизации,
    поэтому показывать надо то, что реально лежит в трекере, а не то, что мы
    послали. Код 200 здесь ничего не доказывает (AGENTS.md §4), а одно
    немедленное чтение не отличает «ещё не применил» от «не применил» —
    различает только время, отсюда тот же цикл, что у set_task_tags().

    Правка заголовка не должна задевать ничего другого: PATCH с лишним полем
    легко стирает состояние задачи, поэтому checked/journalDate/tags/complete
    сверяются до и после.
    """
    task = task or request("GET", f"/task/{task_id}")
    old = task.get("title", "")
    watched = ("checked", "journalDate", "complete", "projectId")

    def snapshot(t):
        state = {k: t.get(k) for k in watched}
        state["tags"] = sorted(t.get("tags") or [])
        return state

    before = snapshot(task)
    request("PATCH", f"/task/{task_id}", body={"title": new_title})

    fresh = None
    for attempt in range(1, TAG_SETTLE_TRIES + 1):
        fresh = request("GET", f"/task/{task_id}")
        if (fresh.get("title") or "").strip() == new_title.strip():
            break
        if attempt < TAG_SETTLE_TRIES:
            time.sleep(TAG_SETTLE_PAUSE)
    else:
        die(f"{task_id}: заголовок не применился за {TAG_SETTLE_TRIES} "
            f"перечитываний ({TAG_SETTLE_PAUSE * (TAG_SETTLE_TRIES - 1):.0f} с) — "
            f"в трекере по-прежнему «{(fresh or {}).get('title', '')}».\n"
            "  Причин две, и отсюда они неразличимы: очередь синхронизации "
            "трекера ещё не применила запись, либо сервер принял её и не "
            "применил.\n"
            "  Различает повтор: та же команда прошла — была очередь; упала "
            "снова — смотри задачу в трекере.")

    after = snapshot(fresh)
    touched = [k for k in before if before[k] != after[k]]
    if touched:
        die(f"{task_id}: переименование задело лишнее — {', '.join(touched)}.\n"
            f"  было {  {k: before[k] for k in touched} }, стало { {k: after[k] for k in touched} }.\n"
            "  Заголовок изменён, остальное состояние задачи изменяться не должно.")
    return old, fresh.get("title", "")


def cmd_rename(args):
    """Переименовать карточку. Заголовок — то, по чему человек находит задачу."""
    cfg, _ = load_config(required=False)
    task = assert_task_allowed(args.id, cfg)
    new = args.title.strip()
    if not new:
        die(f"{args.id}: пустой заголовок — переименовывать не во что.")
    if new == (task.get("title") or "").strip():
        print(f"{args.id}: заголовок уже такой — {task.get('title')}")
        return
    old, saved = rename_task(args.id, new, task)
    print(f"{args.id}: переименована\n  было:  {old}\n  стало: {saved}"
          + ("\n  ⚠ трекер сохранил не то, что отправлено — показан сохранённый"
             if saved.strip() != new else ""))


def set_task_fields(task_id, fields, task=None, watched=SET_WATCHED):
    """Записать поля задачи ОДНИМ PATCH и подтвердить ПЕРЕЧИТЫВАНИЕМ.

    Возвращает `(было, стало)` — словарь прежних значений и свежую задачу.
    Поле не применилось за отведённые перечитывания — `die`: этот API умеет
    ответить `200`, ничего не сделав (AGENTS.md §4), и докладывать об успехе по
    коду ответа нельзя. Одно немедленное чтение при этом не отличает «ещё не
    применил» от «не применил» — различает только время, отсюда тот же цикл с
    паузой, что у `rename_task()` и `set_task_tags()`.

    PATCH с лишним полем легко стирает состояние задачи, поэтому то, чего
    правка касаться не должна, сверяется до и после. Набор сверяемых полей —
    параметр: `regroup` стережёт ещё и родителя с заметкой (`REGROUP_WATCHED`),
    для приоритета с дедлайном они избыточны.
    """
    task = task or request("GET", f"/task/{task_id}")

    def snapshot(t):
        state = {k: t.get(k) for k in watched}
        state["tags"] = sorted(t.get("tags") or [])
        return state

    before_guard = snapshot(task)
    before = {k: task.get(k) for k in fields}
    request("PATCH", f"/task/{task_id}", body=fields)

    fresh = None
    for attempt in range(1, TAG_SETTLE_TRIES + 1):
        fresh = request("GET", f"/task/{task_id}")
        missed = [k for k, v in fields.items() if not field_applied(k, fresh, v)]
        if not missed:
            break
        if attempt < TAG_SETTLE_TRIES:
            time.sleep(TAG_SETTLE_PAUSE)
    else:
        lines = "\n".join(
            f"    {FIELD_TITLES.get(k, k)}: просили {field_show(k, fields[k])}, "
            f"в трекере {field_show(k, (fresh or {}).get(k))}" for k in missed)
        die(f"{task_id}: правка не применилась за {TAG_SETTLE_TRIES} "
            f"перечитываний ({TAG_SETTLE_PAUSE * (TAG_SETTLE_TRIES - 1):.0f} с):\n"
            f"{lines}\n"
            "  Сервер ответил успехом, но поле не изменилось. Причин две, и "
            "отсюда они неразличимы: очередь синхронизации трекера ещё не "
            "применила запись, либо сервер принял её и не применил.\n"
            "  Различает повтор: та же команда прошла — была очередь; упала "
            "снова — смотри задачу в трекере.")

    # Поля тела — намеренная правка: их применимость подтверждена циклом
    # field_applied выше, в guard они не входят (иначе восстановление watched-
    # поля ложно падало: «стало» == то, что просили; инцидент 2026-11-15,
    # восстановление parent после mass-regroup).
    touched = [k for k, v in snapshot(fresh).items()
               if k not in fields and before_guard[k] != v]
    if touched:
        die(f"{task_id}: правка задела лишнее — {', '.join(touched)}.\n"
            f"  было { {k: before_guard[k] for k in touched} }, "
            f"стало { {k: snapshot(fresh)[k] for k in touched} }.\n"
            "  Меняться должны только названные поля.")
    return before, fresh


def cmd_set(args):
    """Сменить приоритет, дедлайн и/или дату старта у СУЩЕСТВУЮЩЕЙ задачи.

    До этой команды `--priority`/`--deadline` были только у `add`, то есть поля
    задавались один раз при создании и больше не менялись. На живой сессии
    шесть карточек оказались принятыми рисками, а понизить им приоритет было
    нечем: либо руками в приложении, либо пересоздавать карточку — а это потеря
    id, тегов `agent:*` и истории отчётов (T-62ba2372).
    """
    cfg, _ = load_config(required=False)
    task = assert_task_allowed(args.id, cfg)

    fields = {}
    if args.priority is not None:
        fields["priority"] = args.priority
    # `is None` против пустой строки — это не придирка: «не трогать» и «снять»
    # обязаны различаться. `--deadline ''` пишет null, отсутствие флага не
    # отправляет поле вовсе.
    if args.deadline is not None:
        fields["deadline"] = parse_date(args.deadline)
    if args.start is not None:
        fields["start"] = parse_date(args.start, "--start")
    if not fields:
        die(f"{args.id}: нечего менять — нужен --priority, --deadline и/или --start.\n"
            "  sing.py set <id> --priority 0            # 0=высокий, 1=обычный, 2=низкий\n"
            "  sing.py set <id> --deadline 2026-10-15\n"
            "  sing.py set <id> --start 2026-10-01      # раньше неё next не выдаст\n"
            "  sing.py set <id> --deadline ''           # снять дедлайн (то же у --start)")

    def value_of(t, k):
        """Приоритета может не быть в задаче вовсе, и это «обычный», а не пусто."""
        return prio_of(t) if k == "priority" else t.get(k)

    # Уже такое значение — не пишем вовсе. Иначе подтверждение перечитыванием
    # ничего не подтверждает: «поле равно ожидаемому» было бы верно и до PATCH.
    already = [k for k, v in fields.items() if field_applied(k, task, v)]
    todo = {k: v for k, v in fields.items() if k not in already}
    for k in already:
        print(f"{args.id}: {FIELD_TITLES[k]} уже {field_show(k, value_of(task, k))}"
              " — не трогаю")
    if not todo:
        warn_start_after_deadline(task)
        print(f"  {task_link(args.id)}")
        return

    _, fresh = set_task_fields(args.id, todo, task)
    for k in todo:
        print(f"{args.id}: {FIELD_TITLES[k]} {field_show(k, value_of(task, k))}"
              f" -> {field_show(k, value_of(fresh, k))}")
    # Что означает новая дата старта для очереди — словами, тем же текстом, что
    # печатает `next`: иначе «поле записано» не отвечает на вопрос «а почему
    # задача пропала из выдачи».
    if "start" in todo:
        later = starts_later(fresh)
        print(f"  начало {later}: до этого дня очередь задачу не выдаст, "
              "на доске она видна с пометкой" if later
              else "  дата старта не в будущем — для очереди задача обычная")
        if (later and cfg and cfg.get("columns", {}).get("review")
                and task_column(args.id, cfg["projectId"]) == col_id(cfg, "review")):
            warn_review_start(fresh)
    warn_start_after_deadline(fresh)
    print(f"  {task_link(args.id)}")


# Секция и колонка ортогональны (api.md), поэтому `regroup` стережёт и то, чего
# `set` не стережёт: родителя и заметку. Именно их теряет PATCH с лишним полем, а
# заметка в этом скилле — постановка задачи и вся история отчётов.
REGROUP_WATCHED = SET_WATCHED + ("parent", "note")


def cmd_regroup(args):
    """Перенести СУЩЕСТВУЮЩУЮ задачу в секцию проекта или снять секцию.

    `--group` был только у `add`: секция задавалась один раз при создании. Разложить
    уже стоящую на доске очередь по разделам было нечем — либо руками в приложении,
    либо пересоздавать карточку с потерей `T-`id, тегов `agent:*` и отчётов.

    Снятие секции — не `null`: у задач «вне секций» в поле `group` лежит id
    безымянной служебной группы проекта (см. `fake_group`), а `null` сервер
    отвергает четырёхсотым. Отсюда `--clear`, который эту группу находит чтением.
    """
    cfg, _ = load_config(required=False)
    task = assert_task_allowed(args.id, cfg)
    pid = task["projectId"]
    if bool(args.group) == bool(args.clear):
        die(f"{args.id}: нужно ровно одно — название секции или --clear.\n"
            "  sing.py regroup <T-id> \"Название секции\"   # перенести\n"
            "  sing.py regroup <T-id> --clear              # вернуть вне секций")

    known = {g["id"]: g["title"] for g in project_groups(pid)}
    if args.clear:
        gid = fake_group(pid)
        if not gid:
            die(f"{args.id}: у проекта {pid} нет служебной группы — снимать секцию "
                "некуда.\n  «вне секций» в этом API — это её id, а не null: "
                "PATCH {\"group\": null} отвергается (400).")
        where = "вне секций"
    else:
        # resolve_group пропускает любой `Q-…` без проверки — для `add` этого
        # хватает (ошибётся сервер при создании), а здесь неизвестная секция
        # обязана отказывать ДО записи, поэтому id сверяется со списком секций.
        gid = resolve_group(pid, args.group)
        if gid not in known:
            listing = ", ".join(f"«{t}»" for t in known.values()) or "нет ни одной"
            die(f"{args.id}: секции {gid} нет в проекте. Есть: {listing}.\n"
                f"  Завести: sing.py groups --create \"...\"")
        where = f"«{known[gid]}»"

    was = task.get("group")
    was_where = f"«{known[was]}»" if was in known else "вне секций"
    # Уже в этой секции — PATCH не отправляется вовсе: подтверждать было бы
    # нечего, «поле равно ожидаемому» верно и до записи (та же логика, что в set).
    if was == gid:
        out = sys.stderr if args.json else sys.stdout
        print(f"{args.id}: уже {where} — не трогаю\n  {task_link(args.id)}", file=out)
        if args.json:
            _regroup_json(args.id, task, cfg, known)
        return

    # Колонка — не поле задачи, а отдельная связка, и снимком до/после её не
    # поймать изнутри set_task_fields. Проверяется здесь: перенос между секциями
    # доски касаться не должен вовсе (секция и колонка ортогональны).
    col_before = task_column(args.id, pid)
    _, fresh = set_task_fields(args.id, {"group": gid}, task, watched=REGROUP_WATCHED)
    col_after = task_column(args.id, pid)
    if col_before != col_after:
        die(f"{args.id}: перенос в секцию задел доску — колонка была {col_before}, "
            f"стала {col_after}.\n  Секция и колонка ортогональны, меняться должна "
            "только секция: проверь задачу в трекере.")

    out = sys.stderr if args.json else sys.stdout
    print(f"{args.id}: {was_where} -> {where}\n  {task_link(args.id)}", file=out)
    if args.json:
        _regroup_json(args.id, fresh, cfg, known)


def _regroup_json(task_id, task, cfg, known):
    """Подтверждённое состояние карточки тем же объектом, что у show/list.

    Машинный вывод у меняющей команды — это ПЕРЕЧИТАННОЕ состояние, а не эхо
    запроса: по нему вызывающий и сверяет, что секция действительно та.
    """
    pid = task.get("projectId")
    cid = task_column(task_id, pid)
    roles = {v: k for k, v in (cfg or {}).get("columns", {}).items()}
    names = {s["id"]: s["name"] for s in project_statuses(pid)}
    titles = tag_titles([task])
    json_out(task_json(task, role=roles.get(cid),
                       column_name=names.get(cid) if cid else None,
                       tags=task_tags(task, titles),
                       group_title=known.get(task.get("group")),
                       appUrl=task_link_app(task_id)))


def cmd_rm(args):
    """Удалить задачу. Для уборки за собой: правила требуют убирать тестовые
    данные в тот же заход, а команды удаления в скилле не было вовсе."""
    cfg, _ = load_config(required=False)
    t = assert_task_allowed(args.id, cfg)
    title = t.get("title", "")
    if not args.yes:
        die(f"{args.id}: «{title}»\n"
            "  удаление необратимо — подтверди явно: sing.py rm <id> --yes")
    request("DELETE", f"/task/{args.id}")
    if request("GET", f"/task/{args.id}", soft=True) is not None:
        die(f"{args.id}: сервер ответил, но задача на месте — не удалена.")
    print(f"{args.id}: удалена — {title}")


def checklist_items(task_id):
    """Пункты чек-листа задачи в ТОМ ЖЕ порядке, в каком их видит агент.

    Один источник порядка на показ и на поиск — принципиально: ссылаться на
    пункт по номеру можно только если нумерация в выводе `show`/`next` и
    нумерация в `check` считаются одинаково. Разойдись сортировка — команда
    молча отметит соседний пункт.
    """
    items = [c for c in paged("/checklist-item", "checklistItems", {"parent": task_id})
             if not c.get("removed")]
    return sorted(items, key=lambda c: (c.get("parentOrder")
                                        if c.get("parentOrder") is not None else 0))


def item_done(item):
    return bool(item.get("done"))


def print_checklist(items, indent="  "):
    """Показать чек-лист с номерами и прогрессом.

    Номер — не украшение: это дешёвый способ сослаться на пункт, и он обязан
    быть в каждом выводе чек-листа, иначе агенту придётся делать лишний запрос
    ради `CH-`id.
    """
    if not items:
        return
    ready = sum(1 for c in items if item_done(c))
    print(f"\n--- чек-лист {ready}/{len(items)} ---")
    for n, c in enumerate(items, 1):
        print(f"{indent}{n}. " + ("[x] " if item_done(c) else "[ ] ")
              + plain(c.get("title", "")))


def resolve_item(items, ref):
    """Найти пункт чек-листа по номеру из вывода, тексту или CH-id.

    Три способа, потому что ссылаются на пункт трое разных: агент только что
    прочитал `show`/`next` и держит в руках номер; человек смотрит в карточку и
    называет пункт словами; скрипт знает `CH-`id. Требовать id было бы лишним
    запросом на каждую отметку, а запрещать текст — заставлять человека считать
    строки.

    Неоднозначность — отказ, а не «возьму первый»: отмеченный не тот пункт
    выглядит как выполненная работа, и никто не пойдёт это перепроверять.
    """
    ref = (ref or "").strip()
    if ref.startswith("CH-"):
        hit = next((c for c in items if c.get("id") == ref), None)
        if not hit:
            die(f"«{ref}»: такого пункта в чек-листе этой задачи нет.")
        return hit
    if re.fullmatch(r"\d+", ref):
        n = int(ref)
        if not 1 <= n <= len(items):
            die(f"«{ref}»: в чек-листе {len(items)} пункт(ов), номера — от 1 "
                f"до {len(items)}.")
        return items[n - 1]
    low = ref.casefold()
    if not low:
        die("Пустая ссылка на пункт: нужен номер, текст пункта или CH-id.")
    # Точное совпадение бьёт подстроку: пункт «тесты» не должен спорить с
    # пунктом «тесты на пагинацию», если назвали его целиком.
    pool = [c for c in items if plain(c.get("title", "")).strip().casefold() == low]
    if not pool:
        pool = [c for c in items if low in plain(c.get("title", "")).casefold()]
    if not pool:
        die(f"«{ref}»: пункт не найден. Список — sing.py checklist <T-id>.")
    if len(pool) > 1:
        listing = "\n".join("    " + plain(c.get("title", "")) for c in pool)
        die(f"«{ref}»: под описание подходит пунктов — {len(pool)}:\n{listing}\n"
            "  уточни текст или сошлись на номер из вывода show/next.")
    return pool[0]


def cmd_checklist(args):
    cfg, _ = load_config(required=False)
    assert_task_allowed(args.id, cfg)
    if not args.items:
        # Без аргументов — показать: нумерованный список и есть тот вход, по
        # которому потом зовут check, а отдельная команда ради этого лишняя.
        items = checklist_items(args.id)
        if not items:
            print(f"{args.id}: чек-листа нет.")
            return
        print_checklist(items)
        return
    existing = checklist_items(args.id)
    base = max((c.get("parentOrder") or 0 for c in existing), default=-1) + 1
    for i, title in enumerate(args.items):
        request("POST", "/checklist-item",
                body={"parent": args.id, "title": title, "parentOrder": base + i})
    fresh = checklist_items(args.id)
    # По коду ответа не верим (AGENTS.md §4): сверяем, что пункты реально легли.
    added = len(fresh) - len(existing)
    if added != len(args.items):
        die(f"{args.id}: отправлено пунктов {len(args.items)}, а в задаче их стало "
            f"больше на {added}. Сервер ответил, но применил не всё.")
    print(f"{args.id}: добавлено пунктов — {len(args.items)}")
    print_checklist(fresh)


def set_checklist(args, done):
    """`check` / `uncheck`: отметить пункты и УБЕДИТЬСЯ, что отметка встала.

    `POST /checklist-item/{id}/check` отвечает 200 и на пункте, который не
    изменился, поэтому единственная настоящая проверка — перечитать список
    тем же запросом, каким его показывают `show`/`next`, и посмотреть на `done`.
    """
    cfg, _ = load_config(required=False)
    assert_task_allowed(args.id, cfg)
    items = checklist_items(args.id)
    if not items:
        die(f"{args.id}: чек-листа нет — отмечать нечего.\n"
            f"  завести: sing.py checklist {args.id} \"шаг 1\" \"шаг 2\"")
    # Сначала разбираем ВСЕ ссылки и только потом пишем: отказ на третьем
    # аргументе не должен оставить половину пунктов отмеченной.
    targets, seen = [], set()
    for ref in args.items:
        hit = resolve_item(items, ref)
        if hit["id"] not in seen:
            seen.add(hit["id"])
            targets.append(hit)
    verb = "check" if done else "uncheck"
    touched = [c for c in targets if item_done(c) != done]
    for c in touched:
        request("POST", f"/checklist-item/{c['id']}/{verb}")
    fresh = {c["id"]: c for c in checklist_items(args.id)}
    stuck = [c for c in touched if item_done(fresh.get(c["id"], c)) != done]
    if stuck:
        names = ", ".join(plain(c.get("title", "")) for c in stuck)
        die(f"{args.id}: сервер ответил 200, но done не изменился у пунктов: {names}.\n"
            "  Состояние трекера не изменилось так, как ожидалось.")
    word = "отмечено" if done else "снято отметок"
    skipped = len(targets) - len(touched)
    tail = f", уже было — {skipped}" if skipped else ""
    print(f"{args.id}: {word} — {len(touched)}{tail}")
    print_checklist(sorted(fresh.values(),
                           key=lambda c: (c.get("parentOrder")
                                          if c.get("parentOrder") is not None else 0)))


def cmd_check(args):
    set_checklist(args, done=True)


def cmd_uncheck(args):
    set_checklist(args, done=False)


# ------------------------------------------------------------- сверка с эталоном

# Скилл живёт в репозитории-эталоне, а работают агенты с копиями, разложенными по
# каталогам инструментов. Правило «после правки — раскатать, до работы — сверить»
# было текстом в AGENTS.md и не сработало ни разу: правку помнят, раскатку нет.
# Поэтому сверка висит на командах, которые рабочий цикл и так делает
# обязательными, — их выполняет любой из пяти агентов и ровно в те два момента,
# когда расхождение ещё можно отработать: перед началом правок и при закрытии.
SYNC_CHECK_COMMANDS = {"start", "done"}


def skill_repo_root(start=None):
    """Корень репозитория-эталона этого скилла, если работа идёт именно в нём.

    В любом другом репозитории сверять нечего и предупреждать не о чем. Признак —
    install.sh рядом с SKILL.md именно этого скилла: одного install.sh мало,
    он есть у половины репозиториев на диске.
    """
    d = os.path.abspath(start or os.getcwd())
    while True:
        skill = os.path.join(d, "SKILL.md")
        if os.path.isfile(os.path.join(d, "tools", "install.sh")) and os.path.isfile(skill):
            try:
                with open(skill, encoding="utf-8") as f:
                    head = f.read(512)
            except OSError:
                return None
            return d if "name: singularity-tasks" in head else None
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def warn_if_skill_drifted(command):
    """Предупредить, если установленные копии скилла разошлись с этим деревом.

    Проверка локальная (сравнение файлов), без сети и без обращения к трекеру.
    Три правила, от которых зависит, будут ли её читать:

      * при совпадении не печатает ничего — гейт, который краснеет на каждом
        действии, перестают читать;
      * никогда не раскатывает сама: из worktree раскатка залила бы в общие
        каталоги чужую незакоммиченную ветку;
      * никогда не роняет команду — сверка не важнее задачи, ради которой её
        позвали, поэтому любая её собственная поломка проходит молча.
    """
    if command not in SYNC_CHECK_COMMANDS or os.environ.get("SINGULARITY_NO_SYNC_CHECK"):
        return
    root = skill_repo_root()
    if not root:
        return
    try:
        r = subprocess.run(
            ["bash", os.path.join(root, "tools", "install.sh"), "--check", "--quiet"],
            cwd=root, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return
    # 0 — совпадает; 1 — расхождение; прочее — сверить не удалось, это не повод шуметь
    if r.returncode != 1:
        return
    targets = (r.stdout or "").strip() or "подробности ниже"
    out = ["", f"⚠ установленные копии скилла разошлись с этим деревом: {targets}",
           "  Либо правка ещё не раскатана, либо база этого дерева устарела:",
           "  пять агентов сейчас работают не по тому, что ты видишь.",
           "  Что именно разошлось: tools/install.sh --check"]
    if os.path.isfile(os.path.join(root, ".git")):   # .git-файл => подключённый worktree
        out.append("  Это worktree — отсюда не раскатывать: install.sh зальёт эту ветку"
                   " в общие каталоги поверх работы параллельных сессий.")
    else:
        out.append("  Раскатать: tools/install.sh")
    print("\n".join(out), file=sys.stderr)


# --------------------------------------------------------------------------- CLI


# Команды с машинным выводом. Список нужен не для красоты: на нём стоит проверка
# в tests/test_pure.py, и новая команда без флага уронит её, а не обнаружится
# через месяц ответом argparse «unrecognized arguments: --json» посреди чужой
# сверки. Проверяются обе стороны — флаг без строки в списке тоже красный.
#
# Показывающие команды здесь все до одной. Из меняющих попали `regroup` и `notes`:
# обе печатают не эхо запроса, а ПЕРЕЧИТАННОЕ состояние, то есть ровно то, ради
# чего вызывающий и читает машинный вывод. Остальные меняющие (`set`, `rename`,
# `move`) флага не имеют: добавлять его надо тем же механизмом и вместе со строкой
# здесь, а не вторым способом печатать JSON.
JSON_COMMANDS = ("projects", "board", "next", "ready", "groups", "list", "show",
                 "regroup", "notes")

JSON_HELP = ("машинный вывод: в stdout только JSON, предупреждения и подсказки — "
             "в stderr; формат объекта задачи одинаков во всех командах")


def json_flag(sp):
    sp.add_argument("--json", action="store_true", help=JSON_HELP)


def build_parser():
    """Разбор аргументов отдельно от запуска: набор проверяет состав флагов, не
    выполняя команд."""
    p = argparse.ArgumentParser(prog="sing.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    # Глобальный флаг перед подкомандой — канон `sing.py --agent <имя> <cmd>`
    # (брифы суб-сессий). Субкомандные --agent объявлены с
    # default=argparse.SUPPRESS: иначе дефолт None субпарсера затер бы
    # значение глобального флага (поведение argparse < 3.13).
    p.add_argument("--agent",
                   help="имя агента (по умолчанию $SINGULARITY_AGENT); "
                        "канон — перед подкомандой: sing.py --agent <имя> <cmd>")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("doctor", help="проверить токен и привязку репо")
    sp.add_argument("--write", action="store_true",
                    help="проверить и права на запись: пробная задача создаётся "
                         "в привязанном проекте и удаляется в том же заходе")
    sp.set_defaults(fn=cmd_doctor)

    sp = sub.add_parser("projects", help="список проектов")
    json_flag(sp)
    sp.set_defaults(fn=cmd_projects)

    sp = sub.add_parser("init", help="привязать репо к проекту (по умолчанию — сухой прогон)")
    sp.add_argument("--project",
                    help="название проекта или P-id; по умолчанию — имя каталога репозитория")
    sp.add_argument("--path", default=".", help="корень репозитория")
    sp.add_argument("--columns", help='JSON вида {"todo":"К работе",...}')
    sp.add_argument("--own-columns", action="store_true",
                    help="создать свои колонки, даже если системных ещё нет "
                         "(доска раздвоится, когда приложение досоздаст свои)")
    sp.add_argument("--no-tasks", action="store_true",
                    help="не создавать обязательные задачи проекта")
    sp.add_argument("--apply", action="store_true", help="выполнить план")
    sp.set_defaults(fn=cmd_init)

    # Разовая адресация соседнего проекта. Текст один на три команды: расхождение
    # в справке читается как разница в поведении, которой нет.
    PROJECT_REF = ("другой подпроект «" + ROOT_PROJECT_TITLE + "» "
                   "(название или P-id) — на одну эту команду; "
                   "привязку репозитория не меняет")

    sp = sub.add_parser("board", help="доска проекта по колонкам")
    sp.add_argument("--limit", type=int, default=10,
                    help="сколько закрытых показывать в колонке done")
    sp.add_argument("--project", metavar="ПРОЕКТ", help=PROJECT_REF)
    json_flag(sp)
    sp.set_defaults(fn=cmd_board)

    sp = sub.add_parser("next", help="следующая задача из очереди")
    sp.add_argument("--column", default="todo", choices=COLUMN_ORDER)
    sp.add_argument("--group", help="брать только из секции (название или Q-id)")
    json_flag(sp)
    sp.set_defaults(fn=cmd_next)

    sp = sub.add_parser("ready", help="готовые к взятию задачи по всем подпроектам "
                                      "«" + ROOT_PROJECT_TITLE + "»")
    sp.add_argument("--limit", type=int, default=10,
                    help="сколько готовых показывать на проект")
    json_flag(sp)
    sp.set_defaults(fn=cmd_ready)

    sp = sub.add_parser("orphan", help="сироты: открытые карты без живой "
                                       "kanban-связки, по всем подпроектам")
    sp.add_argument("--bind", action="store_true",
                    help="привязать кандидатов к «Новые» их проекта "
                         "(пре-чек на карту, подтверждение перечитыванием)")
    sp.set_defaults(fn=cmd_orphan)

    sp = sub.add_parser("groups", help="секции проекта")
    sp.add_argument("--create", metavar="НАЗВАНИЕ", help="завести секцию")
    json_flag(sp)
    sp.set_defaults(fn=cmd_groups)

    sp = sub.add_parser("notes", help="заметки проекта (контекст для агента): "
                                      "без аргументов — показать все")
    sp.add_argument("--add", metavar="ЗАГОЛОВОК", help="создать заметку")
    sp.add_argument("--show", metavar="ID", help="одна заметка целиком")
    sp.add_argument("--edit", metavar="ID",
                    help="переписать заметку текстом из --text")
    sp.add_argument("--append", action="store_true",
                    help="с --edit: дописать --text в конец, а не переписывать")
    sp.add_argument("--rm", metavar="ID", help="удалить заметку (нужен --yes)")
    sp.add_argument("--yes", action="store_true", help="подтвердить удаление")
    sp.add_argument("--text", help="текст заметки (для --add и --edit)")
    json_flag(sp)
    sp.set_defaults(fn=cmd_notes)

    sp = sub.add_parser("list", help="задачи в колонке")
    sp.add_argument("--column", default="todo", choices=COLUMN_ORDER)
    sp.add_argument("--group", help="только из секции (название или Q-id)")
    sp.add_argument("--mine", action="store_true", help="только со своим agent-тегом")
    sp.add_argument("--agent", default=argparse.SUPPRESS,
                    help="имя агента (по умолчанию $SINGULARITY_AGENT)")
    sp.add_argument("--project", metavar="ПРОЕКТ", help=PROJECT_REF)
    json_flag(sp)
    sp.set_defaults(fn=cmd_list)

    sp = sub.add_parser("whoami", help="под каким тегом работает этот агент")
    sp.add_argument("--agent", default=argparse.SUPPRESS)
    sp.set_defaults(fn=cmd_whoami)

    sp = sub.add_parser("show", help="карточка задачи")
    sp.add_argument("id")
    json_flag(sp)
    sp.set_defaults(fn=cmd_show)

    sp = sub.add_parser("start", help="взять задачу в работу: план, колонка, agent-тег")
    sp.add_argument("id")
    sp.add_argument("--plan", help="что собираешься сделать, в двух-трёх пунктах")
    sp.add_argument("--no-plan", action="store_true",
                    help="осознанно без плана (задача на одно движение)")
    sp.add_argument("--take-over", action="store_true",
                    help="забрать задачу, занятую другим агентом (снимет его метку)")
    sp.add_argument("--agent", default=argparse.SUPPRESS,
                    help="имя агента (по умолчанию $SINGULARITY_AGENT)")
    sp.set_defaults(fn=cmd_start)

    sp = sub.add_parser("report", help="дописать отчёт в заметку задачи")
    sp.add_argument("id")
    sp.add_argument("text")
    sp.add_argument("--agent", default=argparse.SUPPRESS)
    sp.set_defaults(fn=cmd_report)

    sp = sub.add_parser("done", help="закрыть задачу (или отправить на проверку)")
    sp.add_argument("id")
    sp.add_argument("--report", help="результат: что сделано, чем проверено, коммит")
    sp.add_argument("--no-report", action="store_true",
                    help="осознанно без результата")
    sp.add_argument("--review", action="store_true", help="в колонку review, не закрывать")
    sp.add_argument("--no-plan", action="store_true",
                    help="закрыть задачу, которую не брали через start")
    sp.add_argument("--agent", default=argparse.SUPPRESS)
    sp.set_defaults(fn=cmd_done)

    sp = sub.add_parser("release", help="вернуть задачу в очередь и снять свой тег")
    sp.add_argument("id")
    sp.add_argument("--report", help="объяснение, почему возвращена")
    sp.add_argument("--agent", default=argparse.SUPPRESS)
    sp.set_defaults(fn=cmd_release)

    sp = sub.add_parser("block", help="пометить задачу заблокированной")
    sp.add_argument("id")
    sp.add_argument("reason")
    sp.add_argument("--agent", default=argparse.SUPPRESS)
    sp.set_defaults(fn=cmd_block)

    sp = sub.add_parser("note-edit",
                        help="переписать строку/блок заметки задачи in-place "
                             "(без rm+re-add)")
    sp.add_argument("id")
    sp.add_argument("pairs", nargs="*", metavar="ПАРА",
                    help="пары OLD NEW: заменить одно вхождение OLD на NEW; "
                         "пары применяются последовательно")
    sp.set_defaults(fn=cmd_note_edit)

    sp = sub.add_parser("note-unload",
                        help="разгрузить большую заметку карты: архив части до "
                             "якоря — в заметку проекта, на карте — хвост + маркер")
    sp.add_argument("id")
    sp.add_argument("--anchor", required=True, metavar="ТЕКСТ",
                    help="текст, встречающийся в заметке ровно ОДИН раз: всё до "
                         "него — в архив, с него — остаётся на карте")
    sp.add_argument("--note-id", metavar="T-ID",
                    help="заметка проекта для архива (по умолчанию — "
                         "единственная заметка проекта)")
    sp.set_defaults(fn=cmd_note_unload)

    sp = sub.add_parser("unarchive",
                        help="восстановить карту из дневника: снять journalDate "
                             "и отметку «выполнена»")
    sp.add_argument("id")
    sp.set_defaults(fn=cmd_unarchive)

    sp = sub.add_parser("add", help="создать задачу/подзадачу")
    sp.add_argument("title")
    sp.add_argument("--parent", help="T-id родительской задачи")
    sp.add_argument("--group", help="секция проекта (название или Q-id)")
    sp.add_argument("--new-group", action="store_true",
                    help="завести секцию, если её нет")
    sp.add_argument("--column", default="todo", choices=COLUMN_ORDER)
    sp.add_argument("--dup-ok", action="store_true",
                    help="не проверять двойников: ни отказа на открытого, "
                         "ни предупреждения на уже закрытого")
    sp.add_argument("--note", help="описание: цель, контекст, границы, критерий готовности")
    sp.add_argument("--no-note", action="store_true",
                    help="осознанно без описания (заголовок исчерпывает задачу)")
    sp.add_argument("--priority", type=int, choices=[0, 1, 2],
                    help="0=высокий, 1=обычный, 2=низкий")
    sp.add_argument("--deadline", help=DATE_HELP)
    sp.add_argument("--start", help=START_HELP)
    sp.add_argument("--project", metavar="ПРОЕКТ", help=PROJECT_REF)
    sp.set_defaults(fn=cmd_add)

    sp = sub.add_parser("move", help="переставить задачу в колонку (починка доски)")
    sp.add_argument("id")
    sp.add_argument("column", choices=COLUMN_ORDER)
    sp.set_defaults(fn=cmd_move)

    sp = sub.add_parser("rename", help="переименовать карточку с подтверждением по факту")
    sp.add_argument("id")
    sp.add_argument("title")
    sp.set_defaults(fn=cmd_rename)

    sp = sub.add_parser("set",
                        help="сменить приоритет, дедлайн и/или дату старта задачи")
    sp.add_argument("id")
    sp.add_argument("--priority", type=int, choices=[0, 1, 2],
                    help="0=высокий, 1=обычный, 2=низкий")
    sp.add_argument("--deadline",
                    help=DATE_HELP + "; пустая строка '' — снять дедлайн")
    sp.add_argument("--start",
                    help=START_HELP + "; пустая строка '' — снять дату старта")
    sp.set_defaults(fn=cmd_set)

    sp = sub.add_parser("regroup", help="перенести задачу в секцию проекта или снять секцию")
    sp.add_argument("id")
    sp.add_argument("group", nargs="?", metavar="СЕКЦИЯ",
                    help="название секции или Q-id; секции нет — отказ "
                         "(завести: sing.py groups --create)")
    sp.add_argument("--clear", action="store_true",
                    help="снять секцию: задача вернётся «вне секций»")
    json_flag(sp)
    sp.set_defaults(fn=cmd_regroup)

    sp = sub.add_parser("rm", help="удалить задачу (уборка за собой)")
    sp.add_argument("id")
    sp.add_argument("--yes", action="store_true", help="подтвердить удаление")
    sp.set_defaults(fn=cmd_rm)

    sp = sub.add_parser("checklist", help="чек-лист задачи: показать или добавить пункты")
    sp.add_argument("id")
    sp.add_argument("items", nargs="*",
                    help="пункты для добавления; без них — показать текущий чек-лист")
    sp.set_defaults(fn=cmd_checklist)

    ITEM_REF = ("номер из вывода show/next, текст пункта "
                "(точное совпадение или однозначная часть) либо CH-id")

    sp = sub.add_parser("check", help="отметить пункт чек-листа выполненным")
    sp.add_argument("id")
    sp.add_argument("items", nargs="+", metavar="ПУНКТ", help=ITEM_REF)
    sp.set_defaults(fn=cmd_check)

    sp = sub.add_parser("uncheck", help="снять отметку с пункта чек-листа")
    sp.add_argument("id")
    sp.add_argument("items", nargs="+", metavar="ПУНКТ", help=ITEM_REF)
    sp.set_defaults(fn=cmd_uncheck)

    return p


def main():
    args = build_parser().parse_args()
    # Короткие префиксы id задачи (как их цитируют в заголовках и отчётах)
    # разрешить до диспетчеризации: каждая команда получит полный UUID, и
    # дальше он ходит в API как есть. Полной id разрешение не видно вовсе —
    # ни доп. запроса, ни вывода.
    for attr in ("id", "parent"):
        if getattr(args, attr, None):
            setattr(args, attr, resolve_task_id(getattr(args, attr)))
    args.fn(args)
    if _CARD_SHOWN:
        # Напоминание догоняет вывод, строки которого несут название и ссылку:
        # пересказывай строку в чат, а не id из памяти (11-05, T-93f70b25).
        print("⚠ В текст для человека карта — «название + ссылка» из вывода выше; "
              "голый T-... id — только в командах и --json.", file=sys.stderr)
    warn_if_skill_drifted(args.cmd)


if __name__ == "__main__":
    main()
