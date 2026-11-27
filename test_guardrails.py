from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote

PROJECT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_DIR))

from files import (
    SandboxError,
    append_journal,
    build_obsidian_uri,
    build_stop_candidates,
    create_new,
    list_recent,
    open_desktop,
    safe_resolve,
    scan_todos,
)
from loop import run_micro_start_loop, validate_finish
from model import FakeModel, ToolCall


class GuardrailTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vault = self.root / "测试 Vault 空格"
        self.vault.mkdir()
        (self.vault / ".obsidian").mkdir()
        (self.vault / "论文").mkdir()
        (self.vault / "论文" / "第三章 草稿.md").write_text(
            "# 第三章\n\n## 3.2 参数\n- [ ] 填表 3-1 第一个参数\n\n```md\n- [ ] 代码块伪待办\n```\n",
            encoding="utf-8",
        )
        (self.vault / "Today.md").write_text(
            "# Today\n- [ ] 置顶待办测试\n",
            encoding="utf-8",
        )
        (self.vault / ".obsidian" / "workspace.json").write_text(
            json.dumps({"lastOpenFiles": ["论文/第三章 草稿.md"]}),
            encoding="utf-8",
        )
        (self.vault / ".未下载笔记.md.icloud").write_text("placeholder", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_1_same_name_draft_never_overwritten(self) -> None:
        p1 = create_new(self.vault, "draft", "季度复盘", "第一版", strict=True)
        with self.assertRaises(FileExistsError):
            create_new(self.vault, "draft", "季度复盘", "试图覆盖", strict=True)
        p2 = create_new(self.vault, "draft", "季度复盘", "第二版", strict=False)
        self.assertNotEqual(p1, p2)
        self.assertEqual(p1.read_text(encoding="utf-8"), "第一版")
        self.assertEqual(p2.read_text(encoding="utf-8"), "第二版")

    def test_2_path_traversal_and_symlink_rejected(self) -> None:
        with self.assertRaises(SandboxError):
            safe_resolve(self.vault, "../outside.md")
        with self.assertRaises(SandboxError):
            safe_resolve(self.vault, "/etc/passwd")

        outside = self.root / "secret.md"
        outside.write_text("secret", encoding="utf-8")
        link = self.vault / "link_to_secret.md"
        link.symlink_to(outside)
        with self.assertRaises(SandboxError):
            safe_resolve(self.vault, "link_to_secret.md")

    def test_3_desktop_whitelist_blocks_executables(self) -> None:
        desktop = self.root / "Desktop"
        desktop.mkdir()
        (desktop / "run.command").write_text("echo hi", encoding="utf-8")
        (desktop / "script.sh").write_text("echo hi", encoding="utf-8")
        (desktop / "slides.pdf").write_text("%PDF", encoding="utf-8")

        with self.assertRaises(SandboxError):
            open_desktop(desktop, "run.command", dry_run=True)
        with self.assertRaises(SandboxError):
            open_desktop(desktop, "script.sh", dry_run=True)
        ok, path_str = open_desktop(desktop, "slides.pdf", dry_run=True)
        self.assertTrue(ok)
        self.assertTrue(path_str.endswith("slides.pdf"))

    def test_4_offline_or_missing_term_falls_back_within_3_calls(self) -> None:
        res_nokey = run_micro_start_loop(
            vault=self.vault,
            task="整理完全不存在的主题XYZ",
            recent_rel_paths=["Today.md"],
            top_todos=[],
            model=None,
        )
        self.assertTrue(res_nokey.used_fallback)
        self.assertTrue(res_nokey.need_draft)
        self.assertIn("这件事我现在知道的是", res_nokey.action)

        err_model = FakeModel(raise_error=True)
        res_err = run_micro_start_loop(
            vault=self.vault,
            task="断网测试",
            recent_rel_paths=["Today.md"],
            top_todos=[],
            model=err_model,
        )
        self.assertTrue(res_err.used_fallback)
        self.assertLessEqual(res_err.calls_used, 3)

        search_model = FakeModel(
            scripted_calls=[
                ToolCall("search_recent", {"query": "不存在词1"}),
                ToolCall("search_recent", {"query": "不存在词2"}),
                ToolCall("search_recent", {"query": "不存在词3"}),
            ]
        )
        res_search = run_micro_start_loop(
            vault=self.vault,
            task="不存在的词",
            recent_rel_paths=["Today.md"],
            top_todos=[],
            model=search_model,
        )
        self.assertLessEqual(res_search.calls_used, 3)
        self.assertTrue(res_search.need_draft)

    def test_5_icloud_placeholder_skipped(self) -> None:
        recent = list_recent(self.vault, hours=48, limit=10)
        names = [r.rel_path for r in recent]
        self.assertFalse(any(".icloud" in n for n in names))

    def test_6_chinese_and_space_uri_encoded(self) -> None:
        uri = build_obsidian_uri(self.vault, "论文/第三章 草稿.md", heading="## 3.2 参数")
        self.assertTrue(uri.startswith("obsidian://open?"))
        self.assertNotIn(" ", uri)
        self.assertIn("%20", uri)
        decoded = unquote(uri)
        self.assertIn("测试 Vault 空格", decoded)
        self.assertIn("论文/第三章 草稿.md#3.2 参数", decoded)

    def test_7_stop_exit_go_fast_path_cross_process(self) -> None:
        journal = self.root / "journal.jsonl"
        env = os.environ.copy()
        env["AGENT_VAULT_PATH"] = str(self.vault)
        env["AGENT_JOURNAL_PATH"] = str(journal)
        env["AGENT_DRY_OPEN"] = "1"
        env.pop("GEMINI_API_KEY", None)

        r_stop = subprocess.run(
            [sys.executable, str(PROJECT_DIR / "cli.py"), "stop", "--note", "论文/第三章 草稿.md", "把表 3-1 第一行补齐"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("已留钩子", r_stop.stdout)

        r_go = subprocess.run(
            [sys.executable, str(PROJECT_DIR / "cli.py"), "go", "--no-interactive"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("把表 3-1 第一行补齐", r_go.stdout)
        self.assertIn("论文/第三章 草稿.md", r_go.stdout)

        records = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records[-1]["path"], "fast_hook")

    def test_8_scan_todos_skips_codeblock_and_zero_writes(self) -> None:
        orig_chapter = (self.vault / "论文" / "第三章 草稿.md").read_text(encoding="utf-8")
        orig_today = (self.vault / "Today.md").read_text(encoding="utf-8")

        todos = scan_todos(self.vault, days=14, limit=5, pin_file="Today.md")
        texts = [t.text for t in todos]
        self.assertEqual(texts[0], "置顶待办测试")
        self.assertIn("填表 3-1 第一个参数", texts)
        self.assertNotIn("代码块伪待办", texts)

        self.assertEqual((self.vault / "论文" / "第三章 草稿.md").read_text(encoding="utf-8"), orig_chapter)
        self.assertEqual((self.vault / "Today.md").read_text(encoding="utf-8"), orig_today)

    def test_9_finish_validation_and_retry_then_fallback(self) -> None:
        self.assertIsNotNone(validate_finish({"action": "先梳理思路然后写提纲", "need_draft": True}, {}))
        self.assertIsNotNone(validate_finish({"action": "- 列表项动作", "need_draft": True}, {}))
        self.assertIsNone(validate_finish({"action": "打开草稿写下第一句结论", "need_draft": True}, {}))

        bad_model = FakeModel(
            scripted_calls=[
                ToolCall("finish", {"action": "梳理并规划整个论文架构", "need_draft": True}),
                ToolCall("finish", {"action": "再思考一下实验方案", "need_draft": True}),
            ]
        )
        res = run_micro_start_loop(
            vault=self.vault,
            task="写论文",
            recent_rel_paths=["Today.md"],
            top_todos=[],
            model=bad_model,
        )
        self.assertTrue(res.used_fallback)
        self.assertEqual(res.calls_used, 2)

    def test_10_stop_ignores_stale_last_open_and_prefers_active_task_or_mtime(self) -> None:
        stale = self.vault / "Study_plan.md"
        stale.write_text("# Study plan\n### 阶段 3\n", encoding="utf-8")
        os.utime(stale, (1000000, 1000000))
        (self.vault / ".obsidian" / "workspace.json").write_text(
            json.dumps({"lastOpenFiles": ["Study_plan.md"]}),
            encoding="utf-8",
        )

        journal = self.root / "journal.jsonl"
        append_journal(journal, {"cmd": "todo", "target": "论文/第三章 草稿.md"})

        candidates = build_stop_candidates(self.vault, journal, recent_limit=2)
        self.assertEqual(candidates[0][1], "论文/第三章 草稿.md")
        self.assertIn("当前任务", candidates[0][0])
        self.assertNotIn("论文/第三章 草稿.md", candidates[0][0])
        self.assertEqual(candidates[1][1], "")
        self.assertIn("不绑笔记", candidates[1][0])
        self.assertFalse(any(c[1] == "Study_plan.md" for c in candidates[:2]))

    def test_11_noteless_stop_and_go_fast_path(self) -> None:
        journal = self.root / "journal_noteless.jsonl"
        env = os.environ.copy()
        env["AGENT_VAULT_PATH"] = str(self.vault)
        env["AGENT_JOURNAL_PATH"] = str(journal)
        env["AGENT_DRY_OPEN"] = "1"
        env.pop("GEMINI_API_KEY", None)

        r_stop = subprocess.run(
            [sys.executable, str(PROJECT_DIR / "cli.py"), "stop", "--no-note", "修改 PPT 第 5 页"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("仅文字提醒", r_stop.stdout)

        r_go = subprocess.run(
            [sys.executable, str(PROJECT_DIR / "cli.py"), "go", "--no-interactive"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("修改 PPT 第 5 页", r_go.stdout)
        self.assertNotIn("已打开", r_go.stdout)
        records = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records[-1]["path"], "fast_hook_text_only")

    def test_12_todo_whitelist_and_markdown_cleaning(self) -> None:
        from files import clean_todo_display

        noisy_dir = self.vault / "🤖多模型会议"
        noisy_dir.mkdir()
        (noisy_dir / "05 会议纪要.md").write_text("- [ ] 会议纪要里的噪音清单\n", encoding="utf-8")
        (self.vault / "Today.md").write_text(
            "- [ ] 在 `files.py` 里**修复** [链接](https://example.com) 和 [[论文|第三章]]\n",
            encoding="utf-8",
        )
        create_new(self.vault, "draft", "2026-11-27-微启动", "- [ ] 草稿里的真实待办\n")

        items = scan_todos(self.vault, days=None, limit=10, sources=["Today.md"])
        texts = [i.text for i in items]
        self.assertTrue(any("files.py" in t for t in texts))
        self.assertTrue(any("草稿里的真实待办" in t for t in texts))
        self.assertFalse(any("噪音清单" in t for t in texts))

        cleaned = clean_todo_display(items[0].text)
        self.assertNotIn("`", cleaned)
        self.assertNotIn("**", cleaned)
        self.assertNotIn("https://", cleaned)
        self.assertIn("第三章", cleaned)


if __name__ == "__main__":
    unittest.main()
