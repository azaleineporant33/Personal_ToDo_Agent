from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from files import TodoItem, read_note, search_recent
from model import ModelBackend, ModelError

FORBIDDEN_CONNECTORS = ("然后", "再", "并且")
FORBIDDEN_VAGUE_WORDS = ("梳理", "思考", "规划", "回顾")
LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)、])\s+")

SYSTEM_PROMPT = (
    "你是一个 Mac + Obsidian 反启动困难微启动助手。"
    "你的唯一目标是给用户 1 个 5 分钟以内就能立刻开始的动作。\n"
    "规则：\n"
    "1. 你只能调用 search_recent、read_note、finish，没有任何写或删的权限。\n"
    "2. finish.action 必须是一行、不超过 60 字、无换行或列表符、不含'然后/再/并且'、不含'梳理/思考/规划/回顾'。\n"
    "3. finish 必须落到具体位置：要么给一个已提供的 target_ref（如 n1），要么设 need_draft=true。\n"
    "4. 找不到相关笔记完全合法，直接 need_draft=true 即可。"
)

TOOL_DECLARATIONS: List[Dict[str, Any]] = [
    {
        "name": "search_recent",
        "description": "在近 14 天的笔记中做关键词搜索，最多返回 3 条匹配。",
        "parameters": {
            "type": "OBJECT",
            "properties": {"query": {"type": "STRING", "description": "简短关键词"}},
            "required": ["query"],
        },
    },
    {
        "name": "read_note",
        "description": "按编号读取某条笔记的片段，每次最多 1200 字。",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "ref": {"type": "STRING", "description": "已提供的笔记编号，例如 n1"},
                "start": {"type": "INTEGER", "description": "起始字符偏移，默认 0"},
            },
            "required": ["ref"],
        },
    },
    {
        "name": "finish",
        "description": "提交唯一的 5 分钟微启动动作并结束循环。",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "一行不超过 60 字的具体动作"},
                "target_ref": {"type": "STRING", "description": "已有笔记编号（可选）"},
                "need_draft": {"type": "BOOLEAN", "description": "是否需要新建草稿"},
                "draft_title": {"type": "STRING", "description": "草稿标题（当 need_draft=true 时）"},
            },
            "required": ["action", "need_draft"],
        },
    },
]


@dataclass
class LoopResult:
    action: str
    target_rel_path: Optional[str]
    need_draft: bool
    draft_title: str
    calls_used: int
    used_fallback: bool
    error_code: Optional[str] = None


def validate_finish(args: Dict[str, Any], allowed_refs: Dict[str, str]) -> Optional[str]:
    action = str(args.get("action") or "").strip()
    if not action:
        return "action 不能为空"
    if "\n" in action or "\r" in action:
        return "action 必须为单行，不能包含换行"
    if LIST_PREFIX_RE.match(action):
        return "action 不能包含列表符号"
    if len(action) > 60:
        return f"action 超过 60 字（当前 {len(action)} 字）"
    for bad in FORBIDDEN_CONNECTORS:
        if bad in action:
            return f"action 只能包含 1 个动作，不能含连接词 '{bad}'"
    for vague in FORBIDDEN_VAGUE_WORDS:
        if vague in action:
            return f"action 不能含空动作词 '{vague}'"

    need_draft = bool(args.get("need_draft", False))
    target_ref = str(args.get("target_ref") or "").strip()
    if not need_draft:
        if not target_ref or target_ref not in allowed_refs:
            return "need_draft=false 时必须提供有效的 target_ref"
    return None


def fallback_result(task: str, calls_used: int = 0, error_code: Optional[str] = None) -> LoopResult:
    clean_task = (task or "微启动").strip()[:30]
    return LoopResult(
        action="写一句：这件事我现在知道的是……",
        target_rel_path=None,
        need_draft=True,
        draft_title=clean_task,
        calls_used=calls_used,
        used_fallback=True,
        error_code=error_code,
    )


