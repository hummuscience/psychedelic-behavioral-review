#!/usr/bin/env python3
"""Download PDFs through publisher text-and-data-mining (TDM) APIs from inside
the institute network, and put them in the PDF store's inbox.

Runs on a computer on the institute network (publishers grant access by IP
address; a VPN doesn't count for Elsevier), not on GitHub. It reads the open
"PDFs needed" issue that the monthly workflow maintains, fetches what a
sanctioned route covers, and uploads each paper to the Nextcloud inbox as
<pmid>.pdf, where the next workflow run picks it up.

Routes (only publisher-approved APIs; no browser scraping, which publisher
licences such as Wiley's forbid):
  - Wiley TDM API      needs WILEY_TDM_TOKEN; gives the PDF
  - Elsevier API       needs ELSEVIER_API_KEY (optional ELSEVIER_INSTTOKEN).
                       The licence covers full text as XML, not PDF, so this
                       uploads <pmid>.md (the XML's text as markdown, which the
                       pipeline reads instead of a Docling conversion) and
                       <pmid>.pdf (for reference; without a PDF licence Elsevier
                       sends only the first page).
Papers from other publishers are reported and left for manual download.

Standard library only (Python 3.8+), so it runs on a server without installs.

    python3 pipeline/fetch_institute.py --check     # test settings and access
    python3 pipeline/fetch_institute.py --dry-run   # show what it would fetch
    python3 pipeline/fetch_institute.py             # fetch and upload

Settings come from environment variables or a KEY=VALUE file, by default
~/.config/psychedelic-review/fetch.env (keep it private: chmod 600):

    WILEY_TDM_TOKEN=...
    ELSEVIER_API_KEY=...            # optional
    ELSEVIER_INSTTOKEN=...          # optional
    STORE_WEBDAV_URL=https://<nextcloud-host>/public.php/webdav
    STORE_WEBDAV_USER=<share token>
    STORE_WEBDAV_PASSWORD=<share password>
    GITHUB_REPO=hummuscience/psychedelic-behavioral-review   # default
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

DEFAULT_CONFIG = Path.home() / ".config" / "psychedelic-review" / "fetch.env"
CHECK_DIR = Path.home() / ".cache" / "psychedelic-review"
DEFAULT_REPO = "hummuscience/psychedelic-behavioral-review"
USER_AGENT = ("psychedelic-behavioral-review-tdm/1.0 "
              "(+https://github.com/hummuscience/psychedelic-behavioral-review)")

# Endpoints (overridable for tests).
GITHUB_API = os.environ.get("GITHUB_API", "https://api.github.com")
CROSSREF_API = os.environ.get("CROSSREF_API", "https://api.crossref.org")
WILEY_API = os.environ.get("WILEY_TDM_API", "https://api.wiley.com/onlinelibrary/tdm/v1/articles/")
ELSEVIER_API = os.environ.get("ELSEVIER_API", "https://api.elsevier.com/content/article/doi/")
IP_ECHO = "https://api.ipify.org"

# Wiley documents at most 60 requests per 10 minutes, i.e. one every 10 s.
WILEY_GAP_S = float(os.environ.get("WILEY_GAP_S", 10.0))
ELSEVIER_GAP_S = float(os.environ.get("ELSEVIER_GAP_S", 2.0))
MIN_PDF_BYTES = 20_000
_last_call = {"wiley": 0.0, "elsevier": 0.0}


# ── Settings ─────────────────────────────────────────────────────────────────

def load_config(path: Path) -> dict:
    cfg = {}
    if path.exists():
        mode = path.stat().st_mode
        if mode & (stat.S_IRGRP | stat.S_IROTH):
            print(f"warning: {path} is readable by other users; run: chmod 600 {path}",
                  file=sys.stderr)
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    for k in ("WILEY_TDM_TOKEN", "ELSEVIER_API_KEY", "ELSEVIER_INSTTOKEN", "STORE_WEBDAV_URL",
              "STORE_WEBDAV_USER", "STORE_WEBDAV_PASSWORD", "GITHUB_REPO"):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    cfg.setdefault("GITHUB_REPO", DEFAULT_REPO)
    return cfg


# ── HTTP ─────────────────────────────────────────────────────────────────────

class Response:
    def __init__(self, status: int, body: bytes, headers: dict):
        self.status, self.body, self.headers = status, body, headers


def http(method: str, url: str, headers: dict | None = None, data: bytes | None = None,
         timeout: int = 60) -> Response:
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return Response(r.status, r.read(), dict(r.headers))
    except urllib.error.HTTPError as e:
        return Response(e.code, e.read() or b"", dict(e.headers or {}))


def is_pdf(data: bytes) -> bool:
    return data[:5] == b"%PDF-" and len(data) >= MIN_PDF_BYTES


def _wait(route: str, gap: float) -> None:
    pause = _last_call[route] + gap - time.time()
    if pause > 0:
        time.sleep(pause)
    _last_call[route] = time.time()


# ── What to fetch ────────────────────────────────────────────────────────────

ITEM_RE = re.compile(r"^- \[ \] `(\d+)\.pdf`(.*)$")
DOI_RE = re.compile(r"https://doi\.org/(10\.\S+?)\s*$")


def parse_issue(body: str) -> list:
    """Unticked items from the "PDFs needed" issue: [{pmid, doi, label}]."""
    items = []
    for line in body.splitlines():
        m = ITEM_RE.match(line.strip())
        if not m:
            continue
        rest = m.group(2)
        d = DOI_RE.search(rest)
        items.append({"pmid": m.group(1), "doi": d.group(1).lower() if d else "",
                      "label": rest.strip(" —·")[:110]})
    return items


def needed_pdfs(repo: str) -> list:
    r = http("GET", f"{GITHUB_API}/repos/{repo}/issues?labels=pdfs-needed&state=open",
             {"Accept": "application/vnd.github+json"})
    if r.status != 200:
        raise SystemExit(f"could not read the PDFs-needed issue (HTTP {r.status})")
    issues = json.loads(r.body)
    return parse_issue(issues[0].get("body") or "") if issues else []


def publisher(doi: str) -> str:
    """'wiley', 'elsevier' or '' (other), from Crossref's record for the DOI."""
    r = http("GET", f"{CROSSREF_API}/works/{urllib.parse.quote(doi)}")
    if r.status != 200:
        return ""
    name = (json.loads(r.body).get("message", {}).get("publisher") or "").lower()
    if "wiley" in name:
        return "wiley"
    if "elsevier" in name:
        return "elsevier"
    return ""


