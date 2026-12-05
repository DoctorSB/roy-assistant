"""«Рой» — вопросы по курсу локальной моделью (Ollama) по базе знаний vault/Темы.

Как отвечает:
  1. модель видит каталог из 90 статей (тема → статья → описание) и выбирает
     1–2 подходящие + ключевые слова для поиска;
  2. дополнительно по ключевым словам ищутся факты во всех конспектах
     (vault/Конспекты) — на случай, если ответ сказан мимоходом;
  3. модель отвечает только по этим материалам, со ссылками [урок, таймкод].

Запуск:
  python3 service/ask.py "когда ставить магазин?"     # ответ в консоли
  python3 service/ask.py --serve                      # веб-страница http://localhost:8765
Только стандартная библиотека Python 3; нужен запущенный Ollama
(brew services start ollama) с моделью gemma4:12b (ollama pull gemma4:12b).
"""
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

BEE = Path(__file__).resolve().parents[1]  # корень проекта (папка с service/ и pipeline/)
VAULT = BEE / "vault"
TOPICS = VAULT / "Темы"
NOTES = VAULT / "Конспекты"
OLLAMA = "http://localhost:11434"
# По умолчанию Gemma 4 12B: на 15 тестовых вопросах точнее qwen3-bee (8b) —
# верно выбирает статьи и прямо показывает расхождения авторов; ≈90 с на вопрос
# против ≈75 с. Другие: BEE_MODEL=qwen3-bee (8b) или qwen3-bee-4b (вдвое быстрее,
# небрежнее) python3 service/ask.py … Сравнение — service/tests/answers/.
MODEL = os.environ.get("BEE_MODEL", "gemma4:12b")
PORT = 8765
# Скорость на M4/16 ГБ: чтение запроса ≈160 ток/с без кэша, ответ ≈17 ток/с,
# поэтому материалов даём ≈8 тыс. токенов и просим короткий ответ.
NUM_CTX = 12288          # меньше 16384 — меньше памяти под кэш (на 16 ГБ иначе своп)
CHARS_PER_TOKEN = 2.55   # замерено: каталог 18,6 тыс. символов = 7,5 тыс. токенов
CONTEXT_TOKENS = 8500    # материалы; остаток до NUM_CTX — инструкция и ответ
FACTS_RESERVE = 1000     # токенов под факты из конспектов
ANSWER_TOKENS = 900      # потолок длины ответа (просим ~250 слов)
KEEP_ALIVE = "30m"       # не выгружать модель между вопросами
DESC_WORDS = 22          # сколько слов описания статьи показывать в каталоге
MAX_ARTICLES = 2
MAX_FACTS = 12

LINK = re.compile(r"\[\[([^\]|#]+)(?:\|([^\]]*))?\]\]")
TS = r"\d{1,2}:\d\d:\d\d(?:[–-]\d{1,2}:\d\d:\d\d)?"


def nfc(s):
    return unicodedata.normalize("NFC", s)


# ---------- база знаний ----------

def load_articles():
    """Все статьи: тема, название, путь, описание (строка «> …»)."""
    if not TOPICS.exists():
        raise SystemExit(f"Нет {TOPICS} — база знаний не найдена.")
    arts = []
    for p in sorted(TOPICS.glob("*/*.md")):
        if p.name == "_Описание.md":
            continue
        m = re.search(r"(?m)^>\s*(.+)$", p.read_text(encoding="utf-8"))
        arts.append({"topic": p.parent.name, "title": p.stem, "path": p,
                     "desc": m.group(1).strip() if m else ""})
    return arts


def catalog(arts):
    """Нумерованный каталог статей, сгруппированный по темам."""
    lines, topic = [], None
    for i, a in enumerate(arts, 1):
        if a["topic"] != topic:
            topic = a["topic"]
            lines.append(f"\n## {topic}")
        words = a["desc"].split()
        desc = " ".join(words[:DESC_WORDS]) + ("…" if len(words) > DESC_WORDS else "")
        lines.append(f"{i}. {a['title']} — {desc}")
    return "\n".join(lines).strip()


def compact(text, sources):
    """Статья без фронтматтера и списка уроков; ссылки [[путь|имя]], ТС → [имя, ТС].

    sources пополняется: имя → путь урока (чтобы потом сделать ссылки на видео).
    """
    text = re.sub(r"(?s)^---\n.*?\n---\n", "", text)
    text = text.split("\n## Уроки по теме")[0]

    def cite(m):
        path, name = m.group(1).strip(), (m.group(2) or m.group(1).split("/")[-1]).strip()
        ts = m.group(3)
        if path.startswith(("Темы/", "Конспекты/")):
            return name
        sources.setdefault(name, path)
        if not ts:
            return name
        first = re.match(r"\d{1,2}:\d\d:\d\d", ts).group(0)  # один таймкод — модели проще
        return f"[{name}, {first}]"

    text = re.sub(r"\[\[([^\]|#]+)(?:\|([^\]]*))?\]\](?:,\s*((?:" + TS + r")(?:,\s*" + TS + r")*))?",
                  cite, text)
    # «([A, 00:01]; [B, 00:02])» → «[A, 00:01]; [B, 00:02]»
    text = re.sub(r"\((\[[^()]*\])\)", r"\1", text)
    return text.strip()


def lesson_title(path):
    return path.split("/")[-1]


def search_facts(keywords, exclude_lessons, limit=MAX_FACTS):
    """Факты из конспектов, где встречается больше всего ключевых слов."""
    stems = {nfc(k.lower())[:max(4, len(k) - 2)] for k in keywords if len(k) >= 3}
    if not stems:
        return []
    found = []
    for p in NOTES.rglob("*.md"):
        lesson = p.relative_to(NOTES).with_suffix("").as_posix()
        for line in p.read_text(encoding="utf-8").splitlines():
            m = re.match(r"- \*\*\[(\d\d:\d\d:\d\d)\]\*\*\s*(.+)", line)
            if not m:
                continue
            low = nfc(m.group(2).lower())
            score = sum(s in low for s in stems)
            if score:
                found.append((score, lesson, m.group(1), m.group(2)))
    found.sort(key=lambda f: (-f[0], f[1] in exclude_lessons))
    return found[:limit]


# ---------- Ollama ----------

class NoStructuredOutput(Exception):
    """Модель в этой версии Ollama не умеет ответ по JSON-схеме (например gemma4)."""


STRUCTURED = {}  # модель → поддерживает ли format (узнаём при первом вызове)


