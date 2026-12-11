#!/usr/bin/env python3
"""Build the nok-jo site: Markdown notes in content/ -> static HTML in dist/.

Usage:
    python build.py                              # content/ -> dist/
    python build.py --content tests/fixtures/content
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import hashlib
import html
import json
import re
import shutil
import sys
import unicodedata
from urllib.parse import urlsplit
from dataclasses import dataclass, field
from pathlib import Path

import markdown
import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape
from pygments.formatters import HtmlFormatter

ROOT = Path(__file__).resolve().parent

# File names (and therefore URLs) are lowercase Latin words joined by hyphens.
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
FRONT_MATTER_RE = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*\n(.*)\Z", re.DOTALL)

# Code highlighting: one Pygments style per colour scheme (see write_code_css).
CODE_STYLE_LIGHT = "default"
CODE_STYLE_DARK = "github-dark"

# A table of contents is only worth showing on longer notes.
TOC_MIN_SECTIONS = 5

# The card on the home page shows the note's "## خلاصه" section, cut to this length.
SUMMARY_HEADING = "خلاصه"
SUMMARY_MAX_CHARS = 220
SUMMARY_HEADING_RE = re.compile(rf"^##[ \t]+{SUMMARY_HEADING}[ \t]*$", re.MULTILINE)
NEXT_SECTION_RE = re.compile(r"^##[ \t]+\S", re.MULTILINE)

# Every note needs these two level-2 sections; all others are optional.
REQUIRED_SECTIONS = (SUMMARY_HEADING, "منبع")

# Text that means "this part of the template was never filled in".
PLACEHOLDER_RE = re.compile(r"اینجا رو خودت پر کن|\b(?:TODO|FIXME)\b")

COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")

# Parts of a note that are never touched when looking for links and placeholders:
# HTML comments, fenced code blocks and inline code.
PROTECTED_RE = re.compile(
    r"<!--.*?-->"
    r"|^[ \t]*(?P<fence>`{3,}|~{3,})[^\n]*\n.*?(?:^[ \t]*(?P=fence)[ \t]*$|\Z)"
    r"|`[^`\n]+`",
    re.DOTALL | re.MULTILINE,
)

# [[slug]], [[category/slug]] or [[slug|label]]
WIKILINK_RE = re.compile(r"\[\[([^\[\]|\n]+?)(?:\|([^\[\]\n]+?))?\]\]")




# --- search normalization -------------------------------------------------------
# Must stay identical to normalize() in static/js/search.js: the index is
# normalized here, the visitor's query there, and the two have to agree.
_SEARCH_MAP = str.maketrans(
    {
        "\u0622": "\u0627", "\u0623": "\u0627", "\u0625": "\u0627", "\u0671": "\u0627",  # آ أ إ ٱ -> ا
        "\u064A": "\u06CC", "\u0649": "\u06CC",  # ي ى -> ی
        "\u0643": "\u06A9",  # ك -> ک
        "\u0629": "\u0647", "\u06C1": "\u0647", "\u06BE": "\u0647", "\u06D5": "\u0647",  # ة ہ ھ ە -> ه
        **{chr(0x06F0 + i): str(i) for i in range(10)},  # ۰-۹
        **{chr(0x0660 + i): str(i) for i in range(10)},  # ٠-٩
    }
)
_SEARCH_DIACRITICS_RE = re.compile("[\u064B-\u065F\u0670\u0640]")  # harakat, dagger alef, tatweel
_SEARCH_INVISIBLE_RE = re.compile("[\u200c\u200d\u200e\u200f]")  # ZWNJ, ZWJ, direction marks
_SEARCH_PUNCT_RE = re.compile(r"[^\w]+")  # anything but letters, digits and "_"


def normalize_search_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_SEARCH_MAP)
    text = _SEARCH_DIACRITICS_RE.sub("", text).lower()
    text = _SEARCH_INVISIBLE_RE.sub("", text)
    return _SEARCH_PUNCT_RE.sub(" ", text).strip()


class BuildError(Exception):
    """A problem in the input that the author has to fix."""


@dataclass
class Report:
    """Problems found while reading the notes.

    Errors stop the build. Warnings do not, except with --strict. Notices are only
    information (for example a link to a note that is not written yet) and never stop it.
    """

    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)

    @staticmethod
    def _where(path: Path, line: int | None) -> str:
        return f"{path}:{line}" if line else str(path)

    def error(self, path: Path, line: int | None, message: str) -> None:
        self.errors.append(f"{self._where(path, line)}: {message}")

    def warn(self, path: Path, line: int | None, message: str) -> None:
        self.warnings.append(f"{self._where(path, line)}: {message}")

    def notice(self, path: Path, line: int | None, message: str) -> None:
        self.notices.append(f"{self._where(path, line)}: {message}")


@dataclass
class Note:
    path: Path
    category: str  # folder name under content/
    slug: str  # file name without .md
    title: str
    tags: list[str]
    reviewed: datetime.date
    tested_with: str
    body_md: str  # the Markdown below the front matter
    body_line: int  # file line number of the first line of body_md
    summary: str = ""  # plain text of the خلاصه section (cut short)
    summary_html: str = ""  # the same, with <code> spans, for the home page card
    body_html: str = ""
    toc: list[dict] = field(default_factory=list)  # [{'id', 'name'}] of level-2 headings, or []

    @property
    def key(self) -> str:
        return f"{self.category}/{self.slug}"

    @property
    def url(self) -> str:
        return f"/{self.category}/{self.slug}/"


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------


def load_yaml(path: Path) -> dict:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise BuildError(f"{path}: file not found") from None
    except yaml.YAMLError as exc:
        raise BuildError(f"{path}: invalid YAML: {exc}") from None
    if not isinstance(data, dict):
        raise BuildError(f"{path}: expected a mapping at the top level")
    return data


def load_site_config(path: Path) -> dict:
    cfg = load_yaml(path)
    for key in ("site", "author", "repo", "categories"):
        if key not in cfg:
            raise BuildError(f"{path}: missing top-level key '{key}'")
    for key in ("home_title", "og_image", "description", "url", "name_en"):
        if not cfg["site"].get(key):
            raise BuildError(f"{path}: site.{key} is required")
    if not isinstance(cfg["author"].get("same_as"), list):
        raise BuildError(f"{path}: author.same_as must be a list of profile URLs")
    seen = set()
    for cat in cfg["categories"]:
        slug = cat.get("slug") if isinstance(cat, dict) else None
        if not isinstance(slug, str) or not SLUG_RE.match(slug):
            raise BuildError(f"{path}: every category needs a lowercase 'slug', got {cat!r}")
        if not cat.get("title"):
            raise BuildError(f"{path}: category '{slug}' has no 'title'")
        if slug in seen:
            raise BuildError(f"{path}: duplicate category slug '{slug}'")
        seen.add(slug)
    return cfg


def load_tags(path: Path) -> set[str]:
    """The controlled tag vocabulary from tags.yaml."""
    tags = load_yaml(path).get("tags")
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise BuildError(f"{path}: expected 'tags:' followed by a list of names")
    return set(tags)


# --------------------------------------------------------------------------
# Notes
# --------------------------------------------------------------------------


def slugify_heading(value: str, separator: str) -> str:
    """Heading id that keeps Persian letters (the default slugify drops them)."""
    value = re.sub(r"[\u200c\s]+", " ", value).strip().lower()  # ZWNJ counts as a space
    value = re.sub(r"[^\w\s-]", "", value)
    return re.sub(r"[\s-]+", separator, value).strip(separator)


def make_markdown() -> markdown.Markdown:
    return markdown.Markdown(
        extensions=["fenced_code", "tables", "codehilite", "toc"],
        extension_configs={
            # guess_lang off: a block with no language stays plain, never mis-coloured.
            "codehilite": {"css_class": "highlight", "guess_lang": False},
            "toc": {"slugify": slugify_heading, "toc_depth": "2-3"},
        },
        output_format="html",
    )


def shorten_html(text: str, limit: int) -> str:
    """Cut `text` (plain text plus <code> spans) to about `limit` characters on a word boundary."""
    out: list[str] = []
    used = 0
    in_code = False
    cut = False
    for token in re.split(r"(</?code>)", text):
        if token in ("<code>", "</code>"):
            out.append(token)
            in_code = token == "<code>"
        elif used + len(token) <= limit:
            out.append(token)
            used += len(token)
        else:
            out.append(token[: limit - used].rsplit(" ", 1)[0])
            cut = True
            break
    if in_code:
        out.append("</code>")
    shortened = "".join(out).strip()
    if cut:  # drop dangling punctuation before the ellipsis
        return shortened.rstrip(" ,.;:،؛") + "…"
    return shortened


def join_list_items(rendered: str) -> str:
    """Turn each <ul>/<ol> into one sentence: items separated by "،" and closed with a full stop."""

    def join(match: re.Match) -> str:
        items = []
        for item in re.findall(r"<li>(.*?)</li>", match.group(0), re.DOTALL):
            text = re.sub(r"<(?!/?code>)[^>]+>", " ", item)
            text = re.sub(r"\s+", " ", text).strip().rstrip(".،؛;:")
            if text:
                items.append(text)
        return " " + "، ".join(items) + ". "

    return re.sub(r"<(ul|ol)>.*?</\1>", join, rendered, flags=re.DOTALL)


def extract_summary(note: Note, body_md: str, md: markdown.Markdown) -> tuple[str, str]:
    """The note's '## خلاصه' section as (plain text, HTML) for its home-page card.

    The HTML keeps only <code> spans: they carry the left-to-right isolation that
    stops names like select_for_update() from being mirrored inside Persian text.
    """
    heading = SUMMARY_HEADING_RE.search(body_md)
    if not heading:
        raise BuildError(f"{note.path}: missing the '## {SUMMARY_HEADING}' section")
    rest = body_md[heading.end():]
    following = NEXT_SECTION_RE.search(rest)
    section = rest[: following.start()] if following else rest
    section = COMMENT_RE.sub("", section)  # template hints

    md.reset()
    rendered = join_list_items(md.convert(section))
    rendered = re.sub(r"</(?:p|li|h[1-6]|blockquote)>|<br\s*/?>", " ", rendered)
    rendered = re.sub(r"<(?!/?code>)[^>]+>", "", rendered)  # drop every tag except <code>
    rendered = re.sub(r"\s+", " ", rendered).strip()
    if not re.sub(r"</?code>", "", rendered).strip():
        raise BuildError(f"{note.path}: the '## {SUMMARY_HEADING}' section has no text")

    summary_html = shorten_html(rendered, SUMMARY_MAX_CHARS)
    summary = html.unescape(re.sub(r"</?code>", "", summary_html))
    return summary, summary_html


def parse_note(path: Path, category: str) -> Note:
    """Read one file and check its front matter. The body is processed later."""
    # utf-8-sig: tolerate the BOM some Windows editors add.
    text = path.read_text(encoding="utf-8-sig")

    match = FRONT_MATTER_RE.match(text)
    if not match:
        raise BuildError(f"{path}: missing front matter (the file must start with '---')")
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        raise BuildError(f"{path}: invalid front matter: {exc}") from None
    if not isinstance(meta, dict):
        raise BuildError(f"{path}: front matter must be key: value pairs")

    title = meta.get("title")
    if not isinstance(title, str) or not title.strip():
        raise BuildError(f"{path}: 'title' is required")

    tags = meta.get("tags")
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise BuildError(f"{path}: 'tags' must be a list, e.g. [python, descriptor]")

    reviewed = meta.get("reviewed")
    # `type(...) is` on purpose: a datetime (date + time) is not accepted.
    if type(reviewed) is not datetime.date:
        raise BuildError(f"{path}: 'reviewed' must be a date like 2026-10-16, got {reviewed!r}")

    tested_with = meta.get("tested_with") or ""
    if not isinstance(tested_with, str):
        raise BuildError(f"{path}: 'tested_with' must be text")

    return Note(
        path=path,
        category=category,
        slug=path.stem,
        title=title.strip(),
        tags=[t.strip() for t in tags],
        reviewed=reviewed,
        tested_with=tested_with.strip(),
        body_md=match.group(2),
        body_line=text[: match.start(2)].count("\n") + 1,
    )


def collect_notes(content_dir: Path, categories: list[dict]) -> tuple[list[Note], list[str]]:
    """Read every note file. Returns (notes, errors); errors are reported all at once."""
    if not content_dir.is_dir():
        return [], [f"{content_dir}: content directory not found"]

    known = {c["slug"] for c in categories}
    notes: list[Note] = []
    errors: list[str] = []

    for entry in sorted(content_dir.iterdir()):
        if entry.name == ".gitkeep":
            continue
        if not entry.is_dir():
            errors.append(f"{entry}: notes must live inside a category folder")
            continue
        if entry.name not in known:
            errors.append(f"{entry}: '{entry.name}' is not a category in site.yaml")
            continue

        for path in sorted(entry.iterdir()):
            if path.name == ".gitkeep":
                continue
            if path.is_dir():
                errors.append(f"{path}: subfolders are not supported")
            elif path.suffix != ".md":
                errors.append(f"{path}: unexpected file (only .md notes are allowed)")
            elif not SLUG_RE.match(path.stem):
                errors.append(f"{path}: file name must be lowercase Latin words joined by '-'")
            else:
                try:
                    notes.append(parse_note(path, entry.name))
                except BuildError as exc:
                    errors.append(str(exc))

    return notes, errors


# --------------------------------------------------------------------------
# Checks on the note text
# --------------------------------------------------------------------------


def same_tab_hosts(cfg: dict) -> set[str]:
    """Hosts whose links open in the same tab: this site and the author's portfolio."""
    hosts: set[str] = set()
    for url in (cfg["site"]["url"], cfg["author"]["portfolio_url"]):
        host = (urlsplit(url).hostname or "").lower()
        if host:
            hosts.update({host, host.removeprefix("www."), "www." + host.removeprefix("www.")})
    return hosts


