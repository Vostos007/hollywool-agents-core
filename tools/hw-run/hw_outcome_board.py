"""Private, reproducible feedback cards. Import only verified receiver.read receipts.

Freeze the inputs and renderer for each revision. Never interpret a free-text
comment, a skipped question or an automated score as an owner decision.
"""

import hashlib
import html
import json
import os
import re
import runpy
from pathlib import Path
from uuid import UUID

BUILDER = Path(__file__).resolve().parents[1] / "decision-board" / "build_board.py"
LABELS = {
    "accept": "Принимаю",
    "partial": "Частично",
    "return": "Доработать",
    "unknown": "Пока не знаю",
}
FIELDS = ("id", "project", "title", "benefit", "metric", "artifact", "sha")
STYLE = """
<style>
*{box-sizing:border-box}
body{margin:0;background:#f4f6f7;color:#152e32;font:16px/1.5 system-ui,sans-serif}
main{max-width:760px;margin:auto;padding:20px;overflow-wrap:anywhere}
h1,h2,p{margin:0 0 12px}
h1{font-size:28px}h2{font-size:21px}
section{padding:22px;border-radius:16px;background:white;margin:20px 0}
small,#pt{color:#486164}#pf{height:5px;background:#08796f;border-radius:5px}
fieldset{display:flex;flex-wrap:wrap;gap:8px;border:none;padding:0;margin:20px 0 12px}
legend{font-weight:bold;padding:0 0 8px}
label,button{padding:10px 12px;cursor:pointer;border-radius:9px}
label{background:#edf3f2}label:has(:checked){outline:2px solid #08796f;background:#d6f7ec}
input{accent-color:#036058}textarea,button{font:inherit}
textarea{width:100%;padding:10px;border:1px solid #859b99;border-radius:8px}
button{color:white;background:#036058;border:0}button:disabled{opacity:.55}
#out{white-space:pre-wrap}#msg{padding:10px 0}
</style>
"""


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def sample(items):
    """Oversample up to two risk cases, then hash-sample the remaining population."""
    pool = {}
    for row in items:
        if not all(isinstance(row.get(k), str) and row[k].strip() for k in FIELDS):
            raise ValueError("Incomplete owner card")
        if row["id"] in pool or type(row.get("risk", False)) is not bool:
            raise ValueError("Ambiguous owner card")
        card = {k: row[k] for k in FIELDS}
        if "threshold" in row:
            comparison = "не более" if row["direction"] == "lower" else "не менее"
            card["metric"] += f" · {comparison} {row['threshold']}"
            card["guard"] = f"{row['guard']} · не более {row['ceiling']}"
            card["window"] = (
                f"Дата запуска {row['at'][:10]}. Срок проверки в днях — {row['days']}."
            )
        pool[row["id"]] = card
    if not pool:
        raise ValueError("No finished results to rate")
    if len(pool) <= 5:
        return [pool[k] for k in sorted(pool)]
    risks = {row["id"] for row in items if row.get("risk")}
    ranked = sorted(
        pool, key=lambda k: _digest(json.dumps([k, pool[k]["sha"]]).encode())
    )
    chosen = [k for k in ranked if k in risks][:2]
    chosen += [k for k in ranked if k not in chosen][: 5 - len(chosen)]
    return [pool[k] for k in sorted(chosen)]


def _card(i, row):
    r = {key: html.escape(value) for key, value in row.items()}
    choices = "".join(
        f'<label><input type="radio" name="q{i}" value="{v}"> {text}</label>'
        for v, text in LABELS.items()
    )
    context = ""
    if "guard" in r:
        context = (
            f"<p><b>Что важно сохранить</b> · {r['guard']}</p><p>{r['window']}</p>"
        )
    return f"""<section data-q="{i}" data-title="{r["title"]}">
<small>{r["project"]} · {r["sha"][:10]}</small>
<h2>{r["title"]}</h2>
<p><b>Где посмотреть</b> · {r["artifact"]}</p>
<p><b>Что должно стать лучше</b> · {r["benefit"]}</p>
<p><b>Как проверим</b> · {r["metric"]}</p>{context}
<fieldset><legend>Как вам результат?</legend>{choices}</fieldset>
<textarea aria-label="Ваш комментарий" maxlength="800" rows="2"
 placeholder="Что заметили? Без имён и контактов клиентов."></textarea>
</section>"""


def _page(rows, binding=None):
    if binding is not None and not re.fullmatch("[0-9a-f]{64}", binding):
        raise ValueError("Invalid snapshot")
    evidence = f' data-evidence="{binding}"' if binding else ""
    key = _digest(json.dumps(rows, sort_keys=True).encode())
    cards = "".join(_card(i, row) for i, row in enumerate(rows, 1))
    body = f"""<title>Оценка готовых изменений</title>
{STYLE}<main data-board="results-{key}" data-date=""{evidence}>
<h1>Что изменилось в работе</h1>
<p>Посмотрите на готовый результат. Если ещё рано судить, пропустите вопрос.
Позже оценку можно изменить.</p>
<div id="pt"></div><div id="pf"></div>{cards}
<button id="send">Сохранить оценки</button>
<div role="status" id="msg"></div><div id="out" hidden></div>
<script type="application/json" id="ans">{{}}</script></main>"""
    builder = runpy.run_path(str(BUILDER))
    return builder["build"](body, builder["template_block"]()).encode()


def build(items: list[dict], destination: Path, *, binding=None) -> str:
    """Create one private board. Return its decision receiver revision."""
    page = _page(sample(items), binding)
    with os.fdopen(
        os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
    ) as stream:
        stream.write(page)
    return _digest(page)


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate receipt field")
    return result


def responses(items: list[dict], payload: str) -> list[dict]:
    """Bind each explicit decision to its target. The caller verifies provenance."""
    rows = sample(items)
    return decode([r["id"] for r in rows], _digest(_page(rows)), payload)


def decode(targets, revision, payload):
    """Use the original immutable card order. Historical reads never invoke the renderer."""
    receipt = json.loads(payload, object_pairs_hook=_unique)
    if not isinstance(receipt, dict) or receipt.get("revision") != revision:
        raise ValueError("Wrong board revision")
    request = str(receipt.get("id"))
    if UUID(request).version != 4 or str(UUID(request)) != request:
        raise ValueError("Invalid receiver request ID")
    answers = receipt.get("answers")
    valid = {
        f"{prefix}{i}" for i in range(1, len(targets) + 1) for prefix in ("q", "c")
    }
    if not isinstance(answers, dict) or not answers or not answers.keys() <= valid:
        raise ValueError("Invalid answers")
    events = []
    for i, target in enumerate(targets, 1):
        if f"q{i}" not in answers:
            continue
        verdict = answers[f"q{i}"]
        if not isinstance(verdict, str) or verdict not in LABELS:
            raise ValueError("Invalid verdict")
        key = _digest(f"{revision}/{request}/{i}".encode())
        events.append({"id": "owner-" + key[:32], "target": target, "verdict": verdict})
    return events