# ── Publisher APIs ───────────────────────────────────────────────────────────

def fetch_wiley(doi: str, token: str) -> tuple:
    """(pdf bytes or None, message)."""
    _wait("wiley", WILEY_GAP_S)
    r = http("GET", WILEY_API + urllib.parse.quote(doi, safe=""),
             {"Wiley-TDM-Client-Token": token})
    if r.status == 200 and is_pdf(r.body):
        return r.body, "ok"
    if r.status == 403:
        return None, "access denied (not subscribed, or this computer isn't on the institute's IP range)"
    if r.status == 404:
        return None, "Wiley doesn't know this DOI"
    return None, f"Wiley API answered HTTP {r.status}"


def _elsevier_get(doi: str, key: str, insttoken: str, accept: str, query: str = "") -> Response:
    _wait("elsevier", ELSEVIER_GAP_S)
    headers = {"X-ELS-APIKey": key, "Accept": accept}
    if insttoken:
        headers["X-ELS-Insttoken"] = insttoken
    return http("GET", ELSEVIER_API + urllib.parse.quote(doi, safe="/") + query, headers)


def _elsevier_error(r: Response) -> str:
    if r.status in (401, 403):
        m = re.search(rb"<statusText>(.*?)</statusText>", r.body or b"", re.S)
        why = f" ({m.group(1).decode('utf-8', 'replace').strip()[:120]})" if m else ""
        return (f"HTTP {r.status}{why}: not entitled to this title's full text, or this "
                "computer isn't on the institute network (VPN doesn't count)")
    if r.status == 404:
        return "Elsevier doesn't know this DOI"
    if r.status == 429:
        return "Elsevier quota exceeded"
    return f"Elsevier API answered HTTP {r.status}"