def external_links_in_new_tab(body_html: str, internal_hosts: set[str]) -> str:
    """Links to other sites (sources, code on GitHub) open in a new tab, so readers keep this one."""

    def fix(match: re.Match) -> str:
        tag = match.group(0)
        if re.search(r"\btarget\s*=", tag):  # the author already decided
            return tag
        href = re.search(r'\bhref\s*=\s*"([^"]*)"', tag)
        if not href:
            return tag
        parts = urlsplit(html.unescape(href.group(1)))
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return tag  # relative links, #anchors, mailto: ...
        if parts.hostname.lower() in internal_hosts:
            return tag
        rel = re.search(r'\brel\s*=\s*"([^"]*)"', tag)
        if rel and "noopener" not in rel.group(1).split():
            tag = tag.replace(rel.group(0), f'rel="{rel.group(1)} noopener"')
        elif not rel:
            tag = tag[:-1] + ' rel="noopener">'
        return tag[:-1] + ' target="_blank">'

    return re.sub(r"<a\b[^>]*>", fix, body_html)


def check_tags(note: Note, vocabulary: set[str], report: Report) -> None:
    if not note.tags:
        report.warn(note.path, None, "the note has no tags")
    seen: set[str] = set()
    for tag in note.tags:
        if tag in seen:
            report.warn(note.path, None, f"tag '{tag}' is listed twice")
        seen.add(tag)
        if tag not in vocabulary:
            hint = difflib.get_close_matches(tag, sorted(vocabulary), n=1)
            suffix = f" Did you mean '{hint[0]}'?" if hint else ""
            report.warn(
                note.path, None, f"unknown tag '{tag}': add it to tags.yaml or fix the spelling.{suffix}"
            )


