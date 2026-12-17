import os, unittest, time, hashlib,hmac
from unittest.mock import AsyncMock,patch
from urllib.parse import urlencode
from aiohttp.test_utils import TestClient,TestServer
from aiohttp import web
os.environ.update(BOT_TOKEN='test',OWNER_ID='7',PUBLIC_URL='https://example.org',DB_PATH=':memory:')
for name in ('BOT_TOKEN_FILE','OWNER_ID_FILE','PUBLIC_URL_FILE'):
    os.environ.pop(name,None)
import server as s

class Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for table in ('pcs','log','codes'):
            s.sql('DELETE FROM '+table)
        s.pending.clear()
        app=web.Application()
        app.router.add_post('/api',s.api)
        self.client=TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
    async def sync(self,key,**kw):
        return await self.client.post('/api',headers={'X-Key':key},json=dict(op='sync',models=['qwen'],**kw))
    async def test_isolation(self):
        code=s.issue()
        a=s.pair(code,'A')
        with self.assertRaises(web.HTTPForbidden):
            s.pair(code,'replay')
        b=s.pair(s.issue(),'B')
        i=s.getpc()['id']
        k=s.sql('select max(id) from pcs').fetchone()[0]
        await self.sync(a)
        s.action('ask',i,'hello')
        s.action('select',k)
        self.assertEqual(await (await self.sync(b)).json(),{})
        job=await (await self.sync(a)).json()
        self.assertEqual(job['messages'][0]['content'],'hello')
        with patch.object(s,'send',AsyncMock()):
            await self.sync(a,reply=job['id'],text='answer')
        self.assertEqual(s.history(i)[1]['content'],'answer')
        self.assertFalse(s.history(k))
        s.action('remove',i)
        self.assertEqual((await self.sync(a)).status,403)
        self.assertFalse(s.history(i))
    async def test_auth(self):
        for user,age,status in [(7,0,200),(8,0,403),(7,4000,403)]:
            data=dict(auth_date=int(time.time())-age,user='{"id":%d}'%user)
            raw='auth_date={auth_date}\nuser={user}'.format(**data)
            key=hmac.new(b'WebAppData',b'test',hashlib.sha256).digest()
            data['hash']=hmac.new(key,raw.encode(),hashlib.sha256).hexdigest()
            r=await self.client.post('/api',headers={'X-TG':urlencode(data)},json={'op':'state'})
            self.assertEqual(r.status,status)
    async def test_delivery(self):
        with patch.object(s,'telegram',AsyncMock()) as api:
            await s.bot({'text':'/add'})
            self.assertEqual(api.await_args_list[0].args[0],'sendDocument')
            self.assertEqual(len(api.await_args_list[-1].args[1]['text']),16)
    async def test_lm(self):
        key=s.pair(s.issue(),'A')
        await self.sync(key)
        i=s.getpc()['id']
        with self.assertRaises(ValueError):
            s.action('start_lm',i)
        await self.sync(key,allowed=True)
        s.action('start_lm',i)
        job=await (await self.sync(key,allowed=True)).json()
        self.assertEqual(job['kind'],'start_lm')
        with patch.object(s,'send',AsyncMock()):
            await self.sync(key,reply=job['id'],text='OK')
        self.assertFalse(s.history(i))

    async def test_voice(self):
        key=s.pair(s.issue(),'B')
        await self.sync(key,voice=True)
        i=s.getpc()['id']
        with self.assertRaises(ValueError):
            await s.voice(dict(voice=dict(duration=61)),s.getpc())
        s.action('ask',i,'[Голосовое сообщение]')
        s.pending[i]['audio']='YQ=='
        j=await (await self.sync(key)).json()
        with patch.object(s,'send',AsyncMock()):
            await self.sync(key,reply=j['id'],text='hello',transcript='привет')
        self.assertEqual(s.history(i)[0]['content'],'привет')

    async def test_chat_switch(self):
        key=s.pair(s.issue(),'PC')
        i=s.getpc()['id']
        s.sql("INSERT INTO log(pc,role,content) VALUES(?,'user','legacy')",(i,))
        await self.sync(key)
        base=s.selected(i)
        self.assertEqual(s.history(i)[0]['content'],'legacy')
        s.action('new',i,'Second')
        other=s.selected(i)
        self.assertFalse(s.history(i))
        s.sql('UPDATE pcs SET models=? WHERE id=?',('["qwen","other"]',i))
        s.action('model',i,'other')
        s.action('switch',i,base)
        self.assertEqual(s.getpc()['model'],'qwen')
        s.action('switch',i,other)
        self.assertEqual(s.getpc()['model'],'other')
        s.action('delete_chat',i,other)
        self.assertEqual(s.selected(i),base)
        self.assertEqual(s.history(i)[0]['content'],'legacy')

    async def test_reply_context(self):
        key=s.pair(s.issue(),'Model')
        await self.sync(key)
        i=s.getpc()['id']
        s.action('style',i,'коротко')
        s.action('ask',i,'question')
        job=await (await self.sync(key)).json()
        self.assertIn('коротко',job['messages'][0]['content'])
        with self.assertRaises(ValueError):
            s.action('new',i,'other')
        with patch.object(s,'send',AsyncMock()):
            await self.sync(key,reply=job['id'],text='answer')
        s.action('star',i,s.history(i)[0]['id'])
        self.assertTrue(s.history(i)[0]['star'])
        s.action('retry',i)
        self.assertEqual(s.pending[i]['messages'],job['messages'])
