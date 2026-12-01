from pathlib import Path
from tempfile import TemporaryDirectory

from qq_digest import open_db, run_round
from test_digest import Source, row

base_time = 1_800_000_000

with TemporaryDirectory() as folder:
    root = Path(folder)
    report = root / "demo.md"
    db = open_db(root / "demo.sqlite")
    try:
        source = Source([
            row(3, base_time + 192, "示例公告：明天提交读书笔记"),
            row(2, base_time + 140, "示例提醒：请核对项目文档"),
            row(1, base_time + 90, "窗口开始前的消息"),
        ])
        run_round(db, source, {"12": "虚构项目群"}, base_time + 100, base_time + 200, report)
        print(report.read_text())
    finally:
        db.close()
