import asyncio
import base64
import json
import tempfile
import time
import unittest
import uuid
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app import DEMO_ROUTE, Service
from carrier import state, verify
from core import Route, Run
from media import linear


class Policy(unittest.TestCase):
    def setUp(self):
        self.r = Run(str(uuid.uuid4()),'demo',DEMO_ROUTE,'green lantern')

    def enter(self):
        self.assertEqual(self.r.event('answered','business'),[('play','disclosure')])
        self.r.event('play_done','business','disclosure')

    def test_auth_overrides_matching_menu_and_callbacks_wait_for_media(self):
        self.enter()
        self.assertEqual(self.r.classify('For customer support press two. Enter your PIN.'),('auth',''))
        self.assertEqual(self.r.signal('auth'),[('stop_media','')])
        self.assertFalse(self.r.event('answered','callback'))
        self.assertFalse(self.r.event('stream_stopped','callback'))
        self.assertEqual(self.r.event('stream_stopped','business'),[('play','auth_handoff')])
        self.assertEqual(self.r.event('play_done','business','auth_handoff'),[('dial','callback')])
        self.assertFalse(self.r.human_signal)

    def test_only_expected_menu_and_only_once(self):
        self.assertEqual(self.r.event('answered','business'),[('play','disclosure')])
        self.assertFalse(self.r.classify('please type any other number'))
        self.assertFalse(self.r.signal(*self.r.classify('For customer support, press two.')))
        self.assertEqual(self.r.event('play_done','business','disclosure'),[('dtmf','2')])
        self.assertFalse(self.r.signal('menu','0'))

    def test_hold_and_challenge_echo_no_callback(self):
        self.enter()
        self.assertEqual(self.r.classify('Please hold for the next available agent'),('hold',''))
        self.r.signal('hold')
        self.assertFalse(self.r.classify('green lantern'))
        self.assertEqual(self.r.signal('greeting'),[('play','green-lantern')])
        self.assertFalse(self.r.classify('green lantern'))
        self.r.event('play_done','business','disclosure')
        self.assertEqual(self.r.state,'challenge_playing')
        self.r.event('play_done','business','green-lantern')
        self.assertFalse(self.r.classify('please repeat green lantern'))
        self.assertEqual(self.r.classify('Sure, green lantern.'),('response',''))

    def test_stale_and_private_numbers_blocked(self):
        base = dict(company='Fixture business',department='Support',source='https://example.invalid/contact',number='+18005550100',steps=[],checked=date.today().isoformat())
        Route.load(base)
        for over in [dict(number='+12125550100'),dict(checked=(date.today()-timedelta(days=31)).isoformat()),dict(steps=[{'phrase':'Enter your account number','digits':'1'}])]:
            with self.assertRaises(ValueError):
                Route.load({**base,**over})

    def test_mulaw(self):
        self.assertEqual(linear(255),0)
        self.assertAlmostEqual(linear(0),-linear(128))

    def test_webhook_signature(self):
        key = Ed25519PrivateKey.generate()
        body = b'{"data":{}}'
        stamp = '1786000000'
        headers = {'telnyx-timestamp':stamp,'telnyx-signature-ed25519':base64.b64encode(key.sign(stamp.encode()+b'|'+body)).decode()}
        self.assertTrue(verify(key.public_key(),headers,body,int(stamp)))
        self.assertFalse(verify(key.public_key(),headers,body+b' ',int(stamp)))
        self.assertFalse(verify(key.public_key(),headers,body,int(stamp)+301))


