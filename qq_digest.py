"""Local, read-only QQ group history and Markdown test runner."""
import argparse
import contextlib
import datetime as dt
import fcntl
import html
import hashlib
import hmac
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo('Asia/Shanghai')
PAGE_SIZE = 20
MAX_PAGES = 100

class CoverageError(ValueError):
    pass

class NativeHistory:
    """Only the two locally verified, read-only bridge methods."""
    endpoint = 'http://127.0.0.1:40654/rpc'
    page_size = PAGE_SIZE

    def page(self, group, anchor):
        peer = {'chatType': 2, 'peerUid': group, 'guildId': ''}
        method, args = (
            ('getAioFirstViewLatestMsgs', [PAGE_SIZE]) if anchor is None else
            ('getMsgsBySeqAndCount', [str(anchor), PAGE_SIZE, True, True])
        )
        request = urllib.request.Request(self.endpoint, data=json.dumps({
            'id': 1, 'method': 'MsgApi.' + method, 'params': [peer, *args],
        }).encode(), headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=10) as response:
            result = json.load(response)
        native = result.get('result')
        if (not result.get('ok') or not isinstance(native, dict) or
                native.get('result') != 0 or not isinstance(native.get('msgList'), list)):
            raise CoverageError('历史接口报错或返回格式异常')
        if len(native['msgList']) > PAGE_SIZE:
            raise CoverageError('历史接口返回超出页大小')
        return native['msgList']

