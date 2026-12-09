import os,json,datetime as dt,random,sys,time,unicodedata
from pathlib import Path
import requests
TZ=dt.timezone(dt.timedelta(hours=3))
ROOT=Path(__file__).parent
BANK=ROOT/'questions.json'; STATE=ROOT/'state.json'
def norm(s): return ''.join(c for c in unicodedata.normalize('NFKC',s) if c.isalnum())
def load():
 q=json.loads(BANK.read_text()); s=json.loads(STATE.read_text()); assert len({x['id'] for x in q})==len(q); assert len({norm(x['question']) for x in q})==len(q)
 for x in q: assert len(x['options'])==4 and len(set(x['options']))==4 and 0<=x['correct']<4 and x['explanation']
 return q,s
def save(s):
 p=STATE.with_suffix('.tmp'); p.write_text(json.dumps(s,ensure_ascii=False,indent=2)); p.replace(STATE)
class Discord:
 def __init__(self):
  self.channel=os.environ['DISCORD_CHANNEL_ID']; self.http=requests.Session(); self.http.headers['Authorization']='Bot '+os.environ['DISCORD_BOT_TOKEN']; self.base='/channels/'+self.channel
 def call(self,method,path,**kw):
  for _ in range(6):
   r=self.http.request(method,'https://discord.com/api/v10'+path,timeout=30,**kw)
   if r.status_code==429: time.sleep(float(r.json()['retry_after'])+.2); continue
   r.raise_for_status(); return r.json() if r.content else None
  raise RuntimeError('Rate limit')
 def post(self,marker,text,poll=None):
  me=self.call('GET','/users/@me')['id']
  for m in self.call('GET',self.base+'/messages',params={'limit':100}):
   if m['author']['id']==me and m.get('content','').endswith('\n-# '+marker): return m
  body={'content':text+'\n-# '+marker,'allowed_mentions':{'parse':[]}}
  if poll: body['poll']=poll
  return self.call('POST',self.base+'/messages',json=body)
 def message(self,id): return self.call('GET',self.base+'/messages/'+id)
 def expire(self,id): return self.call('POST',self.base+'/polls/'+id+'/expire')
def publish(q,s,api,now):
 day=now.date().isoformat(); close=now.replace(hour=21,minute=0,second=0,microsecond=0)
 for slot,h in enumerate((9,12,15),1):
  key=f'{day}-{slot}'; start=now.replace(hour=h,minute=0,second=0,microsecond=0)
  if not start<=now<start+dt.timedelta(minutes=55): continue
  if key not in s['rounds']:
   used={r['question']['id'] for r in s['rounds'].values()}; texts={norm(r['question']['question']) for r in s['rounds'].values()}; available=[x for x in q if x['id'] not in used and norm(x['question']) not in texts]
   if not available: print('Question bank exhausted'); continue
   item=random.choice(available); options=item['options'][:]; random.shuffle(options)
   s['rounds'][key]={'day':day,'question':item,'options':options,'message':None,'revealed':False}; save(s)
  r=s['rounds'][key]
  if r['message']: continue
  item=r['question']; duration=21-h
  m=api.post('quiz:'+key,f'## 🧠 الديوانية | تحدي المستثمر\n**السؤال {slot} | {item["category"]}**\n\nشارك بإجابتك! تُنشر الإجابات مع الشرح مساءً.\nالديوانية | تعلم واستثمر بوعي',{'question':{'text':item['question']},'answers':[{'poll_media':{'text':o}} for o in r['options']],'duration':duration,'allow_multiselect':False,'layout_type':1})
  r['message']=m['id']; save(s)
def settle(s,api,now):
 for day in sorted({r['day'] for r in s['rounds'].values()}):
  close=dt.datetime.combine(dt.date.fromisoformat(day),dt.time(21),TZ)
  if now<close: continue
  rows=[(k,r) for k,r in sorted(s['rounds'].items()) if r['day']==day and r['message']]
  if not rows or all(r['revealed'] for _,r in rows): continue
  ready=True
  for k,r in rows:
   m=api.message(r['message']); p=m['poll']
   if not p.get('results',{}).get('is_finalized'):
    if dt.datetime.fromisoformat(p['expiry'].replace('Z','+00:00'))>now: api.expire(r['message'])
    ready=False
  if not ready or now<close+dt.timedelta(minutes=17): continue
  text='## 🧠 الديوانية | إجابات تحدي المستثمر\n'+day+'\n'
  for k,r in rows:
   x=r['question']; text+=f'\n**{x["question"]}**\n✅ {x["options"][x["correct"]]}\n💡 {x["explanation"]}\n'
  text+='\nنلتقي مع أسئلة جديدة! 💚'
  if len(text)>1850: raise RuntimeError('Answer message too long')
  api.post('quiz-results:'+day,text)
  for _,r in rows: r['revealed']=True
  save(s)
def main():
 q,s=load(); print('Validated question count:',len(q)); mode=sys.argv[1] if len(sys.argv)>1 else 'live'
 if mode=='test': return
 api=Discord(); now=dt.datetime.now(TZ)
 if mode=='test-poll':
  api.post('quiz-test:'+now.isoformat(),'🧪 اختبار تقني لا يدخل ضمن أسئلة اليوم.',{'question':{'text':'كم يساوي 2 + 2؟'},'answers':[{'poll_media':{'text':x}} for x in ['3','4','5','6']],'duration':1,'allow_multiselect':False,'layout_type':1}); return
 if mode=='test-results':
  me=api.call('GET','/users/@me')['id']; messages=api.call('GET',api.base+'/messages',params={'limit':100}); m=next(x for x in messages if x['author']['id']==me and '\n-# quiz-test:' in x.get('content',''))
  if not m['poll'].get('results',{}).get('is_finalized'):
   if dt.datetime.fromisoformat(m['poll']['expiry'].replace('Z','+00:00'))>now: api.expire(m['id'])
   for _ in range(12):
    if api.message(m['id'])['poll'].get('results',{}).get('is_finalized'): break
    time.sleep(5)
   else: raise RuntimeError('Poll not finalized; retry')
  api.post('quiz-test-result:'+m['id'],'🧪 الإجابة الصحيحة: 4. لأن جمع 2 و2 يساوي 4.'); return
 if mode!='live': raise ValueError(mode)
 publish(q,s,api,now); settle(s,api,now)
if __name__=='__main__': main()
