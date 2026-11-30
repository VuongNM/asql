"""Tooling: formatter, go-to-definition, dependency graph and generated docs."""
from __future__ import annotations

import html
import os
from typing import Dict, List, Optional, Tuple

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from .lexer import AsqlError, Token, source, tokenize
from .parser import (Build, Decl, Expect, ModuleSource, Persist, Query, Use, parse_statement,
                     split_persists, strip)
from .project import Project

# ------------------------------------------------------------------ format


def _words(text: str, dialect: str) -> List[str]:
    """What a query says, with the layout taken away: its words in order, without the optional AS."""
    return [t.text if t.kind in ("string", "qident") else t.text.lower()
            for t in tokenize(text, dialect=dialect) if t.is_sig and t.kw != "AS"]


def _pretty(tokens: List[Token], dialect: str) -> str:
    """Re-indent a query. Returns the original text unless the result says exactly the same thing.

    The printer we borrow likes to tidy more than layout: ifnull becomes COALESCE,
    != becomes <>, a column with no alias changes its name. Any of that could change
    what a table holds or what its columns are called, so such a query is left alone.
    """
    text = source(tokens).strip()
    try:
        tree = sqlglot.parse_one(text, dialect=dialect)
        new = tree.sql(dialect=dialect, pretty=True, normalize_functions=False)
        if _words(new, dialect) != _words(text, dialect):
            return text
        for select in tree.find_all(exp.Select):
            for item in select.expressions:
                if not isinstance(item, (exp.Alias, exp.Column, exp.Star, exp.Literal)):
                    return text  # its column is named after the text as written
    except (SqlglotError, AsqlError):
        return text
    return new


def _one_line(tokens: List[Token]) -> str:
    out = []
    for t in strip(tokens):
        out.append(" " if t.kind == "ws" else t.text)
    return "".join(out)


def _format_statement(item, dialect: str) -> str:
    if isinstance(item, Use):
        path = ".".join(item.path)
        if item.star:
            return "%s %s.*;" % (item.word, path)
        return "%s %s;" % (item.word, path) if item.alias == item.path[-1] \
            else "%s %s AS %s;" % (item.word, path, item.alias)
    if isinstance(item, Build):
        if item.kind != "incremental":
            return "BUILD AS %s;" % item.kind.upper()
        return "BUILD AS INCREMENTAL BY %s%s;" % (item.by, " KEY " + ", ".join(item.key) if item.key else "")
    if isinstance(item, Expect):
        if item.kind == "unique":
            return "EXPECT UNIQUE (%s);" % ", ".join(item.cols)
        if item.kind == "not_null":
            return "EXPECT NOT NULL (%s);" % ", ".join(item.cols)
        if item.kind == "rows":
            return "EXPECT ROWS %s %s;" % (item.op, item.number)
        if item.kind == "columns":
            return "EXPECT COLUMNS (%s);" % ", ".join(("%s %s" % c).strip() for c in item.columns)
        return "EXPECT %s;" % _one_line(item.body)
    if isinstance(item, Persist):
        text = "PERSIST " + item.name
        if item.after:
            text += " AFTER " + " AND ".join(".".join(a) for a in item.after)
        if item.every:
            text += " " + item.when().upper()
        if item.on_stale:
            text += " ON STALE " + item.on_stale.upper()
        return text + ";"
    if isinstance(item, Decl):
        if item.kind == "const":
            return "CONST %s%s = %s;" % (item.name, " " + item.type if item.type else "", _one_line(item.body))
        params = "(%s)" % ", ".join(item.params) if item.params is not None else ""
        return "LET %s%s AS\n%s;" % (item.name, params, _pretty(item.body, dialect))
    assert isinstance(item, Query)
    return _pretty(item.tokens, dialect) + ";"