def run_micro_start_loop(
    vault: Path,
    task: str,
    recent_rel_paths: List[str],
    top_todos: List[TodoItem],
    model: Optional[ModelBackend],
    smaller_hint: Optional[str] = None,
    max_calls: int = 3,
    timeout_sec: float = 20.0,
) -> LoopResult:
    if model is None:
        return fallback_result(task, calls_used=0, error_code="no_model_key")

    ref_map: Dict[str, str] = {f"n{i}": rel for i, rel in enumerate(recent_rel_paths[:10], start=1)}
    reverse_map: Dict[str, str] = {rel: ref for ref, rel in ref_map.items()}
    next_ref_idx = len(ref_map) + 1

    lines = [f"用户任务：{task}"]
    if smaller_hint:
        lines.append(f"用户觉得上一个动作「{smaller_hint}」还是太大，请给一个更小、更容易下手的版本。")
    lines.append("近期笔记（编号 -> 相对路径）：")
    for ref, rel in ref_map.items():
        lines.append(f"- {ref}: {rel}")
    if top_todos:
        lines.append("近期未完成待办（供参考，避免重复建草稿）：")
        for td in top_todos[:3]:
            td_ref = reverse_map.get(td.rel_path, "")
            tag = f"[{td_ref}] " if td_ref else ""
            lines.append(f"- {tag}{td.text}")

    history: List[Dict[str, Any]] = [{"role": "user", "parts": [{"text": "\n".join(lines)}]}]
    seen_calls = set()
    invalid_finish_count = 0
    started = time.monotonic()

    for step_idx in range(1, max_calls + 1):
        remaining = timeout_sec - (time.monotonic() - started)
        if remaining <= 0.5:
            return fallback_result(task, calls_used=step_idx - 1, error_code="timeout")

        force_finish = step_idx == max_calls
        try:
            call = model.step(
                system_prompt=SYSTEM_PROMPT,
                history=history,
                tool_declarations=TOOL_DECLARATIONS,
                force_finish=force_finish,
                timeout=min(remaining, 12.0),
            )
        except ModelError as exc:
            return fallback_result(task, calls_used=step_idx, error_code=f"model_error:{exc}")
        except Exception as exc:
            return fallback_result(task, calls_used=step_idx, error_code=f"unexpected:{exc}")

        history.append({"role": "model", "parts": [{"functionCall": {"name": call.name, "args": call.args}}]})

        if call.name == "finish":
            err = validate_finish(call.args, ref_map)
            if err is None:
                need_draft = bool(call.args.get("need_draft", False))
                target_ref = str(call.args.get("target_ref") or "").strip()
                target_rel = None if need_draft else ref_map.get(target_ref)
                draft_title = str(call.args.get("draft_title") or task or "微启动").strip()
                return LoopResult(
                    action=str(call.args["action"]).strip(),
                    target_rel_path=target_rel,
                    need_draft=need_draft,
                    draft_title=draft_title,
                    calls_used=step_idx,
                    used_fallback=False,
                )
            invalid_finish_count += 1
            if invalid_finish_count >= 2 or step_idx >= max_calls:
                return fallback_result(task, calls_used=step_idx, error_code=f"invalid_finish:{err}")
            tool_resp: Dict[str, Any] = {"ok": False, "error": f"finish 校验不通过：{err}，请修正后重新调用 finish"}
        else:
            sig = (call.name, json.dumps(call.args, sort_keys=True, ensure_ascii=False))
            if sig in seen_calls:
                tool_resp = {"ok": False, "error": "已执行过相同参数的查询，请直接基于已有信息调用 finish"}
            else:
                seen_calls.add(sig)
                if call.name == "search_recent":
                    q = str(call.args.get("query") or "")
                    hits = search_recent(vault, q)
                    mapped_hits = []
                    for h in hits:
                        rel = h["rel_path"]
                        if rel not in reverse_map:
                            ref = f"n{next_ref_idx}"
                            next_ref_idx += 1
                            ref_map[ref] = rel
                            reverse_map[rel] = ref
                        mapped_hits.append({"ref": reverse_map[rel], "rel_path": rel, "snippet": h["snippet"]})
                    tool_resp = {"ok": True, "hits": mapped_hits}
                elif call.name == "read_note":
                    ref = str(call.args.get("ref") or "")
                    if ref not in ref_map:
                        tool_resp = {"ok": False, "error": f"未知编号 {ref}，仅允许读取已发出的编号"}
                    else:
                        start = int(call.args.get("start") or 0)
                        tool_resp = {"ok": True, **read_note(vault, ref_map[ref], start=start)}
                else:
                    tool_resp = {"ok": False, "error": f"不支持的工具：{call.name}"}

        history.append(
            {
                "role": "user",
                "parts": [{"functionResponse": {"name": call.name, "response": tool_resp}}],
            }
        )

    return fallback_result(task, calls_used=max_calls, error_code="max_calls_exhausted")
