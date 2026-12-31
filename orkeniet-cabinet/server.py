import os, json, hmac, hashlib, secrets, time, random, re, threading, gzip, base64
from collections import defaultdict, deque
from flask import Flask, request, jsonify, send_from_directory
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

app=Flask(__name__,static_folder=None)
app.config['MAX_CONTENT_LENGTH']=20000
ROOT=os.path.dirname(os.path.abspath(__file__))
BANK=json.loads(open(os.path.join(ROOT,'questions.json'),encoding='utf-8').read())
DB=os.environ.get('DATABASE_URL','')
ADMIN=os.environ.get('ADMIN_SECRET','')
try: KEY=json.loads(os.environ.get('ANSWER_KEY','[]'))
except ValueError: KEY=[]
# Private draft banks: only the list of profile names and an attempt's questions are returned.
PACK=None
PACK_ERROR=False
try:
    parts=sorted(k for k in os.environ if re.fullmatch(r'BANK_PACK_[0-9]{2}',k))
    if parts:
        PACK=json.loads(gzip.decompress(base64.b64decode(''.join(os.environ[k] for k in parts))))
        assert len(PACK['general'])==8 and len(PACK['profiles'])>=1
        for pid,p in PACK['profiles'].items():
            assert len(p['questions'])==12 and isinstance(p['kk'],str) and isinstance(p['ru'],str)
            for i,q in enumerate(PACK['general']+p['questions']):
                assert q['id']==i and q['key'] in range(4) and len(q['kkOptions'])==4 and len(q['ruOptions'])==4
except Exception:
    PACK_ERROR=True; PACK=None
LEGACY_LABEL={'kk':'Мектеп • Қазақстан тарихы (бастапқы демо)','ru':'Школа • История Казахстана (исходный демо)'}
def profiles():
    if not PACK: return [{'id':'legacy',**LEGACY_LABEL}]
    return [{'id':pid,'kk':p['kk'],'ru':p['ru']} for pid,p in PACK['profiles'].items()]
def bank_for(a):
    if a.get('bank_snapshot'): return a['bank_snapshot']
    return [dict(q,key=KEY[i]) for i,q in enumerate(BANK)]
def label_for(a):
    return a.get('profile_label') or LEGACY_LABEL

rng=random.SystemRandom()
LIMIT_LOCK=threading.Lock()
FAILURES=defaultdict(deque)
GLOBAL_FAILURES=deque()
def blocked(client,now):
    with LIMIT_LOCK:
        for q in (FAILURES[client],GLOBAL_FAILURES):
            while q and q[0]<=now-60: q.popleft()
        return len(FAILURES[client])>=8 or len(GLOBAL_FAILURES)>=80
def record_failure(client,now):
    with LIMIT_LOCK:
        FAILURES[client].append(now); GLOBAL_FAILURES.append(now)
        if len(FAILURES)>3000:
            for k in list(FAILURES):
                if not FAILURES[k] or FAILURES[k][-1]<=now-60: FAILURES.pop(k,None)

