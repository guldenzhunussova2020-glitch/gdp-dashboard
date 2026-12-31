import os, json, hmac, hashlib, secrets, time, random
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
rng=random.SystemRandom()
def db(): return psycopg.connect(DB, connect_timeout=5, row_factory=dict_row)
def digest(s): return hashlib.sha256(s.encode()).hexdigest()
def ready(): return bool(DB and len(ADMIN)>=24 and len(KEY)==20)
def setup():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS orkeniet_demo_attempts(
            id text PRIMARY KEY, code_hash text UNIQUE NOT NULL, created_at bigint NOT NULL,
            lang text NOT NULL, format text NOT NULL, started bigint, deadline bigint,
            layout jsonb NOT NULL DEFAULT '[]'::jsonb, answers jsonb NOT NULL DEFAULT '{}'::jsonb,
            score integer, finished bigint)""")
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
@app.get('/health')
def health():
    if not ready(): return fail('Configuration pending',503)
    try:
        with db() as c: c.execute('SELECT 1')
        return jsonify(ok=True,pilot=True)
    except Exception: return fail('Database unavailable',503)
def get_attempt(c,code):
    if not isinstance(code,str) or len(code)>100: return None
    return c.execute('SELECT * FROM orkeniet_demo_attempts WHERE code_hash=%s FOR UPDATE',(digest(code.strip().upper()),)).fetchone()
def finalize(c,a,now):
    if a['finished'] is not None: return a
    score=sum(5 for q in a['layout'] if str(q['id']) in a['answers'] and q['order'][a['answers'][str(q['id'])]]==KEY[q['id']])
    a['score']=score; a['finished']=now
    c.execute('UPDATE orkeniet_demo_attempts SET score=%s,finished=%s WHERE id=%s',(score,now,a['id']))
    return a
def state(a,now):
    res={k:a[k] for k in ['id','lang','format','started','deadline','score','finished','answers']}
    res['remaining']=max(0,(a['deadline'] or now)-now) if a['started'] else 2400
    if a['finished'] is not None:
        n=a['score'];res['award']='certificate' if a['format']=='certificate' or n<70 else 'I' if n>=90 else 'II' if n>=80 else 'III'
    if a['started'] and not a['finished']:
        res['questions']=[{'id':x['id'],'block':BANK[x['id']]['block'],'text':BANK[x['id']][a['lang']],'options':[BANK[x['id']][a['lang']+'Options'][j] for j in x['order']]} for x in a['layout']]
    return res
@app.post('/api/participant')
def participant():
    if not ready(): return fail('Service setup pending / Сервис настраивается',503)
    data=request.get_json(silent=True) or {}; now=int(time.time()); action=data.get('action')
    try:
        with db() as c:
            a=get_attempt(c,data.get('code'))
            if not a: return fail('Код табылмады / Код не найден',403)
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
                lang=d.get('lang');fmt=d.get('format')
                if lang not in ('kk','ru') or fmt not in ('contest','certificate'):return fail('Выберите язык и формат')
                code=secrets.token_hex(12).upper(); ident='DEMO-'+secrets.token_hex(5).upper()
                c.execute('INSERT INTO orkeniet_demo_attempts(id,code_hash,created_at,lang,format) VALUES(%s,%s,%s,%s,%s)',(ident,digest(code),now,lang,fmt))
                return jsonify(id=ident,code=code)
            if action not in ('list','export'): return fail('Unknown operation')
            rows=c.execute('SELECT * FROM orkeniet_demo_attempts ORDER BY created_at DESC LIMIT 500 FOR UPDATE').fetchall()
            for a in rows:
                if a['started'] and a['finished'] is None and now>=a['deadline']:finalize(c,a,now)
            result=[{**{k:a[k] for k in ['id','lang','format','created_at','started','deadline','score','finished']},'answered':len(a['answers'])} for a in rows]
            if action=='export':
                for i,a in enumerate(rows):result[i]['answers']=a['answers'];result[i]['layout']=a['layout']
            return jsonify(rows=result)
    except Exception:
        app.logger.exception('Admin transaction failed')
        return fail('Қайта көріңіз / Повторите попытку',503)
if __name__=='__main__':
    if ready(): setup()
    app.run(host='0.0.0.0',port=int(os.environ.get('PORT','10000')),threaded=True)