def fetch_elsevier(doi: str, key: str, insttoken: str = "") -> tuple:
    """({"md": bytes, "pdf": bytes} or None, message).

    The institute's Elsevier licence covers full text as XML, not PDF (without
    a PDF licence the PDF route sends only the first page). So the text the
    models read comes from the XML, converted to markdown, which the pipeline
    uses in place of a Docling conversion; the PDF is kept for reference."""
    r = _elsevier_get(doi, key, insttoken, "text/xml", "?view=FULL")
    if r.status != 200:
        return None, _elsevier_error(r)
    try:
        md = elsevier_xml_to_markdown(r.body)
    except ET.ParseError:
        return None, "Elsevier sent XML that couldn't be read"
    if md is None:
        return None, ("no full text in Elsevier's XML (not entitled for this title, or "
                      "not on the institute network)")
    p = _elsevier_get(doi, key, insttoken, "application/pdf")
    if p.status != 200 or p.body[:5] != b"%PDF-":
        return None, f"full text ok, but the PDF request failed: {_elsevier_error(p)}"
    return {"md": md.encode("utf-8"), "pdf": p.body}, "ok"


# ── Elsevier full-text XML → markdown ────────────────────────────────────────

def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _kids(el, name: str) -> list:
    return [c for c in el if _local(c.tag) == name]


def _kid(el, name: str):
    return next((c for c in el if _local(c.tag) == name), None)


def _first(el, name: str):
    return next((d for d in el.iter() if _local(d.tag) == name), None)


_BLOCKS = {"display", "list", "table", "figure", "floats", "section", "def-list",
           "textbox", "e-component"}
_SPACES = {"hsp", "vsp", "br"}


def _inline(el, skip_label: bool = False) -> str:
    """The text of an element, leaving out nested blocks (tables, lists...)."""
    out = [el.text or ""]
    for c in el:
        name = _local(c.tag)
        if name in _SPACES:
            out.append(" ")
        elif name not in _BLOCKS and name != "float-anchor" and not (skip_label and name == "label"):
            out.append(_inline(c))
        out.append(c.tail or "")
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _cell(el) -> str:
    return _inline(el).replace("|", "\\|")


def _table_md(tbl) -> list:
    lines = []
    label = _kid(tbl, "label")
    caption = _kid(tbl, "caption")
    head = " ".join(x for x in (_inline(label) if label is not None else "",
                                _inline(caption) if caption is not None else "") if x)
    if head:
        lines += [f"**{head}**", ""]
    for tg in [d for d in tbl.iter() if _local(d.tag) == "tgroup"]:
        cols = [c.get("colname") for c in _kids(tg, "colspec")]
        ncols = _int(tg.get("cols")) or len(cols) or 1
        grid_head, grid_body = [], []
        carry = {}  # column -> rows still covered by a cell above (morerows)
        for part, grid in (("thead", grid_head), ("tbody", grid_body)):
            for sect in _kids(tg, part):
                for row in _kids(sect, "row"):
                    covered = {c for c, n in carry.items() if n > 0}
                    for c in covered:
                        carry[c] -= 1
                    cells, col = [""] * ncols, 0
                    for entry in _kids(row, "entry"):
                        while col in covered:
                            col += 1
                        name_st, name_end = entry.get("namest") or entry.get("colname"), entry.get("nameend")
                        start = cols.index(name_st) if name_st in cols else col
                        end = cols.index(name_end) if name_end in cols else start
                        # A header spanning columns labels each of them.
                        for c in range(start, min(end if part == "thead" else start, ncols - 1) + 1):
                            cells[c] = _cell(entry)
                        if _int(entry.get("morerows")):
                            for c in range(start, end + 1):
                                carry[c] = _int(entry.get("morerows"))
                        col = end + 1
                    grid.append(cells)
        if grid_head:
            header = [" / ".join(dict.fromkeys(r[i] for r in grid_head if r[i])) for i in range(ncols)]
        elif grid_body:
            header, grid_body = grid_body[0], grid_body[1:]
        else:
            continue
        lines.append("| " + " | ".join(header) + " |")
        lines.append("|" + "---|" * ncols)
        lines += ["| " + " | ".join(r) + " |" for r in grid_body]
        lines.append("")
    for note in [d for d in tbl.iter() if _local(d.tag) in ("table-footnote", "legend")]:
        text = " ".join(t for t in (_inline(c) for c in note if _local(c.tag) in
                                    ("label", "note-para", "simple-para", "para")) if t)
        if text:
            lines += [text, ""]
    return lines


