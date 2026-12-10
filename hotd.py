#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hotd — خادم الآلة الساخنة.

الفكرة: بدل أن يُقلع عامل جديد لكل أمر (أربعون ثانية فأكثر)، يعمل هذا
الخادم مرة واحدة ويبقى حيّاً، فيصير كل أمر تالٍ نداء HTTP عادياً.
يحافظ على جلسة bash واحدة، فـ cd ومتغيّرات البيئة والحزم المثبّتة
تبقى بين الأوامر، تماماً كما لو كان المستخدم جالساً أمام طرفية.
"""
import base64
import fcntl
import json
import os
import pty
import queue
import re
import shutil
import signal
import subprocess
import sys
import termios
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

WORK = os.environ.get('HOT_WORK', '/work')
TOKEN = os.environ.get('HOT_TOKEN', '')
IDLE_MAX = int(os.environ.get('HOT_IDLE', '1500'))      # خمول قبل الإغلاق
LIFE_MAX = int(os.environ.get('HOT_LIFE', '19800'))     # عمر الجلسة الأقصى
PORT = int(os.environ.get('HOT_PORT', '8099'))
MARK = '__HOT_END__'
MAX_OUT = 240000

STARTED = time.time()
LAST = time.time()
LOCK = threading.Lock()
STATS = {'cmds': 0, 'writes': 0, 'edits': 0, 'errors': 0}


# ───────────────────────── جلسة bash دائمة ─────────────────────────
class Shell(object):
    """طرفية واحدة تبقى مفتوحة؛ هي سرّ السرعة والحالة معاً."""

    def __init__(self):
        self.lock = threading.RLock()
        self.p = None
        self.fd = -1
        self.q = queue.Queue()
        self.spawn()

    def spawn(self):
        """طرفية زائفة لا أنبوب: الأنبوب يخزّن المخرجات بالكتل فتصل
           متأخرة، والطرفية تمرّرها سطراً سطراً لحظة كتابتها."""
        try:
            if self.p and self.p.poll() is None:
                self.p.kill()
        except Exception:
            pass
        if self.fd and self.fd > 0:
            try:
                os.close(self.fd)
            except Exception:
                pass
        env = dict(os.environ)
        env['PS1'] = ''
        env['TERM'] = 'dumb'
        env['DEBIAN_FRONTEND'] = 'noninteractive'
        env['PIP_DISABLE_PIP_VERSION_CHECK'] = '1'
        env['PYTHONUNBUFFERED'] = '1'
        env['HOME'] = env.get('HOME', '/root')
        master, slave = pty.openpty()

        def _pre():
            # جلسة جديدة + جعل الطرفية طرفيةَ تحكم، وإلا لم تصل مقاطعة
            # المستخدم (Ctrl+C) إلى الأمر العالق
            os.setsid()
            try:
                fcntl.ioctl(0, termios.TIOCSCTTY, 0)
            except Exception:
                pass

        self.p = subprocess.Popen(
            ['/bin/bash', '--noprofile', '--norc', '-s'],
            stdin=slave, stdout=slave, stderr=slave,
            cwd=WORK, env=env, bufsize=0, preexec_fn=_pre,
            close_fds=True)
        os.close(slave)
        self.fd = master
        self.q = queue.Queue()
        threading.Thread(target=self._pump, args=(master,),
                         daemon=True).start()
        # إطفاء الصدى أولاً، وإلا عاد كل أمر مكتوباً داخل مخرجاته
        self._send('stty -echo 2>/dev/null; cd ' + WORK
                   + '; export PS1=""; set +H')
        time.sleep(0.25)
        self._drain()

    def _send(self, s):
        os.write(self.fd, (s + '\n').encode('utf-8'))

    def _drain(self):
        while not self.q.empty():
            try:
                self.q.get_nowait()
            except Exception:
                break

    def _pump(self, fd):
        while True:
            try:
                b = os.read(fd, 65536)
            except OSError:
                break
            if not b:
                break
            self.q.put(b.decode('utf-8', 'replace'))

    def alive(self):
        return self.p is not None and self.p.poll() is None

    def kids(self, pid, depth=0):
        """أبناء الطرفية من ‎/proc‎: نقتل الأمر العالق وحده، لا الجلسة."""
        out = []
        if depth > 4:
            return out
        try:
            with open('/proc/%d/task/%d/children' % (pid, pid)) as f:
                for s in f.read().split():
                    k = int(s)
                    out.append(k)
                    out.extend(self.kids(k, depth + 1))
        except Exception:
            pass
        return out

    def interrupt(self):
        """bash غير التفاعلي بلا تحكّم بالمهام، فلا تكفيه إشارة واحدة:
           نُرسل المقاطعة ثم نقتل ما بقي حيّاً من أبنائه."""
        try:
            os.write(self.fd, b'\x03')
        except Exception:
            pass
        time.sleep(0.3)
        for k in self.kids(self.p.pid):
            for sig in (signal.SIGINT, signal.SIGKILL):
                try:
                    os.kill(k, sig)
                except Exception:
                    break
                time.sleep(0.05)

    def run(self, cmd, timeout):
        """ينفّذ أمراً ويعيد (المخرجات، الرمز، هل انتهت المهلة)."""
        with self.lock:
            if not self.alive():
                self.spawn()
            self._drain()
            tag = MARK + uuid.uuid4().hex[:8]
            try:
                self._send(cmd)
                self._send('printf "\\n%s %s\\n" ' + tag + ' "$?"')
            except Exception:
                self.spawn()
                return ('انقطعت الجلسة وأُعيد تشغيلها. أعد المحاولة.', 1, False)

            buf = []
            size = 0
            code = 0
            cut = False
            end = time.time() + timeout
            while True:
                left = end - time.time()
                if left <= 0:
                    cut = True
                    self.interrupt()
                    back = time.time() + 4
                    while time.time() < back:
                        try:
                            s = self.q.get(timeout=0.3)
                        except queue.Empty:
                            continue
                        if tag in s:
                            break
                    self._drain()
                    break
                try:
                    s = self.q.get(timeout=min(left, 0.5))
                except queue.Empty:
                    continue
                if tag in s:
                    m = re.search(re.escape(tag) + r'\s+(\d+)', s)
                    if m:
                        code = int(m.group(1))
                    pre = s.split(tag)[0]
                    if pre.strip():
                        buf.append(pre)
                    break
                size += len(s)
                if size < MAX_OUT:
                    buf.append(s)
                elif size < MAX_OUT + 200:
                    buf.append('\n… المخرجات طويلة، قُصّت هنا.\n')
            out = ''.join(buf).replace('\r\n', '\n')
            return (out, code, cut)


SH = Shell()


# ───────────────────────── أدوات الملفات ─────────────────────────
def safe(path):
    """لا خروج من مجلّد العمل: الإيجنت حرّ داخله، ممنوع خارجه."""
    p = os.path.normpath(os.path.join(WORK, path.lstrip('/')))
    if not (p == WORK or p.startswith(WORK + os.sep)):
        raise ValueError('مسار خارج مجلّد العمل: ' + path)
    return p


def tree(root, limit=900):
    """فهرس مختصر للمشروع: المسار والحجم، بلا ضجيج."""
    skip = {'.git', 'node_modules', '__pycache__', '.gradle', 'build',
            '.next', 'dist', 'venv', '.venv', '.cache', 'vendor'}
    out = []
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in skip and not d.startswith('.')]
        for f in sorted(files):
            if f.startswith('.'):
                continue
            full = os.path.join(base, f)
            try:
                sz = os.path.getsize(full)
            except OSError:
                continue
            out.append({'path': os.path.relpath(full, root), 'bytes': sz})
            if len(out) >= limit:
                return out
    return out


def do_exec(d):
    cmd = d.get('cmd', '')
    if not cmd.strip():
        return {'error': 'لا أمر'}
    to = min(int(d.get('timeout', 180)), 900)
    t0 = time.time()
    out, code, cut = SH.run(cmd, to)
    STATS['cmds'] += 1
    if code:
        STATS['errors'] += 1
    return {'out': out, 'code': code, 'timeout': cut,
            'ms': int((time.time() - t0) * 1000)}


def do_write(d):
    p = safe(d.get('path', ''))
    os.makedirs(os.path.dirname(p) or WORK, exist_ok=True)
    body = d.get('text')
    if body is None and d.get('b64'):
        body = base64.b64decode(d['b64']).decode('utf-8', 'replace')
    with open(p, 'w', encoding='utf-8') as f:
        f.write(body or '')
    STATS['writes'] += 1
    return {'ok': True, 'path': d.get('path'),
            'bytes': os.path.getsize(p),
            'lines': (body or '').count('\n') + 1}


def do_read(d):
    p = safe(d.get('path', ''))
    if not os.path.isfile(p):
        return {'error': 'لا يوجد ملف بهذا المسار: ' + d.get('path', '')}
    n = os.path.getsize(p)
    if n > 400000:
        return {'error': 'الملف أكبر من أن يُقرأ كاملاً (%d بايت)' % n}
    with open(p, 'r', encoding='utf-8', errors='replace') as f:
        t = f.read()
    a = int(d.get('from', 0))
    b = int(d.get('to', 0))
    if a or b:
        ls = t.split('\n')
        t = '\n'.join(ls[max(a - 1, 0): (b if b else len(ls))])
    return {'text': t, 'bytes': n, 'lines': t.count('\n') + 1}


def do_edit(d):
    """استبدال نصّي دقيق: يرفض إن لم يكن التطابق وحيداً."""
    p = safe(d.get('path', ''))
    if not os.path.isfile(p):
        return {'error': 'لا يوجد ملف بهذا المسار: ' + d.get('path', '')}
    with open(p, 'r', encoding='utf-8', errors='replace') as f:
        t = f.read()
    old = d.get('old', '')
    new = d.get('new', '')
    if not old:
        return {'error': 'النص القديم فارغ'}
    n = t.count(old)
    if n == 0:
        return {'error': 'لم أجد هذا النص في ' + d.get('path', '')
                         + '. اقرأ الملف أولاً وانسخ المقطع كما هو بحرفه.'}
    if n > 1 and not d.get('all'):
        return {'error': 'النص مكرّر %d مرات. وسّع المقطع ليصير وحيداً.' % n}
    bak = p + '.bak'
    shutil.copyfile(p, bak)
    t2 = t.replace(old, new) if d.get('all') else t.replace(old, new, 1)
    with open(p, 'w', encoding='utf-8') as f:
        f.write(t2)
    STATS['edits'] += 1
    i = t.index(old)
    return {'ok': True, 'path': d.get('path'), 'hits': n,
            'line': t[:i].count('\n') + 1,
            'bytes': len(t2.encode('utf-8'))}


def do_insert(d):
    p = safe(d.get('path', ''))
    if not os.path.isfile(p):
        return {'error': 'لا يوجد ملف بهذا المسار'}
    with open(p, 'r', encoding='utf-8', errors='replace') as f:
        ls = f.read().split('\n')
    at = int(d.get('line', 0))
    at = max(0, min(at, len(ls)))
    body = (d.get('text') or '').split('\n')
    ls[at:at] = body
    with open(p, 'w', encoding='utf-8') as f:
        f.write('\n'.join(ls))
    return {'ok': True, 'line': at, 'added': len(body)}


def do_undo(d):
    p = safe(d.get('path', ''))
    bak = p + '.bak'
    if not os.path.isfile(bak):
        return {'error': 'لا نسخة سابقة لهذا الملف'}
    shutil.copyfile(bak, p)
    return {'ok': True, 'path': d.get('path')}


def do_ls(d):
    root = safe(d.get('path', '')) if d.get('path') else WORK
    if not os.path.isdir(root):
        return {'error': 'لا مجلّد بهذا المسار'}
    return {'root': os.path.relpath(root, WORK), 'files': tree(root)}


def do_grep(d):
    pat = d.get('q', '')
    if not pat:
        return {'error': 'لا نمط بحث'}
    out, _, _ = SH.run(
        'grep -rn --binary-files=without-match -m 40 '
        '--exclude-dir=.git --exclude-dir=node_modules '
        + json.dumps(pat) + ' ' + (d.get('path') or '.') + ' | head -60',
        30)
    return {'hits': out}


def do_mv(d):
    a, b = safe(d.get('from', '')), safe(d.get('to', ''))
    os.makedirs(os.path.dirname(b) or WORK, exist_ok=True)
    shutil.move(a, b)
    return {'ok': True}


def do_rm(d):
    p = safe(d.get('path', ''))
    if os.path.isdir(p):
        shutil.rmtree(p)
    elif os.path.exists(p):
        os.remove(p)
    else:
        return {'error': 'لا شيء هنا'}
    return {'ok': True}


def do_stat(d):
    up = int(time.time() - STARTED)
    return {'up': up, 'idle': int(time.time() - LAST),
            'left': max(0, LIFE_MAX - up), 'work': WORK,
            'files': len(tree(WORK)), 'stats': dict(STATS)}


ROUTES = {
    'exec': do_exec, 'write': do_write, 'read': do_read, 'edit': do_edit,
    'insert': do_insert, 'undo': do_undo, 'ls': do_ls, 'grep': do_grep,
    'mv': do_mv, 'rm': do_rm, 'stat': do_stat,
}


# ──────────────────── قناة احتياطية عبر GitHub ────────────────────
# الأنفاق المجانية هشّة: كلاودفلير ردّ 429، وserveo أعطى رابط لوحته.
# فإضافةً إلى النفق نفتح قناة لا تحتاج نفقاً أصلاً: المستودع نفسه صندوق
# بريد. التطبيق يضع ملف طلب، والآلة تستطلع وتردّ بملف جواب. أبطأ من
# النفق بثانيتين، لكنه يعمل دائماً ما دام GitHub يعمل.
BUS_REPO = os.environ.get('BUS_REPO', '')
BUS_TOK = os.environ.get('BUS_TOK', '')
BUS_API = 'https://api.github.com/repos/%s/contents/bus' % BUS_REPO


def gh(method, url, body=None):
    import urllib.request
    import urllib.error
    rq = urllib.request.Request(url, method=method)
    rq.add_header('Authorization', 'Bearer ' + BUS_TOK)
    rq.add_header('Accept', 'application/vnd.github+json')
    rq.add_header('User-Agent', 'rev-hot')
    data = None
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        rq.add_header('Content-Type', 'application/json')
    try:
        with urllib.request.urlopen(rq, data, timeout=25) as r:
            raw = r.read().decode('utf-8')
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        return e.code, {}
    except Exception:
        return 0, {}


def bus_once():
    """جولة واحدة: اقرأ الطلبات المعلّقة، نفّذها، اكتب الأجوبة."""
    global LAST
    code, items = gh('GET', BUS_API + '/req')
    if code != 200 or not isinstance(items, list):
        return False
    did = False
    for it in items:
        name = it.get('name', '')
        if not name.endswith('.json'):
            continue
        rid = name[:-5]
        c2, blob = gh('GET', it.get('url', ''))
        if c2 != 200:
            continue
        try:
            raw = base64.b64decode(blob.get('content', '')).decode('utf-8')
            d = json.loads(raw)
        except Exception:
            d = {}
        # احذف الطلب أولاً: لو تعطّلت الآلة أثناء التنفيذ لا يُعاد الأمر
        gh('DELETE', BUS_API + '/req/' + name,
           {'message': 'req ' + rid, 'sha': it.get('sha', '')})
        LAST = time.time()
        fn = ROUTES.get(d.get('op', ''))
        if not fn:
            res = {'error': 'لا عملية باسم ' + str(d.get('op'))}
        elif TOKEN and d.get('t') != TOKEN:
            res = {'error': 'رمز غير صحيح'}
        else:
            try:
                res = fn(d)
            except Exception as e:
                res = {'error': '%s: %s' % (type(e).__name__, e)}
        txt = json.dumps(res, ensure_ascii=False)
        if len(txt) > 700000:
            res = {'error': 'الناتج أكبر من أن يمرّ عبر القناة؛ اكتبه '
                            'في ملف واقرأ منه بالتجزئة.'}
            txt = json.dumps(res, ensure_ascii=False)
        gh('PUT', BUS_API + '/res/' + name,
           {'message': 'res ' + rid,
            'content': base64.b64encode(txt.encode('utf-8')).decode()})
        did = True
        LAST = time.time()
    return did


def bus_loop():
    if not (BUS_REPO and BUS_TOK):
        return
    sys.stderr.write('قناة GitHub مفتوحة على %s\n' % BUS_REPO)
    hot = 0.0
    while True:
        try:
            if bus_once():
                hot = time.time()
        except Exception as e:
            sys.stderr.write('قناة: %s\n' % e)
        # استطلاع سريع بعد كل نشاط، وبطيء عند الهدوء، كي لا نستنفد
        # حصّة الخمسة آلاف طلب في الساعة
        gap = 0.9 if (time.time() - hot) < 120 else 3.0
        time.sleep(gap)


class H(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def reply(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(b)))
        self.end_headers()
        try:
            self.wfile.write(b)
        except Exception:
            pass

    def do_GET(self):
        if self.path.startswith('/ping'):
            self.reply(200, {'ok': True, 'up': int(time.time() - STARTED)})
        else:
            self.reply(404, {'error': 'لا مسار'})

    def do_POST(self):
        global LAST
        try:
            n = int(self.headers.get('Content-Length', 0))
            d = json.loads(self.rfile.read(n).decode('utf-8')) if n else {}
        except Exception as e:
            self.reply(400, {'error': 'طلب غير صالح: %s' % e})
            return
        if TOKEN and d.get('t') != TOKEN:
            self.reply(403, {'error': 'رمز غير صحيح'})
            return
        LAST = time.time()
        op = self.path.strip('/').split('?')[0]
        fn = ROUTES.get(op)
        if not fn:
            self.reply(404, {'error': 'لا عملية باسم ' + op})
            return
        try:
            self.reply(200, fn(d))
        except Exception as e:
            self.reply(200, {'error': '%s: %s' % (type(e).__name__, e)})


def reaper():
    """الآلة تغلق نفسها عند الخمول: الدقائق المجانية لا تُهدر."""
    while True:
        time.sleep(20)
        if time.time() - LAST > IDLE_MAX:
            sys.stderr.write('خمول طويل، إغلاق.\n')
            os._exit(0)
        if time.time() - STARTED > LIFE_MAX:
            sys.stderr.write('انتهى عمر الجلسة.\n')
            os._exit(0)


def main():
    os.makedirs(WORK, exist_ok=True)
    threading.Thread(target=reaper, daemon=True).start()
    threading.Thread(target=bus_loop, daemon=True).start()
    srv = ThreadingHTTPServer(('127.0.0.1', PORT), H)
    srv.daemon_threads = True
    sys.stderr.write('hotd يستمع على %d\n' % PORT)
    srv.serve_forever()


if __name__ == '__main__':
    main()
