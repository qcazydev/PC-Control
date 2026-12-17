import base64, io, subprocess, shutil
import os, sys, json, socket, threading, queue, time
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
from urllib.error import HTTPError
import tkinter as tk
from tkinter import ttk, messagebox

class Direct(HTTPRedirectHandler):
    def redirect_request(self,*args):
        return None

def request(url,data=None,key='',timeout=10):
    req=Request(url,json.dumps(data).encode() if data is not None else None,
        {'Content-Type':'application/json','X-Key':key})
    with build_opener(ProxyHandler({}),Direct()).open(req,timeout=timeout) as r:
        return json.loads(r.read(2_000_000))

def protect(data,decode=False):
    import ctypes as c
    class Blob(c.Structure):
        _fields_=[('size',c.c_uint32),('data',c.c_void_p)]
    buf=c.create_string_buffer(data)
    src=Blob(len(data),c.addressof(buf))
    target=Blob()
    crypt=c.windll.crypt32
    fn=crypt.CryptUnprotectData if decode else crypt.CryptProtectData
    if not fn(c.byref(src),None,None,None,None,1,c.byref(target)):
        raise OSError()
    try:
        return c.string_at(target.data,target.size)
    finally:
        c.windll.kernel32.LocalFree(c.c_void_p(target.data))

def stats():
    try:
        import psutil
        ram=psutil.virtual_memory()
        return f'CPU {psutil.cpu_percent():.0f}% · RAM {ram.percent:.0f}% · Свободно на диске {shutil.disk_usage(Path.home()).free//2**30} ГБ'
    except Exception:
        return 'Для мониторинга установи psutil'

def start_lm():
    cli=Path.home()/'.lmstudio'/'bin'/'lms.exe'
    if not cli.is_file():
        return 'Не найден lms.exe. Проверь установку LM Studio CLI.'
    try:
        for args in (['daemon','up'],['server','start','--port','1234']):
            subprocess.run([str(cli),*args],check=True,timeout=45,capture_output=True,creationflags=subprocess.CREATE_NO_WINDOW)
        return 'Сервер LM Studio запущен'
    except (OSError,subprocess.SubprocessError):
        return 'Проверь состояние LM Studio и версию lms CLI'

def run(code,name,allowed,voice,screen):
    recognizer=None
    try:
        if code:
            token=request(url,dict(op='pair',name=name,code=code))['token']
            keyfile.write_bytes(protect(json.dumps([url,token]).encode()))
        else:
            origin,token=json.loads(protect(keyfile.read_bytes(),True))
            if origin!=url:
                raise ValueError()
    except Exception:
        events.put('Проверь сервер, имя и код. Новый код доступен в боте.')
        return
    reply={}
    local='http://127.0.0.1:1234/v1/'
    while not stop.is_set():
        try:
            models=[m['id'] for m in request(local+'models',timeout=3)['data']]
        except Exception:
            models=[]
        try:
            job=request(url,dict(op='sync',models=models,allowed=allowed,voice=voice,screen=screen,stats=stats(),**reply),token,50)
            reply={}
            events.put('Подключено · моделей '+str(len(models)) if models else 'Включи сервер LM Studio на порту 1234 и загрузи модель')
        except HTTPError as e:
            if e.code==403:
                events.put('Доступ отозван. Введи новый код.')
                return
            events.put('Ошибка сервера. Повтор через 5 секунд.')
            stop.wait(5)
            continue
        except Exception:
            events.put('Нет связи. Повтор через 5 секунд.')
            stop.wait(5)
            continue
        if job and not stop.is_set():
            if job.get('kind')=='screen':
                reply=dict(reply=job['id'])
                try:
                    if not screen:
                        raise ValueError()
                    events.put('Отправка снимка экрана в Telegram')
                    from PIL import ImageGrab
                    picture=ImageGrab.grab().convert('RGB')
                    picture.thumbnail((1600,1000))
                    buffer=io.BytesIO()
                    picture.save(buffer,format='JPEG',quality=65)
                    reply['image']=base64.b64encode(buffer.getvalue()).decode()
                except Exception:
                    reply.update(error=True,text='Снимок недоступен. Проверь разрешение, Pillow и открытый сеанс Windows.')
                continue
            if job.get('kind')=='start_lm':
                events.put('Запуск LM Studio')
                reply=dict(reply=job['id'],text=start_lm() if allowed else 'Запуск запрещён на ПК')
                continue
            events.put('Генерация · '+job['model'])
            reply=dict(reply=job['id'])
            try:
                if job['model'] not in models:
                    raise ValueError()
                messages=[m for m in job['messages'] if m['role'] in ('user','assistant')]
                if 'audio' in job:
                    if not voice:
                        raise ValueError()
                    events.put('Распознавание голоса')
                    from faster_whisper import WhisperModel
                    if recognizer is None:
                        recognizer=WhisperModel('base',device='cpu',compute_type='int8')
                    parts,_=recognizer.transcribe(io.BytesIO(base64.b64decode(job['audio'])),language='ru',beam_size=1)
                    text=' '.join(part.text for part in parts).strip()[:4000]
                    if not text:
                        raise ValueError()
                    messages[-1]['content']=reply['transcript']=text
                out=request(local+'chat/completions',dict(model=job['model'],messages=messages,max_tokens=2048),timeout=150)
                reply['text']=out['choices'][0]['message']['content'][:16000]
            except Exception:
                if 'audio' in job and 'transcript' not in reply:
                    reply.update(error=True,text='Не удалось распознать голос. Проверь faster-whisper и доступность модели base.')
                    continue
                reply.update(error=True,text='LM Studio не ответила. Проверь модель и размер контекста.')
        else:
            stop.wait(4)

