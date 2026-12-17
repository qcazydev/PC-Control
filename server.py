import base64
import asyncio, hashlib, hmac, io, json, os, secrets, sqlite3, time, zipfile
from pathlib import Path
from urllib.parse import parse_qsl
from aiohttp import web, ClientSession, FormData

def secret(name):
    path=os.getenv(name+'_FILE')
    value=Path(path).read_text().strip() if path else os.getenv(name,'').strip()
    if not value:
        raise RuntimeError('Задай '+name+' или '+name+'_FILE')
    return value

TOKEN = secret('BOT_TOKEN')
OWNER = int(secret('OWNER_ID'))
if OWNER<=0:
    raise ValueError('Нужен ID личного аккаунта')
URL = secret('PUBLIC_URL').rstrip('/')
if not URL.startswith('https://'):
    raise ValueError('PUBLIC_URL must use HTTPS')
def open_database():
    path = os.getenv('DB_PATH')
    if not path:
        directory = Path(os.getenv('DATA_DIR') or '.')
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / 'control.db'
        if not target.exists():
            for old in (Path('/data/control.db'), Path('control.db')):
                if old.is_file() and old.resolve() != target.resolve():
                    temporary = target.with_suffix('.migrating')
                    source = sqlite3.connect(old.resolve().as_uri() + '?mode=ro', uri=True)
                    copy = sqlite3.connect(temporary)
                    try:
                        source.backup(copy)
                        if copy.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                            raise RuntimeError('Ошибка проверки копии SQLite')
                    finally:
                        copy.close()
                        source.close()
                    temporary.replace(target)
                    break
        path = str(target)
    print('SQLite:', path, flush=True)
    return sqlite3.connect(path, isolation_level=None)

