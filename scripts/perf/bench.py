"""Endpoint latency: one client at a time (p50/p95) and 32 clients at once (throughput).
Usage: python bench.py [name filter ...]      (needs seed.py first)
       python bench.py --smoke                 sequential run only; exits 1 if a p95 is over its budget"""
import asyncio, json, os, sys, time

import httpx
B=os.environ.get('PERF_BASE','http://127.0.0.1:5000')
tok=json.load(open(os.environ.get('PERF_TOKENS','/tmp/perf-tokens.json')))
H=lambda u:{'Authorization':'Bearer '+tok[u]}
SH='00000000-0000-4000-8000-0000000000a2'
def pct(xs,p): xs=sorted(xs); return xs[min(len(xs)-1,int(len(xs)*p))]
RESULTS={}
async def seq(c,name,fn,n=40):
    ts=[];size=0
    for i in range(n):
        t=time.perf_counter(); r=await fn(c,i); ts.append((time.perf_counter()-t)*1000); size=len(r.content)
        assert r.status_code<300,(name,r.status_code,r.text[:200])
    RESULTS[name]=pct(ts,.95)
    print(f'{name:34s} p50 {pct(ts,.5):7.1f}ms p95 {pct(ts,.95):7.1f}ms  size {size/1024:8.1f}KB',flush=True)
async def load(c,name,fn,conc=32,dur=6):
    end=time.perf_counter()+dur; ts=[]; errs=0
    async def w(k):
        nonlocal errs
        i=0
        while time.perf_counter()<end:
            t=time.perf_counter(); r=await fn(c,k*100000+i); i+=1
            ts.append((time.perf_counter()-t)*1000)
            if r.status_code>=300: errs+=1
    await asyncio.gather(*[w(k) for k in range(conc)])
    print(f'{name:34s} c={conc:3d} {len(ts)/dur:7.1f} req/s p50 {pct(ts,.5):7.1f}ms p95 {pct(ts,.95):7.1f}ms errs {errs}',flush=True)
# Generous p95 budgets (ms) for --smoke on a shared CI runner; today's numbers are 5 to 10x lower.
BUDGETS={'health':30,'auth/me':40,'delta sync (nothing new)':40,'get one note':40,'PUT note (edit)':60,
         'full sync 300 notes':150,'search q=garden 300':150,'live poll idle (since=top)':80}
since=None
async def main():
    global since
    async with httpx.AsyncClient(base_url=B,timeout=60,limits=httpx.Limits(max_connections=200)) as c:
        r=await c.get('/api/notes',params={'include_deleted':'true'},headers=H('ana')); since=r.json()['server_time']
        nid=r.json()['notes'][10]['id']; note=r.json()['notes'][10]
        tests={
         'health':lambda c,i:c.get('/api/health'),
         'config (no auth)':lambda c,i:c.get('/api/config'),
         'auth/me':lambda c,i:c.get('/api/auth/me',headers=H('ana')),
         'full sync 300 notes':lambda c,i:c.get('/api/notes',params={'include_deleted':'true'},headers=H('ana')),
         'full sync 2000 notes':lambda c,i:c.get('/api/notes',params={'include_deleted':'true'},headers=H('big')),
         'delta sync (nothing new)':lambda c,i:c.get('/api/notes',params={'since':since},headers=H('ana')),
         'delta sync 2000 (nothing new)':lambda c,i:c.get('/api/notes',params={'since':since},headers=H('big')),
         'get one note':lambda c,i:c.get(f'/api/notes/{nid}',headers=H('ana')),
         'PUT note (edit)':lambda c,i:c.put(f'/api/notes/{nid}',json={'title':note['title'],'content':note['content']+f' {i}'},headers=H('ana')),
         'search q=garden 300':lambda c,i:c.get('/api/notes',params={'q':'garden review'},headers=H('ana')),
         'search q=garden 2000':lambda c,i:c.get('/api/notes',params={'q':'garden review'},headers=H('big')),
         'graph 2000':lambda c,i:c.get('/api/graph',headers=H('big')),
         'comments list':lambda c,i:c.get(f'/api/notes/{SH}/comments',headers=H('ana')),
         'live poll idle (since=top)':None,
        }
        # live: join first
        r=await c.post(f'/api/notes/{SH}/live',json={'client':'benchclient01'},headers=H('ana')); lj=r.json()
        sess=lj['session']; top=lj['since']
        tests['live poll idle (since=top)']=lambda c,i:c.post(f'/api/notes/{SH}/live',json={'client':'benchclient01','session':sess,'since':top},headers=H('ana'))
        smoke='--smoke' in sys.argv
        only=[a for a in sys.argv[1:] if a!='--smoke']
        print('--- sequential, one client')
        for k,f in tests.items():
            if not only or any(o in k for o in only): await seq(c,k,f,n=15 if '2000' in k or 'graph' in k else 40)
        if smoke:
            over=[f'{k}: p95 {RESULTS[k]:.0f} ms > {b} ms' for k,b in BUDGETS.items() if k in RESULTS and RESULTS[k]>b]
            print('\n'.join(over) or 'all p95 within budget')
            sys.exit(1 if over else 0)
        print('--- concurrent load')
        for k in ['health','auth/me','delta sync (nothing new)','get one note','PUT note (edit)','live poll idle (since=top)','full sync 300 notes']:
            if not only or any(o in k for o in only): await load(c,k,tests[k],conc=32)
asyncio.run(main())
