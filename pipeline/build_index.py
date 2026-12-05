"""Собирает оглавления базы знаний vault/Темы/ по taxonomy.md и написанным статьям.

- vault/Темы/<NN Тема>/_Описание.md — описание темы и список её статей;
- vault/Темы/_Описание.md — корень: все темы с описаниями и статьями.

Описание статьи берётся из её строки-цитаты «> …» под заголовком, а если
статьи ещё нет — из taxonomy.md (такие статьи помечаются как ненаписанные).
Запуск: python3 pipeline/build_index.py
"""
import re
from pathlib import Path

BEE = Path(__file__).resolve().parents[1]  # корень проекта (папка с service/ и pipeline/)
TAX = BEE / "pipeline/taxonomy.md"
TOPICS = BEE / "vault/Темы"


def parse_taxonomy():
    """[(тема, описание темы, [(статья, описание из плана), …]), …]"""
    text = TAX.read_text(encoding="utf-8").split("\n# Не покрыто")[0]
    result = []
    for block in re.split(r"(?m)^(?=# \d\d )", text):
        if not block.startswith("# "):
            continue
        head, *arts = re.split(r"(?m)^(?=## )", block)
        name = head.splitlines()[0][2:].strip()
        desc = re.sub(r"^Описание темы:\s*", "", " ".join(head.splitlines()[1:]).strip())
        items = []
        for a in arts:
            title = a.splitlines()[0][3:].strip()
            m = re.search(r"^Описание:\s*(.+)$", a, re.M)
            items.append((title, m.group(1).strip() if m else ""))
        result.append((name, desc, items))
    return result


def article_desc(path):
    """Строка-цитата под заголовком статьи (описание для навигации)."""
    m = re.search(r"^>\s*(.+)$", path.read_text(encoding="utf-8"), re.M)
    return m.group(1).strip() if m else ""


def main():
    if not TAX.exists():
        raise SystemExit(f"Нет {TAX} — без плана дерева оглавления не собрать.")
    tree = parse_taxonomy()
    root = ["---", "тип: оглавление", "---", "", "# База знаний курса",
            "",
            "Статьи по темам курса пчеловодства и эко-бизнеса, собранные из конспектов",
            "всех уроков. Каждое утверждение в статьях ссылается на урок и таймкод.",
            "Как искать: выбери тему по описанию → открой её `_Описание` → выбери статью.",
            ""]
    missing = []
    for name, desc, items in tree:
        folder = TOPICS / name
        folder.mkdir(parents=True, exist_ok=True)
        lines = ["---", "тип: описание темы", "---", "", f"# {name}", "", desc, "", "## Статьи", ""]
        root += [f"## [[Темы/{name}/_Описание|{name}]]", "", desc, ""]
        for title, plan_desc in items:
            f = folder / f"{title}.md"
            if f.exists():
                d = article_desc(f) or plan_desc
                lines.append(f"- [[Темы/{name}/{title}|{title}]] — {d}")
                root.append(f"- [[Темы/{name}/{title}|{title}]]")
            else:
                missing.append(f"{name}/{title}")
                lines.append(f"- {title} — (статья ещё не написана) {plan_desc}")
                root.append(f"- {title} (не написана)")
        root.append("")
        (folder / "_Описание.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (TOPICS / "_Описание.md").write_text("\n".join(root), encoding="utf-8")
    total = sum(len(i) for _, _, i in tree)
    print(f"Тем: {len(tree)}, статей в плане: {total}, написано: {total - len(missing)}")
    for m in missing:
        print("  нет статьи:", m)


if __name__ == "__main__":
    main()
