#!/usr/bin/env python3
"""Build the nok-jo site: Markdown notes in content/ -> static HTML in dist/.

Usage:
    python build.py                              # content/ -> dist/
    python build.py --content tests/fixtures/content
"""

from __future__ import annotations

import argparse
import datetime
import html
import re
import shutil
import sys
from dataclasses import dataclass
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


class BuildError(Exception):
    """A problem in the input that the author has to fix."""


@dataclass
class Note:
    category: str  # folder name under content/
    slug: str  # file name without .md
    title: str
    tags: list[str]
    reviewed: datetime.date
    tested_with: str
    summary: str  # plain text of the خلاصه section (cut short)
    summary_html: str  # the same, with <code> spans, for the home page card
    body_html: str
    toc: list[dict]  # [{'id': ..., 'name': ...}] for the level-2 headings, or []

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


def extract_summary(path: Path, body_md: str, md: markdown.Markdown) -> tuple[str, str]:
    """The note's '## خلاصه' section as (plain text, HTML) for its home-page card.

    The HTML keeps only <code> spans: they carry the left-to-right isolation that
    stops names like select_for_update() from being mirrored inside Persian text.
    """
    heading = SUMMARY_HEADING_RE.search(body_md)
    if not heading:
        raise BuildError(f"{path}: missing the '## {SUMMARY_HEADING}' section")
    rest = body_md[heading.end():]
    following = NEXT_SECTION_RE.search(rest)
    section = rest[: following.start()] if following else rest
    section = re.sub(r"<!--.*?-->", "", section, flags=re.DOTALL)  # template hints

    md.reset()
    rendered = re.sub(r"</(?:p|li|h[1-6]|blockquote)>|<br\s*/?>", " ", md.convert(section))
    rendered = re.sub(r"<(?!/?code>)[^>]+>", "", rendered)  # drop every tag except <code>
    rendered = re.sub(r"\s+", " ", rendered).strip()
    if not re.sub(r"</?code>", "", rendered).strip():
        raise BuildError(f"{path}: the '## {SUMMARY_HEADING}' section is empty")

    summary_html = shorten_html(rendered, SUMMARY_MAX_CHARS)
    summary = html.unescape(re.sub(r"</?code>", "", summary_html))
    return summary, summary_html


def parse_note(path: Path, category: str, md: markdown.Markdown) -> Note:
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

    summary, summary_html = extract_summary(path, match.group(2), md)
    md.reset()
    body_html = md.convert(match.group(2))
    sections = [{"id": t["id"], "name": t["name"]} for t in md.toc_tokens if t["level"] == 2]
    return Note(
        category=category,
        slug=path.stem,
        title=title.strip(),
        tags=[t.strip() for t in tags],
        reviewed=reviewed,
        tested_with=tested_with.strip(),
        summary=summary,
        summary_html=summary_html,
        body_html=body_html,
        toc=sections if len(sections) >= TOC_MIN_SECTIONS else [],
    )


def collect_notes(content_dir: Path, categories: list[dict]) -> tuple[list[Note], list[str]]:
    """Read every note. Returns (notes, errors); errors are reported all at once."""
    if not content_dir.is_dir():
        return [], [f"{content_dir}: content directory not found"]

    known = {c["slug"] for c in categories}
    md = make_markdown()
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
                    notes.append(parse_note(path, entry.name, md))
                except BuildError as exc:
                    errors.append(str(exc))

    return notes, errors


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


def write_page(path: Path, html: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(html)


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
    note_template = env.get_template("note.html")
    home_template = env.get_template("home.html")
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
    }

    static_dir = ROOT / "static"
    if not static_dir.is_dir():
        raise BuildError(f"{static_dir}: static directory not found")
    shutil.copytree(static_dir, out_dir / "static")
    write_page(out_dir / "static" / "css" / "code.css", build_code_css())

    write_page(
        out_dir / "index.html",
        home_template.render(
            **context,
            sections=sections,
            note_count=len(notes),
            latest_reviewed=max((n.reviewed for n in notes), default=None),
        ),
    )

    for note in notes:
        page = note_template.render(
            **context,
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
    args = parser.parse_args(argv)

    content_dir = args.content.resolve()
    out_dir = args.out.resolve()

    try:
        cfg = load_site_config(ROOT / "site.yaml")
        notes, errors = collect_notes(content_dir, cfg["categories"])
        if errors:
            print(f"Build failed with {len(errors)} error(s):", file=sys.stderr)
            for message in errors:
                print(f"  - {message}", file=sys.stderr)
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