def check_structure(note: Note, report: Report) -> bool:
    """Required sections, empty sections, leftover template text. True if the note is usable."""
    errors_before = len(report.errors)
    # Blank out comments but keep their line breaks, so line numbers stay right.
    text = COMMENT_RE.sub(lambda m: "\n" * m.group(0).count("\n"), note.body_md)

    stack: list[dict] = []
    level2_titles: list[str] = []
    fence: str | None = None

    def close(entry: dict) -> None:
        if entry["level"] >= 2 and entry["content"] == 0:
            heading = "#" * entry["level"] + " " + entry["title"]
            report.error(note.path, entry["line"], f"section '{heading}' is empty (fill it in or delete it)")

    for offset, line in enumerate(text.split("\n")):
        lineno = note.body_line + offset
        if fence:
            if re.match(rf"^[ \t]*{re.escape(fence[0])}{{{len(fence)},}}[ \t]*$", line):
                fence = None
            elif line.strip():
                for entry in stack:
                    entry["content"] += 1
            continue
        opening = FENCE_OPEN_RE.match(line)
        if opening:
            fence = opening.group(1)
            for entry in stack:  # a code block counts as content
                entry["content"] += 1
            continue

        heading = HEADING_RE.match(line)
        if heading:
            level, title = len(heading.group(1)), heading.group(2).strip()
            if level == 1:
                report.warn(
                    note.path, lineno,
                    "a single '#' heading: the page title comes from front matter, use '##' for sections",
                )
            if level == 2:
                level2_titles.append(title)
            while stack and stack[-1]["level"] >= level:
                close(stack.pop())
            stack.append({"level": level, "title": title, "line": lineno, "content": 0})
        elif line.strip():
            for entry in stack:
                entry["content"] += 1
    while stack:
        close(stack.pop())

    for required in REQUIRED_SECTIONS:
        if required not in level2_titles:
            report.error(note.path, None, f"missing the required section '## {required}'")

    # Leftover template text outside code and comments.
    masked = PROTECTED_RE.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), note.body_md)
    for found in PLACEHOLDER_RE.finditer(masked):
        lineno = note.body_line + masked.count("\n", 0, found.start())
        report.error(note.path, lineno, f"template placeholder text left in the note: '{found.group(0)}'")

    return len(report.errors) == errors_before


