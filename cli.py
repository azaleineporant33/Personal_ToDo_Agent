#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from config import AgentConfig, load_config
from files import (
    SandboxError,
    append_journal,
    build_stop_candidates,
    clean_todo_display,
    create_new,
    get_last_heading,
    is_hook_fresh,
    list_recent,
    open_note,
    read_last_active_task_note,
    read_latest_hook,
    safe_resolve,
    scan_todos,
    scan_todos_in_file,
)
from loop import run_micro_start_loop
from model import FakeModel, GeminiRestModel, ModelBackend


def _build_model(cfg: AgentConfig) -> Optional[ModelBackend]:
    if cfg.use_fake_model:
        return FakeModel()
    if cfg.gemini_api_key:
        return GeminiRestModel(api_key=cfg.gemini_api_key, model=cfg.gemini_model)
    return None


def _open_and_report(
    cfg: AgentConfig,
    rel_path: str,
    heading: Optional[str] = None,
    newly_created: bool = False,
) -> bool:
    ok, uri = open_note(
        cfg.vault_path,
        rel_path,
        heading=heading,
        newly_created=newly_created,
        dry_run=cfg.dry_open,
    )
    if ok:
        loc = f"（{heading}）" if heading else ""
        print(f"✓ 已打开：{rel_path}{loc}")
    else:
        print(f"! 自动打开失败，请手动打开：{cfg.vault_path / rel_path}")
        print(f"  URI: {uri}")
    return ok


def _create_draft_note(cfg: AgentConfig, title: str, action: str) -> str:
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    body = f"- [ ] {action}\n\n# {title}\n\n"
    created = create_new(cfg.vault_path, "draft", f"{stamp}-{title}", body)
    return str(created.relative_to(cfg.vault_path.resolve()))


def _resolve_entry_path(cfg: AgentConfig, entry: str) -> tuple[Optional[str], Optional[str]]:
    if not entry:
        return None, None
    rel = entry
    heading = None
    if "#" in entry:
        rel, heading = entry.split("#", 1)
    rel = rel.strip()
    if not rel:
        return None, None
    try:
        full = safe_resolve(cfg.vault_path, rel)
        if full.exists():
            return rel, heading.strip() if heading else None
    except SandboxError:
        return None, None
    return None, None


def cmd_stop(
    cfg: AgentConfig,
    message: Optional[str],
    no_note: bool = False,
    note_rel: Optional[str] = None,
) -> int:
    t0 = time.monotonic()
    candidates = build_stop_candidates(cfg.vault_path, cfg.journal_path)

    if no_note:
        entry_rel = ""
    elif note_rel:
        safe_resolve(cfg.vault_path, note_rel)
        entry_rel = note_rel
    elif sys.stdin.isatty():
        print("要绑定哪篇笔记？（直接回车选 [1]）")
        for idx, (label, _) in enumerate(candidates, start=1):
            print(f"  [{idx}] {label}")
        try:
            pick_raw = input(f"选择 1-{len(candidates)}（回车默认 1）: ").strip()
        except EOFError:
            pick_raw = ""
        if not pick_raw:
            entry_rel = candidates[0][1]
        elif pick_raw.isdigit() and 1 <= int(pick_raw) <= len(candidates):
            entry_rel = candidates[int(pick_raw) - 1][1]
        else:
            entry_rel = candidates[0][1]
    else:
        entry_rel = candidates[0][1]

    next_step = (message or "").strip()
    if not next_step and sys.stdin.isatty():
        try:
            next_step = input("下次回来第一件事？（回车跳过）: ").strip()
        except EOFError:
            next_step = ""

    heading = get_last_heading(cfg.vault_path, entry_rel) if entry_rel else ""
    now = datetime.now()
    title = Path(entry_rel).stem if entry_rel else "纯文字提醒"
    entry_str = f"{entry_rel}#{heading.lstrip('# ').strip()}" if (entry_rel and heading) else entry_rel

    body = (
        f"## {now.strftime('%Y-%m-%d %H:%M')} · {title}\n"
        f"- 停在：{heading or ('无绑定笔记' if not entry_rel else '文件末尾')}\n"
        f"- 下一步（你写的）：{next_step}\n"
        f"- 入口：{entry_str}\n"
    )
    hook_file = create_new(cfg.vault_path, "hook", now.strftime("%Y-%m-%d-%H%M"), body)
    rel_hook = str(hook_file.relative_to(cfg.vault_path.resolve()))
    print(f"✓ 已留钩子：{rel_hook}")
    if entry_rel:
        print(f"  绑定笔记：{entry_rel}")
    else:
        print("  绑定笔记：（无，仅文字提醒）")
    if next_step:
        print(f"  下一步：{next_step}")
    append_journal(
        cfg.journal_path,
        {
            "cmd": "stop",
            "path": "fast",
            "action": next_step,
            "entry": entry_rel,
            "ms": int((time.monotonic() - t0) * 1000),
        },
    )
    return 0