def format_source(src: str, dialect: str = "sqlite", file: Optional[str] = None) -> str:
    tokens = tokenize(src, file, dialect=dialect)
    chunks: List[List[Token]] = [[]]
    depth = 0
    for t in tokens:
        if t.is_punct("("):
            depth += 1
        elif t.is_punct(")"):
            depth -= 1
        if t.is_punct(";") and depth == 0:
            chunks.append([])
        else:
            chunks[-1].append(t)
    chunks = [piece for chunk in chunks for piece in split_persists(chunk)]
    out: List[str] = []
    kinds: List[str] = []  # for each entry of out: "USE", "CONST", "EXPECT", "PERSIST" or ""
    for chunk in chunks:
        first = next((i for i, t in enumerate(chunk) if t.is_sig), len(chunk))
        lead = chunk[:first]
        # A comment right after the previous ';' on the same line stays on that line.
        same_line = []
        while lead and out:
            if lead[0].kind == "ws" and "\n" not in lead[0].text:
                lead = lead[1:]
            elif lead[0].kind == "comment" and not same_line and "\n" not in lead[0].text:
                same_line.append(lead[0].text)
                lead = lead[1:]
            else:
                break
        if same_line:
            out[-1] += "  " + same_line[0]
        comments: List[str] = []
        for t in lead:  # a blank line between two comments stays: it separates the file's
            if t.kind == "comment":  # description from a note about the first statement
                comments.append(t.text)
            elif comments and t.text.count("\n") > 1 and comments[-1] != "":
                comments.append("")
        while comments and comments[-1] == "":
            comments.pop()
        body = chunk[first:]
        if not body:
            if comments:
                out.append("\n".join(comments))
                kinds.append("")
            continue
        item = parse_statement(body, file)
        last = max(i for i, t in enumerate(body) if t.is_sig)
        if any(t.kind == "comment" for t in body[:last]):
            # A comment in the middle of a statement can't be moved safely: on one line, a
            # `--` would swallow whatever follows it. Keep the statement as it was written.
            text = source(body[:last + 1]) + ";"
        else:
            text = _format_statement(item, dialect)
        trailing = [t.text for t in body[last + 1:] if t.kind == "comment"]
        if trailing:  # comments between the statement and its ';' would otherwise be lost
            text += "  " + trailing[0] + "".join("\n" + c for c in trailing[1:])
        kind = ""
        if not comments and "\n" not in text:
            kind = {"Use": "USE", "Expect": "EXPECT", "Build": "USE", "Persist": "PERSIST"}.get(
                type(item).__name__, "")
            if isinstance(item, Decl) and item.kind == "const":
                kind = "CONST"
        out.append("\n".join(comments + [text]))
        kinds.append(kind)
    pieces = []
    for i, text in enumerate(out):
        if i:
            pieces.append("\n" if kinds[i] and kinds[i] == kinds[i - 1] else "\n\n")
        pieces.append(text)
    return "".join(pieces) + "\n"


def format_files(project: Project, paths: List[str], check: bool) -> List[str]:
    """Format files in place (or just report with `check`). Returns the files that differ."""
    files = [os.path.join(project.root, m.file) for m in project.models()]
    if paths:
        wanted = [os.path.abspath(p) for p in paths]
        files = [f for f in files if any(f == w or f.startswith(w.rstrip(os.sep) + os.sep) for w in wanted)]
        if not files:
            raise AsqlError("no .asql files under %s" % ", ".join(paths))
    changed = []
    for f in files:
        with open(f, encoding="utf-8") as fh:
            src = fh.read()
        new = format_source(src, project.dialect, os.path.relpath(f, project.root))
        if new != src:
            changed.append(os.path.relpath(f, project.root))
            if not check:
                with open(f, "w", encoding="utf-8") as fh:
                    fh.write(new)
    return changed


# -------------------------------------------------------------- definition


def definition(project: Project, file: str, line: int, col: int) -> Optional[dict]:
    """What the name at file:line:col refers to, and where that is defined."""
    m = project.find(file)
    nodes = [project.node_of(m, d) for d in m.decls]
    if m.query is not None:
        nodes.append(("m", m.key))
    for nid in nodes:
        try:
            a = project.analyze(nid)
        except AsqlError:
            continue
        for e in a.edits:
            if e.target is None:
                continue
            first, last = a.tokens[e.start], a.tokens[e.end - 1]
            after_start = (line, col) >= (first.line, first.col)
            before_end = (line, col) < (last.line, last.col + len(last.text))
            if not (after_start and before_end):
                continue
            target = e.target
            tm = project.modules[target[1]]
            if target[0] == "m":
                kind, at, text = "model", 1, tm.doc
            else:
                d = project.decl(target)
                kind, at, text = d.kind.upper(), d.line, d.text
            return {"name": project.display(target), "kind": kind, "line": at, "text": text,
                    "file": os.path.join(project.root, tm.file)}
    return None


# ------------------------------------------------------------------- graph


def module_deps(project: Project, m: ModuleSource) -> List[tuple]:
    """Keys of every other model this one reads (tables, LETs or constants)."""
    nodes = [project.node_of(m, d) for d in m.decls]
    if project.has_result(m):
        nodes.append(("m", m.key))
    seen: List[tuple] = []
    todo = list(nodes)
    visited = set()
    while todo:
        nid = todo.pop()
        if nid in visited:
            continue
        visited.add(nid)
        for dep in project.dependencies(nid):
            if dep[1] != m.key and not dep[1][0].startswith("$"):
                if dep[1] not in seen:
                    seen.append(dep[1])
            elif dep[1] == m.key:
                todo.append(dep)
    return sorted(seen)