def resolve_wikilinks(
    note: Note,
    by_slug: dict[str, list[Note]],
    by_key: dict[str, Note],
    report: Report,
) -> str:
    """Replace [[...]] with a link to the note, or with plain text if it does not exist yet."""
    text = note.body_md

    def replace(match: re.Match, offset: int) -> str:
        target = match.group(1).strip()
        label = (match.group(2) or "").strip()
        lineno = note.body_line + text.count("\n", 0, offset + match.start())

        found = [by_key[target]] if target in by_key else [] if "/" in target else by_slug.get(target, [])
        if len(found) > 1:
            options = " or ".join(f"[[{n.key}]]" for n in found)
            report.error(note.path, lineno, f"[[{target}]] matches several notes, write {options}")
            return html.escape(label or target)
        if not found:
            report.notice(note.path, lineno, f"[[{target}]] points to a note that is not written yet")
            shown = html.escape(label or target)
            return f'<span class="wikilink wikilink--missing" title="هنوز نوشته نشده">{shown}</span>'
        linked = found[0]
        return f'<a class="wikilink" href="{linked.url}">{html.escape(label or linked.title)}</a>'

    def replace_in(segment: str, offset: int) -> str:
        return WIKILINK_RE.sub(lambda m: replace(m, offset), segment)

    out: list[str] = []
    position = 0
    for protected in PROTECTED_RE.finditer(text):
        out.append(replace_in(text[position : protected.start()], position))
        out.append(protected.group(0))
        position = protected.end()
    out.append(replace_in(text[position:], position))
    return "".join(out)