def connect():
    global worker
    if worker and worker.is_alive():
        stop.set()
        status.set('Отключение…')
        return
    if not code.get().strip() and not keyfile.exists():
        status.set('Введи код из Telegram')
        return
    if not messagebox.askokcancel('Подключить LM Studio?',f'Сервер {url} получит нагрузку, список моделей и ответы LM Studio. Если включены снимки, содержимое экрана будет передаваться в личный чат Telegram. Подключай только свой сервер.'):
        return
    stop.clear()
    worker=threading.Thread(target=run,args=(code.get().strip(),name.get(),allow.get(),speech.get(),screen.get()),daemon=True)
    worker.start()
    code.delete(0,'end')
    status.set('Подключение…')

def refresh():
    while not events.empty():
        status.set(events.get())
    running=worker and worker.is_alive()
    for switch in switches:
        switch.config(state='disabled' if running else 'normal')
    button.config(text='Отключить' if running else 'Подключить')
    if not running and stop.is_set():
        status.set('Отключено')
    root.after(300,refresh)

if __name__=='__main__':
    root=tk.Tk()
    root.title('PC Control · LM Studio')
    directory=Path(sys.executable if getattr(sys,'frozen',False) else __file__).parent
    url=(directory/'server.txt').read_text().strip()+'/api'
    if not url.startswith('https://'):
        raise ValueError('HTTPS required')
    keyfile=Path(os.environ['LOCALAPPDATA'])/'PCControl.key'
    worker=None
    stop=threading.Event()
    events=queue.Queue()
    status=tk.StringVar(value='При повторном подключении оставь код пустым')
    ttk.Label(root,text=url,wraplength=390).pack(padx=22,pady=16)
    ttk.Label(root,text='Имя ПК').pack()
    name=ttk.Entry(root,width=40)
    name.insert(0,socket.gethostname())
    name.pack(pady=6)
    ttk.Label(root,text='Одноразовый код').pack()
    code=ttk.Entry(root,width=40,show='•')
    code.pack(pady=6)
    allow=tk.BooleanVar()
    speech=tk.BooleanVar()
    screen=tk.BooleanVar()
    switches=[ttk.Checkbutton(root,text='Разрешить запуск сервера LM Studio',variable=allow),
              ttk.Checkbutton(root,text='Голос через faster-whisper (для .pyw)',variable=speech),
              ttk.Checkbutton(root,text='Разрешить снимки экрана в Telegram',variable=screen)]
    for switch in switches:
        switch.pack(pady=3)
    button=ttk.Button(root,command=connect)
    button.pack(pady=10)
    ttk.Label(root,textvariable=status,wraplength=380).pack(padx=20,pady=15)
    refresh()
    root.mainloop()
