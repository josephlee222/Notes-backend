"""Live editing load over WebSocket: K shared notes of SIZE bytes, two editors each typing a character
every 0.9 s, as in live.py, but through the live server (live_server/).
Reports exchange time (typing -> server answer) and push time (typing -> the other editor has it).
Usage: python live_ws.py K SIZE [SECONDS]   (needs seed.py first; PERF_WS defaults to ws://127.0.0.1:8002)"""
import asyncio, base64, json, os, random, sys, time, uuid

import httpx
import websockets
from pycrdt import Doc, Text
B = os.environ.get('PERF_BASE', 'http://127.0.0.1:5000')
WS = os.environ.get('PERF_WS', 'ws://127.0.0.1:8002')
tok = json.load(open(os.environ.get('PERF_TOKENS', '/tmp/perf-tokens.json')))
H = lambda u: {'Authorization': 'Bearer ' + tok[u]}
K = int(sys.argv[1]); SIZE = int(sys.argv[2]); DUR = float(sys.argv[3]) if len(sys.argv) > 3 else 15
def pct(xs, p): xs = sorted(xs); return xs[min(len(xs) - 1, int(len(xs) * p))] if xs else 0


async def editor(nid, user, sent, ex_lat, push_lat, stop, ready):
    cl = uuid.uuid4().hex
    async with websockets.connect(f'{WS}/api/notes/{nid}/live/ws', max_size=None) as ws:
        await ws.send(json.dumps({'type': 'auth', 'token': tok[user], 'client': cl}))
        assert json.loads(await ws.recv())['type'] == 'ready'
        await ws.send(json.dumps({'type': 'exchange', 'id': 0, 'body': {'since': None, 'session': None, 'updates': []}}))
        doc = Doc(); waiting = {}; n = 0; since = None; sess = None

        async def reader():
            nonlocal since, sess
            while True:
                m = json.loads(await ws.recv())
                if m['type'] == 'exchange':
                    t0 = waiting.pop(m['id'], None)
                    if t0 is not None:
                        ex_lat.append((time.perf_counter() - t0) * 1000)
                    if not m['ok']:
                        print('err', m); continue
                    r = m['res']
                    if r.get('state'): doc.apply_update(base64.b64decode(r['state']))
                    for u in r['updates']: doc.apply_update(base64.b64decode(u))
                    since = r['since'] if since is None else max(since, r['since']); sess = r['session']
                elif m['type'] == 'push':
                    now = time.perf_counter()
                    if m.get('state'): doc.apply_update(base64.b64decode(m['state']))
                    for u in m['updates']: doc.apply_update(base64.b64decode(u))
                    since = max(since or 0, m['since'])
                    # The other editor's latest keystroke on this note.
                    t0 = sent.get((nid, 'ben' if user == 'ana' else 'ana'))
                    if t0 and m['updates']:
                        push_lat.append((now - t0) * 1000); sent.pop((nid, 'ben' if user == 'ana' else 'ana'), None)
        rt = asyncio.create_task(reader())
        while sess is None: await asyncio.sleep(0.01)
        ready.append(1)
        while len(ready) < 2 * K: await asyncio.sleep(0.05)
        await asyncio.sleep(random.random() * 0.9)
        yc = doc.get('content', type=Text)
        while time.perf_counter() < stop:
            sv = doc.get_state(); yc.insert(random.randint(0, len(str(yc))), 'x')
            upd = base64.b64encode(doc.get_update(sv)).decode()
            n += 1; t = time.perf_counter(); waiting[n] = t; sent[(nid, user)] = t
            await ws.send(json.dumps({'type': 'exchange', 'id': n,
                                      'body': {'session': sess, 'since': since, 'updates': [upd], 'cursor': None}}))
            await asyncio.sleep(0.9)
        await asyncio.sleep(1)
        rt.cancel()


def cpu(pattern):
    total = 0.0
    for pid in os.listdir('/proc'):
        if not pid.isdigit(): continue
        try:
            cmd = open(f'/proc/{pid}/cmdline', 'rb').read().replace(b'\0', b' ').decode()
            if pattern in cmd:
                f = open(f'/proc/{pid}/stat').read().rsplit(')', 1)[1].split()
                total += (int(f[11]) + int(f[12])) / os.sysconf('SC_CLK_TCK')
        except OSError:
            pass
    return total


async def main():
    async with httpx.AsyncClient(base_url=B, timeout=60) as c:
        ids = []
        body = ('lorem ipsum dolor sit amet ' * (SIZE // 27 + 1))[:SIZE]
        for i in range(K):
            nid = str(uuid.uuid4()); ids.append(nid)
            await c.post('/api/notes', json={'id': nid, 'title': f'live ws {i}', 'content': body}, headers=H('ana'))
            await c.post(f'/api/notes/{nid}/collaborators', json={'username': 'b-ben', 'permission': 'edit'}, headers=H('ana'))
    ex, push, sent, ready = [], [], {}, []
    stop = time.perf_counter() + DUR + 3
    c0 = cpu('live_server.asgi'); g0 = cpu('gunicorn')
    t0 = time.perf_counter()
    await asyncio.gather(*[editor(n, u, sent, ex, push, stop, ready) for n in ids for u in ('ana', 'ben')])
    wall = time.perf_counter() - t0
    c1 = cpu('live_server.asgi'); g1 = cpu('gunicorn')
    print(f'live ws: {K} notes x2 editors, {SIZE/1000:.0f} KB note: {len(ex)/DUR:6.1f} edits/s  exchange p50 {pct(ex,.5):6.1f} '
          f'p95 {pct(ex,.95):6.1f}ms  push p50 {pct(push,.5):6.1f} p95 {pct(push,.95):6.1f}ms  '
          f'live server CPU {100*(c1-c0)/wall:4.0f}%  gunicorn CPU {100*(g1-g0)/wall:4.0f}%')
asyncio.run(main())