def process_notes(notes: list[Note], vocabulary: set[str], report: Report, internal_hosts: set[str]) -> None:
    """Check every note, resolve its links and render its body."""
    md = make_markdown()
    by_slug: dict[str, list[Note]] = {}
    by_key: dict[str, Note] = {}
    for note in notes:
        by_slug.setdefault(note.slug, []).append(note)
        by_key[note.key] = note

    for note in notes:
        check_tags(note, vocabulary, report)
        usable = check_structure(note, report)
        body_md = resolve_wikilinks(note, by_slug, by_key, report)
        if not usable:
            continue
        try:
            note.summary, note.summary_html = extract_summary(note, body_md, md)
        except BuildError as exc:
            report.errors.append(str(exc))
            continue
        md.reset()
        note.body_html = external_links_in_new_tab(md.convert(body_md), internal_hosts)
        sections = [{"id": t["id"], "name": t["name"]} for t in md.toc_tokens if t["level"] == 2]
        note.toc = sections if len(sections) >= TOC_MIN_SECTIONS else []


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------


def clean_dir(out_dir: Path, protected: list[Path]) -> None:
    """Delete the output directory, but never anything that holds our sources."""
    for path in protected:
        if path == out_dir or path.is_relative_to(out_dir):
            raise BuildError(f"refusing to delete {out_dir}: it contains {path}")
    if out_dir.exists():
        shutil.rmtree(out_dir)


