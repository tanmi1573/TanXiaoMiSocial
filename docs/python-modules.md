# Python 模块与功能索引

[返回项目 README](../README.md)

谭小迷社交器是一个 Windows 桌面程序。无子命令启动时，[main.py](../main.py) 打开 PySide6 界面。使用子命令时，同一个入口负责导入、查询、统计和报告等操作。桌面界面的视觉功能通过 Windows 微信窗口截图和本机中文 OCR 读取可见内容。

## 按功能找代码

| 功能 | 从哪里进入 | 实现与输出 |
| --- | --- | --- |
| 聊天与朋友圈导入 | 「聊天记录」或「朋友圈归档」的「导入 JSON」，命令行 `import` | [sources/files.py](../sources/files.py) 解析 JSON、JSONL 和 Moect 导出，预览账号、时间范围和跳过条目。[storage/__init__.py](../storage/__init__.py) 写入 SQLite，同一份数据再次导入时去重。 |
| 筛选、统计和原文导出 | 两个归档页，命令行 `list`、`search`、`context`、`stats`、`export` | [ui/archive.py](../ui/archive.py) 处理界面筛选和记录详情。[storage/__init__.py](../storage/__init__.py) 查找原文和前后文，[services/reports.py](../services/reports.py) 聚合统计并导出 JSON 或 Markdown。 |
| 朋友圈预览、点赞与归档 | 「视觉朋友圈」 | [ui/vision.py](../ui/vision.py) 提供截图预览、选中操作和账号选择。[services/visual_moments.py](../services/visual_moments.py) 从画面定位动态、核对点赞菜单、处理连续滚动和停止条件，并按配置保存截图和结果。 |
| 聊天截图采集与校对 | 「视觉聊天输出」 | [services/visual_chat.py](../services/visual_chat.py) 建议裁剪区，识别气泡和时间行，合并翻页重叠消息。[ui/vision.py](../ui/vision.py) 保存可重开的记录，支持人工校对及 Markdown、TXT、JSON 导出。 |
| 文字周报与 AI 摘要 | 归档页「报告」、设置页连接测试，命令行 `weekly`、`summary` | [services/reports.py](../services/reports.py) 在本机按关键词生成朋友圈周报，或向所选模型请求结构化摘要。摘要保留原文编号，报告由 [storage/__init__.py](../storage/__init__.py) 保存并按账号查看历史。 |
| 好友核验 | 「好友核验」 | [storage/__init__.py](../storage/__init__.py) 在导入聊天时提取好友验证和消息拒收等系统提示，[ui/archive.py](../ui/archive.py) 展示待复核状态、提示时间和原文。 |
| Windows 微信控件检查 | 命令行 `inspect-ui` | [sources/windows.py](../sources/windows.py) 枚举微信客户端及其公开的无障碍控件，方便排查窗口和控件配置。 |

在线 AI 摘要会把筛选后的正文及引用编号、作者、时间和会话或动态标题发给确认框中的服务。设置页的连接测试使用固定虚构消息。本地 Ollama 在本机处理摘要，文字周报由本地代码生成。

## Python 文件索引

| 文件 | 职责 |
| --- | --- |
| [main.py](../main.py) | 解析命令行参数，分发各子命令，无子命令时启动桌面界面。 |
| [branding.py](../branding.py) | 集中定义产品名称及打包程序名称。 |
| [ui/__init__.py](../ui/__init__.py) | 导出桌面应用初始化、运行和冒烟测试入口。 |
| [ui/window.py](../ui/window.py) | 管理主窗口、页面导航、顶部归档账号、托盘、AI 设置和后台任务。 |
| [ui/archive.py](../ui/archive.py) | 聊天与朋友圈归档页面，负责筛选、统计、报告、上下文入口和好友核验界面。 |
| [ui/vision.py](../ui/vision.py) | 视觉朋友圈与视觉聊天页面，负责确认框、裁剪、采集结果展示、账号选择和聊天校对交互。 |
| [ui/theme.py](../ui/theme.py) | 设置 Qt 配色、样式和应用图标。 |
| [ui/widgets.py](../ui/widgets.py) | 共享按钮、标签、表格和卡片布局。 |
| [services/visual_moments.py](../services/visual_moments.py) | 动态识别、菜单状态校验、点赞复核、自适应下滑、停点匹配和截图归档。 |
| [services/visual_chat.py](../services/visual_chat.py) | 聊天裁剪、气泡及时间行识别、向上翻页、重叠合并和多格式输出。 |
| [services/reports.py](../services/reports.py) | 统计与覆盖范围、结构化摘要、文字周报、引用校验和文件写入。 |
| [services/likes.py](../services/likes.py) | 控件适配流程中的白名单、任务状态和复核逻辑。桌面「视觉朋友圈」由 `visual_moments.py` 执行。 |
| [services/__init__.py](../services/__init__.py) | 服务包入口。 |
| [sources/files.py](../sources/files.py) | 读取导出文件，将聊天、动态、附件引用及时间转换为统一记录。 |
| [sources/vision.py](../sources/vision.py) | 微信窗口绑定、截图、鼠标操作和 Windows 中文 OCR，供两个视觉服务共用。 |
| [sources/windows.py](../sources/windows.py) | Windows 微信进程和窗口探测、UI Automation 控件检查与适配。 |
| [sources/__init__.py](../sources/__init__.py) | 数据来源与系统适配包入口。 |
| [storage/__init__.py](../storage/__init__.py) | 定义归档记录、筛选条件和 SQLite 读写，保存账号、报告及视觉聊天记录。 |
| [tests/test_visual.py](../tests/test_visual.py) | 视觉候选、点赞状态和停止条件、聊天翻页去重、校对保存等回归测试。 |
| [tests/test_workflows.py](../tests/test_workflows.py) | 导入去重、查询导出、报告账号隔离、AI 模拟接口和好友核验证据等流程测试。 |

## 数据保存位置

程序默认使用 `%LOCALAPPDATA%\WeChatAssistant\`。从窗口右上角的「打开数据目录」可以进入实际目录。

| 本地数据 | 内容 |
| --- | --- |
| `archive.sqlite3` | 导入的聊天与朋友圈记录、归档账号、历史报告和已保存的视觉聊天记录。 |
| `settings.ini` | 界面与 AI 服务配置、视觉朋友圈所选账号和点赞停点。设置页输入的 API 密钥仅保留在当前进程内。 |
| `visual-moments/` | 视觉朋友圈保存的截图，归档记录保留截图路径。 |

视觉聊天保存到「视觉聊天输出」的「本机聊天记录」，可以重开、校对和导出。「聊天记录」页面展示导入的聊天归档。视觉采集的朋友圈动态则可以直接在「朋友圈归档」按账号查看。

## 验证入口

使用 [examples/moect-chat.json](../examples/moect-chat.json) 和 [examples/moect-moments.json](../examples/moect-moments.json) 可以验证预览、导入、筛选和报告流程。开发时可在 PowerShell 中先设置独立数据目录。

```powershell
$env:TANXIAOMI_SOCIAL_DATA = Join-Path $PWD "data"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe main.py --smoke-test --windows --ocr
```

回归测试包含本机模拟 HTTP 接口和合成画面。带 `--ocr` 的冒烟测试调用 Windows 中文 OCR。微信窗口截图、滚动和实际点赞可在桌面应用中按 [README 的操作说明](../README.md) 验证。