def cmd_go(cfg: AgentConfig, task: Optional[str], interactive: bool = True) -> int:
    t0 = time.monotonic()
    # A. 断片接续（无任务参数）
    if not task:
        hook = read_latest_hook(cfg.vault_path)
        if is_hook_fresh(hook) and hook and hook.next_step:
            if not hook.entry:
                print(f"▶ {hook.next_step}")
                print("  （纯文字钩子，未绑定笔记）")
                append_journal(
                    cfg.journal_path,
                    {
                        "cmd": "go",
                        "path": "fast_hook_text_only",
                        "action": hook.next_step,
                        "ms": int((time.monotonic() - t0) * 1000),
                    },
                )
                return 0
            rel, heading = _resolve_entry_path(cfg, hook.entry)
            if rel:
                print(f"▶ {hook.next_step}")
                _open_and_report(cfg, rel, heading=heading)
                append_journal(
                    cfg.journal_path,
                    {
                        "cmd": "go",
                        "path": "fast_hook",
                        "target": rel,
                        "action": hook.next_step,
                        "ms": int((time.monotonic() - t0) * 1000),
                    },
                )
                return 0

        fallback_rel = read_last_active_task_note(cfg.vault_path, cfg.journal_path)
        fallback_kind = "fast_active_task"
        if not fallback_rel:
            recent = list_recent(cfg.vault_path, hours=168, limit=1)
            if recent:
                fallback_rel = recent[0].rel_path
                fallback_kind = "fast_recent_edited"
        if fallback_rel:
            action = f"你上次在《{Path(fallback_rel).stem}》，读最后一段并在末尾写半句"
            print(f"▶ {action}")
            _open_and_report(cfg, fallback_rel)
            append_journal(
                cfg.journal_path,
                {
                    "cmd": "go",
                    "path": fallback_kind,
                    "target": fallback_rel,
                    "action": action,
                    "ms": int((time.monotonic() - t0) * 1000),
                },
            )
            return 0

        task = "接续上次工作"

    # B. 5 分钟微启动（Loop）
    recent = [n.rel_path for n in list_recent(cfg.vault_path, hours=48, limit=10)]
    top_todos = scan_todos(cfg.vault_path, days=cfg.todo_days, limit=3, pin_file=cfg.pin_file, sources=cfg.todo_sources)
    model = _build_model(cfg)
    smaller_count = 0
    smaller_hint: Optional[str] = None

    while True:
        res = run_micro_start_loop(
            vault=cfg.vault_path,
            task=task,
            recent_rel_paths=recent,
            top_todos=top_todos,
            model=model,
            smaller_hint=smaller_hint,
            max_calls=cfg.max_loop_calls,
            timeout_sec=cfg.loop_timeout_sec,
        )
        print(f"▶ {res.action}")
        if res.need_draft or not res.target_rel_path:
            opened_rel = _create_draft_note(cfg, res.draft_title, res.action)
            _open_and_report(cfg, opened_rel, newly_created=True)
        else:
            opened_rel = res.target_rel_path
            _open_and_report(cfg, opened_rel)

        append_journal(
            cfg.journal_path,
            {
                "cmd": "go",
                "path": "fallback" if res.used_fallback else "loop",
                "target": opened_rel,
                "action": res.action,
                "calls": res.calls_used,
                "smaller_count": smaller_count,
                "error_code": res.error_code,
                "ms": int((time.monotonic() - t0) * 1000),
            },
        )

        if not interactive or not sys.stdin.isatty() or model is None:
            return 0
        try:
            choice = input("↓ 回车 = 换个更小的   s = 停下: ").strip().lower()
        except EOFError:
            return 0
        if choice == "s" or choice == "q":
            return 0
        smaller_count += 1
        smaller_hint = res.action