def content_hash(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()[:10]


def write_page(path: Path, html: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(html)


def plain_text(body_html: str) -> str:
    text = COMMENT_RE.sub(" ", body_html)
    return html.unescape(re.sub(r"<[^>]+>", " ", text))


def build_search_index(notes: list[Note], category_titles: dict[str, str]) -> str:
    """JSON for the in-browser search: what to show, plus the normalized text to match."""
    entries = [
        {
            "u": note.url,
            "t": note.title,
            "c": category_titles[note.category],
            "g": note.tags,
            "h": note.summary_html,  # escaped text plus <code> spans (see extract_summary)
            "r": note.reviewed.isoformat(),
            "n": {
                "title": normalize_search_text(note.title),
                "tags": normalize_search_text(" ".join(note.tags)),
                "summary": normalize_search_text(note.summary),
                "body": normalize_search_text(plain_text(note.body_html)),
            },
        }
        for note in sorted(notes, key=lambda n: n.url)
    ]
    return json.dumps(entries, ensure_ascii=False, separators=(",", ":"))


# --------------------------------------------------------------------------
# Page metadata (SEO, social previews, structured data)
# --------------------------------------------------------------------------


def absolute(cfg: dict, path: str) -> str:
    return cfg["site"]["url"].rstrip("/") + path


def person_node(cfg: dict) -> dict:
    """The author as schema.org Person.

    Its @id is the same one the portfolio uses for itself (its origin + "/#person"),
    so search engines see one person behind both sites.
    """
    author = cfg["author"]
    origin = urlsplit(author["portfolio_url"])
    return {
        "@type": "Person",
        "@id": f"{origin.scheme}://{origin.netloc}/#person",
        "name": author["name_en"],
        "alternateName": author["name"],
        "url": f"{origin.scheme}://{origin.netloc}/",
        "sameAs": author["same_as"],
    }


def website_node(cfg: dict) -> dict:
    site = cfg["site"]
    return {
        "@type": "WebSite",
        "@id": absolute(cfg, "/#website"),
        "url": absolute(cfg, "/"),
        "name": site["name"],
        "alternateName": site["name_en"],
        "description": site["description"],
        "inLanguage": site["lang"],
        "publisher": {"@id": person_node(cfg)["@id"]},
    }


def base_meta(cfg: dict, *, title: str, description: str, canonical: str | None) -> dict:
    site = cfg["site"]
    return {
        "title": title,
        "description": description,
        "canonical": canonical,
        "robots": "index, follow, max-image-preview:large" if canonical else "noindex",
        "type": "website",
        "image": absolute(cfg, site["og_image"]),
        "image_alt": f"{site['name']} | {cfg['author']['name']}",
        "jsonld": None,
    }


def home_meta(cfg: dict) -> dict:
    site = cfg["site"]
    meta = base_meta(cfg, title=site["home_title"], description=site["description"], canonical=absolute(cfg, "/"))
    meta["jsonld"] = {"@context": "https://schema.org", "@graph": [website_node(cfg), person_node(cfg)]}
    return meta


def note_meta(cfg: dict, note: Note, category_title: str) -> dict:
    site = cfg["site"]
    canonical = absolute(cfg, note.url)
    meta = base_meta(cfg, title=f"{note.title} | {site['name']}", description=note.summary, canonical=canonical)
    meta.update(
        type="article",
        modified=note.reviewed.isoformat(),
        section=category_title,
        tags=note.tags,
        author_url=cfg["author"]["portfolio_url"],
    )
    person_id = person_node(cfg)["@id"]
    meta["jsonld"] = {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "Article",
                "@id": f"{canonical}#article",
                "headline": note.title,
                "description": note.summary,
                "inLanguage": site["lang"],
                "url": canonical,
                "mainEntityOfPage": {"@type": "WebPage", "@id": canonical},
                "dateModified": note.reviewed.isoformat(),
                "keywords": ", ".join(note.tags),
                "articleSection": category_title,
                "image": meta["image"],
                "author": {"@id": person_id},
                "publisher": {"@id": person_id},
                "isPartOf": {"@id": absolute(cfg, "/#website")},
            },
            website_node(cfg),
            person_node(cfg),
        ],
    }
    return meta


