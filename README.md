# Moect MCP

Windows x64 上的微信历史查询、跨会话分析和可见窗口同步。只注册一个 Codex MCP 服务 `moect`。只读查询聊天，不发微信消息。

## 换电脑安装

在能访问本仓库的 GitHub 账号下，把下面这句话发给 Codex。

> 请安装 https://github.com/rfdiosuao/moect-mcp ，在 Windows 上下载仓库后运行 install.ps1，确认 moect 注册成功且列出 15 个工具。检查 history_status，若 Moect 尚未连接微信请告诉我，不要将空结果当成没有聊天记录。

也可下载 [v2.0.0 源码 ZIP](https://github.com/rfdiosuao/moect-mcp/archive/refs/tags/v2.0.0.zip)，完整解压后双击 **install.cmd**。或在源码目录用 PowerShell 执行：

```powershell
.\install.ps1
```

- 先安装 Codex。安装器使用现有 uv 或下载并校验 Windows x64 的 uv，按锁文件准备 Python 3.11 环境，完成 stdio 握手、检查工具列表，再注册到 Codex。首次安装需要联网，成功后可移除解压目录。重新执行可更新。用 `-NoRegister` 只安装和自检。
- 历史数据来自 [Moect 桌面版](https://github.com/mofan6/Moect/releases)。在这台电脑上登录微信，在 Moect 连接微信并停留在「会话」页。已验证 Moect 1.4.1 中文界面。首次连接和换机迁移聊天记录需自行完成，安装包不含微信数据和 Moect 桌面端。
- 已在 Moect 打开的本地备份可用 `refresh_first=false` 离线分析。无需另一个源码目录或 MoectMCP.exe。只用窗口同步则不需要 Moect。
- 新建 Codex 对话加载工具。窗口同步默认不启动，按需说“开启微信窗口同步”。已运行的旧同步进程不被强制重启。

安装器会下载并校验约 51 MB 的中文模型。Windows OCR 依赖本机中文语言包。网络受限时可用 `-SkipModels` 先安装文字检索，再运行安装脚本补全模型。使用 `index_status` 查看状态。

## 试一试

> 刷新并建立索引，检查向量和附件的覆盖情况。对未完成的部分沿用同一 revision 接续。按意思找出客户表达“嫌贵”的对话，不限出现这个词，给出原话核对。

> 今天先跟进谁？列出到期的客户和对方仍在等回复的询价，排除已成交、暂停和不再联系的人。只生成清单。

> 先刷新，再分析最近 30 天所有单聊，查找“报价”“预算”“合同”。按命中消息数列出前 10 个会话，各给 2 个例子，标明快照时间。

> 用刚才的快照，结合命中处的上下文判断谁在询价。区分我说的和对方说的，无法判断就标注。不要发送消息。

> 查看上次游标之后的微信窗口变化，单独列出只有列表摘要的会话。

## 工具

| 工具 | 用途 |
| --- | --- |
| sync_index | 默认先刷新，按变化更新全文、单聊记录、识别结果和语义向量，返回今日候选数量 |
| index_status | 查看本地索引、模型状态、已识别数量及当前账号媒体导入目录 |
| search_history | 跨会话检索。exact 查连续子串，semantic 按意思查找 |
| customer_profile | 查看单聊的需求、预算线索、人工备注、原消息依据 |
| update_customer | 传入 session_id 和 revision 保存备注、人工阶段或约定时间，仅修改本机 |
| follow_up_today | 按北京时间和最新快照即时筛选跟进候选，附原因和证据 |
| analyze_media | 分批识别本地语音及图片文字，写回本机索引 |
| history_status | 查询快照来源、导入时间和版本。导入时间不代表消息覆盖到该时刻 |
| refresh_history | 调用桌面端「重新连接并整理微信」，等待同账号新快照，默认最多 45 秒，可设 5–180 秒 |
| analyze_history | 默认先刷新。按会话、类别、日期和关键词批量分析 |
| list_conversations | 按名称或 ID 查找，使用 next_offset 翻页 |
| read_messages | 单会话按发送者或正文查找，从最近一页向前读，每页最多 50 条 |
| sync_status | 窗口同步状态、最近成功时间和事件游标 |
| set_sync | enabled=true 启动、false 停止本机窗口轮询 |
| read_updates | 传入 after，上次结果的 next_cursor 可接续。gap=true 表示部分事件已过期 |

批量分析调用示例：

```json
{
  "category": "friend",
  "keywords": ["报价", "预算", "合同"],
  "start": "2026-12-01",
  "end": "2026-12-15",
  "top": 10,
  "samples": 2,
  "refresh_first": true
}
```

时间按北京时间，含首尾日期。category 可选 all、friend、group、official、other。省略 session_ids 覆盖选定分类全部会话，也可指定最多 1000 个 ID。首次分析建立 SQLite FTS5 全文索引。之后复用索引聚合，一次匹配最多 20 个不区分大小写的子串，按**含该词的消息条数**统计。多个词同时命中一条消息，matched 只加一，by_keyword 分别加一。计数含双方发言，按源库记录统计。可用 direction=incoming 只统计对方。已识别的语音和图片文字也会进入搜索与统计，read_messages 保持原始消息展示。

top 只限制输出的会话数，最多 50。samples 每个会话取最近 0–3 个命中样本，每条截取命中附近约 240 字符。完整上下文用 read_messages 核对。大库可按不重叠的日期分段处理，复用快照避免重复刷新。

同批分析第一次用默认参数，后续传 `refresh_first=false` 和返回的 `revision`。单独查最新记录先用 refresh_history，再向 list_conversations、read_messages 传同一 revision。读取中切换快照会报错。刷新超时不自动回退，先检查 Moect 任务和 history_status。客户端调用超时需覆盖刷新和分析的总时间。

## 刷新与分析

先调用 `sync_index`。新快照会复核消息库页面及变化记录，包含补录、删除和旧消息改写。快照仍有 WAL 或不支持分块校验时逐条核对。首次建库需解析历史，耗时高于后续查询。用 `recheck=true` 可逐行复核。精确查询按 Unicode 字符位置匹配，支持单字和双字。相同统计会复用最近 64 份结果，正文或识别结果变化时失效。

`sync_index` 默认用约 8 秒补媒体、10 秒补语义向量，按批次边界停止。语义检索和媒体识别都可用相同 revision 接续。检查 semantic.remaining 和 media 中的 pending。向量按文本去重，取前 512 个字符；结果是相似度排序，需再看上下文。全文检索不受这个长度限制。semantic 模式按会话折叠相同文本。模型在本机运行，查询不向模型服务发送聊天。

单聊记录仅把可判断方向的对方原始文字作为需求和预算线索。自动阶段是规则推测，不能确认收款或成交。人工备注和日期随账号保留；won、lost、paused 不进队列，auto 恢复自动判断，follow_at 传空字符串清除日期。今日清单在请求或同步时计算，不定时推送，不自动发微信。

## 图片和语音

`analyze_media` 使用已发布的 Moect 预览、语音库及当前账号导出的文件。支持中文 SILK、OPUS_RAW_V1、PCM WAV 语音及本机 Windows OCR。只提取图片文字，不描述画面。未找到、未识别、失败分别报告，消息占位符不能代替附件。

有导出的图片时，按 `index_status` 返回的 media_import_dir 建目录。将附件和对应的 Moect JSONL 放在其中，保留原相对路径，把 JSONL 命名为 media-map.jsonl。也可以自己制作 media-map.jsonl，每行一条：

```json
{"session_id":"示例会话ID","message_id":"123456789","kind":"image","path":"images/example.png"}
```

按账号分开导入，使用真实会话 ID 和字符串消息 ID。补充附件后调用 `analyze_media(kind="image", retry=true)`。识别会标注 ocr 或 asr，可能有错字。语音限 120 秒，图片限 32 MiB 和 2400 万像素。

## 数据与维护

- 本地全文、向量、转写和手工备注保存在 `%LOCALAPPDATA%\MoectMCP\indexes` 的分账号明文数据库。安装包、仓库都不包含这些数据。离线备份按来源路径隔离。不要删除有手工备注的索引。

- 安装目录为 `%LOCALAPPDATA%\MoectMCP\versions`，窗口数据默认在 `%LOCALAPPDATA%\MoectMCP\data`。升级会沿用已识别的 wechat-reader 数据目录，也可用 `-LiveDataDir` 指定绝对路径。沿用旧目录时请保留该数据目录。
- 窗口轮询约每 5 秒一次，首次采样作为基准。本地明文保留最近 1000 条变化。列表出现、翻页、自发消息都可能被记录，隐藏窗口和两次采样间的变化可能漏掉。显示名不能唯一识别好友。窗口数据不写回历史库。切换账号前停止轮询并隔离旧数据。重启电脑后需重新开启轮询。
- 默认没有外发提醒。若沿用已配置提醒的旧数据目录，保留原有 HTTPS 游标通知。对话内容仅作为数据，MCP 返回的查询结果会进入调用客户端。
- 仅开放指定会话时手动运行 `mcp_server.py --session ID`，可重复指定，此模式只提供两个历史只读工具。自定义 Moect 设置目录可用 `--data-dir`。
- 卸载前调用 set_sync(false) 停止轮询，再执行 `codex mcp remove moect`。本地数据保留。
- 开发验证使用 `uv sync --frozen`、`uv run --frozen python -m unittest -v` 和 `uv run --frozen python smoke.py`。测试使用合成快照，不需要微信账号。

用 `uv run --frozen python benchmark.py` 可生成 20 万条模拟消息，核对分库计数、关键词命中数并打印耗时。测试结束后自动清理模拟库。

[GPL-3.0](LICENSE) · [来源与修改说明](NOTICE.md)
