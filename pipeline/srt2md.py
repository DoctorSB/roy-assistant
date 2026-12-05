#!/usr/bin/env python3
"""Превращает расшифровки Whisper (.srt) в заметки Obsidian (.md).

Запуск:  python3 pipeline/srt2md.py
Берёт:   pipeline/transcripts/*.srt  и  pipeline/.list.tsv (пути к видео из run.sh)
Пишет:   vault/<курс>/<модуль>/…/<урок>.md — та же структура папок, что у видео
Повторный запуск перезаписывает заметки — правьте их копии, а не оригиналы.
"""
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import quote

BEE = Path(__file__).resolve().parents[1]  # корень проекта (папка с service/ и pipeline/)
SRT_DIR = BEE / "pipeline/transcripts"
OUT_DIR = BEE / "vault"
LIST = BEE / "pipeline/.list.tsv"
ROOT = "getcourse"  # папка, из которой запускали run.sh; в хранилище её не повторяем
PARAGRAPH_SEC = 60  # новый абзац с таймкодом примерно раз в минуту

# Фразы, которые Whisper «додумывает» на тишине и музыке (известная особенность на русском)
JUNK = re.compile(
    r"^(субтитры (сделал|создавал|подогнал)|редактор субтитров|корректор|"
    r"продолжение следует|спасибо за просмотр|dimatorzok|amara\.org)",
    re.IGNORECASE,
)
TIME = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->")

# Реплики целиком из междометий («Угу.», «Типа…») — Whisper повторяет их десятками
FILLER_ONLY = {"угу", "ага", "ну", "вот", "типа", "так", "м", "мм", "ммм", "хм", "э", "эм"}
# Слова-паразиты; убираем, только когда они стоят вставкой между знаками препинания:
# «…, вот, там поле» — да, «вот это», «ну и», «как бы не» — нет (там они со смыслом)
FILLER = (r"(?:вот|ну|как бы|типа|значит|в общем(?:-то)?|собственно(?: говоря)?|короче|"
          r"так сказать|скажем так)")
FILLER_IN_PUNCT = re.compile(rf"(^|[,.!?…])\s*{FILLER}\s*(?=[,.!?…])", re.IGNORECASE)
NU_AT_START = re.compile(r"(^|[.!?]\s+)ну\s+(?=\w)", re.IGNORECASE)  # «Ну смотрите» → «Смотрите»
# «да, да, да» → «да»; не трогаем «что что-то»
REPEAT = re.compile(r"\b(\w+)(?:,?\s+\1\b(?![-\w]))+", re.IGNORECASE)
# «что-то, что-то, что-то» → одно; два подряд («такой-то, такой-то») — живая речь
REPEAT_HYPHEN = re.compile(r"\b(\w+-\w+)(?:,?\s+\1\b(?![-\w])){2,}", re.IGNORECASE)
# «что я думаю что я думаю что я думаю» → одна фраза (зацикливание Whisper, до 12 слов)
REPEAT_PHRASE = re.compile(r"\b((?:\w+[,\s]+){1,11}\w+)(?:[,.\s]+\1\b(?![-\w]))+", re.IGNORECASE)


def parse_srt(text):
    """Возвращает список (секунда начала, текст)."""
    out = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = block.strip().splitlines()
        for i, line in enumerate(lines):
            m = TIME.search(line)
            if m:
                h, mnt, s, _ = map(int, m.groups())
                body = " ".join(l.strip() for l in lines[i + 1:]).strip()
                if body:
                    out.append((h * 3600 + mnt * 60 + s, body))
                break
    return out


def clean(segments):
    """Убирает мусорные фразы, реплики-междометия и повторы одной реплики подряд."""
    out, prev, repeats = [], None, 0
    for t, s in segments:
        key = s.lower().strip(" .,!?…")
        if JUNK.search(key) or key in FILLER_ONLY:
            continue
        repeats = repeats + 1 if key == prev else 0
        prev = key
        # фраза целиком повторилась — галлюцинация; а реплики из 1–2 слов бывают
        # и настоящими («…придет доставка?» | «Доставка приходит…»), их режем с третьего раза
        if repeats >= (1 if len(key.split()) >= 3 else 2):
            continue
        out.append((t, s))
    return out


def tidy(text):
    """Чистит абзац: слова-паразиты, повторы слов, лишняя пунктуация."""
    text = re.sub(r"\.{2,}|…", "…", text)
    for _ in range(3):  # «, ну, вот, как бы,» — паразиты идут цепочкой
        text = FILLER_IN_PUNCT.sub(r"\1", text)
    text = NU_AT_START.sub(r"\1", text)
    for _ in range(3):  # схлопнутый цикл может открыть новый повтор на стыке
        text = REPEAT.sub(r"\1", text)
        text = REPEAT_HYPHEN.sub(r"\1", text)
        text = REPEAT_PHRASE.sub(r"\1", text)
    text = text.replace("…", ".")  # многоточия Whisper — это просто паузы
    text = re.sub(r"\s+([,.!?;:])", r"\1", text)
    text = re.sub(r",(?:\s*,)+", ",", text)
    text = re.sub(r",\s*([.!?])", r"\1", text)
    text = re.sub(r"([.!?])(?:\s*[.,])+", r"\1", text)
    text = re.sub(r"^[\s,.]+", "", text)
    text = re.sub(r"\s{2,}", " ", text).strip()
    # заглавная буква в начале абзаца и после конца предложения
    return re.sub(r"(^|[.!?]\s+)(\w)", lambda m: m.group(1) + m.group(2).upper(), text)