def _paras(el) -> str:
    """Text of an element made of paragraphs (a caption, a list item)."""
    return " ".join(t for t in (_inline(p) for p in el
                                if _local(p.tag) in ("simple-para", "para")) if t)


def _figure_md(fig) -> list:
    label, caption = _kid(fig, "label"), _kid(fig, "caption")
    text = (_paras(caption) or _inline(caption)) if caption is not None else ""
    if not text and label is None:
        return []
    lab = _inline(label) if label is not None else "Figure"
    return [f"**{lab}.** {text}".rstrip(), ""]


class _Md:
    def __init__(self, floats: dict):
        self.lines, self.floats, self.done = [], floats, set()

    def float_(self, el) -> None:
        fid = el.get("id")
        if fid in self.done:
            return
        self.done.add(fid)
        name = _local(el.tag)
        self.lines += _table_md(el) if name == "table" else _figure_md(el) if name == "figure" else []

    def blocks(self, el, depth: int) -> None:
        for c in el:
            name = _local(c.tag)
            if name == "section":
                self.section(c, depth + 1)
            elif name in ("para", "simple-para"):
                self.para(c)
            elif name in ("list", "def-list"):
                self.list_(c)
            elif name == "abstract-sec":
                self.section(c, depth + 1)
            elif name in ("table", "figure"):
                self.float_(c)
            elif name in ("sections", "display", "textbox", "textbox-body"):
                self.blocks(c, depth)

    def section(self, sec, depth: int) -> None:
        label, title = _kid(sec, "label"), _kid(sec, "section-title")
        heading = " ".join(x for x in (_inline(label) if label is not None else "",
                                       _inline(title) if title is not None else "") if x)
        if heading:
            self.lines += [f"{'#' * min(depth + 1, 4)} {heading}", ""]
        self.blocks(sec, depth)

    def para(self, p) -> None:
        text = _inline(p)
        if text:
            self.lines += [text, ""]
        for c in p:  # blocks nested inside the paragraph
            name = _local(c.tag)
            if name == "display":
                self.blocks(c, 1)
            elif name in ("list", "def-list"):
                self.list_(c)
            elif name in ("table", "figure"):
                self.float_(c)
        for a in p.iter():
            if _local(a.tag) == "float-anchor" and a.get("refid") in self.floats:
                self.float_(self.floats[a.get("refid")])

    def list_(self, lst) -> None:
        for item in [c for c in lst if _local(c.tag) in ("list-item", "def-term", "def-description")]:
            label = _kid(item, "label")
            bullet = _inline(label) if label is not None else "-"
            text = _paras(item) or _inline(item, skip_label=True)
            if text:
                self.lines.append(f"{bullet} {text}")
            for sub in _kids(item, "list"):
                self.list_(sub)
        self.lines.append("")