db = open_database()
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS pcs(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, key TEXT UNIQUE, seen REAL DEFAULT 0, models TEXT DEFAULT '[]', model TEXT DEFAULT '', active INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS log(id INTEGER PRIMARY KEY, pc INTEGER, role TEXT, content TEXT);
CREATE TABLE IF NOT EXISTS codes(key TEXT PRIMARY KEY, expires REAL);
CREATE TABLE IF NOT EXISTS updates(id INTEGER PRIMARY KEY);
""")
sql = db.execute
pending = {}
metrics = {}
digest = lambda x: hashlib.sha256(x.encode()).hexdigest()

def authorize(raw):
    data = dict(parse_qsl(raw, keep_blank_values=True))
    signature = data.pop('hash','')
    key = hmac.digest(b'WebAppData', TOKEN.encode(), 'sha256')
    body = '\n'.join(f'{k}={v}' for k,v in sorted(data.items()))
    if not hmac.compare_digest(signature, hmac.digest(key,body.encode(),'sha256').hex()):
        raise web.HTTPForbidden()
    if not -30 <= time.time()-int(data['auth_date']) <= 3600 or json.loads(data['user'])['id'] != OWNER:
        raise web.HTTPForbidden()

def issue():
    code = secrets.token_hex(8)
    sql('DELETE FROM codes')
    sql('INSERT INTO codes VALUES(?,?)',(digest(code), time.time()+600))
    return code

def pair(code,name):
    name = ' '.join(name.split())[:40]
    if not name or not sql('DELETE FROM codes WHERE key=? AND expires>?',(digest(code),time.time())).rowcount:
        raise web.HTTPForbidden()
    token = secrets.token_urlsafe(32)
    sql('INSERT INTO pcs(name,key,active) VALUES(?,?,NOT EXISTS(SELECT 1 FROM pcs WHERE active))',(name,digest(token)))
    return token

def getpc(i=None):
    p = sql('SELECT * FROM pcs WHERE active' if i is None else 'SELECT * FROM pcs WHERE id=?', () if i is None else (i,)).fetchone()
    if not p:
        raise ValueError('Сначала добавь или выбери ПК')
    return p

sql("""CREATE TABLE IF NOT EXISTS chats(
    id INTEGER PRIMARY KEY AUTOINCREMENT, pc INTEGER, title TEXT, model TEXT
)""")
if 'chat' not in [r['name'] for r in sql('PRAGMA table_info(log)')]:
    sql('ALTER TABLE log ADD COLUMN chat INTEGER')
sql('CREATE INDEX IF NOT EXISTS by_chat ON log(pc,chat,id)')
sql('CREATE TABLE IF NOT EXISTS selection(pc INTEGER PRIMARY KEY, chat INTEGER)')

if 'style' not in [r['name'] for r in sql('PRAGMA table_info(chats)')]:
    sql("ALTER TABLE chats ADD COLUMN style TEXT DEFAULT ''")

def chat_list(i):
    return [dict(r) for r in sql('SELECT * FROM chats WHERE pc=? ORDER BY id DESC',(i,))]

def choose(i,c):
    row=sql('SELECT * FROM chats WHERE pc=? AND id=?',(i,c)).fetchone()
    if not row:
        raise ValueError('Чат уже удалён')
    sql('INSERT OR REPLACE INTO selection VALUES(?,?)',(i,c))
    sql('UPDATE pcs SET model=? WHERE id=?',(row['model'],i))

def create_chat(i,title):
    c=sql('INSERT INTO chats(pc,title,model) VALUES(?,?,?)',
          (i,title.strip()[:64] or 'Новый чат',getpc(i)['model'])).lastrowid
    choose(i,c)
    return c

def selected(i):
    row=sql('SELECT chat FROM selection WHERE pc=?',(i,)).fetchone()
    if row:
        return row[0]
    c=create_chat(i,'Основной')
    sql('UPDATE log SET chat=? WHERE pc=? AND chat IS NULL',(c,i))
    return c

import re
from collections import defaultdict, deque

samples=defaultdict(lambda:deque(maxlen=90))
online=set()
high=set()
dashboard={}
failures=deque()
sql("CREATE TABLE IF NOT EXISTS prefs(pc INTEGER PRIMARY KEY, alerts INTEGER DEFAULT 0, days INTEGER DEFAULT 0)")
columns={r['name'] for r in sql('PRAGMA table_info(log)')}
if 'star' not in columns:
    sql('ALTER TABLE log ADD COLUMN star INTEGER DEFAULT 0')
if 'created' not in columns:
    sql('ALTER TABLE log ADD COLUMN created INTEGER')
    sql("UPDATE log SET created=unixepoch()")
sql("""CREATE TRIGGER IF NOT EXISTS stamp AFTER INSERT ON log
       BEGIN UPDATE log SET created=unixepoch() WHERE id=NEW.id; END""")

def preferences(i):
    row=sql('SELECT alerts,days FROM prefs WHERE pc=?',(i,)).fetchone()
    return dict(row) if row else dict(alerts=0,days=0)

def stats_for(i):
    return sql("SELECT count(*) FROM log WHERE pc=? AND role='assistant'",(i,)).fetchone()[0]

async def maintenance():
    while True:
        await asyncio.sleep(10)
        expire()
        sql("""DELETE FROM log WHERE star=0 AND EXISTS
               (SELECT 1 FROM prefs WHERE prefs.pc=log.pc AND days>0
                AND created<unixepoch()-days*86400)""")
        for pc in sql('SELECT * FROM pcs').fetchall():
            i=pc['id']
            if i in pending:
                continue
            live=time.time()-pc['seen']<40
            notices=[]
            if live!=(i in online):
                notices.append('В сети' if live else 'Связь потеряна')
                (online.add if live else online.discard)(i)
            recent=list(samples[i])[-3:]
            if not live or not recent or max(recent[-1])<85:
                high.discard(i)
            elif len(recent)==3 and all(max(x)>=90 for x in recent) and i not in high:
                notices.append('Высокая нагрузка · '+metrics[i]['stats'])
                high.add(i)
            if notices and preferences(i)['alerts']:
                try:
                    await send(pc['name']+' · '+' · '.join(notices))
                except Exception:
                    print('Ошибка уведомления',flush=True)

async def export_chat(i):
    data=history(i,-1)
    if not data:
        raise ValueError('История пуста')
    body='\n\n'.join(r['role']+' · '+r['content'] for r in data)
    form=FormData()
    form.add_field('chat_id',str(OWNER))
    form.add_field('document',body.encode(),filename=f'chat-{selected(i)}.txt')
    await telegram('sendDocument',form)

async def monitor(pc):
    i=pc['id']
    state='🟢 В сети' if time.time()-pc['seen']<20 else '⚪ Последние данные'
    body=f"{pc['name']} · {state}\n{metrics.get(i,{}).get('stats','Нет данных')}\nМодель · {pc['model'] or '—'}\nОтветов в истории · {stats_for(i)}"
    previous=dashboard.get(i)
    payload=dict(chat_id=str(OWNER),text=body)
    if previous:
        try:
            await telegram('editMessageText',dict(**payload,message_id=str(previous)))
            return
        except RuntimeError as err:
            if 'not modified' in str(err):
                return
    result=await telegram('sendMessage',payload)
    dashboard[i]=result['message_id']

def check_pin(req):
    pin=os.getenv('PANEL_PIN')
    if not pin:
        return
    now=time.time()
    while failures and failures[0]<now-60:
        failures.popleft()
    if len(failures)>=5:
        raise web.HTTPTooManyRequests()
    supplied=req.headers.get('X-PIN')
    if not supplied or not hmac.compare_digest(supplied.encode(),pin.encode()):
        if supplied:
            failures.append(now)
        raise web.HTTPUnauthorized()


def history(i,limit=30):
    if not i or not sql('SELECT 1 FROM pcs WHERE id=?',(i,)).fetchone():
        return []
    rows=sql('SELECT id,star,role,content FROM log WHERE pc=? AND chat=? ORDER BY id DESC LIMIT ?',
             (i,selected(i),limit))
    return [dict(r) for r in rows][::-1]

def expire():
    for i,j in list(pending.items()):
        if time.time()>j['until']:
            pending.pop(i)

def action(op,i,value=''):
    sql('BEGIN')
    try:
        apply_action(op,i,value)
        sql('COMMIT')
    except Exception:
        sql('ROLLBACK')
        raise

def apply_action(op,i,value=''):
    expire()
    p = getpc(i)
    if op=='select':
        sql('UPDATE pcs SET active=(id=?)',(i,))
    elif op=='remove':
        pending.pop(i,None)
        metrics.pop(i,None)
        samples.pop(i,None)
        sql('DELETE FROM prefs WHERE pc=?',(i,))
        sql('DELETE FROM chats WHERE pc=?',(i,))
        sql('DELETE FROM selection WHERE pc=?',(i,))
        sql('DELETE FROM log WHERE pc=?',(i,))
        sql('DELETE FROM pcs WHERE id=?',(i,))
        if p['active']:
            sql('UPDATE pcs SET active=1 WHERE id=(SELECT min(id) FROM pcs)')
    elif i in pending:
        raise ValueError('Дождись ответа модели')
    elif op=='star':
        sql('UPDATE log SET star=1-star WHERE chat=? AND id=?',(selected(i),value))
    elif op=='prefs':
        days=int(value['days'])
        if days not in (0,7,30,90):
            raise ValueError('Выбери срок хранения')
        sql('INSERT OR REPLACE INTO prefs VALUES(?,?,?)',(i,int(bool(value['alerts'])),days))
    elif op=='new':
        selected(i)
        create_chat(i,value)
    elif op=='switch':
        choose(i,int(value))
    elif op=='style':
        sql('UPDATE chats SET style=? WHERE id=?',(value.strip()[:500],selected(i)))
    elif op=='rename':
        if not value.strip():
            raise ValueError('Введи название')
        sql('UPDATE chats SET title=? WHERE id=?',(value.strip()[:64],selected(i)))
    elif op=='delete_chat':
        c=selected(i)
        if str(c)!=str(value):
            raise ValueError('Выбран другой чат')
        sql('DELETE FROM log WHERE pc=? AND chat=?',(i,c))
        sql('DELETE FROM chats WHERE pc=? AND id=?',(i,c))
        remaining=chat_list(i)
        if remaining:
            choose(i,remaining[0]['id'])
        else:
            create_chat(i,'Основной')
    elif op=='screen':
        if time.time()-p['seen']>20 or not metrics.get(i,{}).get('screen'):
            raise ValueError('Подключи ПК и разреши снимки экрана в его окне')
        pending[i]=dict(id=secrets.token_hex(12),kind='screen',model='Экран',until=time.time()+60,sent=False)
    elif op=='start_lm':
        if time.time()-p['seen']>20 or not metrics.get(i,{}).get('allowed'):
            raise ValueError('Разреши запуск LM Studio в окне на ПК')
        pending[i]=dict(id=secrets.token_hex(12),kind='start_lm',model='LM Studio',until=time.time()+180,sent=False)
    elif op=='clear':
        sql('DELETE FROM log WHERE pc=? AND chat=?',(i,selected(i)))
    elif op=='model' and value in json.loads(p['models']):
        sql('UPDATE chats SET model=? WHERE id=?',(value,selected(i)))
        sql('UPDATE pcs SET model=? WHERE id=?',(value,i))
    elif op in ('ask','retry'):
        if time.time()-p['seen']>20 or p['model'] not in json.loads(p['models']):
            raise ValueError('Проверь подключение ПК и модель в LM Studio')
        context=[dict(role=m['role'],content=m['content']) for m in history(i) if m['role']!='error']
        if op=='retry':
            if len(context)<2:
                raise ValueError('Нет ответа для повтора')
            value=context[-2]['content']
            context=context[:-2]
        if not 0<len(value.strip())<=4000:
            raise ValueError('Введи от 1 до 4000 символов')
        messages = context[-10:]+[dict(role='user',content=value)]
        style=sql('SELECT style FROM chats WHERE id=?',(selected(i),)).fetchone()[0]
        if style:
            messages.insert(0,dict(role='user',content='Пожелания к стилю ответов: '+style))
        pending[i]=dict(id=secrets.token_hex(12),messages=messages,model=p['model'],until=time.time()+180,sent=False)
    else:
        raise ValueError('Проверь выбранную модель')

async def telegram(method, data):
    async with session.post(f'https://api.telegram.org/bot{TOKEN}/{method}',data=data,timeout=45) as r:
        out = await r.json()
        if not out.get('ok'):
            raise RuntimeError(out.get('description'))
        return out['result']

async def send(msg,**extra):
    for start in range(0,len(msg),3500):
        await telegram('sendMessage',dict(chat_id=str(OWNER),text=msg[start:start+3500],**extra))

async def add():
    blob=io.BytesIO()
    with zipfile.ZipFile(blob,'w',zipfile.ZIP_DEFLATED) as z:
        z.write('PC-Control.exe' if Path('PC-Control.exe').exists() else 'PC-Control.pyw')
        z.writestr('server.txt',URL)
        z.write('Windows.txt')
        z.write('Start-PC-Control.cmd')
    form=FormData()
    form.add_field('chat_id',str(OWNER))
    form.add_field('document',blob.getvalue(),filename='PC-Control.zip')
    await telegram('sendDocument',form)
    await send('Распакуй архив на своём ПК и открой PC-Control. Код действует 10 минут, предыдущий отменён. Никому его не пересылай.')
    await send(issue())

async def voice(m,p):
    i=p['id']
    v=m['voice']
    if not metrics.get(i,{}).get('voice'):
        raise ValueError('Включи распознавание в приложении ПК')
    if v.get('duration',0)>60 or v.get('file_size',0)>1500000:
        raise ValueError('Максимум 60 секунд и 1,5 МБ')
    original_chat=selected(i)
    info=await telegram('getFile',dict(file_id=v['file_id']))
    async with session.get(f"https://api.telegram.org/file/bot{TOKEN}/{info['file_path']}",timeout=15) as r:
        if r.status!=200:
            raise ValueError('Не удалось получить запись')
        buf=bytearray()
        async for part in r.content.iter_chunked(65536):
            buf.extend(part)
            if len(buf)>1500000:
                raise ValueError('Запись слишком большая')
    if selected(i)!=original_chat:
        raise ValueError('Чат изменился, отправь голосовое ещё раз')
    action('ask',i,'[Голосовое сообщение]')
    pending[i]['audio']=base64.b64encode(buf).decode()
    await send('Распознавание · '+p['name'])

async def bot(m):
    t=m.get('text','').strip()
    if t in ('/add','＋ Добавить ПК'):
        return await add()
    if t in ('/start','/pcs','Мои ПК'):
        rows=[[dict(text='Панель PC Control',web_app=dict(url=URL))],
              [dict(text='＋ Добавить ПК'),dict(text='Мои ПК')],
              [dict(text='Мониторинг'),dict(text='Запустить LM Studio')],
              [dict(text='Модели'),dict(text='История')], [dict(text='Экран ПК')],
              [dict(text='Чаты'),dict(text='Новый чат')]]
        lines=['PC Control 0.3 · выбери компьютер','/retry · /favorites · /export']
        for p in sql('SELECT * FROM pcs'):
            lines.append(('✓ ' if p['active'] else '')+p['name']+' /pc_'+str(p['id']))
        return await send('\n'.join(lines)+'\n/history — история выбранного ПК',reply_markup=json.dumps(dict(keyboard=rows,resize_keyboard=True)))
    if t.startswith('/pc_') and t[4:].isdigit() and len(t)<14:
        action('select',int(t[4:]))
        return await send('Выбран '+getpc()['name'])
    p=getpc()
    i=p['id']
    command,_,title=t.partition(' ')
    if command in ('/new','/rename') or t=='Новый чат':
        action('rename' if command=='/rename' else 'new',i,'' if t=='Новый чат' else title)
        t='Чаты'
    if t.startswith('/chat_') and t[6:].isdigit() and len(t)<16:
        action('switch',i,t[6:])
        t='Чаты'
    if t=='/delete':
        return await send(f'Удалить текущий чат и его историю на сервере? Подтвердить /delete_{selected(i)}')
    if t.startswith('/delete_'):
        action('delete_chat',i,t[8:])
        t='Чаты'
    if t in ('Чаты','/chats'):
        active=selected(i)
        lines=[f"{'✓ ' if r['id']==active else ''}/chat_{r['id']} · {r['title']} · {r['model'] or 'выбери модель'}" for r in chat_list(i)]
        return await send('\n'.join(lines+['/new название · /rename название','/models · /history · /delete']))
    if t in ('Экран ПК' ,'/screen'):
        action('screen',i)
        return await send('Запрашиваю снимок · '+p['name'])
    if 'voice' in m:
        return await voice(m,p)
    if t in ('Нагрузка','/status','Мониторинг'):
        return await monitor(p)
    if t=='/export':
        return await export_chat(i)
    if t=='/retry':
        action('retry',i)
        return await send('Повторяю запрос')
    if t=='/favorites':
        return await send('\n\n'.join(r['content'] for r in history(i,-1) if r['star']) or 'Добавь сообщения в избранное в панели')
    if t in ('Запустить LM Studio','/lm'):
        action('start_lm',i)
        return await send('Запускаю сервер LM Studio · '+p['name'])
    models=json.loads(p['models'])
    if t in ('Модели','/models'):
        return await send('\n'.join(f'/model_{n} · {name}' for n,name in enumerate(models,1)) or 'Нет моделей. Проверь /lm')
    if t.startswith('/model_') and t[7:].isdigit() and len(t)<12 and 1<=int(t[7:])<=len(models):
        model=models[int(t[7:])-1]
        action('model',i,model)
        return await send('Выбрана модель '+model)
    if t in ('История','/history'):
        return await send('\n\n'.join(r['role']+' · '+r['content'] for r in history(p['id'])) or 'История пуста')
    if not t or t.startswith('/'):
        return await send('Пока поддерживается текст. /pcs — меню')
    action('ask',p['id'],t)
    await send('Запрос отправлен · '+p['name'])

async def polling():
    offset=sql('SELECT coalesce(max(id)+1,0) FROM updates').fetchone()[0]
    while True:
        try:
            for u in await telegram('getUpdates',dict(offset=str(offset),timeout='25')):
                offset=u['update_id']+1
                sql('INSERT OR REPLACE INTO updates VALUES(?)',(offset-1,))
                sql('DELETE FROM updates WHERE id<?',(offset-1,))
                m=u.get('message',{})
                if m.get('chat',{}).get('id')==OWNER and m.get('from',{}).get('id')==OWNER and m['chat']['type']=='private':
                    try:
                        await bot(m)
                    except ValueError as e:
                        await send(str(e))
        except Exception as e:
            print('Telegram error',type(e).__name__,flush=True)
            await asyncio.sleep(4)

async def api(req):
    d=await req.json()
    op=d['op']
    expire()
    if op=='pair':
        return web.json_response(dict(token=pair(d['code'],d['name'])))
    if op=='sync':
        p=sql('SELECT * FROM pcs WHERE key=?',(digest(req.headers.get('X-Key','')),)).fetchone()
        if not p:
            raise web.HTTPForbidden()
        i=p['id']
        models=[s for s in d['models'][:100] if isinstance(s,str) and 0<len(s)<256]
        model=p['model'] or (models[0] if models else '')
        chat_id=selected(i)
        if model!=p['model']:
            sql('UPDATE chats SET model=? WHERE id=?',(model,chat_id))
        sql('UPDATE pcs SET seen=?,models=?,model=? WHERE id=?',(time.time(),json.dumps(models),model,i))
        metrics[i]=dict(stats=str(d.get('stats',''))[:300],allowed=d.get('allowed') is True,voice=d.get('voice') is True,screen=d.get('screen') is True)
        usage=re.search(r'CPU (\d+)%.*RAM (\d+)%',metrics[i]['stats'])
        if usage:
            samples[i].append(tuple(map(int,usage.groups())))
        j=pending.get(i)
        if j and d.get('reply')==j['id'] and j['sent']:
            if j.get('kind')=='screen':
                if d.get('error'):
                    await send(str(d.get('text','Ошибка захвата'))[:1000])
                else:
                    try:
                        image=base64.b64decode(d.get('image',''),validate=True)
                        if not image.startswith(b'\xff\xd8') or len(image)>650000:
                            raise ValueError()
                    except (ValueError,TypeError):
                        raise web.HTTPBadRequest(text='Invalid image')
                    form=FormData()
                    form.add_field('chat_id',str(OWNER))
                    form.add_field('caption',p['name']+' · снимок экрана')
                    form.add_field('photo',image,filename='screen.jpg',content_type='image/jpeg')
                    await telegram('sendPhoto',form)
                pending.pop(i,None)
                return web.json_response({})
            pending.pop(i)
            answer=d['text'][:16000] or 'Пустой ответ'
            if j.get('kind')=='start_lm':
                pass
            elif not d.get('error'):
                if 'audio' in j:
                    j['messages'][-1]['content']=str(d.get('transcript',''))[:4000]
                sql('INSERT INTO log(pc,chat,role,content) VALUES(?,?,?,?),(?,?,?,?)',
                    (i,selected(i),'user',j['messages'][-1]['content'],i,selected(i),'assistant',answer))
            else:
                sql('INSERT INTO log(pc,chat,role,content) VALUES(?,?,?,?)',(i,selected(i),'error',answer))
            try:
                await send(f"{p['name']} · {j['model']}\n{answer}")
            except Exception:
                print('Ответ доступен в панели')
        elif j and not j['sent']:
            j['sent']=True
            return web.json_response(j)
        return web.json_response({})
    authorize(req.headers.get('X-TG',''))
    check_pin(req)
    try:
        if op=='export':
            if selected(getpc(d['pc'])['id'])!=d.get('chat'):
                raise ValueError('Чат изменился')
            await export_chat(d['pc'])
        elif op=='add':
            await add()
        elif op!='state':
            if op in ('ask','retry','star','style','model','clear','rename','delete_chat') and d.get('chat')!=selected(getpc(d['pc'])['id']):
                raise ValueError('Чат изменился. Обнови панель.')
            action(op,d['pc'],d.get('value',''))
    except ValueError as e:
        return web.json_response(dict(error=str(e)),status=409)
    pcs=[dict(r) for r in sql('SELECT id,name,active,models,model,seen FROM pcs')]
    for p in pcs:
        p.update(**metrics.get(p['id'],{}),models=json.loads(p['models']),online=time.time()-p['seen']<20,busy=p['id'] in pending)
    current=next((p['id'] for p in pcs if p['active']),0)
    active=selected(current) if current else None
    size=max(30,int(d.get('limit',30)))
    rows=history(current,size+1)
    job=pending.get(current,{})
    prompt=job['messages'][-1] if 'messages' in job else None
    favorites=[dict(r) for r in sql('SELECT id,role,star,content FROM log WHERE chat=? AND star=1 ORDER BY id',(active,))]
    return web.json_response(dict(pcs=pcs,favorites=favorites,chat=active,chats=chat_list(current),
                                  prefs=preferences(current),samples=list(samples.get(current,[])),answers=stats_for(current),history=rows[-size:],more=len(rows)>size,prompt=prompt))

async def life(app):
    global session
    async with ClientSession() as session:
        try:
            identity=await telegram('getMe',{})
            hook=await telegram('getWebhookInfo',{})
        except Exception:
            raise RuntimeError('Проверь BOT_TOKEN и доступ к Telegram API') from None
        print('Telegram connected @'+identity['username'],flush=True)
        if hook.get('url'):
            raise RuntimeError('Отключи webhook для запуска long polling')
        task=asyncio.create_task(polling())
        watcher=asyncio.create_task(maintenance())
        yield
        watcher.cancel()
        await asyncio.gather(watcher,return_exceptions=True)
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)

async def index(req):
    return web.FileResponse('index.html')

if __name__=='__main__':
    app=web.Application()
    app.cleanup_ctx.append(life)
    app.router.add_get('/',index)
    app.router.add_post('/api',api)
    web.run_app(app,access_log=None,port=int(os.getenv('PORT','8080')))
