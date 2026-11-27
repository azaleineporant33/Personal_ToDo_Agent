#!/usr/bin/env python3
from __future__ import annotations

import argparse
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from cli import _build_model, _create_draft_note, _resolve_entry_path
from config import AgentConfig, load_config
from files import (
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
    scan_todos,
    scan_todos_in_file,
    short_note_label,
)
from loop import run_micro_start_loop


def _as_escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _run_osascript(script: str) -> tuple[int, str]:
    res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    return res.returncode, res.stdout.strip()


def notify(title: str, subtitle: str, message: str) -> None:
    script = (
        f'display notification "{_as_escape(message)}" '
        f'with title "{_as_escape(title)}" '
        f'subtitle "{_as_escape(subtitle)}"'
    )
    _run_osascript(script)


def prompt_text(prompt: str, title: str = "Personal Agent", default: str = "") -> Optional[str]:
    script = (
        f'text returned of (display dialog "{_as_escape(prompt)}" '
        f'with title "{_as_escape(title)}" '
        f'default answer "{_as_escape(default)}" '
        f'buttons {{"取消", "确定"}} default button "确定")'
    )
    rc, out = _run_osascript(script)
    if rc != 0:
        return None
    return out.strip()


def choose_from_list(
    items: List[str],
    prompt: str,
    title: str = "Personal Agent",
    ok_label: str = "确定",
    default_first: bool = False,
) -> Optional[str]:
    if not items:
        return None
    as_items = ", ".join(f'"{_as_escape(it)}"' for it in items)
    default_clause = f' default items {{"{_as_escape(items[0])}"}}' if default_first else ""
    script = (
        f'set res to choose from list {{{as_items}}} '
        f'with title "{_as_escape(title)}" '
        f'with prompt "{_as_escape(prompt)}"'
        f'{default_clause} '
        f'OK button name "{_as_escape(ok_label)}" '
        f'cancel button name "取消"\n'
        f'if res is false then return ""\n'
        f'return item 1 of res'
    )
    rc, out = _run_osascript(script)
    if rc != 0 or not out:
        return None
    return out


def show_action_dialog(action: str, opened_note: str, allow_smaller: bool = False) -> str:
    msg = f"▶ {_as_escape(action)}\\n\\n✓ 已打开：{_as_escape(opened_note)}"
    if allow_smaller:
        script = (
            f'button returned of (display dialog "{msg}" '
            f'with title "5 分钟微启动" '
            f'buttons {{"换个更小的", "开始干活"}} default button "开始干活")'
        )
    else:
        script = (
            f'button returned of (display dialog "{msg}" '
            f'with title "5 分钟微启动" '
            f'buttons {{"开始干活"}} default button "开始干活")'
        )
    rc, out = _run_osascript(script)
    if rc != 0:
        return "开始干活"
    return out


def show_text_only_hook(next_step: str) -> None:
    msg = f"▶ {_as_escape(next_step)}\\n\\n（未绑定 Obsidian 笔记）"
    script = (
        f'display dialog "{msg}" '
        f'with title "断片接续（Go）" '
        f'buttons {{"知道了，开干"}} default button "知道了，开干"'
    )
    _run_osascript(script)


