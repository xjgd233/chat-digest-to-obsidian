# 聊天日报 → Obsidian

把指定群和时间窗口内的消息整理成 Markdown 日报。公开版可以用虚构消息离线跑一轮，观察增量读取、去重、写入和补跑如何配合。

![从消息历史到 Markdown 与处理进度的流程图](docs/images/workflow.svg)

## 先看实际输出

下面的内容由仓库里的演示程序直接生成，使用虚构消息和临时 SQLite 数据库。

~~~md
## 虚构项目群

### 待核实

- **虚构项目群 · 01-15 16:02:20** 示例提醒：请核对项目文档
- **虚构项目群 · 01-15 16:03:12** 示例公告：明天提交读书笔记 · 日期 2027-01-16
~~~

[查看完整演示输出](docs/demo-output.md)

## 快速开始

需要 Python 3.10+。当前实现使用 SQLite 和 POSIX 文件锁，可以在 macOS 或 Linux 上试用，无需安装第三方 Python 包。

~~~sh
git clone https://github.com/xjgd233/chat-digest-to-obsidian.git
cd chat-digest-to-obsidian
python3 demo.py
python3 -m unittest -v
~~~

如果想把演示输出拿到 Obsidian 里看，可运行 **python3 demo.py > demo-report.md**，再把生成的 Markdown 文件拖进一个测试 Vault。

## 为什么这么处理

| 层 | 做什么 | 遇到异常时 |
| --- | --- | --- |
| 消息来源 | 从指定群分页读取，按时间窗口过滤 | 页面停滞、缺口或错误可体现在覆盖结果中。 |
| 本地 SQLite | 归一化事件并按消息标识去重 | 同一窗口可以复跑，已经保存的消息不会重复计入。 |
| Markdown 输出 | 按群和类别输出，写入后读回验证 | 写入失败时可以重试该轮。 |
| 窗口进度 | 完整处理后才推进每个群的进度 | 前一个窗口尚有缺口时，后面的窗口不会把缺口盖过去。 |

日报用规则分类、识别部分明确日期。像「尽快」「回头交」这类含糊内容仍需要人核实。演示只使用本地模拟来源。目前包含实验性的 QQ 接入，微信接入和生产环境定时运行尚未随本版发布。

## 从代码看完整流程

- [演示入口](demo.py)准备测试消息和临时输出目录。
- [日报核心](qq_digest.py)处理查询、覆盖检查、渲染和进度。
- [测试](test_digest.py)覆盖分页边界、重复运行、写入失败、缺口恢复、指定群过滤和 Markdown 转义。

## 文档参考

[工程文档：架构、数据格式、故障恢复与验证](docs/architecture.md)

[PixelMate 的项目展示](https://github.com/xjgd233/PixelMate) · [shot-scraper 的命令与示例组织方式](https://github.com/simonw/shot-scraper)