def elsevier_xml_to_markdown(xml: bytes) -> str | None:
    """Markdown from an Elsevier full-text XML response, or None if it holds no
    full text (only metadata and abstract, as for a title we aren't entitled to).

    Keeps title, abstract and highlights, the body's sections, lists, tables
    and figure captions, and appendices; leaves out references."""
    root = ET.fromstring(xml)
    body = next((d for d in root.iter() if _local(d.tag) == "body"
                 and any(_local(x.tag) in ("section", "para") for x in d.iter())), None)
    raw = _first(root, "rawtext")
    raw_text = re.sub(r"\s+", " ", "".join(raw.itertext())).strip() if raw is not None else ""
    if body is None and len(raw_text.split()) < 500:
        return None
    floats = {d.get("id"): d for d in root.iter()
              if _local(d.tag) in ("table", "figure") and d.get("id")}
    md = _Md(floats)
    article = next((d for d in root.iter() if _local(d.tag) in ("article", "simple-article",
                                                                  "converted-article")), root)
    head = next((d for d in article.iter() if _local(d.tag) in ("head", "simple-head")), None)
    title = _first(head, "title") if head is not None else None
    if title is None:
        title = next((d for d in root.iter() if d.tag == "{http://purl.org/dc/elements/1.1/}title"),
                     None)
    if title is not None:
        md.lines += [f"# {_inline(title)}", ""]
    abstracts = [d for d in head.iter() if _local(d.tag) == "abstract"
                 and d.get("class") != "graphical"] if head is not None else []
    for ab in abstracts:
        heading, secs = _kid(ab, "section-title"), _kids(ab, "abstract-sec")
        if heading is None and len(secs) == 1 and _kid(secs[0], "section-title") is not None:
            md.section(secs[0], 1)  # e.g. a plain-language summary: its own title
            continue
        md.lines += [f"## {_inline(heading) if heading is not None else 'Abstract'}", ""]
        md.blocks(ab, 1)
    desc = next((d for d in root.iter()
                 if d.tag == "{http://purl.org/dc/elements/1.1/}description"), None)
    if not abstracts and desc is not None and _inline(desc):
        md.lines += ["## Abstract", "", _inline(desc), ""]
    start = len(md.lines)
    if body is not None:
        md.blocks(body, 0)
    else:
        md.lines += [raw_text, ""]
    first = next((x for x in md.lines[start:] if x.strip()), "#")
    if not first.startswith("#"):  # untitled introduction: don't let it run on from the abstract
        md.lines[start:start] = ["## Main text", ""]
    for app in [d for d in article.iter() if _local(d.tag) == "appendices"]:
        md.blocks(app, 0)
    rest = [f for fid, f in floats.items() if fid not in md.done]
    if rest:
        md.lines += ["## Figures and tables", ""]
        for f in rest:
            md.float_(f)
    out = []
    for line in md.lines:
        # Elsevier XML can hold a section twice (online and print versions):
        # drop a heading that repeats the one just before it.
        if line.startswith("#") and line == next((x for x in reversed(out) if x.strip()), None):
            continue
        out.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"


def markdown_stats(md: str) -> str:
    lines = md.splitlines()
    heads = sum(1 for x in lines if re.match(r"#{2,4} ", x))
    tables = sum(1 for x in lines if x.startswith("|---"))
    return f"{heads} headings, {len(md.split()):,} words, {tables} tables"


# ── PDF store (Nextcloud share link via WebDAV) ──────────────────────────────

class Store:
    def __init__(self, url: str, user: str, password: str):
        self.base = url.rstrip("/")
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.auth = {"Authorization": f"Basic {token}"}

    def _url(self, path: str) -> str:
        return f"{self.base}/{urllib.parse.quote(path)}"

    def check(self) -> str:
        r = http("PROPFIND", self._url("inbox/"), {**self.auth, "Depth": "0"})
        return "ok" if r.status in (200, 207) else f"HTTP {r.status}"

    def has(self, name: str) -> bool:
        return http("PROPFIND", self._url(f"inbox/{name}"),
                    {**self.auth, "Depth": "0"}).status in (200, 207)

    def put(self, name: str, data: bytes, ctype: str = "application/pdf") -> bool:
        r = http("PUT", self._url(f"inbox/{name}"),
                 {**self.auth, "Content-Type": ctype}, data=data, timeout=300)
        return r.status in (200, 201, 204)

    def put_paper(self, pmid: str, got) -> bool:
        """Upload a fetched paper: PDF bytes, or {"md", "pdf"} from Elsevier.
        The markdown goes first: the pipeline only looks for a paper once its
        PDF is in the inbox."""
        if isinstance(got, dict):
            if not self.put(f"{pmid}.md", got["md"], "text/markdown; charset=utf-8"):
                return False
            got = got["pdf"]
        return self.put(f"{pmid}.pdf", got)


def describe(got) -> str:
    if isinstance(got, dict):
        md = got["md"].decode("utf-8")
        return f"full text from XML ({markdown_stats(md)}) + {len(got['pdf']) // 1024} KB PDF"
    return f"{len(got) // 1024} KB"


# ── Main ─────────────────────────────────────────────────────────────────────

