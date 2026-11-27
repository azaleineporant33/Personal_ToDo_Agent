# Personal ToDo Agent v0.1

基于 Python 标准库（零第三方依赖，兼容 macOS 自带 Python 3.9+）的 Mac + Obsidian 反启动困难个人 Agent 原型。

## 1. 快速在隔离测试 Vault 体验（无需 API Key）

默认配置指向本目录下的隔离副本 `test_vault/`，绝不触碰真实 Obsidian 库：

```bash
cd /Users/AZALEINE/Projects/Personal_ToDo_Agent

# 查看近 14 天未完成待办（0 LLM）
AGENT_DRY_OPEN=1 python3 cli.py todo --no-interactive

# 停手留钩子（0 LLM，独占新建 Agent/Hooks/）
python3 cli.py stop "把表 3-1 第一个参数填进去"

# 断片接续（0 LLM 快路径，直接回到上次停下的笔记）
AGENT_DRY_OPEN=1 python3 cli.py go --no-interactive

# 一键打开当前任务笔记去手动勾选（0 LLM）
AGENT_DRY_OPEN=1 python3 cli.py check

# 模糊任务微启动（无 Key 自动降级新建带 - [ ] 的草稿；加 AGENT_USE_FAKE_MODEL=1 可用 FakeModel 演练）
AGENT_DRY_OPEN=1 python3 cli.py go "整理实验结果" --no-interactive
```

去掉 `AGENT_DRY_OPEN=1` 就会真正调用 macOS `open` 拉起 Obsidian。

## 2. 跑护栏测试

```bash
python3 -m unittest test_guardrails.py -v
```

## 3. 接入 Gemini API Key（随时即插即用）

在 Google AI Studio 创建限制为 Gemini API 的 Key 后，写入环境变量即可解锁 `go "模糊任务"` 的 3 步裸 Loop：

```bash
export GEMINI_API_KEY="你的Key"
export GEMINI_MODEL="gemini-2.5-flash"   # 可选
```

## 4. 切换到真实 Vault 与绑定终端别名

确认护栏测试全部通过并做好备份后，复制 `config.example.json` 为 `config.json`，把 `vault_path` 改为你的真实 Obsidian 目录（`journal_path` 保持在 Vault 之外），并在 `~/.zshrc` 加入：

```zsh
alias go='python3 /Users/AZALEINE/Projects/Personal_ToDo_Agent/cli.py go'
alias stop='python3 /Users/AZALEINE/Projects/Personal_ToDo_Agent/cli.py stop'
alias todo='python3 /Users/AZALEINE/Projects/Personal_ToDo_Agent/cli.py todo'
alias check='python3 /Users/AZALEINE/Projects/Personal_ToDo_Agent/cli.py check'
```