def not_found_meta(cfg: dict) -> dict:
    return base_meta(
        cfg,
        title=f"صفحه پیدا نشد | {cfg['site']['name']}",
        description=cfg["site"]["description"],
        canonical=None,
    )


def build_sitemap(cfg: dict, notes: list[Note]) -> str:
    entries = [(absolute(cfg, "/"), max((n.reviewed for n in notes), default=None))]
    entries += [(absolute(cfg, n.url), n.reviewed) for n in sorted(notes, key=lambda n: n.url)]
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for url, modified in entries:
        lines.append("  <url>")
        lines.append(f"    <loc>{html.escape(url)}</loc>")
        if modified:
            lines.append(f"    <lastmod>{modified.isoformat()}</lastmod>")
        lines.append("  </url>")
    lines.append("</urlset>")
    return "\n".join(lines) + "\n"


def build_robots(cfg: dict) -> str:
    return f"User-agent: *\nAllow: /\n\nSitemap: {absolute(cfg, '/sitemap.xml')}\n"


def build_code_css() -> str:
    """Syntax-highlighting CSS: a light theme, plus a dark one for the dark scheme."""
    light = HtmlFormatter(style=CODE_STYLE_LIGHT).get_style_defs(".highlight")
    dark_pinned = HtmlFormatter(style=CODE_STYLE_DARK).get_style_defs(
        ':root[data-theme="dark"] .highlight'
    )
    dark_auto = HtmlFormatter(style=CODE_STYLE_DARK).get_style_defs(
        ':root:not([data-theme="light"]) .highlight'
    )

    def without_background(css: str) -> str:
        # The block background comes from style.css, so it follows the page theme.
        return re.sub(r"^[^\n{]*\.highlight\s*\{\s*background:[^}]*\}\n?", "", css, flags=re.M)

    parts = [
        "/* Generated by build.py (Pygments) - do not edit. */",
        without_background(light),
        "@media (prefers-color-scheme: dark) {",
        without_background(dark_auto),
        "}",
        without_background(dark_pinned),
    ]
    return "\n".join(parts) + "\n"