def open_db(path):
    db = sqlite3.connect(path, timeout=15)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS messages (
      group_id TEXT NOT NULL, msg_id TEXT NOT NULL, seq INTEGER NOT NULL,
      sent INTEGER NOT NULL, text TEXT NOT NULL, types TEXT NOT NULL,
      PRIMARY KEY(group_id,msg_id));
    CREATE INDEX IF NOT EXISTS message_time ON messages(group_id,sent);
    CREATE TABLE IF NOT EXISTS capture (
      group_id TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
      oldest INTEGER, newest INTEGER, complete INTEGER NOT NULL, issue TEXT,
      PRIMARY KEY(group_id,start,end));
    CREATE TABLE IF NOT EXISTS report_progress (group_id TEXT PRIMARY KEY, through INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS report_runs (
      group_id TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
      saved INTEGER NOT NULL, complete INTEGER NOT NULL,
      PRIMARY KEY(group_id,start,end));
    """)
    return db

def accept_event(groups, event):
    return (event.get('post_type') == 'message' and event.get('message_type') == 'group'
            and str(event.get('group_id', '')) in groups)

def normalize(group, row):
    if not isinstance(row, dict) or str(row.get('peerUid')) != group or str(row.get('chatType')) != '2':
        raise CoverageError('历史响应的群号或会话类型不符')
    try:
        sequence, sent = int(row['msgSeq']), int(row['msgTime'])
        msg_id = str(row['msgId'])
        if sequence <= 0 or sent <= 0 or not re.fullmatch(r'[1-9][0-9]*',msg_id):
            raise ValueError
        elements = row['elements']
        if not isinstance(elements, list):
            raise ValueError
        text, types = [], set()
        for element in elements:
            kind = str(element.get('elementType', 'unknown'))
            if kind == '1':
                value = (element.get('textElement') or {}).get('content')
                if isinstance(value, str):
                    text.append(value)
            else:
                types.add(kind if kind.isdecimal() else 'unknown')
        return (group, msg_id, sequence, sent, ''.join(text), ','.join(sorted(types)))
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise CoverageError('历史记录缺少有效的标识、时间或类型') from exc

def collect(db, source, group, start, end):
    rows = {}
    anchor = oldest = newest = previous_oldest = None
    issue = None
    try:
        for _ in range(MAX_PAGES):
            raw = source.page(group, anchor)
            if not raw:
                raise CoverageError('提前遇到空页，未覆盖窗口起点')
            page = [normalize(group, item) for item in raw]
            page.sort(key=lambda m: m[2], reverse=True)
            high, low = page[0][2], page[-1][2]
            if anchor is not None and high > anchor:
                raise CoverageError('分页游标未前进')
            if len({m[1] for m in page}) != len(page):
                raise CoverageError('同一页返回重复 ID')
            for item in page:
                if item[1] in rows and rows[item[1]] != item:
                    raise CoverageError('同一消息 ID 返回冲突内容')
                rows[item[1]] = item
            oldest = min(item[3] for item in rows.values())
            newest = max(item[3] for item in rows.values())
            sequences = sorted({m[2] for m in page})
            if anchor is not None and high != anchor:
                raise CoverageError(f'分页游标缺口：请求游标 {anchor}，返回序号 {low}–{high}')
            gap = next(((a, b) for a, b in zip(sequences, sequences[1:]) if b - a != 1), None)
            if gap is not None:
                left, right = gap
                raise CoverageError(f'页内序号缺口 {left}→{right}，本页游标 {anchor}，返回序号 {low}–{high}')
            if previous_oldest is not None and max(item[3] for item in page)>previous_oldest:
                raise CoverageError('跨页消息时间与序列顺序不一致')
            if any(new[2]!=old[2] and new[3]<old[3] for new,old in zip(page,page[1:])):
                raise CoverageError('消息时间与序列顺序不一致')
            # A full native page may split system and chat records sharing the
            # last sequence. Re-read inclusively before moving past that seq.
            if (len(page)==getattr(source,'page_size',0) and
                    any(m[2]==low and m[3]>=start for m in page)):
                overlap = [normalize(group,item) for item in source.page(group,low)]
                if not overlap or max(m[2] for m in overlap)!=low:
                    raise CoverageError('历史页边界无法包含式复读')
                boundary = [m for m in overlap if m[2]==low]
                if not {m[1] for m in page if m[2]==low}.issubset({m[1] for m in boundary}):
                    raise CoverageError('历史页边界复读尚未覆盖已见记录')
                if len(boundary)==source.page_size:
                    raise CoverageError('同一消息序列占满边界页，覆盖未确认')
                for item in boundary:
                    if item[1] in rows and rows[item[1]]!=item:
                        raise CoverageError('历史页边界出现记录冲突')
                    rows[item[1]]=item
                oldest=min(item[3] for item in rows.values())
                newest=max(item[3] for item in rows.values())
            previous_oldest=min(m[3] for m in rows.values() if m[2]==low)
            if oldest < start:
                break
            if low == 1:
                raise CoverageError('已到可见序列起点，时间窗口边界未确认')
            anchor = low - 1
        else:
            raise CoverageError('到达最大页数，历史覆盖未完成')
    except CoverageError as exc:
        issue = str(exc)
    except (OSError, ValueError, TypeError):
        issue = '历史请求失败或响应无法读取'
    inserted = duplicates = 0
    with db:
        for item in rows.values():
            if not start <= item[3] < end:
                continue
            existing = db.execute('SELECT seq,sent,text,types FROM messages WHERE group_id=? AND msg_id=?', item[:2]).fetchone()
            if existing is not None:
                duplicates += 1
                if tuple(existing) != item[2:]:
                    issue = '历史记录与已入库记录冲突'
                continue
            db.execute('INSERT INTO messages VALUES (?,?,?,?,?,?)', item)
            inserted += 1
        db.execute('INSERT OR REPLACE INTO capture VALUES (?,?,?,?,?,?,?)',
                   (group,start,end,oldest,newest,int(issue is None),issue))
    return {'complete': issue is None,'issue': issue,'oldest': oldest,'newest': newest,
            'inserted': inserted,'duplicates': duplicates}

def safe_md(text):
    # Chat data is inert text. Escape markup and keep each record on one line.
    plain = ' '.join(html.escape(text).split())
    return re.sub(r'([\\`*_{}\[\]()#+!|:])', r'\\\1', plain)

def local_time(ts):
    return dt.datetime.fromtimestamp(ts,BEIJING)

DATE = re.compile(r'(?<!\d)\d{4}[-年]\d{1,2}[-月]\d{1,2}(?:日)?|今天|今日|明天|明日|后天|昨天')
RELATIVE = {'昨天':-1,'今天':0,'今日':0,'明天':1,'明日':1,'后天':2}

def explicit_date(text, sent):
    matches = DATE.findall(text)
    if len(matches) != 1:
        return None
    item = matches[0]
    if item in RELATIVE:
        return (local_time(sent).date()+dt.timedelta(days=RELATIVE[item])).isoformat()
    try:
        return dt.date(*map(int,re.findall(r'\d+',item))).isoformat()
    except ValueError:
        return None

def category(text):
    if re.search(r'我来|我负责|我会.{0,12}(提交|处理|发给)|需要我',text):
        return '需我核实的可能行动'
    if re.search(r'上课|调课|停课|作业|实验报告|截止|交作业',text):
        return '课程与作业'
    if re.search(r'通知|班会|签到|全体|集合|报名',text):
        return '班级通知'
    return '待核实'

def render(db, groups, start, end, outcomes):
    lines = ['# QQ 日报（测试）','',
             f'北京时间 {local_time(start):%Y-%m-%d %H:%M:%S} 至 {local_time(end):%Y-%m-%d %H:%M:%S}（不含结束时刻）','']
    for group,name in groups.items():
        lines.extend([f'## {safe_md(name)}',''])
        result = outcomes[group]
        if not result['complete']:
            lines.append(f"> 覆盖有缺口：{result['issue']}。待补窗口 {local_time(start):%m-%d %H:%M} 至 {local_time(end):%m-%d %H:%M}。")
            if result['oldest'] is not None:
                lines.append(f"> 已读的历史记录时间范围 {local_time(result['oldest']):%m-%d %H:%M:%S} 至 {local_time(result['newest']):%m-%d %H:%M:%S}。")
            lines.append('')
        categories = {}
        for row in db.execute('SELECT * FROM messages WHERE group_id=? AND sent>=? AND sent<? ORDER BY sent,seq,msg_id',(group,start,end)):
            text = row['text']
            label = category(text)
            when = explicit_date(text,row['sent'])
            text_hint = f' · 日期 {when}' if when else ''
            type_hint = f" · 非文字类型 {row['types']}，内容待核实" if row['types'] else ''
            categories.setdefault(label,[]).append(
                f"- **{safe_md(name)} · {local_time(row['sent']):%m-%d %H:%M:%S}** "
                f"{safe_md(text) or '无可读文字'}{text_hint}{type_hint}")
        if not categories:
            lines.extend(['本轮无消息。' if result['complete'] else '本轮尚未读到该群消息。',''])
        for label in ('课程与作业','班级通知','需我核实的可能行动','待核实'):
            if label in categories:
                lines.extend([f'### {label}','',*categories[label],''])
    return '\n'.join(lines)+'\n'

def save_report(path, content):
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,mode='w',encoding='utf-8',delete=False) as tmp:
        pending = Path(tmp.name)
        try:
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(pending,path)
        finally:
            pending.unlink(missing_ok=True)
    if path.read_text(encoding='utf-8') != content:
        raise OSError('日报读回不一致')
    with contextlib.ExitStack() as stack:
        fd = os.open(path.parent,os.O_RDONLY)
        stack.callback(os.close,fd)
        os.fsync(fd)

def run_round(db, source, groups, start, end, path, *, after_save=None):
    if not groups:
        return {}
    if end <= start:
        raise ValueError('结束时间必须晚于起点')
    outcomes = {}
    for group in groups:
        result = collect(db,source,group,start,end)
        progress = db.execute('SELECT through FROM report_progress WHERE group_id=?',(group,)).fetchone()
        pending = db.execute('''SELECT 1 FROM report_runs
            WHERE group_id=? AND end<=? AND complete=0
              AND NOT EXISTS (SELECT 1 FROM report_progress p
                              WHERE p.group_id=report_runs.group_id AND p.through>=report_runs.end)
            LIMIT 1''',(group,start)).fetchone()
        if pending or progress and start>progress[0]:
            result.update(complete=False,issue='前一处理窗口尚有缺口')
        outcomes[group] = result
    content = render(db,groups,start,end,outcomes)
    save_report(path,content)
    if after_save is not None:
        after_save(content)
    with db:
        for group,result in outcomes.items():
            db.execute('INSERT OR REPLACE INTO report_runs VALUES (?,?,?,?,?)',
                       (group,start,end,1,int(result['complete'])))
            if result['complete']:
                db.execute("""INSERT INTO report_progress VALUES (?,?)
                    ON CONFLICT(group_id) DO UPDATE SET through=max(through,excluded.through)""",(group,end))
    return outcomes

def load_groups(path):
    groups = json.loads(path.read_text()).get('groups',{})
    if not isinstance(groups,dict) or any(not re.fullmatch(r'[1-9]\d*',k) or not isinstance(v,str) or not v.strip() for k,v in groups.items()):
        raise ValueError('groups 必须是群号到群名的映射')
    return groups

def local_tree(root):
    root = root.resolve()
    parent = Path('/private/tmp').resolve()
    if not root.is_relative_to(parent) or root==parent:
        raise ValueError('真实测试数据仅允许保存到本机专用临时目录')
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise ValueError('测试状态目录须由当前用户持有且权限为 700')
    return root

def timestamp(value):
    parsed=dt.datetime.fromisoformat(value)
    return int((parsed if parsed.tzinfo else parsed.replace(tzinfo=BEIJING)).timestamp())

def serve_events(root, groups, lower, upper, token_path):
    token_path = token_path.resolve()
    if not token_path.is_relative_to(root) or token_path.stat().st_mode & 0o077:
        raise ValueError('事件密钥须位于本机测试状态目录且仅当前用户可读')
    token = token_path.read_text().strip().encode()
    if len(token) < 32:
        raise ValueError('测试事件密钥过短')
    pending = threading.Event()

    def worker():
        # Coalesce bursts. A failed pull stays visible in capture; fixed rounds
        # independently retry all allowed groups, including missed events.
        while True:
            pending.wait()
            pending.clear()
            end = min(upper,int(time.time())+1)
            if end <= lower:
                continue
            try:
                with (root/'run.lock').open('a') as lock:
                    fcntl.flock(lock,fcntl.LOCK_EX)
                    with contextlib.closing(open_db(root/'qq.sqlite')) as db:
                        for group in groups:
                            collect(db,NativeHistory(),group,lower,end)
            except (OSError,sqlite3.Error):
                print('实时采集写入失败，固定窗口可重试',flush=True)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def read_body(self):
            limit = 1048576
            if self.headers.get('Transfer-Encoding','').lower() == 'chunked':
                body = bytearray()
                while True:
                    header = self.rfile.readline(128)
                    if not header.endswith(b'\r\n'):
                        raise ValueError('Malformed chunk header')
                    length = int(header.split(b';',1)[0].strip(),16)
                    if length < 0 or length > limit-len(body):
                        raise ValueError('Body exceeds limit')
                    if length == 0:
                        if self.rfile.readline(128) != b'\r\n':
                            raise ValueError('Unexpected trailers')
                        return bytes(body)
                    chunk = self.rfile.read(length)
                    if len(chunk) != length or self.rfile.read(2) != b'\r\n':
                        raise ValueError('Incomplete chunk')
                    body.extend(chunk)
            length = int(self.headers.get('Content-Length',0))
            if not 0 < length <= limit:
                raise ValueError('Invalid body length')
            return self.rfile.read(length)

        def do_POST(self):
            if self.path != '/onebot':
                self.send_error(404)
                return
            self.connection.settimeout(3)
            try:
                body = self.read_body()
                signature = 'sha1=' + hmac.new(token,body,hashlib.sha1).hexdigest()
                if not hmac.compare_digest(self.headers.get('x-signature',''),signature):
                    self.send_error(401)
                    return
                event = json.loads(body)
                if not isinstance(event,dict):
                    raise ValueError('Invalid event')
            except (ValueError,TimeoutError):
                self.send_error(400)
                return
            if accept_event(groups,event):
                pending.set()
            self.send_response(200)
            self.send_header('Content-Type','application/json')
            self.send_header('Content-Length','2')
            self.end_headers()
            self.wfile.write(b'{}')

    with HTTPServer(('127.0.0.1',14654),Handler) as server:
        threading.Thread(target=worker,daemon=True).start()
        print('测试事件接收监听 127.0.0.1:14654',flush=True)
        server.serve_forever()

def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,required=True)
    parser.add_argument('--state-dir',type=Path,required=True)
    parser.add_argument('--test-group-only',action='store_true',required=True)
    parser.add_argument('--test-group-id',required=True,help='当前运行允许的唯一测试群编号')
    parser.add_argument('--listen-key',type=Path,help='仅运行本机单向事件接收')
    parser.add_argument('--start',required=True,type=timestamp)
    parser.add_argument('--end',required=True,type=timestamp)
    args=parser.parse_args()
    groups=load_groups(args.config)
    if not groups:
        print('白名单为空，未采集')
        return
    if set(groups) != {args.test_group_id}:
        parser.error('只允许使用显式指定的测试群')
    if args.end <= args.start:
        parser.error('结束时间必须晚于起点')
    if not args.listen_key and args.end > int(time.time()):
        parser.error('日报截止时间不能晚于当前时间')
    root=local_tree(args.state_dir)
    if args.listen_key:
        serve_events(root,groups,args.start,args.end,args.listen_key)
        return
    stamp=f'{local_time(args.start):%Y%m%dT%H%M%S}-{local_time(args.end):%Y%m%dT%H%M%S}'
    path=root/'reports'/f'{stamp}.md'
    with (root/'run.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        with contextlib.closing(open_db(root/'qq.sqlite')) as db:
            result=run_round(db,NativeHistory(),groups,args.start,args.end,path)
    print(json.dumps({'path':str(path),'groups':result},ensure_ascii=False))

if __name__ == '__main__':
    main()