def cmd_todo(cfg: AgentConfig, keyword: Optional[str], show_all: bool, interactive: bool = True) -> int:
    t0 = time.monotonic()
    limit = None if show_all else 5
    items = scan_todos(
        cfg.vault_path,
        days=cfg.todo_days,
        limit=limit,
        pin_file=cfg.pin_file,
        keyword=keyword,
        sources=cfg.todo_sources,
    )
    if not items:
        print("当前白名单里没有未完成的 - [ ] 待办（可在 config.json 的 todo_sources 中添加待办笔记或目录）。")
        append_journal(cfg.journal_path, {"cmd": "todo", "hits": 0, "ms": int((time.monotonic() - t0) * 1000)})
        return 0

    for idx, item in enumerate(items, start=1):
        pin = "★ " if item.pinned else ""
        head = f" · {item.heading}" if item.heading else ""
        print(f"[{idx}] {pin}{clean_todo_display(item.text)}  ({item.rel_path}{head} · L{item.line_no})")

    if not interactive or not sys.stdin.isatty():
        append_journal(cfg.journal_path, {"cmd": "todo", "hits": len(items), "ms": int((time.monotonic() - t0) * 1000)})
        return 0

    try:
        raw = input(f"↓ 输入 1-{len(items)} = 打开去勾选   g1-g{len(items)} = 拆成 5 分钟微启动   q = 退出: ").strip().lower()
    except EOFError:
        return 0
    if not raw or raw == "q":
        append_journal(cfg.journal_path, {"cmd": "todo", "hits": len(items), "ms": int((time.monotonic() - t0) * 1000)})
        return 0
    if raw.startswith("g") and raw[1:].isdigit():
        pick = int(raw[1:])
        if 1 <= pick <= len(items):
            return cmd_go(cfg, items[pick - 1].text, interactive=interactive)
    elif raw.isdigit():
        pick = int(raw)
        if 1 <= pick <= len(items):
            chosen = items[pick - 1]
            print(f"  第 {chosen.line_no} 行：- [ ] {chosen.text}")
            _open_and_report(cfg, chosen.rel_path, heading=chosen.heading)
            append_journal(
                cfg.journal_path,
                {
                    "cmd": "todo",
                    "hits": len(items),
                    "target": chosen.rel_path,
                    "ms": int((time.monotonic() - t0) * 1000),
                },
            )
            return 0
    print("未识别的输入，已退出。")
    return 0


def cmd_check(cfg: AgentConfig) -> int:
    t0 = time.monotonic()
    target_rel: Optional[str] = None
    hook = read_latest_hook(cfg.vault_path)
    if hook and hook.entry:
        target_rel, _ = _resolve_entry_path(cfg, hook.entry)
    if not target_rel:
        target_rel = read_last_active_task_note(cfg.vault_path, cfg.journal_path)
    if not target_rel:
        recent = list_recent(cfg.vault_path, hours=168, limit=1)
        if recent:
            target_rel = recent[0].rel_path

    if not target_rel:
        print("没有找到最近工作的笔记，可以先用 todo 查看待办。")
        return 0

    todos = scan_todos_in_file(cfg.vault_path, target_rel)
    if todos:
        first = todos[0]
        _open_and_report(cfg, target_rel, heading=first.heading)
        for td in todos[:5]:
            head = f"（{td.heading} · 第 {td.line_no} 行）" if td.heading else f"（第 {td.line_no} 行）"
            print(f"  - [ ] {td.text} {head}")
    else:
        _open_and_report(cfg, target_rel)
        print("  当前笔记中没有未完成的 - [ ] 待办。")
    print("↓ 勾完后如需留钩子，直接运行 stop")
    append_journal(
        cfg.journal_path,
        {"cmd": "check", "target": target_rel, "todos_found": len(todos), "ms": int((time.monotonic() - t0) * 1000)},
    )
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="agent", description="Mac + Obsidian 反启动困难个人 Agent v0.1")
    parser.add_argument("--config", type=Path, default=None, help="指定 config.json 路径")
    sub = parser.add_subparsers(dest="command", required=True)

    p_go = sub.add_parser("go", help="断片接续或 5 分钟微启动")
    p_go.add_argument("task", nargs="*", help="模糊任务描述（留空则走钩子接续）")
    p_go.add_argument("--no-interactive", action="store_true", help="非交互模式")

    p_stop = sub.add_parser("stop", help="停手留钩子（0 LLM）")
    p_stop.add_argument("message", nargs="*", help="下次回来第一件事")
    p_stop.add_argument("--no-note", action="store_true", help="不绑定笔记，仅留纯文字钩子")
    p_stop.add_argument("--note", default=None, help="显式指定要绑定的笔记相对路径")

    p_todo = sub.add_parser("todo", help="扫描近 14 天未完成 - [ ]（0 LLM）")
    p_todo.add_argument("keyword", nargs="?", default=None, help="可选关键词过滤")
    p_todo.add_argument("--all", action="store_true", help="显示全部匹配项")
    p_todo.add_argument("--no-interactive", action="store_true", help="仅列出不进入交互")

    sub.add_parser("check", help="打开当前任务笔记去手动勾选（0 LLM）")

    args = parser.parse_args(argv)
    cfg = load_config(args.config)

    if args.command == "go":
        task_str = " ".join(args.task).strip() or None
        return cmd_go(cfg, task_str, interactive=not args.no_interactive)
    if args.command == "stop":
        msg = " ".join(args.message).strip() or None
        return cmd_stop(cfg, msg, no_note=args.no_note, note_rel=args.note)
    if args.command == "todo":
        return cmd_todo(cfg, args.keyword, args.all, interactive=not args.no_interactive)
    if args.command == "check":
        return cmd_check(cfg)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