def render_site(notes: list[Note], cfg: dict, out_dir: Path) -> None:
    env = Environment(
        loader=FileSystemLoader(ROOT / "templates"),
        autoescape=select_autoescape(["html"]),
        undefined=StrictUndefined,  # a typo in a template fails the build
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.policies["json.dumps_kwargs"] = {"ensure_ascii": False, "sort_keys": False}
    note_template = env.get_template("note.html")
    home_template = env.get_template("home.html")
    not_found_template = env.get_template("404.html")
    category_titles = {c["slug"]: c["title"] for c in cfg["categories"]}

    # One home-page section per category that has notes (site.yaml order),
    # newest note first. A category without notes is not shown anywhere.
    sections = []
    for category in cfg["categories"]:
        items = [n for n in notes if n.category == category["slug"]]
        if items:
            items.sort(key=lambda n: (-n.reviewed.toordinal(), n.title))
            sections.append({**category, "notes": items})

    context = {
        "site": cfg["site"],
        "author": cfg["author"],
        "repo": cfg["repo"],
        "nav_categories": sections,
        "year": datetime.date.today().year,
        "same_as": cfg["author"]["same_as"],
    }

    static_dir = ROOT / "static"
    if not static_dir.is_dir():
        raise BuildError(f"{static_dir}: static directory not found")
    shutil.copytree(static_dir, out_dir / "static")
    write_page(out_dir / "static" / "css" / "code.css", build_code_css())

    # Cache busting: a short hash of each file's content goes into its URL, so browsers
    # and CDNs fetch a changed file at once instead of serving an old copy for minutes.
    def asset(path: str) -> str:
        file = out_dir / "static" / path
        if not file.is_file():
            raise BuildError(f"a template uses static/{path}, which does not exist")
        return f"/static/{path}?v={content_hash(file.read_bytes())}"

    env.globals["asset"] = asset

    search_index = build_search_index(notes, category_titles)
    write_page(out_dir / "search-index.json", search_index)
    context["search_index_url"] = f"/search-index.json?v={content_hash(search_index.encode('utf-8'))}"
    write_page(out_dir / "sitemap.xml", build_sitemap(cfg, notes))
    write_page(out_dir / "robots.txt", build_robots(cfg))
    write_page(out_dir / "404.html", not_found_template.render(**context, meta=not_found_meta(cfg)))

    write_page(
        out_dir / "index.html",
        home_template.render(
            **context,
            meta=home_meta(cfg),
            sections=sections,
            note_count=len(notes),
            latest_reviewed=max((n.reviewed for n in notes), default=None),
        ),
    )

    for note in notes:
        page = note_template.render(
            **context,
            meta=note_meta(cfg, note, category_titles[note.category]),
            note=note,
            category_title=category_titles[note.category],
        )
        write_page(out_dir / note.category / note.slug / "index.html", page)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the nok-jo site.")
    parser.add_argument("--content", type=Path, default=ROOT / "content", help="notes folder")
    parser.add_argument("--out", type=Path, default=ROOT / "dist", help="output folder")
    parser.add_argument("--strict", action="store_true", help="treat warnings as errors")
    args = parser.parse_args(argv)

    content_dir = args.content.resolve()
    out_dir = args.out.resolve()
    report = Report()

    try:
        cfg = load_site_config(ROOT / "site.yaml")
        vocabulary = load_tags(ROOT / "tags.yaml")
        notes, read_errors = collect_notes(content_dir, cfg["categories"])
        report.errors.extend(read_errors)
        process_notes(notes, vocabulary, report, same_tab_hosts(cfg))

        if report.notices:
            print(f"{len(report.notices)} notice(s) (they never stop the build):", file=sys.stderr)
            for message in report.notices:
                print(f"  - {message}", file=sys.stderr)
        if report.warnings:
            print(f"{len(report.warnings)} warning(s):", file=sys.stderr)
            for message in report.warnings:
                print(f"  - {message}", file=sys.stderr)
        failed = bool(report.errors) or (args.strict and bool(report.warnings))
        if report.errors:
            print(f"Build failed with {len(report.errors)} error(s):", file=sys.stderr)
            for message in report.errors:
                print(f"  - {message}", file=sys.stderr)
        elif failed:
            print("Build failed: warnings are errors in --strict mode.", file=sys.stderr)
        if failed:
            return 1

        clean_dir(out_dir, protected=[ROOT, content_dir, ROOT / "templates"])
        render_site(notes, cfg, out_dir)
    except BuildError as exc:
        print(f"Build failed: {exc}", file=sys.stderr)
        return 1

    print(f"Built {len(notes)} note(s) -> {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
