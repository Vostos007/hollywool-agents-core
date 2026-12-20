"""Сторож досок решений и сборка доски: отрицательные, положительные и браузерная проверки.

Контракт доски: страница начинается точным байтовым префиксом (title,
необязательная fit-строка, признак, script с блоком шаблона), метки и признак
встречаются ровно по одному разу. «Это доска?» — один байтовый тест
(hw:decision-board или hw-board-send); тест ошибается в сторону запрета.
Отрицательные (код 2): атрибуты у script, код вокруг меток, два блока, блок
не в начале, признак без блока, capabilities не те. Положительные (код 0):
вывод сборщика, обычный отчёт, повторная сборка идемпотентна. Браузерный тест
перенесён из проверки 10.11.2026 и пропускается без Playwright.
"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / "tools" / "decision-board" / "board_guard.py"
BUILD = ROOT / "tools" / "decision-board" / "build_board.py"
TEMPLATE = ROOT / "tools" / "decision-board" / "board-send.js"

sys.path.insert(0, str(ROOT / "tools" / "decision-board"))
import build_board  # noqa: E402
from build_board import BEGIN, BEGIN_V1, END, MARKER_LINE, MARKER_V1, extract_block  # noqa: E402

BOARD_SRC = """<title>Доска решений (тест)</title>
<meta name="claude:viewport-fit-sides" content="cover">
<style>.card{border:1px solid #ccc;padding:10px;margin:10px 0}#out{white-space:pre-wrap}</style>
<main data-board="t1" data-date="10.11.2026">
<h1>Доска решений</h1>
<div class="bar"><span id="pt">Отвечено: 0 из 1</span><div class="track"><div class="fill" id="pf"></div></div></div>
<section class="card" data-q="1" data-title="Тестовый вопрос">
<h3>1. Тестовый вопрос</h3>
<label class="opt"><input type="radio" name="q1" value="Да">Да</label>
<label class="opt"><input type="radio" name="q1" value="Нет">Нет</label>
<textarea placeholder="Комментарий (по желанию)"></textarea>
</section>
<button id="send">Скопировать ответ</button>
<p id="msg">Выбор сохраняется в этой вкладке.</p>
<pre id="out" hidden class="card"></pre>
<script type="application/json" id="ans">{}</script>
</main>"""

NON_BOARD = "<!doctype html><html><head><title>Отчёт</title></head><body><p>обычная страница</p></body></html>"

LIKE_BOARD = """<title>Опрос</title>
<main>
<section data-q="1" data-title="Вопрос">
<label><input type="radio" name="q1" value="Да">Да</label>
<textarea></textarea>
</section>
</main>"""

# Находка круга 4: заголовок с сущностями в исходнике — document.title даёт
# раскодированный текст, публикация обязана экранировать его обратно.
ENT_TITLE = ('Доска решений: A &lt; B &amp; C &gt; D '
             '&quot;кавычки&quot; &#39;апостроф&#39;')
ENT_TITLE_DECODED = 'Доска решений: A < B & C > D "кавычки" \'апостроф\''


def run_guard(payload, *args):
    return subprocess.run([sys.executable, str(GUARD), *args], input=json.dumps(payload),
                          capture_output=True, text=True, timeout=30)


def run_build(src: Path, *args):
    return subprocess.run([sys.executable, str(BUILD), str(src), *args],
                          capture_output=True, text=True, timeout=30)


def template_text() -> str:
    return TEMPLATE.read_text(encoding="utf-8")


def template_block() -> str:
    block = extract_block(template_text())
    assert block is not None
    return block


def write_page(tmp_path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def board_path(tmp_path):
    return write_page(tmp_path, "board.html", BOARD_SRC)


@pytest.fixture
def built_board(board_path):
    result = run_build(board_path)
    assert result.returncode == 0, result.stderr
    return board_path


@pytest.fixture
def built(built_board) -> str:
    return built_board.read_text(encoding="utf-8")


def payload(board, **tool_input):
    ti = {"capabilities": ["artifact", "comments"]}
    ti.update(tool_input)
    ti.setdefault("path", str(board))
    return {"tool_name": "Artifact", "tool_input": ti}


# ---------- шаблон и сборка ----------

def test_template_is_single_source_and_board_agnostic():
    text = template_text()
    assert text.count(BEGIN) == 1 and text.count(END) == 1
    block = extract_block(text)
    assert block is not None
    # скелет страницы собирается из кусков: в тексте страницы он встречается один раз
    assert "<!doctype" not in block and "<body" not in block
    # признак доски страница несёт ровно один раз: литерала в шаблоне быть не должно
    assert "hw:decision-board" not in text
    # ничего доско-специфичного внутри меток
    for foreign in ("data-board=", "board-1110", "10.11.2026", "board-11"):
        assert foreign not in block


def test_build_puts_prefix_first_and_is_idempotent(built_board, built, tmp_path):
    assert built.startswith("<title>Доска решений (тест)</title>\n")
    head, body = built.split("</script>\n", 1)
    assert head == ("<title>Доска решений (тест)</title>\n"
                    '<meta name="claude:viewport-fit-sides" content="cover">\n'
                    + MARKER_LINE + "<script>" + BEGIN + template_block() + END)
    assert body.startswith("<style>.card{")  # тело исходника без изменений
    assert built.count(BEGIN) == 1 and built.count(END) == 1
    assert built.count("hw:decision-board") == 1
    # повторная сборка на месте — тот же байтовый результат
    assert run_build(built_board).returncode == 0
    assert built_board.read_text(encoding="utf-8") == built
    # и в другой файл
    other = tmp_path / "again.html"
    assert run_build(built_board, "-o", str(other)).returncode == 0
    assert other.read_text(encoding="utf-8") == built


def test_build_without_fit_sides_line(tmp_path):
    src = write_page(tmp_path, "nofit.html",
                     BOARD_SRC.replace('<meta name="claude:viewport-fit-sides" content="cover">\n', ""))
    assert run_build(src).returncode == 0
    text = src.read_text(encoding="utf-8")
    assert text.split("\n", 1)[1].startswith('<meta name="hw:decision-board"')
    # отдельной fit-строки в префиксе нет; единственное упоминание — внутри блока шаблона
    assert text.count('<meta name="claude:viewport-fit-sides"') == 1
    assert run_guard(payload(src)).returncode == 0


def test_rebuild_keeps_answers_and_single_block(tmp_path):
    """Повторная сборка сохраняет script#ans с ответами побайтно и не дублирует блок."""
    answers = '{"st":{"q1":"Да"},"sentAt":"2026-11-10T12:00:00.000Z"}'
    path = write_page(tmp_path, "board.html",
                      BOARD_SRC.replace('<script type="application/json" id="ans">{}</script>',
                                        '<script type="application/json" id="ans">' + answers + '</script>'))
    assert run_build(path).returncode == 0
    first = path.read_text(encoding="utf-8")
    assert run_build(path).returncode == 0  # повторная сборка
    second = path.read_text(encoding="utf-8")
    assert first == second
    assert ('<script type="application/json" id="ans">' + answers + '</script>') in second
    assert second.count('<script type="application/json" id="ans">') == 1
    assert second.count(BEGIN) == 1 and second.count(END) == 1
    assert run_guard(payload(path)).returncode == 0


def test_legacy_rebuild_keeps_embedded_answers(tmp_path, built):
    answers = '{"st":{"q1":"Да"}}'
    old = built.replace(MARKER_LINE, MARKER_V1).replace(BEGIN, BEGIN_V1).replace(
        'id="ans">{}</script>', f'id="ans">{answers}</script>')
    page = write_page(tmp_path, "legacy.html", old)
    assert run_guard(payload(page)).returncode == 2  # A v2 script relabelled v1 is not trusted.
    assert run_build(page).returncode == 0
    assert f'id="ans">{answers}</script>' in page.read_text(encoding="utf-8")
    assert run_guard(payload(page)).returncode == 0


def test_rebuild_keeps_previous_file_when_replacement_fails(tmp_path, monkeypatch, built):
    page = write_page(tmp_path, "board.html", built.replace('id="ans">{}', 'id="ans">{"st":{"q1":"Да"}}'))
    old = page.read_bytes()

    def unavailable(*_):
        raise OSError("replacement did not complete")

    monkeypatch.setattr(build_board.os, "replace", unavailable)
    with pytest.raises(SystemExit, match="replacement did not complete"):
        build_board.main([str(page)])
    assert page.read_bytes() == old
    assert list(tmp_path.iterdir()) == [page]


def test_builder_refuses_dirty_input(tmp_path, built):
    cases = {
        "begin-in-body": BOARD_SRC + "\n<script>" + BEGIN + "</script>",
        "end-in-body": BOARD_SRC + END,
        "marker-in-body": BOARD_SRC + '<meta name="hw:decision-board" content="x">\n',
        "no-title": "<div>страница без заголовка</div>",
        "title-with-tag": "<title>а < b</title>\n<div>x</div>",
        # признак есть, штатного блока после него нет
        "broken-prefix": built.replace("<script>" + BEGIN, "", 1),
        # чужой блок прямо в теле исходника
        "block-in-body": BOARD_SRC + "<script>" + BEGIN + template_block() + END + "</script>\n",
    }
    for name, text in cases.items():
        path = write_page(tmp_path, name + ".html", text)
        assert run_build(path).returncode != 0, name


def test_builder_heals_tampered_block(built_board, built):
    """Сборка пересобранной страницы с правленым блоком ставит свежий шаблон."""
    tampered = built.replace("decision-board-send v2", "decision-board-send v2 tampered", 1)
    built_board.write_text(tampered, encoding="utf-8")
    assert run_build(built_board).returncode == 0
    assert built_board.read_text(encoding="utf-8") == built


@pytest.mark.parametrize("leading", ["\n", "\n \t\n"])
def test_leading_whitespace_passes_and_rebuilds(tmp_path, built, leading):
    path = write_page(tmp_path, "leading.html", leading + built)
    assert run_guard(payload(path)).returncode == 0
    assert run_build(path).returncode == 0
    assert run_guard(payload(path)).returncode == 0
    first = path.read_bytes()
    assert run_build(path).returncode == 0
    assert path.read_bytes() == first


@pytest.mark.parametrize('suffix', ['', '</body>', '</html>', '</body></html>\n'])
def test_wrapper_and_inner_whitespace(tmp_path, built, suffix):
    start = ('<!doctype html><html><head><meta charset=utf8><meta name=viewport '
             'content="width=device-width,initial-scale=1,viewport-fit=cover"><style></style></head><body>')
    path = write_page(tmp_path, 'wrapped.html', start + '\n \t\n' + built + suffix)
    assert run_guard(payload(path)).returncode == 0
    assert run_build(path).returncode == 0
    assert run_guard(payload(path)).returncode == 0
    first = path.read_bytes()
    assert run_build(path).returncode == 0
    assert path.read_bytes() == first


def test_bad_document_wrappers_are_rejected(tmp_path, built):
    start = ('<!doctype html><html><head><meta charset=utf8><meta name=viewport '
             'content="width=device-width,initial-scale=1,viewport-fit=cover"><style>ok</style></head><body>')
    for wrapper in (start.replace('</head>', '<script>x</script></head>'),
                    'extra' + start, start.replace('</head>', '')):
        path = write_page(tmp_path, 'bad-wrapper.html', wrapper + built + '</body></html>')
        assert run_guard(payload(path)).returncode == 2
        assert run_build(path).returncode != 0


# ---------- сторож: положительные ----------

def test_built_board_passes(built_board):
    ok = run_guard(payload(built_board))
    assert ok.returncode == 0, ok.stderr
    assert ok.stderr == ""
    ok_publish = run_guard(payload(built_board, action="publish"))
    assert ok_publish.returncode == 0, ok_publish.stderr
    ok_dict = run_guard(payload(built_board, capabilities={"artifact": True, "comments": True}))
    assert ok_dict.returncode == 0, ok_dict.stderr


def test_non_board_passes(tmp_path):
    path = write_page(tmp_path, "report.html", NON_BOARD)
    result = run_guard(payload(path))
    assert result.returncode == 0
    assert result.stderr == ""


def test_like_board_gets_warning_but_passes(tmp_path):
    for name, text in (("like.html", LIKE_BOARD), ("source.html", BOARD_SRC)):
        path = write_page(tmp_path, name, text)
        result = run_guard(payload(path))
        assert result.returncode == 0, (name, result.stderr)
        assert "board_guard" in result.stderr and "build_board.py" in result.stderr


def test_other_tools_and_non_publish_are_ignored(built_board):
    assert run_guard({"tool_name": "Write", "tool_input": {"path": str(built_board)}}).returncode == 0
    assert run_guard(payload(built_board, action="unpublish")).returncode == 0
    assert run_guard(payload(built_board, asset={"path": "x.png"})).returncode == 0
    assert run_guard(payload(built_board, path=str(built_board) + ".md")).returncode == 0


def test_input_is_read_once_and_only_tool_input(built_board):
    """Вход читается один раз и только ключ tool_input (toolInput больше не читается)."""
    legacy = {"tool_name": "Artifact",
              "toolInput": {"path": str(built_board), "capabilities": []}}
    assert run_guard(legacy).returncode == 0


def test_read_and_parse_errors_pass(tmp_path):
    missing = run_guard(payload(tmp_path / "no-such.html"))
    assert missing.returncode == 0
    broken = subprocess.run([sys.executable, str(GUARD)], input="not json{",
                            capture_output=True, text=True, timeout=30)
    assert broken.returncode == 0


# ---------- сторож: отрицательные ----------

def test_guard_denies_script_attributes(tmp_path, built):
    """У script не должно быть атрибутов: type, src — блок не штатный."""
    for name, attr in (("json-type", '<script type="application/json">'),
                       ("src", "<script src=x>")):
        path = write_page(tmp_path, name + ".html",
                          built.replace("<script>" + BEGIN, attr + BEGIN, 1))
        result = run_guard(payload(path))
        assert result.returncode == 2, (name, result.stderr)
        assert "префикс" in result.stderr or "шаблон" in result.stderr


def test_guard_denies_code_around_markers(tmp_path, built):
    """Код в том же script до или после меток — блок уже не шаблонный."""
    before = built.replace("<script>" + BEGIN, "<script>var x=1;\n" + BEGIN, 1)
    after = built.replace(END + "</script>", END + "\nvar y=2;</script>", 1)
    for name, text in (("code-before", before), ("code-after", after)):
        path = write_page(tmp_path, name + ".html", text)
        result = run_guard(payload(path))
        assert result.returncode == 2, (name, result.stderr)


def test_guard_denies_two_blocks(tmp_path, built):
    extra = "<script>" + BEGIN + template_block() + END + "</script>\n"
    for name, text in (("after", built + extra), ("before", extra + built)):
        path = write_page(tmp_path, "two-" + name + ".html", text)
        result = run_guard(payload(path))
        assert result.returncode == 2, (name, result.stderr)
        assert "ровно один" in result.stderr


def test_guard_denies_block_not_at_start(tmp_path, built):
    """Перед блоком не должно быть ничего: div, комментарий, textarea, template."""
    for junk in ('<div>x</div>\n', "<!-- <p>привет</p> -->\n",
                 "<textarea></textarea>\n", "<template></template>\n"):
        path = write_page(tmp_path, "junk.html", junk + built)
        result = run_guard(payload(path))
        assert result.returncode == 2, (junk, result.stderr)
    # вся доска целиком внутри комментария — не доска для публикации
    path = write_page(tmp_path, "commented.html", "<!--\n" + built + "\n-->")
    result = run_guard(payload(path))
    assert result.returncode == 2
    assert "уберите строку" in result.stderr or "префикс" in result.stderr


def test_guard_denies_marker_without_block(tmp_path):
    """Признак есть, блока нет: страница без правок не проедет (ошибка в сторону запрета)."""
    with_meta = NON_BOARD.replace(
        "<title>Отчёт</title>",
        '<title>Отчёт</title>\n<meta name="hw:decision-board" content="v1">')
    prose = NON_BOARD.replace("<p>обычная страница</p>",
                              "<p>в отчёте упомянута строка hw:decision-board</p>")
    send_prose = NON_BOARD.replace("<p>обычная страница</p>",
                                   "<p>здесь упоминается hw-board-send</p>")
    for name, text in (("meta.html", with_meta), ("prose.html", prose),
                       ("send.html", send_prose)):
        path = write_page(tmp_path, name, text)
        result = run_guard(payload(path))
        assert result.returncode == 2, (name, result.stderr)
        assert "уберите строку" in result.stderr


def test_guard_denies_modified_block(tmp_path, built):
    path = write_page(tmp_path, "tampered.html",
                      built.replace("decision-board-send v2", "decision-board-send v2 tampered", 1))
    result = run_guard(payload(path))
    assert result.returncode == 2
    assert "шаблон" in result.stderr


def test_guard_denies_wrong_capabilities(built_board):
    only_artifact = run_guard(payload(built_board, capabilities=["artifact"]))
    assert only_artifact.returncode == 2
    assert "comments" in only_artifact.stderr
    no_caps = run_guard({"tool_name": "Artifact", "tool_input": {"path": str(built_board)}})
    assert no_caps.returncode == 2
    assert "comments" in no_caps.stderr
    # capabilities не словарь и не список — после распознавания доски это отказ
    garbage = run_guard(payload(built_board, capabilities="artifact comments"))
    assert garbage.returncode == 2
    assert "comments" in garbage.stderr


# ---------- post-режим ----------

def test_post_mode_reminds_about_watch(built_board):
    by_event = run_guard({**payload(built_board), "hook_event_name": "PostToolUse"})
    assert by_event.returncode == 0
    assert "auto-replies armed" in by_event.stdout
    by_arg = run_guard(payload(built_board), "post")
    assert by_arg.returncode == 0
    assert "ArtifactComments watch" in by_arg.stdout


def test_post_mode_silent_for_non_board(tmp_path):
    path = write_page(tmp_path, "report.html", NON_BOARD)
    result = run_guard(payload(path), "post")
    assert result.returncode == 0
    assert result.stdout == ""


# ---------- блок шаблона: лимит байт ----------

NODE_SHORT_TEXT = r"""// проверка находки 4: последняя ступень сокращения режет по байтам utf-8
const fs = require('fs');
const block = fs.readFileSync(process.argv[2], 'utf8');
function el(o){return Object.assign({addEventListener:function(){},textContent:'',style:{},
 hidden:false,dataset:{},appendChild:function(){}},o)}
const TITLE='\u754c'.repeat(2000);
const section=el({dataset:{q:'1',title:TITLE},querySelector:function(){return null},
 querySelectorAll:function(){return []}});
const main=el({dataset:{board:'t1',date:'10.11.2026'},previousElementSibling:null,
 innerHTML:'<main></main>',cloneNode:function(){return el({innerHTML:''})}});
const btn=el({disabled:false,onclick:null});
let sent=null;
global.window=global;
window.claude={use:function(n){
 if(n==='comments')return Promise.resolve({
  canSendToClaude:function(){return Promise.resolve('available')},
  anchorFor:function(){return Promise.resolve({a:1})},
  sendToClaude:function(o){sent=o.text;return Promise.resolve()}});
 if(n==='artifact')return Promise.resolve({publish:function(){return Promise.resolve()}});
 return Promise.resolve(null)}};
global.document={
 querySelector:function(s){if(s==='main')return main;return null},
 querySelectorAll:function(s){return s==='section[data-q]'?[section]:[]},
 getElementById:function(id){if(id==='send')return btn;if(id==='ans')return {textContent:'{}'};return el({})},
 createElement:function(){return el({innerHTML:''})},
 head:{querySelector:function(){return null}},
 title:'Доска решений'};
global.localStorage={getItem:function(){return null},setItem:function(){}};
global.sessionStorage={getItem:function(){return null},setItem:function(){},removeItem:function(){}};
(0,eval)(block);
setTimeout(function(){
 btn.onclick();
 setTimeout(function(){
  if(sent===null){console.error('не отправлено');process.exit(1)}
  const b=Buffer.byteLength(sent,'utf8');
  console.log(b);
  if(b>4096){console.error('больше 4096 байт');process.exit(1)}
  process.exit(0);
 },100);
},50);
"""


def test_short_text_last_step_cuts_by_bytes(tmp_path):
    """Находка 4: заголовок из многобайтовых символов — резать по байтам, не по символам.

    node — быстрый прогон; без node случай покрыт браузерным тестом ниже.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node не установлен; случай покрыт браузерным тестом")
    harness = tmp_path / "short-text.js"
    harness.write_text(NODE_SHORT_TEXT, encoding="utf-8")
    result = subprocess.run([node, str(harness), str(TEMPLATE)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert int(result.stdout.strip().splitlines()[-1]) <= 4096


NODE_PUBLISH_TITLE = r"""// проверка находки круга 4: заголовок экранируется при сериализации публикации
const fs = require('fs');
const template = fs.readFileSync(process.argv[2], 'utf8');
function el(o){return Object.assign({addEventListener:function(){},textContent:'',style:{},
 hidden:false,dataset:{},appendChild:function(){}},o)}
const section=el({dataset:{q:'1',title:'Вопрос'},querySelector:function(){return null},
 querySelectorAll:function(){return []}});
const main=el({dataset:{board:'t1',date:'10.11.2026'},previousElementSibling:null,
 innerHTML:'<section data-q="1"></section><script type="application/json" id="ans">{}</script>',
 cloneNode:function(){return el({})}});
const btn=el({disabled:false,onclick:null});
let pub=null;
global.window=global;
window.claude={use:function(n){
 if(n==='comments')return Promise.resolve({
  canSendToClaude:function(){return Promise.resolve('available')},
  anchorFor:function(){return Promise.resolve({a:1})},
  sendToClaude:function(){return Promise.resolve()}});
 if(n==='artifact')return Promise.resolve({publish:function(h){pub=h;return Promise.resolve()}});
 return Promise.resolve(null)}};
global.document={
 currentScript:{outerHTML:'<script>'+template.replace(/\s+$/,'')+'</script>'},
 querySelector:function(s){if(s==='main')return main;return null},
 querySelectorAll:function(s){return s==='section[data-q]'?[section]:[]},
 getElementById:function(id){if(id==='send')return btn;if(id==='ans')return {textContent:'{}'};return el({})},
 createElement:function(){return el({innerHTML:''})},
 head:{querySelector:function(){return null}},
 title:'Доска решений: A < B & C > D "кавычки" \'апостроф\''};
global.localStorage={getItem:function(){return null},setItem:function(){}};
global.sessionStorage={getItem:function(){return null},setItem:function(){},removeItem:function(){}};
(0,eval)(template);
setTimeout(function(){
 btn.onclick();
 setTimeout(function(){
  if(pub===null){console.error('не опубликовано');process.exit(1)}
  fs.writeFileSync(1,pub);
 },100);
},50);
"""


def test_publish_escapes_title(tmp_path):
    """Находка круга 4: document.title с & < > и кавычками экранируется в публикации.

    Опубликованный html проходит сторожа и повторную сборку, заголовок
    сохраняется экранированным. node — быстрый прогон; без node случай
    покрыт браузерным тестом ниже.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node не установлен; случай покрыт браузерным тестом")
    harness = tmp_path / "publish-title.js"
    harness.write_text(NODE_PUBLISH_TITLE, encoding="utf-8")
    result = subprocess.run([node, str(harness), str(TEMPLATE)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, (result.stdout, result.stderr)
    pub = result.stdout
    assert ('<title>' + ENT_TITLE + '</title>\n') in pub
    published = write_page(tmp_path, "published.html", pub)
    ok = run_guard(payload(published))
    assert ok.returncode == 0, ok.stderr
    assert run_build(published).returncode == 0
    first = published.read_bytes()
    assert run_build(published).returncode == 0
    assert published.read_bytes() == first
    assert run_guard(payload(published)).returncode == 0


# ---------- браузерный тест ----------