def mermaid(project: Project) -> str:
    lines = ["graph LR"]
    ids = {m.key: "n%d" % i for i, m in enumerate(project.models())}
    for m in project.models():
        lines.append('  %s["%s"]' % (ids[m.key], ".".join(m.path)))
    for m in project.models():
        for dep in module_deps(project, m):
            lines.append("  %s --> %s" % (ids[dep], ids[m.key]))
    return "\n".join(lines)


def _svg(project: Project, deps: Dict[tuple, List[tuple]]) -> str:
    level: Dict[tuple, int] = {}

    def depth(k: tuple) -> int:
        if k not in level:
            level[k] = 0
            level[k] = 1 + max((depth(d) for d in deps[k]), default=-1)
        return level[k]

    for k in deps:
        depth(k)
    # Pull each model as close to its readers as it can go, so lines stay short.
    readers: Dict[tuple, List[tuple]] = {k: [] for k in deps}
    for k, ds in deps.items():
        for d in ds:
            readers[d].append(k)
    for k in sorted(deps, key=lambda k: -level[k]):
        if readers[k]:
            level[k] = min(level[r] for r in readers[k]) - 1
    cols: Dict[int, List[tuple]] = {}
    for k in sorted(deps):
        cols.setdefault(level[k], []).append(k)
    W, H, GX, GY = 220, 46, 70, 16
    pos = {}
    for lv, keys in cols.items():
        for i, k in enumerate(keys):
            pos[k] = (20 + lv * (W + GX), 20 + i * (H + GY))
    width = 40 + (max(cols) + 1) * (W + GX) - GX if cols else 200
    height = 40 + max(len(v) for v in cols.values()) * (H + GY) - GY if cols else 60
    long_edges = any(level[k] - level[d] > 1 for k, ds in deps.items() for d in ds)
    lane = height - 6  # long lines run under the boxes instead of behind them
    if long_edges:
        height += 22
    parts = ['<svg viewBox="0 0 %d %d" width="%d" role="img" aria-label="Which model reads which">'
             % (width, height, width)]
    for k, ds in deps.items():
        for d in ds:
            x1, y1 = pos[d][0] + W, pos[d][1] + H / 2
            x2, y2 = pos[k][0], pos[k][1] + H / 2
            h = GX / 2
            if level[k] - level[d] > 1:
                parts.append('<path class="edge" d="M%d %d C%d %d, %d %d, %d %d L%d %d C%d %d, %d %d, %d %d"/>'
                             % (x1, y1, x1 + h, y1, x1 + h, lane, x1 + GX, lane, x2 - GX, lane,
                                x2 - h, lane, x2 - h, y2, x2, y2))
            else:
                parts.append('<path class="edge" d="M%d %d C%d %d, %d %d, %d %d"/>'
                             % (x1, y1, x1 + h, y1, x2 - h, y2, x2, y2))
    for k, (x, y) in pos.items():
        dotted = ".".join(k)
        parts.append('<a href="#%s"><rect class="node" x="%d" y="%d" width="%d" height="%d" rx="8"/>'
                     '<text class="ns" x="%d" y="%d">%s</text><text class="nm" x="%d" y="%d">%s</text></a>'
                     % (dotted, x, y, W, H, x + 12, y + 17, html.escape(".".join(k[:-1])),
                        x + 12, y + 35, html.escape(k[-1])))
    parts.append("</svg>")
    return "".join(parts)


# -------------------------------------------------------------------- docs

_CSS = """
:root{--bg:#fbfaf7;--ink:#14213d;--muted:#5b6478;--line:#dcd8cf;--card:#fff;--accent:#1d3a8a;--code:#f3f1ec}
@media (prefers-color-scheme:dark){:root{--bg:#0e1420;--ink:#e8eaf0;--muted:#9aa3b5;--line:#263042;--card:#151d2c;--accent:#8fb0ff;--code:#101826}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 Inter,-apple-system,"Segoe UI",sans-serif}
main{max-width:1000px;margin:0 auto;padding:32px 16px 80px}
h1,h2{font-family:Newsreader,Georgia,serif;font-weight:600;line-height:1.2}h1{font-size:34px;margin:0 0 4px}
h2{font-size:24px;margin:0;word-break:break-word}h3{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:20px 0 6px}
p{margin:6px 0}.muted{color:var(--muted)}a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
section{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:20px;margin:20px 0}
table{border-collapse:collapse;width:100%;font-size:14px}td,th{text-align:left;padding:5px 12px 5px 0;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:500}code,pre{font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace}
pre{background:var(--code);padding:12px;border-radius:8px;overflow:auto;margin:6px 0}
details summary{cursor:pointer;color:var(--accent);font-size:14px;margin-top:10px}
.tag{display:inline-block;font-size:12px;border:1px solid var(--line);border-radius:99px;padding:1px 9px;color:var(--muted);margin-left:6px;vertical-align:middle}
.graph{overflow:auto}.node{fill:var(--card);stroke:var(--line)}.edge{fill:none;stroke:var(--muted);stroke-width:1.2}
.ns{font-size:10.5px;fill:var(--muted)}.nm{font-size:14px;font-weight:600;fill:var(--ink)}
ul.toc{columns:2;padding-left:18px;font-size:14px}@media(max-width:640px){ul.toc{columns:1}}
"""