def chat(messages, fmt=None, stream=False, num_predict=ANSWER_TOKENS):
    # num_ctx одинаковый во всех вызовах — иначе Ollama перезагружает модель
    body = {"model": MODEL, "messages": messages, "stream": stream, "think": False,
            "keep_alive": KEEP_ALIVE,
            "options": {"temperature": 0.2, "num_predict": num_predict, "num_ctx": NUM_CTX}}
    if fmt:
        body["format"] = fmt
    req = urllib.request.Request(f"{OLLAMA}/api/chat", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    try:
        resp = urllib.request.urlopen(req, timeout=600)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        if fmt and "structured output" in detail:
            raise NoStructuredOutput(detail) from e
        raise SystemExit(f"Ollama вернула ошибку {e.code}: {detail[:200]}")
    except OSError as e:
        raise SystemExit(f"Ollama не отвечает ({e}). Запустите: brew services start ollama")
    if not stream:
        return json.loads(resp.read())
    return _lines(resp)


def _lines(resp):
    """Поток ответа Ollama; при досрочном выходе (gen.close()) соединение
    закрывается, и Ollama прекращает генерацию."""
    try:
        for line in resp:
            if line.strip():
                yield json.loads(line)
    finally:
        resp.close()


PICK_SYSTEM = (
    "Ты — навигатор по базе знаний курса пчеловодства и эко-бизнеса. "
    "Тебе дан пронумерованный каталог статей и вопрос пользователя. "
    "Выбери 1–2 статьи, в которых скорее всего есть ответ (вторую — только если вопрос "
    "явно затрагивает две темы) — их номера в id_статей, и 3–8 ключевых слов для поиска по конспектам уроков "
    "(существительные в начальной форме, синонимы, термины пчеловодства). "
    "Ответь только JSON.")
# Ollama выводит поля по алфавиту, поэтому номера — в поле «id_статей» (латиница
# раньше кириллицы): модель 4b выписывает много ключевых слов и, если они идут
# первыми, обрывает JSON раньше номеров. maxItems не ставим — 4b от него сбивается.
PICK_FORMAT = {"type": "object", "required": ["id_статей", "ключевые_слова"], "properties": {
    "id_статей": {"type": "array", "items": {"type": "integer"}},
    "ключевые_слова": {"type": "array", "items": {"type": "string"}}}}

ANSWER_SYSTEM = (
    "Ты — помощник по курсу пчеловодства и эко-бизнеса. Отвечай ТОЛЬКО по материалам "
    "ниже (статьи базы знаний и факты из конспектов уроков), ничего не добавляй от себя. "
    "Пиши по-русски, коротко и конкретно: до 250 слов, 4–10 пунктов, только самое "
    "важное для вопроса — цифры, сроки, шаги. После каждого утверждения ставь "
    "источник в квадратных скобках, скопировав его из материалов рядом с этим фактом: "
    "[название урока, чч:мм:сс]. Источник — это всегда урок из квадратных скобок, "
    "а не название материала или статьи. Если авторы курса расходятся во мнениях — "
    "скажи об этом. "
    "Если ответа в материалах нет, прямо скажи «В материалах курса ответа не нашлось» "
    "и не выдумывай.")


REWRITE_RULE = (
    "Перед новым вопросом даны предыдущие вопросы этого чата. Если новый вопрос — "
    "уточнение, непонятное без них (например «а осенью?», «а сколько стоит?»), запиши в "
    "q_полный_вопрос его самостоятельную формулировку: сохрани ВСЕ слова и смысл нового "
    "вопроса и добавь недостающую тему из ПОСЛЕДНЕГО предыдущего вопроса. Пример: "
    "«Чем кормить пчёл вместо сахара?» + «а канди можно?» → «Можно ли кормить пчёл "
    "канди вместо сахара?»; «Сколько магазинов ставить?» + «а если семья слабая?» → "
    "«Сколько магазинов ставить, если семья слабая?». Если новый вопрос понятен сам по "
    "себе — повтори его без изменений. Статьи выбирай по полному вопросу.")
# полный вопрос — сразу после номеров, до ключевых слов (на них 8b может
# зациклиться, и до последнего поля дело не дойдёт)
PICK_FORMAT_CHAT = {"type": "object",
                    "required": ["id_статей", "q_полный_вопрос", "ключевые_слова"],
                    "properties": {"id_статей": PICK_FORMAT["properties"]["id_статей"],
                                   "q_полный_вопрос": {"type": "string"},
                                   "ключевые_слова": PICK_FORMAT["properties"]["ключевые_слова"]}}
MAX_KEYWORDS = 8


def parse_pick(content):
    """JSON выбора статей, в том числе оборванный на середине или в ```json."""
    if "{" in content:
        content = content[content.index("{"):]
    try:
        return json.loads(content[:content.rindex("}") + 1] if "}" in content else content)
    except ValueError:
        pass
    data = {}
    m = re.search(r'"id_статей"\s*:\s*\[([\d,\s]*)', content)
    data["id_статей"] = [int(n) for n in re.findall(r"\d+", m.group(1))] if m else []
    m = re.search(r'"q_полный_вопрос"\s*:\s*"((?:[^"\\]|\\.)*)"', content)
    if m:
        data["q_полный_вопрос"] = json.loads(f'"{m.group(1)}"')
    kw = content.split('"ключевые_слова"', 1)[1].split("]")[0] if '"ключевые_слова"' in content else ""
    data["ключевые_слова"] = re.findall(r'"([^"]{2,40})"', kw)
    return data


def keywords_done(content):
    """Ключевые слова уже дописаны или их набралось достаточно — дальше не ждём:
    модель 8b порой зацикливается на них («зимовный запас пчёл…») на сотни токенов."""
    if '"ключевые_слова"' not in content:
        return False
    kw = content.split('"ключевые_слова"', 1)[1]
    return "]" in kw or len(re.findall(r'"[^"]{2,40}"', kw)) >= MAX_KEYWORDS


def pick_articles(question, arts, history=()):
    """Выбор статей. history — предыдущие вопросы чата: тогда модель заодно
    переписывает уточнение в самостоятельный вопрос (в том же вызове, чтобы
    не сбивать кэш каталога). Возвращает (статьи, ключевые слова, полный вопрос)."""
    history = list(history)[-3:]
    if history:
        prev = "\n".join(f"{i + 1}) {q}" for i, q in enumerate(history))
        # правило — после каталога: системный промпт и каталог должны совпадать
        # с обычным вызовом, иначе Ollama не возьмёт их из кэша (+20–45 с)
        system, fmt = PICK_SYSTEM, PICK_FORMAT_CHAT
        tail = (f"{REWRITE_RULE.strip()}\n\nПредыдущие вопросы этого чата:\n{prev}"
                f"\n\nНовый вопрос: {question}")
    else:
        system, fmt, tail = PICK_SYSTEM, PICK_FORMAT, f"Вопрос: {question}"
    msgs = [{"role": "system", "content": system},
            {"role": "user", "content": f"Каталог:\n{catalog(arts)}\n\n{tail}"}]
    gen = None
    if STRUCTURED.get(MODEL, True):
        try:
            gen = chat(msgs, fmt=fmt, stream=True, num_predict=400)
            STRUCTURED[MODEL] = True
        except NoStructuredOutput:
            STRUCTURED[MODEL] = False
    if gen is None:  # без схемы: просим JSON словами (после каталога — кэш не страдает)
        keys = list(fmt["properties"])
        example = {"id_статей": [12], "q_полный_вопрос": "…", "ключевые_слова": ["…", "…"]}
        example = {k: example[k] for k in keys}
        msgs[1]["content"] += ("\n\nОтветь только JSON без пояснений, поля строго в таком "
                               f"порядке: {json.dumps(example, ensure_ascii=False)}")
        gen = chat(msgs, stream=True, num_predict=400)
    content = ""
    for chunk in gen:
        content += chunk.get("message", {}).get("content", "")
        if keywords_done(content):
            break
    gen.close()
    data = parse_pick(content)
    full = str(data.get("q_полный_вопрос") or "").strip() if history else ""
    if not (5 <= len(full) <= 300):  # модель не справилась — вопрос как есть + предыдущий
        full = f"{question} (предыдущий вопрос: {history[-1]})" if history else question
    elif history:  # переписала, но потеряла значимое слово вопроса — допишем вопрос
        lost = [w for w in re.findall(r"[а-яёa-z]{5,}", nfc(question.lower()))
                if w[:4] not in nfc(full.lower())]
        if lost:
            full = f"{full} — {question}"
    question = full
    nums = [n for n in data.get("id_статей", []) if isinstance(n, int) and 1 <= n <= len(arts)]
    picked = list({n: arts[n - 1] for n in nums}.values())[:MAX_ARTICLES]  # порядок модели
    keywords = [str(k) for k in data.get("ключевые_слова", [])][:MAX_KEYWORDS]
    # главной (первой) делаем статью, чьё название ближе к вопросу по словам:
    # модель 8b порой ставит главную второй
    stems = {w[:5] for w in re.findall(r"[а-яё]{4,}", nfc(question.lower()))}

    def closeness(a):
        title, desc = nfc(a["title"].lower()), nfc(a["desc"].lower())
        return 2 * sum(s in title for s in stems) + sum(s in desc for s in stems)

    picked.sort(key=closeness, reverse=True)  # sort устойчивый: при равенстве — порядок модели
    if not picked:  # модель ничего не выбрала — берём ближайшую по словам статью, если есть
        best = max(arts, key=closeness)
        picked = [best] if closeness(best) >= 2 else []
    return picked, keywords, question


def summary_only(text):
    """Название, описание и раздел «Коротко» — для второй, вспомогательной статьи."""
    m = re.search(r"(?s)^(.*?## Коротко\n.*?)(?=\n## )", text)
    return (m.group(1) if m else text[:3000]).strip() + "\n…(полностью — в статье)"


def build_context(question, picked, keywords):
    """Тексты статей + найденные факты, в пределах бюджета контекста."""
    budget = CONTEXT_TOKENS * CHARS_PER_TOKEN
    sources, parts, used = {}, [], []
    for i, a in enumerate(picked):
        text = compact(a["path"].read_text(encoding="utf-8"), sources)
        if i > 0:
            text = summary_only(text)
        room = budget - FACTS_RESERVE * CHARS_PER_TOKEN - sum(map(len, parts))
        if room < 2000:
            break
        if len(text) > room:  # вторая статья не влезает целиком — берём начало
            text = text[:int(room)].rsplit("\n", 1)[0] + "\n…(статья сокращена)"
        # заголовок без названия статьи: иначе модель подписывает им источники
        parts.append(f"=== Материал {i + 1} ===\n{text}")
        used.append(a)
    words = keywords + re.findall(r"[А-Яа-яЁё]{5,}", question)
    facts = search_facts(words, set(sources.values()))
    if facts:
        lines = []
        for _, lesson, ts, fact in facts:
            name = lesson_title(lesson)
            sources.setdefault(name, lesson)
            line = f"- {fact} [{name}, {ts}]"
            if sum(map(len, parts)) + sum(map(len, lines)) + len(line) > budget:
                break
            lines.append(line)
        parts.append(f"=== Материал {len(parts) + 1}: факты из конспектов уроков ===\n"
                     + "\n".join(lines))
    return "\n\n".join(parts), sources, used


def timecode_owners(context):
    """Таймкод → урок, если таймкод в материалах встречается только у одного урока.

    Нужно, чтобы восстановить источник, если модель подписала его неверно."""
    owners = {}
    for name, ts in re.findall(r"\[([^\[\]]+?),\s*(\d{1,2}:\d\d:\d\d)\]", context):
        owners.setdefault(ts, set()).add(name.strip())
    return {ts: next(iter(n)) for ts, n in owners.items() if len(n) == 1}


CITE = re.compile(r"\d\d:\d\d:\d\d\]")
JUNK_STARTS = ("в материалах курса ответа", "источник")


class TailFilter:
    """Убирает из потока ответа лишние строки, если ответ уже со ссылками на уроки:
    «В материалах курса ответа не нашлось» (модель 4b дописывает её после хорошего
    ответа), повторный список «Источники: …» и строки из одних ссылок. Строку, которая может оказаться
    такой, придерживает до конца строки; остальной текст отдаёт сразу."""

    def __init__(self):
        self.done = ""   # уже отданный текст
        self.line = ""   # начало текущей строки, которое пока придержано
        self.line_open = False  # начало текущей строки уже отдано (она не лишняя)

    def _key(self, line):
        return line.strip().lstrip("-*>•— ").lower()

    def _maybe_junk(self, line):
        k = self._key(line)
        return k.startswith("[") or any(j.startswith(k) or k.startswith(j) for j in JUNK_STARTS)

    def _junk(self, line):
        k = self._key(line)
        if not CITE.search(self.done):
            return False
        only_refs = k.startswith("[") and not re.sub(r"\[[^\]]*\]|[\s;,.]", "", k)
        return (only_refs or k.startswith("источник")
                or (k.startswith(JUNK_STARTS[0]) and "не нашлось" in k))

    def feed(self, piece):
        out = ""
        for part in re.split(r"(\n)", piece):
            if not part:
                continue
            if part == "\n":
                line, self.line = self.line + "\n", ""
                if self.line_open:          # строка уже частично отдана — отдаём конец
                    out += "\n"
                    self.done += "\n"
                elif not self._junk(line):
                    out += line
                    self.done += line
                self.line_open = False
                continue
            if self.line_open:              # проверяем только начало строки
                out += part
                self.done += part
                continue
            self.line += part
            if not self._maybe_junk(self.line):
                out += self.line
                self.done += self.line
                self.line = ""
                self.line_open = True
        return out

    def flush(self):
        line, self.line = self.line, ""
        self.line_open = False
        return "" if self._junk(line) else line


TS_IN_BRACKETS = re.compile(r"\[([^\[\]]*?\d{1,2}:\d\d:\d\d[^\[\]]*)\]")
NUMBER = re.compile(r"(?<![\d.,])\d+(?:[.,]\d+)?")


def norm_ts(ts):
    return ts.zfill(8)


def numbers(text):
    """Числа текста без таймкодов, «2,5» → «2.5»."""
    text = re.sub(r"\d{1,2}:\d\d:\d\d", " ", text)
    found = {n.replace(",", ".") for n in NUMBER.findall(text)}
    # «3,5 тыс.» = 3500, «1,2 млн» = 1200000 — в источнике и ответе пишут по-разному
    for n, unit in re.findall(r"(\d+(?:[.,]\d+)?)\s*(тыс|млн)", text):
        v = float(n.replace(",", ".")) * (1000 if unit == "тыс" else 1000000)
        found.add(str(int(v)) if v == int(v) else str(v))
    return found


def check_answer(text, context):
    """Проверка ответа по материалам: у каждого пункта есть ли источник, есть ли его
    таймкод в материалах и стоят ли все цифры пункта рядом с этим таймкодом.

    Возвращает [{"line": номер строки ответа, "note": что не так}] — только проблемы,
    и число проверенных пунктов."""
    by_ts = {}
    for line in context.splitlines():
        for ts in re.findall(r"\d{1,2}:\d\d:\d\d", line):
            by_ts.setdefault(norm_ts(ts), []).append(line)
    problems, checked = [], 0
    for i, line in enumerate(text.splitlines()):
        body = re.sub(r"^\s*(\d+[.)]|[-*•—])\s*", "", line)
        if len(re.findall(r"[А-Яа-яЁёA-Za-z]{3,}", body)) < 4:
            continue  # пустая строка, заголовок, строка из одних ссылок
        stamps = [norm_ts(t) for b in TS_IN_BRACKETS.findall(body)
                  for t in re.findall(r"\d{1,2}:\d\d:\d\d", b)]
        if not stamps:
            if re.match(r"^\s*(\d+[.)]|[-*•])\s", line):  # пункт списка без ссылки
                checked += 1
                problems.append({"line": i, "note": "нет ссылки на урок"})
            continue
        checked += 1
        unknown = [t for t in stamps if t not in by_ts]
        if len(unknown) == len(stamps):
            problems.append({"line": i, "note": "таймкода нет в материалах"})
            continue
        src = " ".join(l for t in stamps for l in by_ts.get(t, []))
        missing = sorted(numbers(TS_IN_BRACKETS.sub(" ", body)) - numbers(src), key=float)
        if missing:
            problems.append({"line": i, "note": "в источнике нет чисел: " + ", ".join(missing)})
    return problems, checked


def answer(question, history=()):
    """Генератор событий: ('статус', текст) / ('источники', …) / ('текст', кусок).

    history — предыдущие вопросы того же чата: по ним уточнение переписывается в
    самостоятельный вопрос, и дальше всё идёт по нему. Прошлые ответы модели не
    передаются — контекст нужен под материалы."""
    arts = load_articles()
    yield "статус", "Выбираю статьи…" if not history else "Уточняю вопрос и выбираю статьи…"
    picked, keywords, full = pick_articles(question, arts, history)
    if full != question:
        yield "понят_как", full
    question = full
    yield "статьи", [{"title": a["title"], "topic": a["topic"],
                      "path": a["path"].relative_to(VAULT).with_suffix("").as_posix()}
                     for a in picked]
    context, sources, used = build_context(question, picked, keywords)
    yield "источники", sources
    yield "таймкоды", timecode_owners(context)
    yield "статус", ("Читаю: " + ", ".join(f"«{a['title']}»" for a in used)
                     if used else "Подходящих статей нет — ищу по конспектам") + "…"
    msgs = [{"role": "system", "content": ANSWER_SYSTEM},
            {"role": "user", "content": f"Материалы:\n\n{context}\n\nВопрос: {question}"}]
    flt, full = TailFilter(), ""
    for chunk in chat(msgs, stream=True):
        piece = flt.feed(chunk.get("message", {}).get("content", ""))
        if chunk.get("done"):
            piece += flt.flush()
        if piece:
            full += piece
            yield "текст", piece
        if chunk.get("done"):
            problems, checked = check_answer(full, context)
            yield "проверка", {"проблемы": problems, "пунктов": checked}
            yield "готово", {"prompt_tokens": chunk.get("prompt_eval_count"),
                             "answer_tokens": chunk.get("eval_count")}


# ---------- видео ----------

def media_path(lesson):
    """(файл, тип) для урока: mp4 из поля «видео» заметки, а если видео удалено —
    аудиодорожка audio/<имя>.m4a (имя = путь от корня проекта, «/» → «__», как в run.sh)."""
    note = VAULT / f"{lesson}.md"
    if not note.exists():
        return None, None
    m = re.search(r'(?m)^видео:\s*"(.*)"\s*$', note.read_text(encoding="utf-8"))
    if not m:
        return None, None
    # значение записано srt2md.yaml_str: кавычки и «\» экранированы
    video = Path(re.sub(r'\\(.)', r'\1', m.group(1)))
    if video.exists():
        return video, "video/mp4"
    try:
        name = video.relative_to(BEE).with_suffix("").as_posix().replace("/", "__")
    except ValueError:
        return None, None
    audio = BEE / "audio" / f"{name}.m4a"
    return (audio, "audio/mp4") if audio.exists() else (None, None)


def seconds(ts):
    h, m, s = map(int, ts.split(":"))
    return h * 3600 + m * 60 + s


# ---------- консоль ----------

def cli(question):
    for kind, data in answer(question):
        if kind == "статус":
            print(f"· {data}", file=sys.stderr)
        elif kind == "понят_как":
            print(f"· понял вопрос как: {data}", file=sys.stderr)
        elif kind == "текст":
            print(data, end="", flush=True)
        elif kind == "проверка":
            bad = data["проблемы"]
            print(f"\n\n· проверка: подтверждено {data['пунктов'] - len(bad)} из "
                  f"{data['пунктов']} пунктов", file=sys.stderr)
            for p in bad:
                print(f"  ⚠ строка {p['line'] + 1}: {p['note']}", file=sys.stderr)
        elif kind == "готово":
            print(f"\n· токенов в запросе: {data['prompt_tokens']}, в ответе: "
                  f"{data['answer_tokens']}", file=sys.stderr)


# ---------- чаты ----------
# Чат — файл service/chats/<id>.json: {"id", "title", "created", "updated", "items": [вопрос…]}.
# Каждый вопрос отвечается заново по материалам; модели передаётся только
# предыдущий вопрос чата (см. answer), поэтому длина чата на качество не влияет.

CHATS = BEE / "service/chats"
CHAT_ID = re.compile(r"^[\w-]{1,64}$")


def chat_path(chat_id):
    if not CHAT_ID.match(chat_id or ""):
        return None
    return CHATS / f"{chat_id}.json"


def chat_load(chat_id):
    path = chat_path(chat_id)
    if not path or not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def chat_save(c):
    CHATS.mkdir(exist_ok=True)
    tmp = CHATS / f".{c['id']}.tmp"
    tmp.write_text(json.dumps(c, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(chat_path(c["id"]))  # атомарно: оборванная запись не испортит чат


def chat_new(question):
    now = time.strftime("%Y-%m-%d %H:%M")
    chat_id = time.strftime("%Y%m%d-%H%M%S-") + format(int(time.time() * 1000) % 1000, "03d")
    title = question if len(question) <= 60 else question[:57].rsplit(" ", 1)[0] + "…"
    return {"id": chat_id, "title": title, "created": now, "updated": now, "items": []}


def chat_list():
    out = []
    for f in CHATS.glob("*.json") if CHATS.exists() else []:
        try:
            c = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            continue
        out.append({"id": c["id"], "title": c["title"], "updated": c["updated"],
                    "count": len(c["items"])})
    return sorted(out, key=lambda c: c["updated"], reverse=True)


# ---------- веб ----------

PAGE = r"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Рой — ИИ-помощник по курсу</title><style>
:root{--bg:#fbf8f1;--fg:#221f1a;--muted:#857e70;--accent:#b07a0c;--accent2:#d99a1e;--card:#fff;--line:#e9e2d2;
  --side:#f4efe3;--qbg:#f3e7c9;--warn:#b8392b;--shadow:0 10px 30px -12px rgba(120,84,10,.28);
  --serif:"New York",ui-serif,"Iowan Old Style","Palatino",Georgia,serif;
  --brand:"Avenir Next",Avenir,"Helvetica Neue",sans-serif;
  --sans:"Avenir Next",Avenir,-apple-system,BlinkMacSystemFont,system-ui,sans-serif}
@media (prefers-color-scheme:dark){:root{--bg:#191713;--fg:#ece6d8;--muted:#9b937f;--accent:#e6b445;--accent2:#f0c35a;
  --card:#23201a;--line:#363126;--side:#1e1c17;--qbg:#3a3120;--warn:#ff8a7a;--shadow:0 12px 34px -14px rgba(0,0,0,.7)}}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.6 var(--sans);display:flex;
  -webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility}
button{font:inherit;padding:10px 16px;border:0;border-radius:10px;background:var(--accent);color:#fff;cursor:pointer;transition:background .15s,border-color .15s,transform .1s}
button:hover{background:var(--accent2)} button:active{transform:scale(.97)}
button:disabled{opacity:.5;cursor:default;transform:none}
a{color:var(--accent)}

/* боковая панель */
aside{width:272px;flex:none;background:var(--side);border-right:1px solid var(--line);display:flex;flex-direction:column;height:100vh}
.brand{display:flex;align-items:center;gap:12px;margin:18px 16px 14px;font:200 20px/1.2 var(--brand);letter-spacing:.38em;text-transform:uppercase;color:var(--accent)}
.brand svg{flex:none}
#new{margin:0 12px 12px;text-align:left;background:transparent;color:var(--fg);border:1px solid var(--line)}
#new:hover{border-color:var(--accent);background:var(--card)}
#list{overflow-y:auto;flex:1;padding:0 8px 16px}
.chat{display:flex;align-items:center;border-radius:9px;margin-bottom:2px}
.chat a{flex:1;min-width:0;padding:7px 9px;color:var(--fg);text-decoration:none;font-size:14px}
.chat a span{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.chat a small{color:var(--muted);font-size:12px}
.chat.on{background:var(--card);box-shadow:inset 3px 0 0 var(--accent)}
.chat:hover{background:var(--card)}
.chat button{background:none;color:var(--muted);padding:4px 8px;visibility:hidden;font-size:15px}
.chat button:hover{color:var(--warn);background:none}
.chat:hover button{visibility:visible}
.empty-list{color:var(--muted);font-size:13px;padding:2px 10px}

/* основная часть */
#main{flex:1;min-width:0;display:flex;flex-direction:column;height:100vh;position:relative;overflow:hidden}
#main::before{content:"";position:absolute;inset:0;pointer-events:none;opacity:0;transition:opacity .4s;
  background:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='56' height='100'%3E%3Cpath d='M28 66L0 50V16L28 0l28 16v34L28 66v34' fill='none' stroke='%23c08a14' stroke-opacity='.13'/%3E%3C/svg%3E"),
    radial-gradient(ellipse 60% 45% at 50% 42%,rgba(226,170,50,.20),transparent 70%);
  -webkit-mask-image:radial-gradient(ellipse 70% 60% at 50% 45%,#000 30%,transparent 80%);
          mask-image:radial-gradient(ellipse 70% 60% at 50% 45%,#000 30%,transparent 80%)}
#feed,footer{position:relative}
#feed{flex:1;overflow-y:auto;padding:24px 16px}
#feed>*{max-width:780px;margin-left:auto;margin-right:auto}
.item{margin-bottom:34px;animation:rise .35s ease-out}
@keyframes rise{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
.q{font:500 17px/1.45 var(--sans);background:var(--qbg);border-radius:16px 16px 4px 16px;padding:10px 16px;margin:0 0 10px auto;width:fit-content;max-width:85%}
.meta{color:var(--muted);font-size:13px;margin:4px 0 6px}
.full{text-align:right;font-style:italic}.full:empty{display:none}
.st.busy::before{content:"";display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--accent);margin-right:8px;vertical-align:1px;animation:pulse 1.1s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:.25;transform:scale(.8)}50%{opacity:1;transform:scale(1.15)}}
.arts a{display:inline-block;margin:0 10px 4px 0;font-size:14px;text-decoration:none;border-bottom:1px solid transparent}
.arts a:hover{border-bottom-color:var(--accent)}
.answer{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 18px;line-height:1.68;box-shadow:0 1px 0 var(--line)}
.answer:empty{display:none}
.warn{color:var(--warn);font-size:12.5px;align-self:center}
.pt{margin:0 0 9px}.pt:last-child{margin-bottom:0}
.pt.bul{position:relative;padding-left:16px}.pt.bul::before{content:"•";position:absolute;left:2px;color:var(--accent)}
.gap{height:4px}
.refs{display:flex;flex-wrap:wrap;gap:4px 6px;margin:4px 0 0 16px;line-height:1.5}
.pt.bul .refs{margin-left:0}
.cite{font-size:12.5px;text-decoration:none;-webkit-box-decoration-break:clone;box-decoration-break:clone;background:color-mix(in srgb,var(--accent) 12%,transparent);padding:1px 7px;border-radius:999px}
.cite:hover{background:color-mix(in srgb,var(--accent) 22%,transparent)}

/* строка ввода */
footer{padding:12px 16px 16px;border-top:1px solid var(--line);background:var(--bg)}
footer>*{max-width:780px;margin-left:auto;margin-right:auto}
form{display:flex;gap:6px;align-items:center;background:var(--card);border:1px solid var(--line);border-radius:16px;padding:6px 6px 6px 16px;box-shadow:var(--shadow);transition:border-color .15s,box-shadow .15s}
form:focus-within{border-color:var(--accent)}
input{flex:1;min-width:0;font:inherit;font-size:16px;padding:8px 0;border:0;outline:0;background:transparent;color:var(--fg)}
input::placeholder{color:var(--muted)}
#b{border-radius:11px;padding:9px 18px;font-weight:600;max-width:160px;overflow:hidden;white-space:nowrap;
  transition:opacity .18s,transform .18s,max-width .22s,padding .22s,background .15s}
/* пока строка пустая — кнопки нет; высота строки при этом не меняется */
form{min-height:56px}
form:not(.typed) #b{opacity:0;transform:scale(.85);max-width:0;padding-left:0;padding-right:0;pointer-events:none}
video{width:100%;max-height:40vh;margin-bottom:10px;border-radius:12px;display:none;background:#000}

/* стартовый экран: строка по центру */
.hero{text-align:center;padding:0 8px}
.hero svg{filter:drop-shadow(0 6px 14px rgba(200,140,20,.35))}
.hero h2{font:200 clamp(54px,8vw,80px)/1 var(--brand);letter-spacing:.42em;padding-left:.42em;text-transform:uppercase;margin:20px 0 20px}
.hero h2 em{color:var(--accent);font-style:normal}
.hero p{color:var(--muted);font-size:17px;margin:0 auto 6px;max-width:520px;text-wrap:balance}
.hero p.tag{color:var(--fg);font:300 13px/1.6 var(--brand);letter-spacing:.3em;text-transform:uppercase;margin-bottom:12px}
#chips{display:none;flex-wrap:wrap;gap:8px;justify-content:center;margin-top:18px}
.chip{background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:999px;padding:7px 15px;font-size:14px;font-weight:400}
.chip:hover{background:var(--card);border-color:var(--accent);color:var(--accent)}
body.empty #main::before{opacity:1}
body.empty #feed{flex:0 0 auto;overflow:visible;margin-top:auto;padding-bottom:26px}
body.empty footer{margin-bottom:auto;border-top:0;background:transparent;padding-bottom:14vh}
body.empty form{padding:8px 8px 8px 22px;border-radius:20px;min-height:66px}
body.empty input{font-size:18px;padding:10px 0}
body.empty #b{padding:12px 22px;border-radius:14px}
body.empty #chips{display:flex}
body.empty footer>*{max-width:640px}

#menu,#top{display:none}
@media (max-width:760px){
  body{display:block}
  aside{position:fixed;z-index:5;left:0;top:0;width:82%;max-width:320px;transform:translateX(-100%);transition:transform .22s,box-shadow .22s}
  aside.open{transform:none;box-shadow:0 0 30px #0005}
  #top{display:flex;align-items:center;gap:6px;padding:6px 8px;border-bottom:1px solid var(--line);position:relative;z-index:1;background:var(--bg);font:200 16px var(--brand);letter-spacing:.38em;text-transform:uppercase;color:var(--accent)}
  body.empty #top{border-bottom:0;background:transparent}
  #menu{display:inline-block;background:none;color:var(--fg);padding:4px 8px;font-size:20px}
  .chat button{visibility:visible}
  body.empty footer{padding-bottom:10vh}
  .hero p{font-size:15px}
  body.empty form{padding-left:16px} body.empty input{font-size:17px} body.empty #b{padding:11px 16px}
}
</style></head><body class="empty">
<aside id="side"><div class="brand"><svg width="28" height="28" viewBox="0 0 32 32" aria-hidden="true"><path d="M16 2l12 7v14l-12 7-12-7V9z" fill="url(#g28)"/><defs><linearGradient id="g28" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#f3c34e"/><stop offset="1" stop-color="#c8860f"/></linearGradient></defs><text x="16" y="16.5" text-anchor="middle" dominant-baseline="central" font-size="14" style="letter-spacing:0;text-transform:none;font-family:'Apple Color Emoji',sans-serif">🐝</text></svg><span>Рой</span></div>
<button id="new">＋ Новый чат</button><div id="list"></div></aside>
<div id="main">
<div id="top"><button id="menu" aria-label="Чаты">☰</button>Рой</div>
<div id="feed"></div>
<footer><video id="v" controls></video>
<form id="f"><input id="q" placeholder="Спросите что-нибудь о пчёлах или эко-бизнесе…" autocomplete="off" autofocus><button id="b">Спросить</button></form>
<div id="chips"></div></footer>
</div><script>
const $=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let cur='',busy=false;
const feed=$('feed');
const HERO=`<div class="hero"><svg width="64" height="64" viewBox="0 0 32 32" aria-hidden="true"><path d="M16 2l12 7v14l-12 7-12-7V9z" fill="url(#g64)"/><defs><linearGradient id="g64" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#f3c34e"/><stop offset="1" stop-color="#c8860f"/></linearGradient></defs><text x="16" y="16.5" text-anchor="middle" dominant-baseline="central" font-size="14" style="letter-spacing:0;text-transform:none;font-family:'Apple Color Emoji',sans-serif">🐝</text></svg><h2><em>Рой</em></h2>
<p class="tag">ИИ-помощник по пчеловодству и эко-бизнесу</p>
<p>222 урока отвечают как один — со ссылкой на точное место в записи.</p></div>`;
const EXAMPLES=['Когда ставить магазин на улей?','Чем лечить варроатоз без химии?','Как поймать рой ловушкой?','Как продать мёд дороже?'];
if(matchMedia('(max-width:760px)').matches)$('q').placeholder='Ваш вопрос…';
// кнопка «Спросить» видна, только когда в строке есть текст
const syncBtn=()=>$('f').classList.toggle('typed',$('q').value.trim()!=='');
$('q').addEventListener('input',syncBtn);
$('chips').innerHTML=EXAMPLES.map(e=>`<button type="button" class="chip">${esc(e)}</button>`).join('');
$('chips').addEventListener('click',e=>{const c=e.target.closest('.chip');if(!c||busy)return;$('q').value=c.textContent;syncBtn();$('f').requestSubmit()});
function setEmpty(on){document.body.classList.toggle('empty',on);if(on)feed.innerHTML=HERO}

function render(it){
  if(!(it.text||'').trim())return '';  // пока нет текста — нет и рамки ответа
  let h=esc(it.text||'').replace(/\*\*(.+?)\*\*/g,'<b>$1</b>');
  // [урок, ТС] → «таблетка» ▶; в одних скобках может быть несколько уроков и таймкодов:
  // [А, 00:01:02; Б, 00:03:04] или [А, 00:01:02, 00:05:06] — каждому своя «таблетка»
  const TS=/\d{1,2}:\d\d:\d\d/g;
  h=h.replace(/\[([^\[\]]*?\d{1,2}:\d\d:\d\d[^\[\]]*)\]/g,(m,inner)=>{
    let name='',out=[];
    for(const part of inner.split(/\s*;\s*/)){
      const stamps=part.match(TS)||[];
      const head=part.replace(TS,'').replace(/[\s,]+$/,'').replace(/^[\s,]+/,'').trim();
      if(head)name=head;
      for(const ts of stamps){
        let n=name;const z=ts.padStart(8,'0');
        if(!it.sources[n]&&it.owners[z])n=it.owners[z];  // модель подписала неверно — урок по таймкоду
        const p=it.sources[n];
        out.push(p?`<a class="cite" href="#" data-l="${esc(p)}" data-t="${ts}">▶ ${n}, ${ts}</a>`:`[${n}, ${ts}]`);  // h уже экранирован
      }
    }
    return out.length?out.join(' '):m});
  // скобки вокруг ссылок не нужны — их заменяет «таблетка» ▶
  h=h.replace(/\(\s*((?:<a class="cite"[^>]*>[^<]*<\/a>[\s;,]*)+)\)/g,(m,x)=>x.replace(/[\s;,]+$/,''));
  h=h.replace(/\s*\[Материал \d+[^\]]*\]/g,'');  // модель изредка подписывает источник номером материала
  const warns={};(it.check?it.check['проблемы']:[]).forEach(p=>warns[p.line]=p.note);
  // ссылки на записи — отдельной строкой под пунктом: к фразе они всё равно не привязаны
  const CITE=/<a class="cite"[^>]*>[^<]*<\/a>/g;
  return h.split(/\n/).map((l,i)=>{
    const refs=l.match(CITE)||[];
    let t=l.replace(CITE,' ')
      .replace(/\(\s*[;,\s]*\)/g,'')            // пустые скобки, где были ссылки
      .replace(/\s*[;,](\s*[;,])*\s*([.;,]?)\s*$/,'$2')  // хвост «; ;» после ссылок
      .replace(/\s+([.,;:])/g,'$1').trim();
    const bullet=/^[-*] /.test(t); if(bullet)t=t.replace(/^[-*] /,'');
    if(!t&&!refs.length)return '<div class="gap"></div>';
    const w=warns[i]?`<span class="warn">⚠ ${esc(warns[i])}</span>`:'';
    const under=refs.length||w?`<div class="refs">${refs.join('')}${w}</div>`:'';
    return `<div class="pt${bullet?' bul':''}">${t}${under}</div>`;
  }).join('');
}
function checkText(c){
  if(!c||!c['пунктов'])return '';
  const n=c['пунктов'],bad=c['проблемы'].length;
  return `Проверка по материалам: подтверждено ${n-bad} из ${n} пунктов`+(bad?' (⚠ — сверьте по записи)':'');
}
function obs(p){return 'obsidian://open?vault=vault&file='+encodeURIComponent(p)}
function itemEl(it){
  const d=document.createElement('div');d.className='item';
  d.innerHTML=`<div class="q">${esc(it.q)}</div><div class="full meta"></div><div class="arts"></div><div class="meta st"></div><div class="answer"></div>`;
  fill(d,it,it.status||'');return d;
}
function fill(d,it,status){
  d.querySelector('.arts').innerHTML=(it.articles||[]).map(a=>`<a href="${obs(a.path)}">📄 ${esc(a.title)}</a>`).join('');
  d.querySelector('.full').textContent=it.full?'Понял вопрос как: '+it.full:'';
  const st=d.querySelector('.st');st.textContent=status||checkText(it.check);
  st.classList.toggle('busy',!!status&&!status.startsWith('Ошибка'));
  d.querySelector('.answer').innerHTML=render(it);
}
function toBottom(){feed.scrollTop=feed.scrollHeight}

async function loadList(){
  const list=await (await fetch('/chats')).json();
  $('list').innerHTML=list.map(c=>`<div class="chat${c.id===cur?' on':''}"><a href="#${c.id}" data-id="${c.id}"><span>${esc(c.title)}</span><small>${esc(c.updated)} · ${c.count} вопр.</small></a><button data-del="${c.id}" title="Удалить чат">✕</button></div>`).join('')
    ||'<div class="empty-list">Здесь появятся ваши чаты.</div>';
}
async function openChat(id){
  if(busy)return; cur=id||'';
  history.replaceState(null,'',cur?'#'+cur:location.pathname);
  feed.innerHTML='';$('side').classList.remove('open');
  if(cur){const r=await fetch('/chat?id='+encodeURIComponent(cur));
    if(r.ok){const items=(await r.json()).items;setEmpty(!items.length);if(items.length)items.forEach(it=>feed.append(itemEl(it)))}
    else{cur='';setEmpty(true)}}
  else setEmpty(true);
  loadList();requestAnimationFrame(toBottom);$('q').focus();
}
$('new').onclick=()=>openChat('');
$('menu').onclick=()=>$('side').classList.toggle('open');
$('list').addEventListener('click',async e=>{
  const del=e.target.closest('[data-del]');
  if(del){e.preventDefault();if(busy||!confirm('Удалить этот чат?'))return;
    await fetch('/chat/delete?id='+encodeURIComponent(del.dataset.del),{method:'POST'});
    if(del.dataset.del===cur)openChat('');else loadList();return}
  const a=e.target.closest('a[data-id]');if(a){e.preventDefault();openChat(a.dataset.id)}
});
document.addEventListener('click',e=>{const a=e.target.closest('a.cite');if(!a)return;e.preventDefault();
  const v=$('v');const [h,m,s]=a.dataset.t.split(':').map(Number);
  v.onloadedmetadata=()=>{v.style.height=v.videoHeight?'':'54px'};  // аудио — без чёрного экрана
  v.src='/video?l='+encodeURIComponent(a.dataset.l)+'#t='+(h*3600+m*60+s);v.style.display='block';v.play()});

$('f').onsubmit=async e=>{e.preventDefault();
  const q=$('q').value.trim();if(!q||busy)return;
  busy=true;$('b').disabled=true;$('q').value='';syncBtn();
  if(document.body.classList.contains('empty')){setEmpty(false);feed.innerHTML=''}
  const it={q,text:'',articles:[],sources:{},owners:{},check:null};
  const d=itemEl(it);feed.append(d);toBottom();
  let status='Отправляю вопрос…';fill(d,it,status);
  try{
    const r=await fetch('/ask?q='+encodeURIComponent(q)+'&chat='+encodeURIComponent(cur));
    const rd=r.body.getReader(),dec=new TextDecoder();let buf='';
    for(;;){const {value,done}=await rd.read();if(done)break;buf+=dec.decode(value,{stream:true});
      let i;while((i=buf.indexOf('\n'))>=0){const [k,v]=JSON.parse(buf.slice(0,i));buf=buf.slice(i+1);
        if(k==='чат'){if(cur!==v){cur=v;history.replaceState(null,'','#'+cur);loadList()}}
        else if(k==='статус')status=v;
        else if(k==='статьи')it.articles=v;
        else if(k==='источники')it.sources=v;
        else if(k==='таймкоды')it.owners=v;
        else if(k==='текст'){it.text+=v;status=''}
        else if(k==='проверка')it.check=v;
        else if(k==='понят_как')it.full=v;
        else if(k==='готово')status='';
        else if(k==='ошибка')status='Ошибка: '+v;
        const near=feed.scrollHeight-feed.scrollTop-feed.clientHeight<80;
        fill(d,it,status);if(near)toBottom();}}
  }catch(err){fill(d,it,'Ошибка соединения: '+err)}
  busy=false;$('b').disabled=false;loadList();$('q').focus();
};
openChat(decodeURIComponent(location.hash.slice(1)));
window.addEventListener('hashchange',()=>{const id=decodeURIComponent(location.hash.slice(1));if(id!==cur)openChat(id)});
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        url = urlparse(self.path)
        qs = parse_qs(url.query)
        if url.path == "/":
            self._send(200, "text/html; charset=utf-8", PAGE.encode())
        elif url.path == "/ask":
            self._ask(qs.get("q", [""])[0].strip(), qs.get("chat", [""])[0])
        elif url.path == "/chats":
            self._json(chat_list())
        elif url.path == "/chat":
            c = chat_load(qs.get("id", [""])[0])
            self._json(c) if c else self._send(404, "text/plain; charset=utf-8",
                                               "Чат не найден".encode())
        elif url.path == "/video":
            self._video(qs.get("l", [""])[0])
        else:
            self._send(404, "text/plain; charset=utf-8", "Нет такой страницы".encode())

    def do_POST(self):
        url = urlparse(self.path)
        qs = parse_qs(url.query)
        if url.path == "/chat/delete":
            path = chat_path(qs.get("id", [""])[0])
            if path and path.exists():
                path.unlink()
            self._json({"ok": True})
        else:
            self._send(404, "text/plain; charset=utf-8", "Нет такой страницы".encode())

    def _json(self, data):
        self._send(200, "application/json; charset=utf-8",
                   json.dumps(data, ensure_ascii=False).encode())

    def _send(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _ask(self, question, chat_id):
        """Ответ потоком NDJSON; вопрос и ответ дописываются в чат (новый, если id нет)."""
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.end_headers()
        c = chat_load(chat_id) or chat_new(question)
        # для уточнений берём вопросы в той формулировке, как модель их поняла
        history = [it.get("full") or it["q"] for it in c["items"]]
        item = {"q": question, "time": time.strftime("%Y-%m-%d %H:%M"), "model": MODEL,
                "articles": [], "sources": {}, "owners": {}, "text": "", "check": None}
        keys = {"статьи": "articles", "источники": "sources", "таймкоды": "owners",
                "проверка": "check", "понят_как": "full"}

        def send(ev):
            self.wfile.write((json.dumps(ev, ensure_ascii=False) + "\n").encode())
            self.wfile.flush()

        try:
            send(["чат", c["id"]])
            for kind, data in answer(question, history):
                if kind == "текст":
                    item["text"] += data
                elif kind in keys:
                    item[keys[kind]] = data
                send([kind, data])
        except SystemExit as e:
            item["text"] += f"\n\n(Ошибка: {e})"
            try:
                send(["ошибка", str(e)])
            except OSError:
                pass
        except OSError:  # браузер закрыли посреди ответа — сохраняем, что успели
            item["text"] += "\n\n(ответ прерван)"
        if question and item["text"].strip():
            c["items"].append(item)
            c["updated"] = item["time"]
            chat_save(c)

    def _video(self, lesson):
        path, ctype = media_path(nfc(lesson))
        if not path:
            path, ctype = media_path(lesson)
        roots = {(BEE / "getcourse").resolve(), (BEE / "audio").resolve()}
        if not path or not roots & set(path.resolve().parents):
            return self._send(404, "text/plain; charset=utf-8",
                              "Ни видео, ни аудио этого урока не найдено".encode())
        size = path.stat().st_size
        start, end = 0, size - 1
        rng = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if rng:
            if rng.group(1):
                start = int(rng.group(1))
                end = int(rng.group(2)) if rng.group(2) else end
            else:  # bytes=-N — последние N байт
                start = max(0, size - int(rng.group(2)))
        end = min(end, size - 1)
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with path.open("rb") as f:
            f.seek(start)
            left = end - start + 1
            try:
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass  # браузер перемотал и оборвал запрос — это нормально


def serve():
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Откройте http://localhost:{PORT}  (остановить — Ctrl+C)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    args = sys.argv[1:]
    if args == ["--serve"]:
        serve()
    elif args:
        cli(" ".join(args))
    else:
        print(__doc__)
