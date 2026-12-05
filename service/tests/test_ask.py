"""Прогон тестовых вопросов через ask.py; результат — service/tests/answers/test_answers_<модель>.md
(модель — по умолчанию из ask.py или BEE_MODEL=…)."""
import re, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ask

ANSWERS = Path(__file__).parent / "answers"

QUESTIONS = [
    "Когда ставить магазин на улей и сколько?",
    "Как предотвратить роение?",
    "Чем лечить варроатоз без химии?",
    "Сколько мёда оставлять пчёлам на зиму и как собрать гнездо?",
    "Как отличить натуральный мёд от подделки?",
    "Как сделать настойку прополиса?",
    "С чего начать пасеку новичку и сколько это стоит?",
    "Как правильно поймать рой ловушкой?",
    "Как продавать мёд на Ozon и Wildberries?",
    "Какие гранты можно получить на пасеку?",
    "Нужен ли сертификат, чтобы продавать мёд?",
    "Как защитить соты от восковой моли?",
    "Чем кормить пчёл вместо сахара?",
    "Как продать мёд дороже?",
    "Как выращивать клубнику на гидропонике?",
]

OUT = "test_answers_" + re.sub(r"[^\w.-]+", "_", ask.MODEL) + ("_part" if len(sys.argv) > 1 else "") + ".md"  # частичный прогон не затирает полный
out = [f"# Тестовые ответы ask.py ({ask.MODEL})\n"]
total = [0, 0, 0.0]  # пунктов, с проблемами, секунд
qs = QUESTIONS[int(sys.argv[1]):] if len(sys.argv) > 1 else QUESTIONS
for q in qs:
    t = time.time(); text = ""; arts = []; info = {}; chk = {"проблемы": [], "пунктов": 0}
    for kind, data in ask.answer(q):
        if kind == "статьи": arts = [a["title"] for a in data]
        elif kind == "текст": text += data
        elif kind == "готово": info = data
        elif kind == "проверка": chk = data
    n, bad = chk["пунктов"], chk["проблемы"]
    total[0] += n; total[1] += len(bad); total[2] += time.time() - t
    lines = text.splitlines()
    notes = "".join(f"\n> ⚠ {p['note']}: «{lines[p['line']].strip()[:80]}…»" for p in bad)
    out.append(f"## {q}\n\n*Статьи:* {', '.join(arts) or '—'} · *токенов:* "
               f"{info.get('prompt_tokens')}/{info.get('answer_tokens')} · *время:* {time.time()-t:.0f} с"
               f" · *проверка:* {n - len(bad)}/{n}\n\n{text}\n{notes}\n")
    (ANSWERS / OUT).write_text("\n".join(out), encoding="utf-8")
    print(f"{time.time()-t:5.0f} с  {q}", flush=True)
summary = (f"Итого: подтверждено {total[0] - total[1]} из {total[0]} пунктов "
           f"({100 * (total[0] - total[1]) / max(total[0], 1):.0f}%), "
           f"среднее время {total[2] / len(qs):.0f} с")
out.insert(1, f"*{summary}*\n")
(ANSWERS / OUT).write_text("\n".join(out), encoding="utf-8")
print(summary)
