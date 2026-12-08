# Power AI

Power AI is one local Agent with three separate skills: Battery Historian, Power Analyzer, and Feedback Analyzer. The Agent owns their lifecycle and the gateway routes each skill to its own workspace.

## Large Bugreport Reliability

- Battery Historian displays its native result as soon as the Historian response is ready.
- After the Historian result is visible, Power AI uploads the report once more to parse capacity, brightness, volume, and RPMH subsystem snapshots asynchronously. The uploads are intentionally sequential to avoid browser security extensions blocking concurrent reads of the same file.
- The upload page shows elapsed processing time instead of remaining at `0%`; uploads time out after 30 minutes with an explicit error.

## 启动

双击 `D:\AI\power-ai\run.bat`，或双击 `D:\AI\START_POWERAI.bat`。

- 统一入口：`http://localhost:9999/`
- Battery Historian 内部端口：`9998`
- Power Analyzer / Feedback Analyzer 内部端口：`8000`

`run.bat` 使用目录内的 `.venv` 启动 `power_ai_agent.py`。该 Agent 统一管理原生 Battery Historian、功耗分析服务和网页网关；本机可离线启动，不依赖归档目录。

## 功能

- **Battery Historian**：保留原生 Bugreport 上传、Battery History、Power Statistics、表格和双报告对比。
- **设备信号**：结果页显示电池容量、屏幕亮度（百分比/nit 或 Historian 原生亮度等级）和音量流。
- **Power Analyzer**：左侧“功耗问题分析”进入单侧分析、双侧对比、trace 和 Power Monitor 分析。Battery Historian 不再作为 Power Analyzer 的内部模式。
- **Feedback Analyzer**：左侧“用户反馈分析”上传单份 Bugreport 和用户问题描述，按待机/息屏后台/亮屏/充电/发热场景给出可计量现象、根因证据链、反证与数据缺口，并支持用户校正后迭代规则。
- **历史分析**：结果自动保存到 `D:\AI\power-ai\data\power_ai_history.sqlite3`，服务重启后可从 Power Analyzer 的“历史分析”恢复报告。
- **反馈闭环**：结果页反馈同时写入 SQLite 和兼容旧工具的 `feedback.jsonl`；至少积累 3 条同场景反馈后，系统才会调整提示优先级，不直接改核心阈值。

## 历史接口

- `GET /api/history?limit=50&offset=0&query=关键词`：历史摘要列表。
- `GET /api/history/{history_id}`：完整结构化分析结果。
- `DELETE /api/history/{history_id}`：删除一条历史及其反馈。
- `GET /api/feedback?limit=50`：反馈记录及误报/漏报标签。
- `POST /api/feedback-analysis/upload`：提交 Bugreport 和 `description`，返回异步任务 ID。
- `POST /api/feedback-analysis/feedback`：提交 Feedback Analyzer 的最终结论和证据校正。
- `GET /api/feedback-analysis/feedback?limit=50`：查看 Feedback Analyzer 的校正样本。

数据库只保存元数据、摘要、结构化结果、质量门禁和反馈，不保存原始 trace 或 bugreport 二进制文件。需要迁移或备份时复制整个 `data` 目录；如需改位置，可设置 `POWER_ANALYZER_HISTORY_DB` 环境变量。

技能注册说明见 `skills/README.md`，Feedback Analyzer 规则说明见 `skills/feedback-analyzer/SKILL.md`。

关闭启动窗口或按 `Ctrl+C` 可停止 Agent。再次启动时会清理 `8000`、`9998`、`9999` 的旧本地进程。