def db(): return psycopg.connect(DB, connect_timeout=5, row_factory=dict_row)
def digest(s): return hashlib.sha256(s.encode()).hexdigest()
def ready(): return bool(DB and len(ADMIN)>=24 and len(KEY)==20 and not PACK_ERROR)
def setup():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS orkeniet_demo_attempts(
            id text PRIMARY KEY, code_hash text UNIQUE NOT NULL, created_at bigint NOT NULL,
            lang text NOT NULL, format text NOT NULL, started bigint, deadline bigint,
            layout jsonb NOT NULL DEFAULT '[]'::jsonb, answers jsonb NOT NULL DEFAULT '{}'::jsonb,
            score integer, finished bigint)""")
        c.execute('ALTER TABLE orkeniet_demo_attempts ADD COLUMN IF NOT EXISTS display_code text')
        c.execute('ALTER TABLE orkeniet_demo_attempts ADD COLUMN IF NOT EXISTS browser_hash text')
        c.execute('CREATE UNIQUE INDEX IF NOT EXISTS orkeniet_demo_code_idx ON orkeniet_demo_attempts(display_code)')
        c.execute("ALTER TABLE orkeniet_demo_attempts ADD COLUMN IF NOT EXISTS profile text NOT NULL DEFAULT 'legacy'")
        c.execute('ALTER TABLE orkeniet_demo_attempts ADD COLUMN IF NOT EXISTS profile_label jsonb')
        c.execute('ALTER TABLE orkeniet_demo_attempts ADD COLUMN IF NOT EXISTS bank_snapshot jsonb')
        c.execute('ALTER TABLE orkeniet_demo_attempts ADD COLUMN IF NOT EXISTS bank_version text')
def fail(msg,status=400): return jsonify(error=msg),status
@app.after_request
def secure(r):
    r.headers['Cache-Control']='no-store'
    r.headers['X-Content-Type-Options']='nosniff'
    r.headers['Referrer-Policy']='no-referrer'
    r.headers['X-Frame-Options']='DENY'
    return r
@app.get('/')
def home(): return send_from_directory(ROOT,'cabinet.html')
@app.get('/api/profiles')
def list_profiles():
    if not ready(): return fail('Configuration pending',503)
    return jsonify(profiles=profiles(),version=PACK['version'] if PACK else 'legacy',pilot=True)
@app.get('/health')
def health():
    if not ready(): return fail('Configuration pending',503)
    try:
        with db() as c: c.execute('SELECT 1')
        return jsonify(ok=True,pilot=True,profiles=len(profiles()),version=PACK['version'] if PACK else 'legacy')
    except Exception: return fail('Database unavailable',503)
def get_attempt(c,code):
    if not isinstance(code,str) or not re.fullmatch(r'[0-9]{4}',code.strip()): return None
    return c.execute('SELECT * FROM orkeniet_demo_attempts WHERE code_hash=%s FOR UPDATE',(digest(code.strip().upper()),)).fetchone()
def finalize(c,a,now):
    if a['finished'] is not None: return a
    bank=bank_for(a)
    score=sum(5 for q in a['layout'] if str(q['id']) in a['answers'] and q['order'][a['answers'][str(q['id'])]]==bank[q['id']]['key'])
    a['score']=score; a['finished']=now
    c.execute('UPDATE orkeniet_demo_attempts SET score=%s,finished=%s WHERE id=%s',(score,now,a['id']))
    return a
def state(a,now):
    res={k:a[k] for k in ['id','lang','format','started','deadline','score','finished','answers']}
    res['profile_label']=label_for(a)
    res['profile']=a.get('profile','legacy')
    res['remaining']=max(0,(a['deadline'] or now)-now) if a['started'] else 2400
    if a['finished'] is not None:
        n=a['score'];res['award']='certificate' if a['format']=='certificate' or n<70 else 'I' if n>=90 else 'II' if n>=80 else 'III'
    if a['started'] and not a['finished']:
        bank=bank_for(a)
        res['questions']=[{'id':x['id'],'block':bank[x['id']]['block'],'text':bank[x['id']][a['lang']],'options':[bank[x['id']][a['lang']+'Options'][j] for j in x['order']]} for x in a['layout']]
    return res
@app.post('/api/participant')
def participant():
    if not ready(): return fail('Service setup pending / Сервис настраивается',503)
    data=request.get_json(silent=True) or {}; now=int(time.time()); action=data.get('action')
    token=data.get('browserToken',''); client=request.remote_addr or 'unknown'
    if not isinstance(token,str) or not re.fullmatch(r'[a-f0-9]{64}',token): return fail('Браузерді жаңартыңыз / Обновите страницу',400)
    bh=digest(token)
    try:
        with db() as c:
            a=get_attempt(c,data.get('code'))
            if not a or (a['browser_hash'] and not hmac.compare_digest(a['browser_hash'],bh)):
                if blocked(client,now): return fail('Тым көп әрекет. 60 секундтан кейін қайталаңыз / Слишком много попыток. Повторите через 60 секунд',429)
                record_failure(client,now)
                return fail('Код жарамсыз немесе басқа браузерде пайдаланылған / Код неверен или уже привязан к другому браузеру',403)
            if not a['browser_hash']:
                if blocked(client,now): return fail('Тым көп әрекет / Слишком много попыток',429)
                if action!='state':
                    record_failure(client,now)
                    return fail('Код жарамсыз немесе басқа браузерде пайдаланылған / Код неверен или уже привязан к другому браузеру',403)
                c.execute('UPDATE orkeniet_demo_attempts SET browser_hash=%s WHERE id=%s',(bh,a['id']))
                a['browser_hash']=bh
            if a['started'] and a['finished'] is None and now>=a['deadline']: a=finalize(c,a,now)
            if action=='start' and not a['started']:
                if data.get('agree') is not True: return fail('Подтвердите правила')
                # Only a demonstration; official contest activation is intentionally unavailable.
                ids=list(range(20));rng.shuffle(ids)
                layout=[]
                for i in ids:
                    order=list(range(4));rng.shuffle(order);layout.append({'id':i,'order':order})
                a.update(started=now,deadline=now+2400,layout=layout)
                c.execute('UPDATE orkeniet_demo_attempts SET started=%s,deadline=%s,layout=%s WHERE id=%s',(now,now+2400,Jsonb(layout),a['id']))
            elif action=='answer':
                if not a['started'] or a['finished'] is not None: return jsonify(state(a,now))
                q=data.get('question');o=data.get('option')
                if type(q)!=int or type(o)!=int or q not in range(20) or o not in range(4): return fail('Некорректный ответ')
                a['answers'][str(q)]=o
                c.execute('UPDATE orkeniet_demo_attempts SET answers=%s WHERE id=%s',(Jsonb(a['answers']),a['id']))
            elif action=='finish' and a['started'] and a['finished'] is None: a=finalize(c,a,now)
            elif action not in ('state','start','finish','answer'): return fail('Unknown operation')
            return jsonify(state(a,now))
    except Exception:
        app.logger.exception('Participant transaction failed')
        return fail('Қайта көріңіз / Повторите попытку',503)
@app.post('/api/admin')
def admin():
    if not ready(): return fail('Service setup pending / Сервис настраивается',503)
    d=request.get_json(silent=True) or {}
    val=d.get('password','')
    if not isinstance(val,str) or not hmac.compare_digest(val,ADMIN): return fail('Құпиясөз қате / Неверный пароль',403)
    action=d.get('action');now=int(time.time())
    try:
        with db() as c:
            if action=='create':
                lang=d.get('lang');fmt=d.get('format');pid=d.get('profile','legacy')
                if PACK:
                    if not isinstance(pid,str) or pid not in PACK['profiles']: return fail('Бейінді таңдаңыз / Выберите профиль')
                    p=PACK['profiles'][pid]; label={'kk':p['kk'],'ru':p['ru']}; snapshot=PACK['general']+p['questions']; version=PACK['version']
                else:
                    if pid!='legacy': return fail('Профиль недоступен')
                    label=LEGACY_LABEL;snapshot=bank_for({});version='legacy'
                if lang not in ('kk','ru') or fmt not in ('contest','certificate'):return fail('Выберите язык и формат')
                for _ in range(100):
                    code=str(1000+secrets.randbelow(9000)); ident='DEMO-'+secrets.token_hex(5).upper()
                    row=c.execute('INSERT INTO orkeniet_demo_attempts(id,code_hash,created_at,lang,format,display_code,profile,profile_label,bank_snapshot,bank_version) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id',(ident,digest(code),now,lang,fmt,code,pid,Jsonb(label),Jsonb(snapshot),version)).fetchone()
                    if row: return jsonify(id=ident,code=code,profile_label=label)
                return fail('Бос код жоқ / Нет свободного кода',409)
            if action=='rebind':
                cid=d.get('id','')
                row=c.execute('UPDATE orkeniet_demo_attempts SET browser_hash=NULL WHERE id=%s AND finished IS NULL RETURNING id',(cid,)).fetchone()
                return jsonify(ok=True) if row else fail('Қолжетімсіз / Недоступно',404)
            if action not in ('list','export'): return fail('Unknown operation')
            rows=c.execute('SELECT * FROM orkeniet_demo_attempts ORDER BY created_at DESC LIMIT 500 FOR UPDATE').fetchall()
            for a in rows:
                if a['started'] and a['finished'] is None and now>=a['deadline']:finalize(c,a,now)
            result=[{**{k:a[k] for k in ['id','display_code','lang','format','created_at','started','deadline','score','finished','profile','bank_version']},'answered':len(a['answers']),'profile_label':label_for(a)} for a in rows]
            if action=='export':
                for i,a in enumerate(rows):result[i]['answers']=a['answers'];result[i]['layout']=a['layout']
            return jsonify(rows=result)
    except Exception:
        app.logger.exception('Admin transaction failed')
        return fail('Қайта көріңіз / Повторите попытку',503)
if __name__=='__main__':
    if ready(): setup()
    app.run(host='0.0.0.0',port=int(os.environ.get('PORT','10000')),threaded=True)
