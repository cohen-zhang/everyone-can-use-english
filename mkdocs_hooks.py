"""MkDocs hooks: Obsidian-style wikilinks + vault-root paths → normal Markdown (docs_dir = learning-notes/)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath

try:
    import yaml
except ImportError:  # pragma: no cover - optional at hook import time
    yaml = None

# Allow \| inside table cells; path may include #fragment before |title.
WIKI_LINK = re.compile(
    r"(?<!!)\[\[((?:[^\]\\]|\\.)+?)(?:\\?\|((?:[^\]\\]|\\.)+?))?\]\]"
)
MD_LEARNING_NOTES = re.compile(r"\]\(([^)]*learning-notes/[^)]+)\)")
MD_TRANSCRIPT_LINK = re.compile(r"\]\(([^)]*/transcript/[^)]+\.(?:txt|ya?ml))\)")
SOURCE_EXTS = (".txt", ".yaml", ".yml")

_stem_to_paths: dict[str, list[str]] | None = None
_repo_root: Path | None = None
_docs_dir: Path | None = None
# (season, episode) → {theme, slug, ...}
_episode_titles: dict[tuple[int, int], dict[str, str]] | None = None
_recent_additions_markdown: str | None = None

EPISODE_NUM = re.compile(r"s(\d+)e(\d+)", re.IGNORECASE)
SCENE_INDEX_THEME = re.compile(
    r"##\s*场景分段索引（S\d+E\d+\s*·\s*(.+?)）\s*$", re.MULTILINE
)


def _season_ep_from_name(name: str) -> tuple[int, int] | None:
    match = EPISODE_NUM.search(name)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _load_episode_titles(docs_dir: Path) -> dict[tuple[int, int], dict[str, str]]:
    """Load every ``modern-family/sXX/episode-titles.yaml`` keyed by (season, episode)."""
    out: dict[tuple[int, int], dict[str, str]] = {}
    if yaml is None:
        return out
    root = docs_dir / "tv-series/modern-family"
    if not root.is_dir():
        return out
    for path in sorted(root.glob("s*/episode-titles.yaml")):
        season_m = re.search(r"s(\d+)$", path.parent.name, re.I)
        if not season_m:
            continue
        season = int(season_m.group(1))
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for ep, meta in (data.get("episodes") or {}).items():
            out[(season, int(ep))] = meta if isinstance(meta, dict) else {}
    return out


def _episode_theme(
    season: int | None,
    ep: int | None,
    titles: dict[tuple[int, int], dict[str, str]],
) -> str:
    if not season or not ep:
        return ""
    return str((titles.get((season, ep)) or {}).get("theme") or "").strip()


def _theme_from_transcript_txt(txt_path: Path) -> str:
    match = SCENE_INDEX_THEME.search(txt_path.read_text(encoding="utf-8", errors="replace"))
    return match.group(1).strip() if match else ""


def _page_title_for_episode(
    season: int,
    ep: int,
    kind: str,
    titles: dict[tuple[int, int], dict[str, str]],
) -> str | None:
    theme = _episode_theme(season, ep, titles)
    if not theme:
        return None
    prefix = {
        "transcript": "【字幕】",
        "daily-lines": "【场景句】",
        "key-dad": "【亲子对话】",
        "transcript-hand": "【精编场景句】",
    }.get(kind)
    if not prefix:
        return None
    return f"{prefix}S{season:02d}E{ep:02d} · {theme}"


def _kind_from_path(src_path: str) -> tuple[int | None, int | None, str | None]:
    src = src_path.replace("\\", "/")
    if "tv-series/modern-family/s" not in src:
        return None, None, None
    se = _season_ep_from_name(src)
    if not se:
        return None, None, None
    season, ep = se
    name = Path(src).name
    if "/transcript/" in src and name.endswith("-transcript.md"):
        return season, ep, "transcript"
    if "/transcript/" in src and "daily-lines" in name:
        return season, ep, "transcript-hand"
    if "/notes/" in src and name.endswith("-daily-lines.md"):
        return season, ep, "daily-lines"
    if "key-to-being-a-great-dad" in name:
        return season, ep, "key-dad"
    return season, ep, None


def _default_link_title(raw: str) -> str:
    se = _season_ep_from_name(raw)
    titles = _episode_titles or {}
    if se and titles:
        season, ep = se
        if "-transcript" in raw or raw.endswith(".txt"):
            theme = _episode_theme(season, ep, titles)
            if theme:
                return f"【字幕】S{season:02d}E{ep:02d} · {theme}"
        if "-daily-lines" in raw:
            theme = _episode_theme(season, ep, titles)
            if theme:
                return f"【场景句】S{season:02d}E{ep:02d} · {theme}"
    return PurePosixPath(raw.replace("\\", "/")).name


def _fence_code(content: str, lang: str = "text") -> str:
    """Wrap content in a fenced code block (longer fence if body contains ```)."""
    fence = "```"
    while f"{fence}{lang}" in content or content.rstrip().endswith(fence):
        fence += "`"
    return f"{fence}{lang}\n{content}\n{fence}\n"


def _episode_label_from_name(name: str) -> str:
    match = re.search(r"s(\d+)e(\d+)", name, re.IGNORECASE)
    if match:
        return f"S{match.group(1)}E{match.group(2)}"
    return Path(name).stem


def _write_if_changed(path: Path, text: str) -> None:
    # mkdocs serve watches docs_dir; rewriting identical files triggers an endless rebuild loop.
    if path.is_file() and path.read_text(encoding="utf-8", errors="replace") == text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _generate_transcript_md_pages(
    docs_dir: Path, titles: dict[tuple[int, int], dict[str, str]]
) -> None:
    """Build companion ``.md`` pages for ``transcript/`` ``.txt`` and ``.yaml`` sources."""
    for transcript_dir in docs_dir.rglob("transcript"):
        if not transcript_dir.is_dir():
            continue
        expected: set[Path] = set()

        for txt_path in sorted(transcript_dir.glob("*-transcript.txt")):
            body = txt_path.read_text(encoding="utf-8", errors="replace")
            label = _episode_label_from_name(txt_path.name)
            se = _season_ep_from_name(txt_path.name)
            theme = ""
            if se:
                theme = _episode_theme(se[0], se[1], titles)
            theme = theme or _theme_from_transcript_txt(txt_path)
            if theme:
                page_title = f"【字幕】{label} · {theme}"
            else:
                page_title = f"【字幕】{label}"
            md_path = txt_path.with_suffix(".md")
            expected.add(md_path)
            _write_if_changed(
                md_path,
                f"---\ntitle: {page_title}\n---\n\n"
                f"# {page_title}\n\n"
                f"**导航：** [字幕目录](README.md)\n\n"
                f"原文（`{txt_path.name}`）：\n\n"
                f"{_fence_code(body)}",
            )

        for yaml_path in sorted(transcript_dir.glob("*-scenes.yaml")):
            body = yaml_path.read_text(encoding="utf-8", errors="replace")
            md_path = yaml_path.with_suffix(".md")
            expected.add(md_path)
            _write_if_changed(
                md_path,
                f"# {_episode_label_from_name(yaml_path.name)} 场景分段配置\n\n"
                f"**导航：** [字幕目录](README.md)\n\n"
                f"源文件（`{yaml_path.name}`）：\n\n"
                f"{_fence_code(body, 'yaml')}",
            )

        for pattern in ("*-transcript.md", "*-scenes.md"):
            for path in transcript_dir.glob(pattern):
                if path not in expected:
                    path.unlink()


SPEECH_DIR_NAME = "每日语音文本"
_H1_RE = re.compile(r"^#\s+(.+)$", re.M)


def _sync_daily_speech_docs(repo_root: Path, docs_dir: Path) -> None:
    """Mirror repo-root speech texts into docs_dir so they get a top nav tab."""
    src = repo_root / SPEECH_DIR_NAME
    dest = docs_dir / SPEECH_DIR_NAME
    if dest.is_symlink() or dest.is_file():
        dest.unlink()
    if not src.is_dir():
        if dest.exists():
            shutil.rmtree(dest)
        return

    expected: dict[Path, str] = {}
    for path in src.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in {".md", ".txt"}:
            continue
        expected[dest / path.relative_to(src)] = path.read_text(
            encoding="utf-8", errors="replace"
        )
    expected.update(_speech_section_indexes(src, dest, repo_root))

    for target, text in expected.items():
        _write_if_changed(target, text)
    if dest.is_dir():
        for path in sorted(dest.rglob("*"), reverse=True):
            if path.is_file() and path not in expected:
                path.unlink()
            elif path.is_dir() and not any(path.iterdir()):
                path.rmdir()


def _speech_section_indexes(src: Path, dest: Path, repo_root: Path) -> dict[Path, str]:
    """README hubs for mirrored speech folders that lack one in the TTS source tree."""
    def has_text(folder: Path) -> bool:
        return any(
            p.is_file() and p.suffix.lower() in {".md", ".txt"} for p in folder.rglob("*")
        )

    out: dict[Path, str] = {}
    for src_dir in sorted(p for p in src.rglob("*") if p.is_dir() and has_text(p)):
        if (src_dir / "README.md").exists():
            continue
        child_dirs = sorted(p for p in src_dir.iterdir() if p.is_dir() and has_text(p))
        pages = sorted(
            p for p in src_dir.glob("*.md") if p.name.lower() != "readme.md"
        )
        if not child_dirs and not pages:
            continue
        title = _NAV_FOLDER_DISPLAY.get(src_dir.name, src_dir.name)
        lines = [f"# {title}\n", "\n"]
        for child in child_dirs:
            label = _NAV_FOLDER_DISPLAY.get(child.name, child.name)
            lines.append(f"- [{label}]({child.name}/README.md)\n")
        for page in pages:
            rel = f"{SPEECH_DIR_NAME}/{page.relative_to(src).as_posix()}"
            label = _speech_display_title(rel, repo_root) or page.stem
            lines.append(f"- [{label}]({page.name})\n")
        out[dest / src_dir.relative_to(src) / "README.md"] = "".join(lines)
    return out


def _shorten_h1(h1: str) -> str:
    h1 = re.sub(r"\*\*(.+?)\*\*", r"\1", h1)
    h1 = re.sub(r"\s*`[^`]+`\s*$", "", h1).strip()
    h1 = re.split(r"\s*—\s*", h1, maxsplit=1)[0].strip()
    return h1


def _speech_display_title(src_path: str, repo_root: Path | None = None) -> str | None:
    posix = src_path.replace("\\", "/")
    if not posix.startswith(f"{SPEECH_DIR_NAME}/"):
        return None
    if Path(posix).name.lower() in {"readme.md", "index.md"}:
        return None
    root = repo_root or _repo_root
    if root is None:
        return None
    rel = posix[len(SPEECH_DIR_NAME) + 1 :]
    note = root / "learning-notes" / rel
    if note.is_file():
        text = note.read_text(encoding="utf-8")
        match = _H1_RE.search(text)
        if match:
            return _shorten_h1(match.group(1))
    stem = Path(rel).stem
    return stem.replace("-", " ")


_FRONTMATTER_TITLE_RE = re.compile(
    r"\A---\s*\n.*?^title:\s*[\"']?(.+?)[\"']?\s*$.*?^---\s*$",
    re.MULTILINE | re.DOTALL,
)
_RECENT_EXCLUDED_NAMES = {"README.md", "index.md", "reading-growth-map.md"}
# Stems that stay off the home-page "最近添加" cards (adult / private notes).
_RECENT_EXCLUDED_STEMS = {"adult-intimacy-oral"}
_RECENT_CATEGORY_LABELS = {
    "tv-series": "美剧与影视",
    "english-song": "英文歌曲",
    "parenting-english": "亲子英语",
    "personal-english-book": "个人材料书",
    "pronunciation": "发音",
    "grammar-lab": "语法",
}


def _document_title(path: Path) -> str:
    text = path.read_text(encoding="utf-8", errors="replace")
    frontmatter = _FRONTMATTER_TITLE_RE.search(text)
    if frontmatter:
        return frontmatter.group(1).strip()
    h1 = _H1_RE.search(text)
    if h1:
        return re.sub(r"\s*\{[^}]+\}\s*$", "", h1.group(1)).strip()
    return path.stem.replace("-", " ")


def _recent_markdown_files(repo_root: Path, docs_dir: Path, limit: int = 6):
    """Return newest committed Markdown additions as (date, docs path, title)."""
    try:
        output = subprocess.run(
            [
                "git",
                "log",
                "--diff-filter=A",
                "--format=@@%aI",
                "--name-only",
                "--",
                "learning-notes",
            ],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return []

    current_date = ""
    seen: set[str] = set()
    recent: list[tuple[str, str, str]] = []
    for raw in output.splitlines():
        line = raw.strip()
        if line.startswith("@@"):
            current_date = line[2:12]
            continue
        if not line.endswith(".md") or line in seen:
            continue
        seen.add(line)
        prefix = "learning-notes/"
        if not line.startswith(prefix):
            continue
        rel = line[len(prefix) :]
        path = docs_dir / rel
        parts = PurePosixPath(rel).parts
        if (
            not path.is_file()
            or path.name in _RECENT_EXCLUDED_NAMES
            or path.stem in _RECENT_EXCLUDED_STEMS
            or "transcript" in parts
            or rel.startswith(f"{SPEECH_DIR_NAME}/")
        ):
            continue
        recent.append((current_date, rel, _document_title(path)))
        if len(recent) >= limit:
            break
    return recent


def _build_recent_additions(repo_root: Path, docs_dir: Path) -> str:
    recent = _recent_markdown_files(repo_root, docs_dir)
    if not recent:
        return (
            '<div class="recent-empty">新文稿提交后，会自动出现在这里。</div>'
        )
    cards = ['<div class="grid cards recent-additions" markdown>\n']
    for date, rel, title in recent:
        category = _RECENT_CATEGORY_LABELS.get(
            PurePosixPath(rel).parts[0], PurePosixPath(rel).parts[0]
        )
        cards.extend(
            [
                "\n-   :material-file-document-outline:{ .lg .middle } "
                f"**[{title}]({rel})**\n",
                "\n    ---\n",
                f"\n    <span class=\"recent-meta\">{date} · {category}</span>\n",
            ]
        )
    cards.append("\n</div>")
    return "".join(cards)


def _personal_reading_payload(docs_dir: Path) -> str | None:
    """Load personal-reading-data.yml as a JSON string, or None if unavailable."""
    if yaml is None:
        return None
    source = docs_dir / "personal-reading-data.yml"
    if not source.is_file():
        return None
    data = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
    return json.dumps(
        data,
        ensure_ascii=False,
        indent=2,
        default=lambda value: value.isoformat(),
    )


def _write_personal_reading_json(
    docs_dir: Path, site_dir: Path | None = None, payload: str | None = None
) -> None:
    """Publish Agent-maintained reading YAML as browser-friendly JSON."""
    payload = payload if payload is not None else _personal_reading_payload(docs_dir)
    if payload is None:
        return
    targets = [docs_dir / "assets/data/personal-reading.json"]
    if site_dir is not None:
        targets.append(Path(site_dir) / "assets/data/personal-reading.json")
    for target in targets:
        _write_if_changed(target, payload + "\n")


_EMBEDDED_DATA_RE = re.compile(
    r"(const EMBEDDED_DATA = )\{.*?\n\};",
    re.DOTALL,
)


def _sync_personal_reading_html(docs_dir: Path, payload: str | None = None) -> None:
    """Keep the offline embed in personal-reading.html aligned with YAML."""
    payload = payload if payload is not None else _personal_reading_payload(docs_dir)
    if payload is None:
        return
    html_path = docs_dir / "personal-reading.html"
    if not html_path.is_file():
        return
    text = html_path.read_text(encoding="utf-8")
    replacement = r"\1" + payload + ";"
    updated, count = _EMBEDDED_DATA_RE.subn(replacement, text, count=1)
    if count and updated != text:
        html_path.write_text(updated, encoding="utf-8")


def _publish_personal_reading(docs_dir: Path, site_dir: Path | None = None) -> None:
    payload = _personal_reading_payload(docs_dir)
    if payload is None:
        return
    _sync_personal_reading_html(docs_dir, payload)
    _write_personal_reading_json(docs_dir, site_dir, payload)


def _build_animal_puzzle(repo_root: Path) -> None:
    """Keep animal game JSON and its offline HTML embed aligned with the vocab."""
    script = repo_root / "scripts/build_animal_puzzle_data.py"
    if not script.is_file():
        return
    subprocess.run(
        [sys.executable, str(script)],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )


def on_config(config, **kwargs):
    global _stem_to_paths, _repo_root, _docs_dir, _episode_titles
    global _recent_additions_markdown
    _stem_to_paths = None
    _repo_root = Path(config.config_file_path).resolve().parent
    _docs_dir = Path(config.docs_dir)
    if not _docs_dir.is_absolute():
        _docs_dir = _repo_root / _docs_dir
    _sync_daily_speech_docs(_repo_root, _docs_dir)
    _episode_titles = _load_episode_titles(_docs_dir)
    _generate_transcript_md_pages(_docs_dir, _episode_titles)
    _recent_additions_markdown = _build_recent_additions(_repo_root, _docs_dir)
    _publish_personal_reading(_docs_dir)
    _build_animal_puzzle(_repo_root)
    return config


def on_post_build(config, **kwargs):
    docs_dir = Path(config.docs_dir)
    if not docs_dir.is_absolute():
        docs_dir = Path(config.config_file_path).resolve().parent / docs_dir
    _publish_personal_reading(docs_dir, Path(config.site_dir))


def on_pre_page(page, config=None, **kwargs):
    season, ep, kind = _kind_from_path(page.file.src_path)
    if season and ep and kind and _episode_titles:
        title = _page_title_for_episode(season, ep, kind, _episode_titles)
        if title:
            page.title = title
    speech_title = _speech_display_title(page.file.src_path)
    if speech_title:
        page.title = speech_title
    return page


def on_page_context(context, page, config, **kwargs):
    src = (
        getattr(page.file, "src_uri", None) or page.file.src_path or ""
    ).replace("\\", "/")
    if src.startswith(f"{SPEECH_DIR_NAME}/"):
        repo = str(config.get("repo_url") or "").rstrip("/")
        if repo:
            page.edit_url = f"{repo}/edit/master/{src}"
    return context


def _index(files) -> dict[str, list[str]]:
    global _stem_to_paths
    if _stem_to_paths is not None:
        return _stem_to_paths
    by_stem: dict[str, list[str]] = {}
    for f in files.documentation_pages():
        p = f.src_path.replace("\\", "/")
        if not p.endswith(".md"):
            continue
        stem = p[:-3]
        key = stem.split("/")[-1]
        by_stem.setdefault(key, []).append(stem)
    _stem_to_paths = by_stem
    return _stem_to_paths


def _strip_docs_prefix(slug: str) -> str:
    s = slug.strip()
    if s.startswith("learning-notes/"):
        s = s[len("learning-notes/") :]
    return s.strip()


def _source_to_md_slug(slug: str) -> str:
    """Map ``transcript/`` ``.txt`` / ``.yaml`` slugs to generated ``.md`` stems."""
    s = slug
    for ext in SOURCE_EXTS:
        if s.endswith(ext):
            return str(PurePosixPath(s).with_suffix(".md"))[:-3]
    return s


def _resolve_target_stem(slug: str, files, page) -> str | None:
    """Return path stem relative to docs_dir (no .md), or None."""
    s = _strip_docs_prefix(slug)
    if not s:
        return None
    s = _source_to_md_slug(s)
    if s.endswith(".md"):
        s = s[:-3]
    if "/" in s:
        if any(f.src_path.replace("\\", "/") == s + ".md" for f in files.documentation_pages()):
            return s
        return None
    matches = _index(files).get(s, [])
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        cur_dir = PurePosixPath(page.file.src_path.replace("\\", "/")).parent.as_posix()
        for st in matches:
            if PurePosixPath(st).parent.as_posix() == cur_dir:
                return st
    return None


def _rel_url(from_src: str, to_md_src: str) -> str:
    fd = os.path.dirname(from_src.replace("\\", "/")) or "."
    tt = to_md_src.replace("\\", "/")
    rel = os.path.relpath(tt, fd)
    return rel.replace("\\", "/")


def _resolve_docs_md_path(page_src: str, link: str) -> str | None:
    """Resolve a Markdown link target to a docs-relative ``.md`` path."""
    page_dir = PurePosixPath(page_src.replace("\\", "/")).parent
    target = PurePosixPath(link.replace("\\", "/"))
    if not target.is_absolute() and "://" not in link:
        target = page_dir / target
    normalized = PurePosixPath(
        os.path.normpath(target.as_posix()).replace("\\", "/")
    )
    if normalized.suffix != ".md":
        normalized = normalized.with_suffix(".md")
    return normalized.as_posix()


def _wiki_replacer(markdown: str, page, files):
    cur = page.file.src_path.replace("\\", "/")

    def repl(m: re.Match) -> str:
        raw = m.group(1).strip()
        title = (m.group(2) or "").strip() or _default_link_title(raw)
        frag = ""
        if "#" in raw:
            raw, _, frag_part = raw.partition("#")
            raw = raw.strip()
            frag = "#" + frag_part.strip()
        if raw.startswith("!"):
            return m.group(0)
        stem = _resolve_target_stem(raw, files, page)
        if not stem:
            return m.group(0)
        target_md = stem + ".md"
        if not any(f.src_path.replace("\\", "/") == target_md for f in files.documentation_pages()):
            return m.group(0)
        return f"[{title}]({_rel_url(cur, target_md)}{frag})"

    return WIKI_LINK.sub(repl, markdown)


def _md_learning_notes_replacer(markdown: str, page, files):
    cur = page.file.src_path.replace("\\", "/")

    def repl(m: re.Match) -> str:
        inner = m.group(1)
        frag = ""
        if "#" in inner:
            path_part, _, rest = inner.partition("#")
            frag = "#" + rest
            inner = path_part
        i = inner.find("learning-notes/")
        if i < 0:
            return m.group(0)
        tail = inner[i + len("learning-notes/") :].lstrip("/")
        if tail.endswith(SOURCE_EXTS):
            tail = str(PurePosixPath(tail).with_suffix(".md"))
        elif not tail.endswith(".md"):
            tail = tail + ".md"
        if not any(f.src_path.replace("\\", "/") == tail for f in files.documentation_pages()):
            return m.group(0)
        return f"]({_rel_url(cur, tail)}{frag})"

    return MD_LEARNING_NOTES.sub(repl, markdown)


def _md_transcript_link_replacer(markdown: str, page, files):
    cur = page.file.src_path.replace("\\", "/")

    def repl(m: re.Match) -> str:
        inner = m.group(1)
        frag = ""
        if "#" in inner:
            path_part, _, rest = inner.partition("#")
            frag = "#" + rest
            inner = path_part
        if not inner.endswith(SOURCE_EXTS):
            return m.group(0)
        md_rel = _resolve_docs_md_path(cur, inner)
        if not md_rel or not any(
            f.src_path.replace("\\", "/") == md_rel for f in files.documentation_pages()
        ):
            return m.group(0)
        return f"]({_rel_url(cur, md_rel)}{frag})"

    return MD_TRANSCRIPT_LINK.sub(repl, markdown)


def _prepend_speech_heading(markdown: str, page) -> str:
    src = getattr(getattr(page, "file", None), "src_path", "") or ""
    title = _speech_display_title(src)
    if not title:
        return markdown
    body = markdown.lstrip("\n")
    if body.startswith("#"):
        return markdown
    return f"# {title}\n\n{body}"


def on_page_markdown(markdown, page, files, **kwargs):
    if files is None:
        return markdown
    out = _prepend_speech_heading(markdown, page)
    if (page.file.src_path or "").replace("\\", "/") == "index.md":
        out = out.replace(
            "<!-- RECENT_ADDITIONS -->",
            _recent_additions_markdown or "",
        )
    out = _wiki_replacer(out, page, files)
    out = _md_learning_notes_replacer(out, page, files)
    out = _md_transcript_link_replacer(out, page, files)
    out = _hard_break_song_lyrics(out, page)
    return out


def _hard_break_song_lyrics(markdown: str, page) -> str:
    """Preserve per-line breaks in english-song lyric blocks on GitHub Pages.

    CommonMark collapses single newlines inside a paragraph; song notes store
    one lyric line per newline. Append Markdown hard-break spaces so MkDocs
    renders each line separately.
    """
    src = getattr(getattr(page, "file", None), "src_path", "") or ""
    src = src.replace("\\", "/")
    if not src.startswith("english-song/"):
        return markdown

    lines = markdown.splitlines(keepends=True)
    out: list[str] = []
    in_lyrics = False

    for line in lines:
        raw = line[:-1] if line.endswith("\n") else line
        newline = "\n" if line.endswith("\n") else ""
        stripped = raw.strip()

        if re.match(r"^##\s+", stripped):
            in_lyrics = bool(re.match(r"^##\s+歌词", stripped))
            out.append(line)
            continue

        if not in_lyrics:
            out.append(line)
            continue

        # Keep structure lines unchanged.
        if (
            not stripped
            or stripped.startswith("#")
            or stripped.startswith(">")
            or stripped.startswith("|")
            or stripped.startswith("```")
            or stripped == "---"
            or stripped.startswith("![")
        ):
            out.append(line)
            continue

        # Already a hard break, or HTML break.
        if raw.rstrip("\r").endswith("  ") or raw.rstrip().endswith("<br>"):
            out.append(line)
            continue

        out.append(raw.rstrip() + "  " + newline)

    return "".join(out)


def _is_section_index_page(node) -> bool:
    """True for folder index/README pages (URL is the section folder itself)."""
    file = getattr(node, "file", None)
    if file is not None:
        name = getattr(file, "name", None) or ""
        src = (
            getattr(file, "src_uri", None)
            or getattr(file, "src_path", None)
            or ""
        ).replace("\\", "/")
        base = Path(src).name if src else name
        if base in ("index.md", "README.md") or name in ("index.md", "README.md"):
            return True
    return False


def _dir_parts_for_leaf(node) -> list[str] | None:
    """Directory path parts for a nav leaf (decoded URL segments)."""
    from urllib.parse import unquote

    url = getattr(node, "url", None) or ""
    parts = [unquote(p) for p in url.strip("/").split("/") if p]
    if not parts:
        return None
    # index.md / README.md URLs point at the folder; keep full path.
    if _is_section_index_page(node):
        return parts
    if len(parts) == 1:
        return parts
    return parts[:-1]


def _collect_dir_prefixes(nodes) -> list[list[str]]:
    """Collect directory prefixes from nav leaves (index-aware)."""
    prefixes: list[list[str]] = []
    for node in nodes or []:
        kids = getattr(node, "children", None)
        if kids:
            prefixes.extend(_collect_dir_prefixes(kids))
            continue
        pref = _dir_parts_for_leaf(node)
        if pref:
            prefixes.append(pref)
    return prefixes


def _section_dir_path_from_children(item) -> list[str] | None:
    """Infer shared docs directory path parts from a section's page URLs."""
    prefixes = _collect_dir_prefixes(getattr(item, "children", None) or [])
    if not prefixes:
        url = getattr(item, "url", None) or ""
        from urllib.parse import unquote

        parts = [unquote(p) for p in url.strip("/").split("/") if p]
        return parts if parts else None

    # Prefer the longest shared directory path, but if an index leaf made a
    # shorter prefix (parent folder), use the longest among non-parent-only paths.
    # Example bug without index-aware dirs:
    #   index → [personal-english-book]
    #   page  → [personal-english-book, one-minute-drill]
    #   common → personal-english-book  (wrong section title)
    common = prefixes[0][:]
    for pref in prefixes[1:]:
        i = 0
        while i < len(common) and i < len(pref) and common[i] == pref[i]:
            i += 1
        common = common[:i]
        if not common:
            break
    if not common:
        return None
    return common


def _section_dir_from_children(item) -> str | None:
    """Infer the docs folder name from a section's page URLs."""
    path = _section_dir_path_from_children(item)
    return path[-1] if path else None


_SEASON_FOLDER_LABEL = {
    "s01": "第一季",
    "s02": "第二季",
    "s03": "第三季",
    "s04": "第四季",
    "s05": "第五季",
}


def _nav_title_for_folder(folder: str, dir_path: list[str] | None) -> str:
    """Map folder slug → sidebar title; qualify notes/transcript with season."""
    base = _NAV_FOLDER_DISPLAY.get(folder, folder)
    if folder not in {"notes", "transcript"} or not dir_path:
        return base
    season = None
    for part in reversed(dir_path[:-1]):
        if part in _SEASON_FOLDER_LABEL:
            season = part
            break
    if not season:
        return base
    return f"{_SEASON_FOLDER_LABEL[season]} · {base}"


def _usable_nav_title(title) -> bool:
    return isinstance(title, str) and bool(title.strip()) and title.strip().lower() != "none"


def _title_from_page_source(node) -> str | None:
    """Title for nav when ``mkdocs serve --dirty`` skipped reading the page.

    Unread pages have no Markdown yet, so MkDocs reports the title as None.
    """
    file = getattr(node, "file", None)
    if file is None or _docs_dir is None:
        return None
    src = (
        getattr(file, "src_uri", None) or getattr(file, "src_path", None) or ""
    ).replace("\\", "/")
    if not src:
        return None
    speech = _speech_display_title(src)
    if speech:
        return speech
    path = _docs_dir / src
    if not path.is_file():
        return None
    return _document_title(path)


def _rename_nav_sections(items) -> None:
    for item in items or []:
        children = getattr(item, "children", None)
        if children:
            dir_path = _section_dir_path_from_children(item)
            folder = dir_path[-1] if dir_path else None
            if folder:
                item.title = _nav_title_for_folder(folder, dir_path)
            elif getattr(item, "title", None) in _NAV_SECTION_TITLES:
                item.title = _NAV_SECTION_TITLES[item.title]
            _rename_nav_sections(children)
        else:
            title = getattr(item, "title", None)
            if not _usable_nav_title(title):
                title = _title_from_page_source(item)
            if title in _NAV_SECTION_TITLES:
                title = _NAV_SECTION_TITLES[title]
            if _usable_nav_title(title) and getattr(item, "title", None) != title:
                item.title = title


# Folder slug (from URL) → left-nav display title (Chinese-first).
_NAV_FOLDER_DISPLAY = {
    "tv-series": "美剧与影视",
    "english-song": "英文歌曲",
    SPEECH_DIR_NAME: "每日语音文本",
    "parenting-english": "亲子英语",
    "personal-english-book": "个人材料书",
    "pronunciation": "发音",
    "grammar-lab": "语法",
    "breakup-loss": "分手·思念",
    "love-romance": "恋爱·浪漫",
    "emotions": "情绪",
    "life-attitude": "生活态度",
    "relationships": "关系",
    "celine-kids": "儿歌·亲子",
    "children-song": "日常儿歌",
    "classic-books-with-holes": "洞洞书跟读",
    "daily-life": "日常生活",
    "week-with-celine": "一周综合",
    "communication-patterns": "沟通句式",
    "vocabulary": "词汇",
    "games-and-activities": "游戏与活动",
    "school-life": "校园生活",
    "learning-management": "学习管理",
    "reference-guides": "参考指南",
    "modern-family": "摩登家庭",
    "a-day-in-the-life-of-jeff": "Jeff 的一天",
    "peppa-pig": "小猪佩奇",
    "scripts": "剧本与语料",
    "characters": "人物",
    "s01": "第一季",
    "s02": "第二季",
    "notes": "场景句",
    "transcript": "英中字幕",
    "one-minute-drill": "1分钟练习",
    "daily": "每日播客",
    "DailyEnglishTalk": "Daily English Talk",
    "study": "学习",
    "life": "生活",
    "work": "工作",
    "investing": "投资",
    "mind-body-brain-health": "身心脑健康",
    "vocab-story": "词汇故事",
    "analysis-sentence": "句子分析",
    "50-first-dates": "初恋50次",
    "finding-nemo": "海底总动员",
    "forrest-gump": "阿甘正传",
    "kung-fu-panda": "功夫熊猫",
    "spider-man-into-the-spider-verse": "蜘蛛侠：平行宇宙",
    "the-matrix": "黑客帝国",
    "the-pursuit-of-happyness": "当幸福来敲门",
    "the-shawshank-redemption": "肖申克的救赎",
    "the-truman-show": "楚门的世界",
    "the-wolf-of-wall-street": "华尔街之狼",
    "wall-e": "机器人总动员",
    "zootopia": "疯狂动物城",
}

# Fallback: Material Title Case → Chinese (when folder slug cannot be inferred).
_NAV_SECTION_TITLES = {
    "English song": "英文歌曲",
    "Breakup loss": "分手·思念",
    "Love romance": "恋爱·浪漫",
    "Emotions": "情绪",
    "Life attitude": "生活态度",
    "Relationships": "关系",
    "Celine kids": "儿歌·亲子",
    "Children song": "日常儿歌",
    "Classic books with holes": "洞洞书跟读",
    "Parenting english": "亲子英语",
    "Personal english book": "个人材料书",
    "Grammar lab": "语法",
    "Tv series": "美剧与影视",
    "Communication patterns": "沟通句式",
    "Daily life": "日常生活",
    "Games and activities": "游戏与活动",
    "Learning management": "学习管理",
    "Reference guides": "参考指南",
    "School life": "校园生活",
    "Mind body brain health": "身心脑健康",
    "Vocab story": "词汇故事",
    "A day in the life of jeff": "Jeff 的一天",
    "Modern family": "摩登家庭",
    "Peppa pig": "小猪佩奇",
    "Pronunciation": "发音",
    "Vocabulary": "词汇",
    "Investing": "投资",
    "Life": "生活",
    "Study": "学习",
    "Work": "工作",
    "One minute drill": "1分钟练习",
    "Analysis sentence": "句子分析",
    "World cinema quick notes": "World cinema",
}


# Visible order under 美剧与影视. Everything else keeps MkDocs' own order.
_TV_SERIES_FRONT = (
    "peppa-pig",
    "modern-family",
    "a-day-in-the-life-of-jeff",
)


def _nav_child_folder(item) -> str | None:
    """Folder slug for a nav section, or None for a loose page."""
    if not getattr(item, "children", None):
        return None
    path = _section_dir_path_from_children(item)
    return path[-1] if path else None


def _reorder_section_children(children, front_slugs: tuple[str, ...]) -> None:
    """Keep the section index first, then the named folders, then the rest."""
    indexes = []
    front = {slug: [] for slug in front_slugs}
    rest = []
    for child in list(children):
        if not getattr(child, "children", None) and (
            getattr(child, "is_index", False) or _is_section_index_page(child)
        ):
            indexes.append(child)
            continue
        slug = _nav_child_folder(child)
        if slug in front:
            front[slug].append(child)
        else:
            rest.append(child)
    ordered = indexes
    for slug in front_slugs:
        ordered.extend(front[slug])
    ordered.extend(rest)
    children[:] = ordered


def _reorder_tv_series_nav(items) -> None:
    for item in items or []:
        children = getattr(item, "children", None)
        if not children:
            continue
        if _section_dir_path_from_children(item) == ["tv-series"]:
            _reorder_section_children(children, _TV_SERIES_FRONT)
        _reorder_tv_series_nav(children)


def on_nav(nav, config, files, **kwargs):
    items = getattr(nav, "items", None) or nav
    _reorder_tv_series_nav(items)
    _rename_nav_sections(items)
    return nav