def run(cfg: dict, dry_run: bool = False, limit: int = 0) -> dict:
    store = Store(cfg["STORE_WEBDAV_URL"], cfg["STORE_WEBDAV_USER"], cfg["STORE_WEBDAV_PASSWORD"])
    items = needed_pdfs(cfg["GITHUB_REPO"])
    print(f"{len(items)} PDF(s) listed in the PDFs-needed issue")
    done, failed, no_route = [], [], []
    for it in items[: limit or None]:
        if not it["doi"]:
            no_route.append({**it, "why": "no DOI"})
            continue
        pub = publisher(it["doi"])
        if pub == "wiley" and cfg.get("WILEY_TDM_TOKEN"):
            fetch = lambda d: fetch_wiley(d, cfg["WILEY_TDM_TOKEN"])
        elif pub == "elsevier" and cfg.get("ELSEVIER_API_KEY"):
            fetch = lambda d: fetch_elsevier(d, cfg["ELSEVIER_API_KEY"],
                                             cfg.get("ELSEVIER_INSTTOKEN", ""))
        else:
            no_route.append({**it, "why": pub or "other publisher"})
            continue
        name = f"{it['pmid']}.pdf"
        if store.has(name):
            print(f"  already in inbox  {name}")
            continue
        if dry_run:
            print(f"  would fetch ({pub})  {name}  {it['label'][:70]}")
            continue
        data, msg = fetch(it["doi"])
        if data is None:
            failed.append({**it, "why": f"{pub}: {msg}"})
            print(f"  failed ({pub})    {name}  {msg}")
        elif store.put_paper(it["pmid"], data):
            done.append(it)
            print(f"  uploaded ({pub})  {name}  {describe(data)}  {it['label'][:50]}")
        else:
            failed.append({**it, "why": "upload to the PDF store failed"})
            print(f"  failed upload     {name}")
    print(f"\n{len(done)} uploaded, {len(failed)} failed, "
          f"{len(no_route)} without an API route (download those by hand)")
    return {"uploaded": done, "failed": failed, "no_route": no_route}


def check(cfg: dict) -> bool:
    ok = True
    ip = http("GET", IP_ECHO, timeout=15)
    print(f"public IP of this computer: {ip.body.decode().strip() if ip.status == 200 else '?'}"
          "  (should be an institute address)")
    for k in ("STORE_WEBDAV_URL", "STORE_WEBDAV_USER", "STORE_WEBDAV_PASSWORD"):
        if not cfg.get(k):
            print(f"missing setting: {k}")
            ok = False
    if ok:
        res = Store(cfg["STORE_WEBDAV_URL"], cfg["STORE_WEBDAV_USER"],
                    cfg["STORE_WEBDAV_PASSWORD"]).check()
        print(f"PDF store inbox: {res}")
        ok = ok and res == "ok"
    items = needed_pdfs(cfg["GITHUB_REPO"])
    print(f"PDFs-needed issue: {len(items)} item(s)")
    for route, key in (("wiley", "WILEY_TDM_TOKEN"), ("elsevier", "ELSEVIER_API_KEY")):
        if not cfg.get(key):
            print(f"{route}: no {key} set, skipped")
            continue
        sample = next((it for it in items if it["doi"] and publisher(it["doi"]) == route), None)
        if not sample:
            print(f"{route}: no {route} paper in the issue to test with")
            continue
        fetch = fetch_wiley if route == "wiley" else fetch_elsevier
        args = (cfg[key],) if route == "wiley" else (cfg[key], cfg.get("ELSEVIER_INSTTOKEN", ""))
        data, msg = fetch(sample["doi"], *args)
        print(f"{route}: test download of {sample['doi']}: "
              f"{'ok, ' + describe(data) if data else msg}")
        if isinstance(data, dict):
            CHECK_DIR.mkdir(parents=True, exist_ok=True)
            out = CHECK_DIR / f"{sample['pmid']}.md"
            out.write_bytes(data["md"])
            out.chmod(0o600)
            print(f"  the text the models would read is in {out} (have a look, then delete it)")
        ok = ok and data is not None
    return ok


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--check", action="store_true", help="test settings and access, upload nothing")
    ap.add_argument("--dry-run", action="store_true", help="list what would be fetched")
    ap.add_argument("--limit", type=int, default=0, help="process at most N items")
    args = ap.parse_args()
    cfg = load_config(args.config)
    if args.check:
        sys.exit(0 if check(cfg) else 1)
    for k in ("STORE_WEBDAV_URL", "STORE_WEBDAV_USER", "STORE_WEBDAV_PASSWORD"):
        if not cfg.get(k):
            sys.exit(f"missing setting {k} (see --help)")
    run(cfg, dry_run=args.dry_run, limit=args.limit)


if __name__ == "__main__":
    main()