def docs_html(project: Project, checker=None) -> str:
    from .expect import label

    models = project.models()
    deps = {m.key: module_deps(project, m) for m in models}
    used_by: Dict[tuple, List[tuple]] = {m.key: [] for m in models}
    for k, ds in deps.items():
        for d in ds:
            used_by[d].append(k)
    link = lambda k: '<a href="#%s">%s</a>' % (".".join(k), html.escape(".".join(k)))
    esc = html.escape
    out = ["<!doctype html><html lang=en><meta charset=utf-8>",
           "<meta name=viewport content='width=device-width,initial-scale=1'>",
           "<title>%s models</title><style>%s</style><main>" % (esc(os.path.basename(project.root)), _CSS),
           "<h1>%s</h1><p class=muted>%d models. Generated by asql docs.</p>"
           % (esc(os.path.basename(project.root)), len(models)),
           "<section><h3 style='margin-top:0'>What reads what</h3><div class=graph>%s</div></section>"
           % _svg(project, deps),
           "<section><h3 style='margin-top:0'>Models</h3><ul class=toc>%s</ul></section>"
           % "".join("<li>%s</li>" % link(m.key) for m in models)]
    for m in models:
        dotted = ".".join(m.path)
        has_result = project.has_result(m)
        kind = "constants only" if not has_result else (m.build.kind if m.build else "table")
        if m.persists and not project.builds_result(m):
            kind = "persists %d table%s" % (len(m.persists), "" if len(m.persists) == 1 else "s")
        out.append("<section id='%s'><h2>%s<span class=tag>%s</span></h2>" % (dotted, esc(dotted), kind))
        if m.persists:
            out.append("<p class=muted>Writes: %s</p>" % "; ".join(
                "<code>%s</code>%s" % (esc(dotted + "." + m.final_binding(p.key).name),
                                       " " + esc(p.when()) if p.every else "") for p in m.persists))
        if m.doc:
            out.append("<p>%s</p>" % esc(m.doc))
        out.append("<p class=muted><code>%s</code></p>" % esc(m.file))
        cols = lineage = None
        if has_result and checker is not None:
            cols = checker.columns(("m", m.key))
            if cols is not None and checker.sources is not None:
                try:
                    lineage = {r[0]: r[2] for r in checker.lineage(m)}
                except AsqlError:
                    lineage = None
        if cols:
            out.append("<h3>Columns</h3><table><tr><th>Name<th>Type<th>Comes from</tr>")
            for name, typ in cols:
                src = ", ".join(lineage.get(name, [])) if lineage else ""
                out.append("<tr><td><code>%s</code><td>%s<td class=muted>%s</tr>"
                           % (esc(name), esc(typ if typ != "?" else ""), esc(src)))
            out.append("</table>")
        decls = m.current()
        if decls:
            out.append("<h3>Variables</h3><table>")
            for d in decls:
                sig = d.name + ("(%s)" % ", ".join(d.params) if d.params is not None else "")
                value = _one_line(d.body) if d.kind == "const" else ""
                out.append("<tr><td>%s<td><code>%s</code><td class=muted><code>%s</code></tr>" % (
                    d.kind.upper(), esc(sig), esc((d.type + " = " if d.type else "") + value)))
            out.append("</table>")
        if m.expects:
            out.append("<h3>Checks</h3><ul>%s</ul>" % "".join(
                "<li><code>%s</code></li>" % esc(label(e)) for e in m.expects))
        if deps[m.key]:
            out.append("<h3>Reads</h3><p>%s</p>" % ", ".join(link(k) for k in deps[m.key]))
        if used_by[m.key]:
            out.append("<h3>Read by</h3><p>%s</p>" % ", ".join(link(k) for k in sorted(used_by[m.key])))
        with open(os.path.join(project.root, m.file), encoding="utf-8") as fh:
            out.append("<details><summary>Source</summary><pre>%s</pre></details>" % esc(fh.read().strip()))
        if has_result:
            try:
                out.append("<details><summary>Compiled SQL</summary><pre>%s</pre></details>"
                           % esc(project.compile(m).sql))
            except AsqlError:
                pass
        out.append("</section>")
    out.append("</main></html>")
    return "\n".join(out)
