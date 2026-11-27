from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote, urlencode

EXCLUDED_DIRS = {".obsidian", ".trash", ".git", "Templates", "模板"}
DESKTOP_ALLOWED_EXTS = {".pdf", ".docx", ".pptx", ".key", ".pages", ".txt"}
DESKTOP_FORBIDDEN_EXTS = {".app", ".command", ".sh", ".workflow"}
TODO_RE = re.compile(r"^\s*[-*]\s+\[ \]\s+(.+?)\s*$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
HOOK_TIME_RE = re.compile(r"^##\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})")


class SandboxError(ValueError):
    """Raised when a path escapes the vault or uses symlinks."""


@dataclass
class NoteMeta:
    rel_path: str
    mtime: float


@dataclass
class TodoItem:
    rel_path: str
    line_no: int
    heading: Optional[str]
    text: str
    mtime: float
    pinned: bool = False


@dataclass
class HookRecord:
    rel_path: str
    created_at: Optional[datetime]
    title: str
    stopped_at: str
    next_step: str
    entry: str


def _ensure_no_symlinks(root: Path, target: Path) -> None:
    """Reject symlinks at every path component under root."""
    if root.is_symlink():
        raise SandboxError("Vault root cannot be a symlink")
    rel = target.relative_to(root)
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise SandboxError(f"Symlink rejected: {cur}")


def safe_resolve(vault: Path, rel_path: str) -> Path:
    """Resolve a relative path strictly inside vault without symlinks."""
    if not rel_path or rel_path.startswith("/") or rel_path.startswith("~"):
        raise SandboxError(f"Absolute path rejected: {rel_path}")
    vault_real = vault.resolve()
    candidate = vault / rel_path
    norm_candidate = Path(os.path.normpath(str(candidate)))
    try:
        norm_candidate.relative_to(Path(os.path.normpath(str(vault))))
    except ValueError as exc:
        raise SandboxError(f"Path escapes vault: {rel_path}") from exc
    _ensure_no_symlinks(vault, norm_candidate)
    resolved = norm_candidate.resolve()
    try:
        resolved.relative_to(vault_real)
    except ValueError as exc:
        raise SandboxError(f"Resolved path escapes vault: {rel_path}") from exc
    return resolved


def _is_icloud_placeholder(path: Path) -> bool:
    name = path.name
    return name.endswith(".icloud") or (name.startswith(".") and ".icloud" in name)


def _iter_vault_markdown(
    vault: Path,
    exclude_agent: bool = True,
    exclude_hooks_only: bool = False,
) -> List[NoteMeta]:
    if not vault.exists():
        return []
    results: List[NoteMeta] = []
    for dirpath, dirnames, filenames in os.walk(vault, followlinks=False):
        cur_dir = Path(dirpath)
        rel_dir = cur_dir.relative_to(vault)
        kept_dirs: List[str] = []
        for d in dirnames:
            sub = cur_dir / d
            if sub.is_symlink() or d.startswith(".") or d in EXCLUDED_DIRS:
                continue
            if exclude_agent and rel_dir == Path(".") and d == "Agent":
                continue
            if exclude_hooks_only and rel_dir == Path("Agent") and d == "Hooks":
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in filenames:
            fpath = cur_dir / fname
            if _is_icloud_placeholder(fpath) or fpath.is_symlink():
                continue
            if not fname.endswith(".md") or fname.startswith("."):
                continue
            try:
                st = fpath.stat()
            except OSError:
                continue
            rel = str(fpath.relative_to(vault))
            results.append(NoteMeta(rel_path=rel, mtime=st.st_mtime))
    results.sort(key=lambda item: item.mtime, reverse=True)
    return results


def list_recent(vault: Path, hours: int = 48, limit: int = 10) -> List[NoteMeta]:
    cutoff = time.time() - hours * 3600
    notes = _iter_vault_markdown(vault, exclude_agent=True)
    recent = [n for n in notes if n.mtime >= cutoff]
    if not recent:
        recent = notes
    return recent[:limit]


def search_recent(vault: Path, query: str, days: int = 14, limit: int = 3) -> List[Dict[str, str]]:
    q = query.strip().lower()
    if not q:
        return []
    cutoff = time.time() - days * 86400
    matches: List[Dict[str, str]] = []
    for note in _iter_vault_markdown(vault, exclude_agent=False, exclude_hooks_only=True):
        if note.mtime < cutoff:
            continue
        try:
            full = safe_resolve(vault, note.rel_path)
            text = full.read_text(encoding="utf-8", errors="ignore")
        except (SandboxError, OSError):
            continue
        idx = text.lower().find(q)
        if idx == -1 and q not in note.rel_path.lower():
            continue
        start = max(0, idx - 60) if idx != -1 else 0
        snippet = text[start : start + 180].replace("\n", " ").strip()
        matches.append({"rel_path": note.rel_path, "snippet": snippet})
        if len(matches) >= limit:
            break
    return matches


def read_note(vault: Path, rel_path: str, start: int = 0, max_chars: int = 1200) -> Dict[str, object]:
    full = safe_resolve(vault, rel_path)
    text = full.read_text(encoding="utf-8", errors="ignore")
    start = max(0, int(start))
    chunk = text[start : start + max_chars]
    remaining = max(0, len(text) - (start + len(chunk)))
    return {
        "rel_path": rel_path,
        "start": start,
        "content": chunk,
        "truncated": remaining > 0,
        "next_start": start + len(chunk) if remaining > 0 else None,
        "remaining_chars": remaining,
    }


def read_last_open_files(vault: Path) -> List[str]:
    ws = vault / ".obsidian" / "workspace.json"
    if not ws.exists() or ws.is_symlink():
        return []
    try:
        data = json.loads(ws.read_text(encoding="utf-8"))
        files = data.get("lastOpenFiles")
        if isinstance(files, list):
            valid: List[str] = []
            for f in files:
                if isinstance(f, str) and f.endswith(".md"):
                    try:
                        p = safe_resolve(vault, f)
                        if p.exists():
                            valid.append(f)
                    except SandboxError:
                        continue
            return valid
    except Exception:
        return []
    return []


def get_last_heading(vault: Path, rel_path: str) -> str:
    try:
        full = safe_resolve(vault, rel_path)
        text = full.read_text(encoding="utf-8", errors="ignore")
    except (SandboxError, OSError):
        return ""
    last = ""
    in_code = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if not in_code:
            m = HEADING_RE.match(line)
            if m:
                last = f"{m.group(1)} {m.group(2)}"
    return last


def list_desktop_names(desktop_dir: Path, limit: int = 15) -> List[str]:
    if not desktop_dir.exists() or desktop_dir.is_symlink():
        return []
    names: List[str] = []
    try:
        for entry in sorted(desktop_dir.iterdir(), key=lambda p: p.name):
            if entry.name.startswith(".") or entry.is_symlink() or entry.is_dir():
                continue
            if entry.suffix.lower() in DESKTOP_ALLOWED_EXTS:
                names.append(entry.name)
            if len(names) >= limit:
                break
    except OSError:
        return []
    return names


def _sanitize_stem(stem: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "-", stem).strip(" .-")
    return cleaned[:48] or "untitled"


def create_new(
    vault: Path,
    kind: str,
    stem: str,
    body: str,
    strict: bool = False,
) -> Path:
    """Create a brand new file in Agent/Hooks or Agent/Drafts using exclusive 'x' mode."""
    if kind not in ("hook", "draft"):
        raise ValueError(f"Unsupported kind: {kind}")
    subdir = "Hooks" if kind == "hook" else "Drafts"
    target_dir = vault / "Agent" / subdir
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_stem = _sanitize_stem(stem)
    rel_base = f"Agent/{subdir}/{safe_stem}.md"
    target = safe_resolve(vault, rel_base)

    if strict:
        with open(target, "x", encoding="utf-8") as fh:
            fh.write(body)
        return target

    for idx in range(0, 100):
        suffix = "" if idx == 0 else f"-{idx + 1}"
        rel_try = f"Agent/{subdir}/{safe_stem}{suffix}.md"
        candidate = safe_resolve(vault, rel_try)
        try:
            with open(candidate, "x", encoding="utf-8") as fh:
                fh.write(body)
            return candidate
        except FileExistsError:
            continue
    raise FileExistsError(f"Could not allocate unique file for {safe_stem}")


def read_latest_hook(vault: Path) -> Optional[HookRecord]:
    hooks_dir = vault / "Agent" / "Hooks"
    if not hooks_dir.exists() or hooks_dir.is_symlink():
        return None
    candidates = [
        p for p in hooks_dir.iterdir()
        if p.is_file() and not p.is_symlink() and p.suffix == ".md" and not _is_icloud_placeholder(p)
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (p.name, p.stat().st_mtime), reverse=True)
    latest = candidates[0]
    rel = str(latest.relative_to(vault))
    text = latest.read_text(encoding="utf-8", errors="ignore")
    return parse_hook(rel, text)


def parse_hook(rel_path: str, text: str) -> HookRecord:
    created_at: Optional[datetime] = None
    title = ""
    stopped_at = ""
    next_step = ""
    entry = ""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("## "):
            m = HOOK_TIME_RE.match(s)
            if m:
                try:
                    created_at = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M")
                except ValueError:
                    pass
            if "·" in s:
                title = s.split("·", 1)[1].strip()
        elif s.startswith("- 停在：") or s.startswith("- 停在:"):
            stopped_at = s.split("：", 1)[-1] if "：" in s else s.split(":", 1)[-1]
            stopped_at = stopped_at.strip()
        elif s.startswith("- 下一步"):
            val = s.split("：", 1)[-1] if "：" in s else s.split(":", 1)[-1]
            next_step = val.strip()
        elif s.startswith("- 入口：") or s.startswith("- 入口:"):
            val = s.split("：", 1)[-1] if "：" in s else s.split(":", 1)[-1]
            entry = val.strip()
    return HookRecord(
        rel_path=rel_path,
        created_at=created_at,
        title=title,
        stopped_at=stopped_at,
        next_step=next_step,
        entry=entry,
    )


def is_hook_fresh(hook: Optional[HookRecord], max_hours: int = 72) -> bool:
    if not hook or not hook.created_at:
        return False
    return datetime.now() - hook.created_at <= timedelta(hours=max_hours)


def scan_todos_in_file(vault: Path, rel_path: str, mtime: float = 0.0, pinned: bool = False) -> List[TodoItem]:
    try:
        full = safe_resolve(vault, rel_path)
        text = full.read_text(encoding="utf-8", errors="ignore")
    except (SandboxError, OSError):
        return []
    items: List[TodoItem] = []
    in_code = False
    cur_heading: Optional[str] = None
    for idx, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        hm = HEADING_RE.match(line)
        if hm:
            cur_heading = f"{hm.group(1)} {hm.group(2)}"
            continue
        tm = TODO_RE.match(line)
        if tm:
            items.append(
                TodoItem(
                    rel_path=rel_path,
                    line_no=idx,
                    heading=cur_heading,
                    text=tm.group(1).strip(),
                    mtime=mtime,
                    pinned=pinned,
                )
            )
    return items


MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
WIKI_LINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
INLINE_CODE_RE = re.compile(r"`([^`]+)`")
BOLD_ITALIC_RE = re.compile(r"(\*\*|__|\*|~~)(.+?)\1")


def clean_todo_display(text: str, max_len: int = 44) -> str:
    """Strip noisy Markdown syntax from a todo line for clean UI display."""
    s = WIKI_LINK_RE.sub(lambda m: (m.group(2) or m.group(1)).strip(), text)
    s = MD_LINK_RE.sub(r"\1", s)
    s = INLINE_CODE_RE.sub(r"\1", s)
    for _ in range(2):
        s = BOLD_ITALIC_RE.sub(r"\2", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > max_len:
        s = s[: max_len - 1] + "…"
    return s


def _iter_markdown_under(vault: Path, sub_rel: str) -> List[NoteMeta]:
    try:
        target = safe_resolve(vault, sub_rel)
    except SandboxError:
        return []
    if not target.exists():
        return []
    if target.is_file():
        if target.suffix == ".md" and not _is_icloud_placeholder(target):
            try:
                return [NoteMeta(rel_path=str(target.relative_to(vault.resolve())), mtime=target.stat().st_mtime)]
            except OSError:
                return []
        return []

    results: List[NoteMeta] = []
    vault_real = vault.resolve()
    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        cur_dir = Path(dirpath)
        kept_dirs: List[str] = []
        for d in dirnames:
            sub = cur_dir / d
            if sub.is_symlink() or d.startswith(".") or d in EXCLUDED_DIRS:
                continue
            if cur_dir.name == "Agent" and d == "Hooks":
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in filenames:
            fpath = cur_dir / fname
            if _is_icloud_placeholder(fpath) or fpath.is_symlink():
                continue
            if not fname.endswith(".md") or fname.startswith("."):
                continue
            try:
                st = fpath.stat()
            except OSError:
                continue
            results.append(NoteMeta(rel_path=str(fpath.relative_to(vault_real)), mtime=st.st_mtime))
    results.sort(key=lambda item: item.mtime, reverse=True)
    return results


def scan_todos(
    vault: Path,
    days: Optional[int] = 14,
    limit: Optional[int] = 5,
    pin_file: Optional[str] = None,
    keyword: Optional[str] = None,
    sources: Optional[List[str]] = None,
) -> List[TodoItem]:
    cutoff = (time.time() - days * 86400) if days is not None else None
    kw = keyword.strip().lower() if keyword else None
    all_items: List[TodoItem] = []
    seen_files = set()

    if pin_file:
        try:
            pf = safe_resolve(vault, pin_file)
            if pf.exists() and pf.is_file():
                seen_files.add(pin_file)
                for item in scan_todos_in_file(vault, pin_file, pf.stat().st_mtime, pinned=True):
                    if not kw or kw in item.text.lower() or kw in item.rel_path.lower():
                        all_items.append(item)
        except SandboxError:
            pass

    if sources is not None:
        effective_sources = list(sources)
        if "Agent/Drafts" not in effective_sources:
            effective_sources.append("Agent/Drafts")
        note_list: List[NoteMeta] = []
        for src in effective_sources:
            note_list.extend(_iter_markdown_under(vault, src))
    else:
        note_list = _iter_vault_markdown(vault, exclude_agent=False, exclude_hooks_only=True)

    for note in note_list:
        if note.rel_path in seen_files:
            continue
        if cutoff is not None and note.mtime < cutoff:
            continue
        seen_files.add(note.rel_path)
        for item in scan_todos_in_file(vault, note.rel_path, note.mtime, pinned=False):
            if not kw or kw in item.text.lower() or kw in item.rel_path.lower():
                all_items.append(item)

    if limit is not None:
        return all_items[:limit]
    return all_items


def build_obsidian_uri(vault: Path, rel_path: str, heading: Optional[str] = None) -> str:
    safe_resolve(vault, rel_path)
    file_param = rel_path
    if heading:
        clean_heading = re.sub(r"^#{1,6}\s+", "", heading).strip()
        if clean_heading:
            file_param = f"{rel_path}#{clean_heading}"
    query = urlencode({"vault": vault.name, "file": file_param}, quote_via=quote)
    return f"obsidian://open?{query}"


def open_note(
    vault: Path,
    rel_path: str,
    heading: Optional[str] = None,
    newly_created: bool = False,
    dry_run: bool = False,
) -> Tuple[bool, str]:
    uri = build_obsidian_uri(vault, rel_path, heading=heading)
    if dry_run:
        return True, uri
    if newly_created:
        time.sleep(0.5)
    for attempt in range(2):
        res = subprocess.run(["open", uri], capture_output=True, text=True)
        if res.returncode == 0:
            return True, uri
        if attempt == 0:
            time.sleep(0.5)
    return False, uri


def open_desktop(desktop_dir: Path, filename: str, dry_run: bool = False) -> Tuple[bool, str]:
    if "/" in filename or "\\" in filename or filename in (".", ".."):
        raise SandboxError(f"Invalid desktop filename: {filename}")
    target = desktop_dir / filename
    if target.is_symlink():
        raise SandboxError(f"Desktop symlink rejected: {filename}")
    ext = target.suffix.lower()
    if ext in DESKTOP_FORBIDDEN_EXTS or ext not in DESKTOP_ALLOWED_EXTS:
        raise SandboxError(f"Desktop file extension not allowed: {ext or '(none)'}")
    resolved = target.resolve()
    try:
        resolved.relative_to(desktop_dir.resolve())
    except ValueError as exc:
        raise SandboxError(f"Desktop path escape rejected: {filename}") from exc
    if not resolved.exists():
        raise FileNotFoundError(str(resolved))
    if dry_run:
        return True, str(resolved)
    res = subprocess.run(["open", str(resolved)], capture_output=True, text=True)
    return res.returncode == 0, str(resolved)


def append_journal(journal_path: Path, record: Dict[str, object]) -> None:
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"ts": datetime.now().isoformat(timespec="seconds"), **record}
    with open(journal_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")


def read_last_active_task_note(vault: Path, journal_path: Path) -> Optional[str]:
    """Return the most recently launched task note from journal.jsonl (go/todo/check)."""
    if not journal_path.exists() or journal_path.is_symlink():
        return None
    try:
        lines = journal_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("cmd") not in ("go", "todo", "check"):
            continue
        rel = str(rec.get("target") or "").strip()
        if not rel:
            continue
        try:
            p = safe_resolve(vault, rel)
            if p.exists() and p.is_file():
                return rel
        except SandboxError:
            continue
    return None


def short_note_label(rel_path: str, max_len: int = 26) -> str:
    """Format a vault relative path into a compact, human-readable label."""
    p = Path(rel_path)
    stem = p.stem
    if len(stem) > max_len:
        stem = stem[: max_len - 1] + "…"
    parts = p.parts
    if len(parts) > 1:
        top_dir = parts[0]
        if len(top_dir) > 12:
            top_dir = top_dir[:11] + "…"
        return f"{stem}（{top_dir}）"
    return stem


def build_stop_candidates(
    vault: Path,
    journal_path: Path,
    recent_limit: int = 3,
) -> List[Tuple[str, str]]:
    """Build concise, per-folder-deduplicated (label, rel_path) candidates for Stop."""
    candidates: List[Tuple[str, str]] = []
    seen_files = set()
    seen_dirs = set()

    active_rel = read_last_active_task_note(vault, journal_path)
    if active_rel:
        candidates.append((f"▶ 当前任务：{short_note_label(active_rel)}", active_rel))
        seen_files.add(active_rel)
        seen_dirs.add(str(Path(active_rel).parent))

    candidates.append(("✎ 不绑笔记（只留一句文字提醒）", ""))

    added_recent = 0
    for note in list_recent(vault, hours=168, limit=25):
        if note.rel_path in seen_files:
            continue
        parent_dir = str(Path(note.rel_path).parent)
        if parent_dir in seen_dirs:
            continue
        candidates.append((f"最近编辑：{short_note_label(note.rel_path)}", note.rel_path))
        seen_files.add(note.rel_path)
        seen_dirs.add(parent_dir)
        added_recent += 1
        if added_recent >= recent_limit:
            break

    return candidates