def ui_go(cfg: AgentConfig, task: Optional[str] = None) -> int:
    t0 = time.monotonic()
    if not task:
        hook = read_latest_hook(cfg.vault_path)
        if is_hook_fresh(hook) and hook and hook.next_step:
            if not hook.entry:
                show_text_only_hook(hook.next_step)
                append_journal(
                    cfg.journal_path,
                    {
                        "cmd": "go",
                        "ui": "mac",
                        "path": "fast_hook_text_only",
                        "action": hook.next_step,
                        "ms": int((time.monotonic() - t0) * 1000),
                    },
                )
                return 0
            rel, heading = _resolve_entry_path(cfg, hook.entry)
            if rel:
                open_note(cfg.vault_path, rel, heading=heading, dry_run=cfg.dry_open)
                notify("断片接续（Go）", rel, f"▶ {hook.next_step}")
                append_journal(
                    cfg.journal_path,
                    {
                        "cmd": "go",
                        "ui": "mac",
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
            open_note(cfg.vault_path, fallback_rel, dry_run=cfg.dry_open)
            notify("断片接续（Go）", fallback_rel, f"▶ {action}")
            append_journal(
                cfg.journal_path,
                {
                    "cmd": "go",
                    "ui": "mac",
                    "path": fallback_kind,
                    "target": fallback_rel,
                    "action": action,
                    "ms": int((time.monotonic() - t0) * 1000),
                },
            )
            return 0

        task = "接续上次工作"

    return ui_micro_start(cfg, task)


def ui_micro_start(cfg: AgentConfig, task: Optional[str] = None) -> int:
    t0 = time.monotonic()
    if not task:
        task = prompt_text("输入一个模糊任务（5 分钟微启动）：", title="模糊任务微启动")
        if not task:
            return 0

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
        if res.need_draft or not res.target_rel_path:
            opened_rel = _create_draft_note(cfg, res.draft_title, res.action)
            open_note(cfg.vault_path, opened_rel, newly_created=True, dry_run=cfg.dry_open)
        else:
            opened_rel = res.target_rel_path
            open_note(cfg.vault_path, opened_rel, dry_run=cfg.dry_open)

        append_journal(
            cfg.journal_path,
            {
                "cmd": "go",
                "ui": "mac",
                "path": "fallback" if res.used_fallback else "loop",
                "target": opened_rel,
                "action": res.action,
                "calls": res.calls_used,
                "smaller_count": smaller_count,
                "error_code": res.error_code,
                "ms": int((time.monotonic() - t0) * 1000),
            },
        )

        btn = show_action_dialog(res.action, opened_rel, allow_smaller=(model is not None))
        if btn != "换个更小的":
            return 0
        smaller_count += 1
        smaller_hint = res.action


def ui_todo(cfg: AgentConfig) -> int:
    t0 = time.monotonic()
    items = scan_todos(cfg.vault_path, days=cfg.todo_days, limit=8, pin_file=cfg.pin_file, sources=cfg.todo_sources)
    if not items:
        append_journal(
            cfg.journal_path,
            {"cmd": "todo", "ui": "mac", "hits": 0, "ms": int((time.monotonic() - t0) * 1000)},
        )
        notify("待办列表（Todo）", "白名单内暂无待办", "可在 config.json 的 todo_sources 里添加你的待办笔记")
        return 0

    labels: List[str] = []
    for idx, item in enumerate(items, start=1):
        pin = "★ " if item.pinned else ""
        clean_txt = clean_todo_display(item.text)
        labels.append(f"[{idx}] {pin}{clean_txt}  —  {short_note_label(item.rel_path)} L{item.line_no}")

    picked = choose_from_list(
        labels,
        prompt="选一条待办，立即在 Obsidian 中打开定位去勾选：",
        title="待办列表（ToDo Check）",
        ok_label="打开去勾选",
        default_first=True,
    )
    if not picked:
        append_journal(
            cfg.journal_path,
            {"cmd": "todo", "ui": "mac", "hits": len(items), "ms": int((time.monotonic() - t0) * 1000)},
        )
        return 0
    idx = labels.index(picked)
    chosen = items[idx]
    open_note(cfg.vault_path, chosen.rel_path, heading=chosen.heading, dry_run=cfg.dry_open)
    loc = f"{chosen.heading} · 第 {chosen.line_no} 行" if chosen.heading else f"第 {chosen.line_no} 行"
    notify("已打开待办", f"{short_note_label(chosen.rel_path)}（{loc}）", clean_todo_display(chosen.text))
    append_journal(
        cfg.journal_path,
        {
            "cmd": "todo",
            "ui": "mac",
            "hits": len(items),
            "target": chosen.rel_path,
            "ms": int((time.monotonic() - t0) * 1000),
        },
    )
    return 0


def ui_check(cfg: AgentConfig) -> int:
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
        notify("Check", "未找到最近笔记", "可以先点 Todo 查看待办")
        return 0

    todos = scan_todos_in_file(cfg.vault_path, target_rel)
    if todos:
        first = todos[0]
        open_note(cfg.vault_path, target_rel, heading=first.heading, dry_run=cfg.dry_open)
        loc = f"{first.heading} · L{first.line_no}" if first.heading else f"L{first.line_no}"
        notify("打开当前任务去勾选", f"{target_rel}（{loc}）", f"- [ ] {first.text}")
    else:
        open_note(cfg.vault_path, target_rel, dry_run=cfg.dry_open)
        notify("打开当前任务", target_rel, "当前笔记中没有未完成的 - [ ] 待办")

    append_journal(
        cfg.journal_path,
        {
            "cmd": "check",
            "ui": "mac",
            "target": target_rel,
            "todos_found": len(todos),
            "ms": int((time.monotonic() - t0) * 1000),
        },
    )
    return 0


def ui_stop(cfg: AgentConfig) -> int:
    t0 = time.monotonic()
    candidates = build_stop_candidates(cfg.vault_path, cfg.journal_path)
    labels = [c[0] for c in candidates]
    picked = choose_from_list(
        labels,
        prompt="这次停手要绑定哪篇笔记？（直接回车选第 1 项，也可不绑笔记）",
        title="停手留钩子（第 1/2 步）",
        ok_label="下一步",
        default_first=True,
    )
    if not picked:
        return 0
    entry_rel = candidates[labels.index(picked)][1]

    prompt_header = (
        f"绑定：{short_note_label(entry_rel)}\n下次回来第一件事？（可直接点确定留空）"
        if entry_rel
        else "不绑笔记（纯文字提醒）\n下次回来第一件事？"
    )
    next_step = prompt_text(prompt_header, title="停手留钩子（第 2/2 步）")
    if next_step is None:
        return 0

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
    notify(
        "已留钩子（Stop）",
        entry_rel or "纯文字提醒",
        next_step or f"已记录：{rel_hook}",
    )
    append_journal(
        cfg.journal_path,
        {
            "cmd": "stop",
            "ui": "mac",
            "path": "fast",
            "action": next_step,
            "entry": entry_rel,
            "ms": int((time.monotonic() - t0) * 1000),
        },
    )
    return 0


def ui_menu(cfg: AgentConfig) -> int:
    options = [
        "▶ 断片接续（Go）",
        "☑ 看待办去勾选（Todo）",
        "⚡ 模糊任务 5 分钟微启动",
        "✓ 打开当前任务去勾选（Check）",
        "⏹ 停手留钩子（Stop）",
    ]
    picked = choose_from_list(
        options,
        prompt="现在要做什么？",
        title="Personal Agent",
        ok_label="运行",
        default_first=True,
    )
    if not picked:
        return 0
    if picked.startswith("▶"):
        return ui_go(cfg)
    if picked.startswith("☑"):
        return ui_todo(cfg)
    if picked.startswith("⚡"):
        return ui_micro_start(cfg)
    if picked.startswith("✓"):
        return ui_check(cfg)
    if picked.startswith("⏹"):
        return ui_stop(cfg)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="mac_ui", description="macOS 原生弹窗入口（零终端依赖）")
    parser.add_argument("--config", type=Path, default=None, help="指定 config.json 路径")
    parser.add_argument(
        "action",
        nargs="?",
        choices=["menu", "go", "start", "todo", "check", "stop"],
        default="menu",
        help="留空弹出总菜单，或直接触发对应功能",
    )
    args = parser.parse_args(argv)
    cfg = load_config(args.config)

    if args.action == "go":
        return ui_go(cfg)
    if args.action == "start":
        return ui_micro_start(cfg)
    if args.action == "todo":
        return ui_todo(cfg)
    if args.action == "check":
        return ui_check(cfg)
    if args.action == "stop":
        return ui_stop(cfg)
    return ui_menu(cfg)


if __name__ == "__main__":
    raise SystemExit(main())
