# 日报数据模型与重跑语义

日报把「读到哪些消息」「文件是否写出」和「窗口能不能算处理完成」分开记录。生成 Markdown 文件以后，仍可能存在需要补跑的来源缺口。

## 窗口和身份

窗口采用 **[start, end)**。开始秒计入本轮，结束秒留给下一轮。输出显示北京时间，内部使用 Unix 时间戳。来源对象提供 page(group, anchor)。每条历史记录需要有与请求一致的群号及会话类型，并能提供正常的消息 ID、序号与时间。

| SQLite 表 | 主键 | 用途 |
| --- | --- | --- |
| messages | group_id、msg_id | 保存窗口内已归一化的消息 |
| capture | group_id、start、end | 记录本轮取数边界、覆盖情况及原因 |
| report_runs | group_id、start、end | 记录文件保存与窗口完成状态 |
| report_progress | group_id | 保存各群已确认处理到的时间边界 |

分页按序号向过去读取。原生满页可能把共享同一个序号的记录切开，因此先用包含式游标重读页尾，再移动到更小序号。游标不匹配、序号缺口或提前空页会留下覆盖问题。去重键使用消息 ID，消息序号用于检测页边界。相同 ID 的内容与已存记录冲突时，原记录保留，当前覆盖标记为不完整。

## 提交顺序和故障恢复

~~~text
采集并提交消息与覆盖证据
    ↓
渲染、同目录临时文件、替换目标、读回
    ↓
调用可选的 after_save 回调
    ↓
在 SQLite 事务里登记报告和已完整覆盖的进度
~~~

| 发生了什么 | 检查什么 | 重跑建议 |
| --- | --- | --- |
| 前页没有返回预期序号 | capture.issue 和窗口边界 | 修复来源后用相同群和窗口补跑。 |
| Markdown 写出失败 | 目标文件及目录权限，report_progress 是否保持旧值 | 修复路径后重跑整轮，已入库消息可复用。 |
| Markdown 可读，但后续操作中断 | 文件内容、report_runs 与 report_progress | 重跑同一窗口，调用方需自行保证回调可重复执行。 |
| 后续窗口提示前一窗口有缺口 | 查未完成的 report_runs 与当前 through | 优先补最早未覆盖的窗口，再顺序复跑。 |

文件替换与 SQLite 事务分开提交。系统依靠重跑恢复两处状态，共享目录上的多进程与跨设备操作还没有验证。CLI 在本地状态目录使用进程锁。运行测试接入时必须同时指定 --test-group-only 和 --test-group-id，配置中只允许存在与该参数一致的一个测试群。

## 可复现证据

~~~sh
python3 -m unittest -v test_digest.DigestTest.test_full_page_rereads_shared_boundary
python3 -m unittest -v test_digest.DigestTest.test_write_failure_and_retry
python3 -m unittest -v test_digest.DigestTest.test_later_window_cannot_skip_incomplete_first_round
~~~

这三项分别覆盖共享序号、写失败后补跑、旧窗口缺口。 [完整的测试文件](../test_digest.py) · [SQLite 事务文档](https://sqlite.org/lang_transaction.html)
