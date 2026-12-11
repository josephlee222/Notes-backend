"""Live editing load: K shared notes of SIZE bytes, two editors each typing a character every 0.9 s.
Usage: python live.py K SIZE [SECONDS]   (needs seed.py first)"""
import asyncio, base64, json, os, random, sys, time, uuid

import httpx
from pycrdt import Doc, Text
B=os.environ.get('PERF_BASE','http://127.0.0.1:5000')
tok=json.load(open(os.environ.get('PERF_TOKENS','/tmp/perf-tokens.json')))
H=lambda u:{'Authorization':'Bearer '+tok[u]}
K=int(sys.argv[1]); SIZE=int(sys.argv[2]); DUR=float(sys.argv[3]) if len(sys.argv)>3 else 15
def pct(xs,p): xs=sorted(xs); return xs[min(len(xs)-1,int(len(xs)*p))] if xs else 0
async def editor(c,nid,user,lat,stop):
    cl=uuid.uuid4().hex[:16]; doc=Doc(); 
    r=(await c.post(f'/api/notes/{nid}/live',json={'client':cl},headers=H(user))).json()
    doc.apply_update(base64.b64decode(r['state'])); sess=r['session']; since=r['since']
    yc=doc.get('content',type=Text)
    while time.perf_counter()<stop:
        sv=doc.get_state()
        pos=random.randint(0,len(str(yc))); yc.insert(pos,'x')
        upd=base64.b64encode(doc.get_update(sv)).decode()
        t=time.perf_counter()
        r=await c.post(f'/api/notes/{nid}/live',json={'client':cl,'session':sess,'since':since,'updates':[upd],'cursor':None},headers=H(user))
        lat.append((time.perf_counter()-t)*1000)
        if r.status_code!=200: print('err',r.status_code,r.text[:100]); continue
        j=r.json(); since=j['since']
        for u in j['updates']: doc.apply_update(base64.b64decode(u))
        if 'state' in j and j['state']: doc.apply_update(base64.b64decode(j['state']))
        await asyncio.sleep(0.9)
async def main():
    async with httpx.AsyncClient(base_url=B,timeout=60,limits=httpx.Limits(max_connections=500)) as c:
        ids=[]
        body=('lorem ipsum dolor sit amet '*(SIZE//27+1))[:SIZE]
        for i in range(K):
            nid=str(uuid.uuid4()); ids.append(nid)
            await c.post('/api/notes',json={'id':nid,'title':f'live {i}','content':body},headers=H('ana'))
            await c.post(f'/api/notes/{nid}/collaborators',json={'username':'b-ben','permission':'edit'},headers=H('ana'))
        lat=[]; stop=time.perf_counter()+DUR
        await asyncio.gather(*[editor(c,n,u,lat,stop) for n in ids for u in ('ana','ben')])
        print(f'live: {K} notes x2 editors, {SIZE/1000:.0f} KB note: {len(lat)/DUR:6.1f} polls/s  p50 {pct(lat,.5):6.1f}ms p95 {pct(lat,.95):6.1f}ms p99 {pct(lat,.99):6.1f}ms')
asyncio.run(main())
