"""Seed perf accounts: b-ana (300 notes), b-ben (20), b-big (PERF_BIG, default 2000) and a note ana shares
with ben. Writes their tokens to PERF_TOKENS. Needs an admin account (PERF_ADMIN / PERF_ADMIN_PASSWORD)."""
import json
import os
import random

import httpx

B=os.environ.get('PERF_BASE','http://127.0.0.1:5000')+'/api'
c=httpx.Client(timeout=60)
def login(u,p): return c.post(B+'/auth/login',json={'username':u,'password':p}).json()['token']
at=login(os.environ.get('PERF_ADMIN','admin'),os.environ.get('PERF_ADMIN_PASSWORD','adminpass123'))
H=lambda t:{'Authorization':'Bearer '+t}
users={'ana':300,'ben':20,'big':int(os.environ.get('PERF_BIG','2000'))}
tok={}
for u in users:
    c.post(B+'/admin/users',json={'username':'b-'+u,'password':'benchpass123'},headers=H(at))
    tok[u]=login('b-'+u,'benchpass123')
random.seed(1)
words='alpha beta gamma delta meeting project groceries idea plan travel budget code review design sprint garden recipe book film music workout'.split()
def para(n): return ' '.join(random.choice(words) for _ in range(n)).capitalize()+'.'
labels=['Work','Home','Ideas','Travel','Work/Projects','Recipes']
def content(i):
    k=i%6
    if k==0: return '\n'.join(f'- [{"x" if random.random()<.3 else " "}] {para(4)}' for _ in range(random.randint(3,12)))
    if k==1: return f'## {para(3)}\n\n{para(40)}\n\n```python\ndef f(x):\n    return x*{i}\n```\n\n{para(30)}'
    if k==2: return '\n\n'.join(para(random.randint(20,80)) for _ in range(random.randint(2,8)))
    if k==5 and i%60==5: return '\n\n'.join(para(80) for _ in range(120))  # ~50 KB note
    return para(random.randint(5,60))
for u,n in users.items():
    for i in range(n):
        r=c.post(B+'/notes',json={'title':f'Note {i} {para(2)}','content':content(i),'tags':random.sample(labels,random.randint(0,2)),'pinned':i<4},headers=H(tok[u]))
        assert r.status_code==201,r.text
# shared note: ana shares one with ben (edit)
r=c.post(B+'/notes',json={'id':'00000000-0000-4000-8000-0000000000a2','title':'Shared live','content':'hello'},headers=H(tok['ana']))
print(c.post(B+'/notes/00000000-0000-4000-8000-0000000000a2/collaborators',json={'username':'b-ben','permission':'edit'},headers=H(tok['ana'])).status_code)
json.dump(tok,open(os.environ.get('PERF_TOKENS','/tmp/perf-tokens.json'),'w'))
print('ok')