class DemoApi(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.svc = Service(SimpleNamespace(mode='demo',secret='',db=':memory:'))
        self.c = TestClient(TestServer(self.svc.webapp()))
        await self.c.start_server()
        self.addAsyncCleanup(self.c.close)

    async def run_scenario(self, scenario, result):
        resp = await self.c.post('/api/calls',json={'scenario':scenario})
        self.assertEqual(resp.status,202)
        data = await resp.json()
        path = '/api/calls/'+data['id']
        async with asyncio.timeout(10):
            while self.svc.active:
                await asyncio.sleep(.05)
        res = await (await self.c.get(path)).json()
        self.assertEqual(res['state'],result)
        self.assertEqual(res['step'],1)
        return path,res

    async def test_demo_end_to_end_with_confirmation(self):
        path,res = await self.run_scenario('human','connected')
        self.assertEqual(res['bridged'],1)
        self.assertEqual(res['human_signal'],1)
        self.assertGreaterEqual(res['handoff_seconds'],1)
        self.assertEqual((await self.c.post(path+'/confirm',json={'human_confirmed':True})).status,200)
        self.assertEqual((await self.c.post(path+'/confirm',json={'human_confirmed':False})).status,409)

    async def test_auth_handoff(self):
        _,res = await self.run_scenario('auth','auth_handoff')
        self.assertEqual((res['bridged'],res['human_signal']),(1,0))

    async def test_timeout_and_missed(self):
        for scenario,expected in [('timeout','timed_out'),('missed','no_connection'),('closed','no_connection')]:
            _,res = await self.run_scenario(scenario,expected)
            self.assertEqual(res['bridged'],0)

    async def test_api_rejects_extra_calls_and_can_cancel(self):
        self.assertEqual((await self.c.get('/')).status,200)
        self.assertEqual((await self.c.get('/ui.js')).status,200)
        self.assertEqual((await self.c.post('/telnyx/events',data='x')).status,404)
        self.assertEqual((await self.c.post('/api/calls',json={'scenario':'x'})).status,400)
        resp = await self.c.post('/api/calls',json={'scenario':'human'})
        id = (await resp.json())['id']
        self.assertEqual((await self.c.post('/api/calls',json={'scenario':'human'})).status,409)
        self.assertEqual((await self.c.post(f'/api/calls/{id}/cancel',json={})).status,202)
        await self.svc.active.task
        row = self.svc.book.get(id,'demo')
        self.assertEqual(row['state'],'cancelled')


class FakeCarrier:
    def __init__(self):
        self.ops = []

    async def dial(self,r,leg,stream):
        self.ops.append(('dial',leg,stream))
        return 'id_'+leg

    async def command(self,r,cid,name,tag='',**args):
        self.ops.append((name,cid,args))
        return {}


class PilotApi(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        route_path = Path(tmp.name)/'route.json'
        obj = dict(company='Fake Support',department='Support',source='https://example.invalid/contact',number='+18005550100',steps=[],checked=date.today().isoformat())
        route_path.write_text(json.dumps(obj))
        self.key = Ed25519PrivateKey.generate()
        async def local_decode(pcm):
            self.assertGreaterEqual(len(pcm),24000)
            return 'Please enter your password.'
        self.auth = {'Authorization':'Bearer fixture-operator-auth'}
        cfg = SimpleNamespace(mode='live',secret='fixture-operator-auth',db=':memory:',route=Route.load(obj),route_path=route_path,
                              cap=60,connection='phone-test',pubkey=self.key.public_key(),
                              origin='https://example.invalid',caller='+12125550113',callback='+12125550117',
                              speech=SimpleNamespace(decode=local_decode))
        self.svc = Service(cfg)
        self.c = TestClient(TestServer(self.svc.webapp()))
        await self.c.start_server()
        self.addAsyncCleanup(self.c.close)
        self.svc.carrier = FakeCarrier()

    def sign(self,body):
        ts = str(int(time.time()))
        return {'telnyx-timestamp':ts,'telnyx-signature-ed25519':base64.b64encode(self.key.sign(ts.encode()+b'|'+body)).decode()}

    async def event(self,kind,leg='business',tag='',event_id=None,include_connection=True,include_state=True,**more):
        p = dict(call_control_id='id_'+leg,**more)
        if include_connection:
            p['connection_id']='phone-test'
        if include_state:
            p['client_state']=state(self.run_id,leg,tag)
        raw = json.dumps({'data':{'id':event_id or str(uuid.uuid4()),'event_type':kind,'payload':p}}).encode()
        self.assertEqual((await self.c.post('/telnyx/events',data=raw,headers=self.sign(raw))).status,200)

    async def wait(self,target):
        async with asyncio.timeout(3):
            while self.svc.book.get(self.run_id,'live')['state']!=target:
                await asyncio.sleep(.02)

    async def test_signed_audio_auth_disconnect_confirmed_then_callback_and_bridge(self):
        self.assertEqual((await self.c.get('/api/info')).status,401)
        self.assertEqual((await self.c.post('/api/calls',headers=self.auth,json={'confirm':True,'number':'+12125550100'})).status,400)
        started = await self.c.post('/api/calls',headers=self.auth,json={'confirm':True})
        self.assertEqual(started.status,202)
        self.run_id = (await started.json())['id']
        self.assertEqual((await self.c.post('/telnyx/events',data='{}')).status,401)
        await self.event('call.answered',event_id='answered-one')
        await self.event('call.answered',event_id='answered-one')
        await self.wait('disclosing')
        await self.event('call.playback.ended',tag='disclosure',status='completed')
        await self.wait('navigating')
        j = self.svc.active
        path = '/telnyx/media/'+self.run_id+'/'+j.stream_token
        ws = await self.c.ws_connect(path,headers=self.sign(j.ws_url().encode()))
        await ws.send_json({'event':'start','start':{'client_state':state(self.run_id,'business'),'call_control_id':'id_business',
                            'media_format':{'encoding':'PCMU','sample_rate':8000,'channels':1}}})
        for i in range(12):
            await ws.send_json({'event':'media','media':{'track':'inbound','chunk':str(i),'payload':base64.b64encode(b'\x11'*2000).decode()}})
        await self.wait('stopping_media')
        self.assertFalse(any(op[:2]==('dial','callback') for op in self.svc.carrier.ops))
        await ws.close()
        await self.event('streaming.stopped',include_connection=False,include_state=False)
        await self.wait('announcing')
        await self.event('call.playback.ended',tag='auth_handoff',status='completed')
        await self.wait('calling_back')
        await self.event('call.answered',leg='callback')
        await self.wait('accept_callback')
        await self.event('call.gather.ended',leg='callback',tag='accept',status='valid',digits='1')
        await self.wait('bridging')
        await self.event('call.bridged')
        await self.wait('in_call')
        await self.event('call.hangup')
        await self.wait('auth_handoff')
        self.assertEqual([op[0] for op in self.svc.carrier.ops],['dial','playback_start','streaming_stop','playback_start','dial','gather_using_audio','bridge','hangup','hangup'])
        row = self.svc.book.get(self.run_id,'live')
        self.assertEqual((row['bridged'],row['human_signal']),(1,0))
        self.assertNotIn('password',json.dumps(row))
        await j.task
        self.assertEqual((await self.c.post('/api/calls',headers=self.auth,json={'confirm':True})).status,429)