def hms(sec):
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def nfc(s):
    # в .list.tsv встречаются и NFC, и NFD («й» = «и» + знак краткой), APFS их не различает
    return unicodedata.normalize("NFC", s)


def video_paths():
    """Имя расшифровки -> (путь к видео, длительность) по списку из run.sh."""
    found = {}
    if not LIST.exists():
        return found
    for line in LIST.read_text(encoding="utf-8").splitlines():
        if "\t" not in line:
            continue
        dur, path = line.split("\t", 1)
        parts = Path(path).with_suffix("").parts
        # run.sh называл файл по пути от папки запуска; не знаем, какой это был уровень —
        # перебираем все «хвосты» пути
        for k in range(1, len(parts) + 1):
            found.setdefault(nfc("__".join(parts[-k:])), (path, int(dur or 0)))
    return found


# Символы, которые Obsidian не любит в именах файлов и ссылках [[…]]
BAD_CHARS = str.maketrans({":": " -", "|": "-", "#": "№", "^": "", "[": "(", "]": ")",
                           "?": "", "*": "", "<": "«", ">": "»", "\\": "-", '"': ""})


def clean_name(s):
    """Название папки/урока из выгрузки GetCourse -> аккуратное имя для Obsidian."""
    s = s.replace("ПЧ Л", "ПЧЁЛ")  # выгрузка потеряла «Ё»
    s = re.sub(r"\s+", " ", s.translate(BAD_CHARS)).strip(" .")
    return s or "Без названия"


def tag_of(parts):
    """['VIP', 'Модуль 6', 'РОЕНИЕ'] -> 'vip/модуль-6/роение' (вложенный тег Obsidian)."""
    slugs = [re.sub(r"[\W_]+", "-", p.lower()).strip("-") for p in parts]
    return "/".join(s for s in slugs if s)


def yaml_str(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def main():
    if not SRT_DIR.exists():
        sys.exit(f"Нет папки {SRT_DIR} — сначала запустите run.sh")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    videos = video_paths()
    n, dups, written, seen = 0, 0, set(), {}  # seen: текст расшифровки -> заметка, где он уже есть
    for srt in sorted(SRT_DIR.glob("*.srt")):
        name = nfc(srt.stem)
        segs = clean(parse_srt(srt.read_text(encoding="utf-8", errors="replace")))
        path, dur = videos.get(name, ("", 0))
        # путь к видео точнее имени .srt: в нём сохранены точки и полные названия
        rel = [nfc(p) for p in Path(path).with_suffix("").parts] if path else name.split("__")
        if ROOT in rel:
            rel = rel[rel.index(ROOT) + 1:]
        raw_title = rel[-1].strip()
        folders = [clean_name(p) for p in rel[:-1]]
        title = clean_name(raw_title)
        if not dur and segs:
            dur = segs[-1][0]

        # абзацы примерно по минуте
        paras, cur, start = [], [], None
        for t, s in segs:
            if start is None:
                start = t
            if cur and t - start >= PARAGRAPH_SEC:
                paras.append((start, tidy(" ".join(cur))))
                cur, start = [], t
            cur.append(s)
        if cur:
            paras.append((start, tidy(" ".join(cur))))

        fm = ["---"]
        if raw_title != title:
            fm.append(f"aliases: [{yaml_str(raw_title)}]")
        if folders:
            fm.append(f"курс: {yaml_str(folders[0])}")
        if len(folders) > 1:
            fm.append(f"раздел: {yaml_str(' / '.join(folders[1:]))}")
        if path:
            fm.append(f"видео: {yaml_str(path)}")
        fm.append(f"длительность: {yaml_str(hms(dur))}")
        if folders:
            fm.append(f"tags: [{tag_of(folders)}]")
        fm.append("---")

        out = OUT_DIR.joinpath(*folders) / f"{title}.md"
        k = 2
        while out in written:  # два урока с одинаковым названием в одной папке
            out = out.with_name(f"{title} ({k}).md"); k += 1
        written.add(out)

        body = [f"# {title}", ""]
        if folders:
            body += [f"Раздел: {' / '.join(folders)}", ""]
        if path:
            body += [f"[▶ Открыть видео](file://{quote(path)})", ""]
        # одно и то же видео лежит в двух разделах курса: текст храним один раз,
        # иначе Copilot находит его дважды
        text_key = "\n".join(text for _, text in paras)
        if text_key and text_key in seen:
            first = seen[text_key]
            body += [f"Это видео повторяет урок [[{first}|{first.rsplit('/', 1)[-1]}]], "
                     "расшифровка там.", ""]
            dups += 1
        else:
            if text_key:
                seen[text_key] = out.relative_to(OUT_DIR).with_suffix("").as_posix()
            body += ["## Расшифровка", ""]
            for t, text in paras:
                if re.search(r"\w", text):  # после чистки могло остаться «!»
                    body += [f"**[{hms(t)}]** {text}", ""]

        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("\n".join(fm + [""] + body), encoding="utf-8")
        n += 1
    print(f"Готово: {n} заметок в {OUT_DIR}, из них {dups} — ссылки на такой же урок")


if __name__ == "__main__":
    main()
