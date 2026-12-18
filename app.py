import asyncio
import base64
import hmac
import json
import os
import secrets
import sqlite3
import time
import uuid
from collections import deque
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from carrier import Carrier, CarrierError, state, unstate, verify
from core import CHALLENGES, DONE, MEDIA_PHASES, PHONE, Route, Run, Step

ROOT = Path(__file__).resolve().parent
SCENARIOS = {'human', 'auth', 'timeout', 'missed', 'closed'}
CLIPS = {'disclosure', 'representative', 'handoff', 'auth_handoff', 'accept'} | {x.replace(' ', '-') for x in CHALLENGES}
DEMO_ROUTE = Route('Example Support (fictional)', 'Customer support', '', '', '', (Step('for customer support press two', '2'),))
WEBHOOKS = {'call.initiated':'initiated', 'call.answered':'answered', 'call.hangup':'hangup',
            'call.playback.ended':'play_done', 'streaming.stopped':'stream_stopped',
            'streaming.failed':'media_lost', 'call.gather.ended':'gather_done', 'call.bridged':'bridged'}


def config_from_env():
    mode = os.getenv('APP_MODE', 'demo')
    if mode not in {'demo', 'live'}:
        raise SystemExit('APP_MODE must be demo or live.')
    cfg = SimpleNamespace(mode=mode, db=os.getenv('APP_DB', 'results.sqlite3'),
                          secret=os.getenv('PILOT_ACCESS_TOKEN', ''), port=int(os.getenv('PORT', '8080')))
    if mode == 'demo':
        return cfg
    from media import LocalSpeech
    cfg.origin = os.environ['PUBLIC_HTTPS_ORIGIN'].rstrip('/')
    parsed = urlsplit(cfg.origin)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or
            parsed.path or parsed.query or parsed.fragment):
        raise SystemExit('PUBLIC_HTTPS_ORIGIN must be a bare HTTPS origin.')
    cfg.caller, cfg.callback = os.environ['TELNYX_FROM'], os.environ['PILOT_CALLBACK_TO']
    if len(cfg.secret) < 32 or not cfg.secret.isascii() or not all(PHONE.fullmatch(s) for s in (cfg.caller, cfg.callback)):
        raise SystemExit('Live mode requires a long ASCII operator token and two US-format numbers.')
    cfg.key = os.environ['TELNYX_API_KEY']
    cfg.connection = os.environ['TELNYX_CONNECTION_ID']
    cfg.pubkey = Ed25519PublicKey.from_public_bytes(base64.b64decode(os.environ['TELNYX_PUBLIC_KEY'], validate=True))
    cfg.cap = int(os.getenv('PILOT_CAP_SECONDS', '900'))
    if not 60 <= cfg.cap <= 7200 or not cfg.key or not cfg.connection:
        raise SystemExit('Set cap to 60–7200 seconds and configure Telnyx.')
    cfg.route_path = Path(os.environ['PILOT_ROUTE_FILE'])
    cfg.route = read_route(cfg)
    if any(not (ROOT / 'audio' / (n+'.wav')).is_file() for n in CLIPS):
        raise SystemExit('Run make_audio.py with the local Piper voice before enabling live mode.')
    cfg.speech = LocalSpeech(os.environ['WHISPER_MODEL_DIR'])
    return cfg


def read_route(cfg):
    route = Route.load(json.loads(cfg.route_path.read_text()))
    if len({route.number, cfg.callback, cfg.caller}) != 3:
        raise ValueError('Business, caller ID, and callback numbers must differ.')
    return route


class Book:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''CREATE TABLE IF NOT EXISTS calls (
          id TEXT PRIMARY KEY, mode TEXT NOT NULL, company TEXT NOT NULL, department TEXT NOT NULL,
          started INTEGER NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
          step INTEGER NOT NULL DEFAULT 0, human_signal INTEGER NOT NULL DEFAULT 0,
          bridged INTEGER NOT NULL DEFAULT 0, seconds INTEGER NOT NULL DEFAULT 0,
          handoff_seconds INTEGER, human_confirmed INTEGER, checked TEXT NOT NULL,
          cooldown_until INTEGER NOT NULL DEFAULT 0);
          CREATE INDEX IF NOT EXISTS calls_started ON calls(mode,started);
        ''')
        with self.db:
            self.db.execute("UPDATE calls SET state='interrupted', reason='Web process restarted before this run ended.' WHERE state NOT IN (" + ','.join('?' for _ in DONE) + ')', tuple(DONE))

    def create(self, r, now, cap):
        with self.db:
            self.db.execute('''INSERT INTO calls(id, mode, company, department, started, state, checked, cooldown_until)
                             VALUES (?,?,?,?,?,?,?,?)''', (r.id, r.mode, r.route.company, r.route.department,
                             now, r.state, r.route.checked, now+cap+60 if r.mode=='live' else 0))
            self.db.execute('DELETE FROM calls WHERE started < ?', (now - 30*86400,))

    def update(self, job):
        r = job.run
        now = int(time.time())
        with self.db:
            self.db.execute('''UPDATE calls SET state=?, reason=?, step=?,human_signal=?,bridged=?,seconds=?,
                         handoff_seconds=?,cooldown_until=CASE WHEN ? THEN MIN(cooldown_until, ?) ELSE cooldown_until END WHERE id=?''',
                         (r.state,r.reason,r.step,r.human_signal,r.bridged,max(0,now-job.start),job.handoff,
                          job.safe_end, now+60,r.id))

    def get(self, run_id, mode):
        item = self.db.execute('SELECT id,mode,company,department,started,state,reason,step,human_signal,bridged,seconds,handoff_seconds,human_confirmed,checked FROM calls WHERE id=? AND mode=?', (run_id,mode)).fetchone()
        return dict(item) if item else None

    def recent(self, mode):
        rows = self.db.execute('SELECT id FROM calls WHERE mode=? ORDER BY started DESC LIMIT 30', (mode,)).fetchall()
        return [self.get(row['id'], mode) for row in rows]

    def allowed(self, now):
        total, until = self.db.execute("SELECT COUNT(*), MAX(cooldown_until) FROM calls WHERE mode='live' AND started>=?", (now-86400,)).fetchone()
        return total < 5 and (until is None or now >= until)

    def confirm(self, run_id, mode, confirmed):
        with self.db:
            return self.db.execute('UPDATE calls SET human_confirmed=? WHERE id=? AND mode=? AND human_signal=1 AND bridged=1 AND human_confirmed IS NULL', (int(confirmed),run_id,mode)).rowcount == 1


class Job:
    def __init__(self, svc, run, scenario):
        self.svc, self.run, self.scenario = svc, run, scenario
        self.q = asyncio.Queue(96)
        self.legs = {}
        self.events, self.seen = deque(), set()
        self.stream_token = secrets.token_urlsafe(24)
        self.ws = None
        self.start = int(time.time())
        self.cap = svc.cfg.cap if run.mode == 'live' else 20
        self.handoff = None
        self.phase_since = time.monotonic()
        self.safe_end = False
        self.overloaded = False
        self.task = None

    def enqueue(self, item):
        try:
            self.q.put_nowait(item)
            return True
        except asyncio.QueueFull:
            self.overloaded = True
            return False

    def ws_url(self):
        return 'wss://' + self.svc.cfg.origin.removeprefix('https://') + '/telnyx/media/' + self.run.id + '/' + self.stream_token

    async def action(self, op, arg):
        r = self.run
        if r.mode == 'demo':
            return
        c = self.svc.carrier
        business = self.legs.get('business')
        cb = self.legs.get('callback')
        clip = lambda name: self.svc.cfg.origin + '/audio/' + name + '.wav'
        if op == 'dial':
            self.legs[arg] = await c.dial(r, arg, self.ws_url() if arg == 'business' else None)
        elif op == 'play':
            await c.command(r, business, 'playback_start', arg, audio_url=clip(arg), audio_type='wav', client_state=state(r.id, 'business', arg))
        elif op == 'dtmf':
            await c.command(r, business, 'send_dtmf', str(r.step), digits=arg)
        elif op == 'stop_media':
            await c.command(r, business, 'streaming_stop')
            await self.close_media()
        elif op == 'gather':
            await c.command(r, cb, 'gather_using_audio', audio_url=clip('accept'), valid_digits='1', minimum_digits=1,
                            maximum_digits=1, maximum_tries=1, timeout_millis=15000, client_state=state(r.id, 'callback', 'accept'))
        elif op == 'bridge':
            await c.command(r, business, 'bridge', call_control_id=cb, prevent_double_bridge=True)

    async def close_media(self):
        if self.ws is not None:
            # No local reader remains enabled once the policy leaves the media phases.
            with suppress(Exception):
                await asyncio.wait_for(self.ws.close(), 1)

    async def cleanup(self):
        await self.close_media()
        if self.run.mode == 'demo':
            return
        legs = tuple(self.legs.values())
        items = await asyncio.gather(*(self.svc.carrier.command(self.run, cid, 'hangup') for cid in legs), return_exceptions=True)
        self.safe_end = bool(legs) and not any(isinstance(x, BaseException) for x in items)

    def reduce(self, item):
        r = self.run
        if item[0] == 'signal':
            _, kind, detail, gen = item
            if gen == r.generation or kind in {'auth', 'closed'}:
                return r.signal(kind, detail)
            return []
        if item[0] == 'provider':
            _, ev_id, kind, leg, cid, tag, ok = item
            if ev_id in self.seen or (leg in self.legs and self.legs[leg] != cid):
                return []
            if len(self.events) == 1024:
                self.seen.remove(self.events.popleft())
            self.events.append(ev_id)
            self.seen.add(ev_id)
            self.legs.setdefault(leg, cid)
            return r.event(kind, leg, tag, ok)
        return r.event(*item[1:])

    async def drive(self):
        r = self.run
        demo = None
        stop_at = time.monotonic()+self.cap
        try:
            if r.mode == 'demo':
                demo = asyncio.create_task(self.demo())
            else:
                await self.action('dial','business')
            while r.state not in DONE:
                now = time.monotonic()
                phase_elapsed = now-self.phase_since
                phase_limit = {'dialing':55,'disclosing':22,'requesting':22,'challenge_playing':25,
                               'challenge_wait':12,'stopping_media':12,'announcing':25,
                               'calling_back':32,'accept_callback':23,'bridging':12}.get(r.state)
                gen = r.generation
                if now >= stop_at:
                    ops = r.event('expired')
                elif self.overloaded:
                    ops = r.finish('failed','Event queue overflow; closed safely.')
                elif phase_limit is not None and phase_elapsed > phase_limit:
                    if r.state == 'challenge_wait':
                        ops = r.event('challenge_timeout')
                    else:
                        ops = r.finish('failed','A required call step timed out; no further action was taken.')
                else:
                    try:
                        item = await asyncio.wait_for(self.q.get(), min(.5,max(.001,stop_at-now)))
                    except asyncio.TimeoutError:
                        continue
                    ops = self.reduce(item)
                if r.generation != gen:
                    self.phase_since = time.monotonic()
                    if r.bridged and self.handoff is None:
                        self.handoff = max(0,int(time.time())-self.start)
                    self.svc.book.update(self)
                for op, arg in ops:
                    if op != 'hangup':
                        await self.action(op,arg)
        except CarrierError as e:
            r.finish('failed', str(e))
        except asyncio.CancelledError:
            r.finish('interrupted', 'Server stopped the pilot.')
        except Exception:
            # Deliberately do not log raw payloads or exception values.
            r.finish('failed','Unexpected pilot error; no automatic retry.')
        finally:
            if demo is not None:
                demo.cancel()
                await asyncio.gather(demo,return_exceptions=True)
            await self.cleanup()
            self.svc.book.update(self)
            if self.svc.active is self:
                self.svc.active = None

    async def demo(self):
        async def phase(expected):
            while self.run.state != expected:
                await asyncio.sleep(.025)

        async def send(expected,*item):
            await phase(expected)
            await asyncio.sleep(.48)
            self.enqueue(item)

        def speech(text):
            return ('signal',*self.run.classify(text),self.run.generation)

        await send('dialing','event','answered','business')
        await send('disclosing','event','play_done','business','disclosure')
        await phase('navigating')
        self.enqueue(speech('For customer support, press two.'))
        await asyncio.sleep(.55)
        if self.scenario == 'closed':
            self.enqueue(speech('We are currently closed.'))
            return
        if self.scenario != 'auth':
            self.enqueue(speech('I am the virtual assistant.'))
            await send('requesting','event','play_done','business','representative')
            await asyncio.sleep(.2)
            self.enqueue(speech('Please hold for the next available representative.'))
            if self.scenario == 'timeout':
                await send('holding','event','expired')
                return
            await asyncio.sleep(.65)
            self.enqueue(speech('Hi, my name is Jamie. How can I help you?'))
            await send('challenge_playing','event','play_done','business',self.run.challenge.replace(' ','-'))
            await asyncio.sleep(.35)
            self.enqueue(speech(self.run.challenge))
        else:
            self.enqueue(speech('Please enter your account number.'))
        await send('stopping_media','event','stream_stopped','business')
        await send('announcing','event','play_done','business','auth_handoff' if self.run.auth else 'handoff')
        await send('calling_back','event','answered','callback')
        await send('accept_callback','event','gather_done','callback','accept',self.scenario != 'missed')
        if self.scenario != 'missed':
            await send('bridging','event','bridged','business')
            await send('in_call','event','hangup','business')


class Service:
    def __init__(self, cfg):
        self.cfg = cfg
        self.book = Book(cfg.db)
        self.active = None
        self.orphans = set()

    async def lifecycle(self, app):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10,connect=4)) as http:
            self.carrier = Carrier(http, self.cfg)
            yield
            if self.active:
                self.active.task.cancel()
                await asyncio.gather(self.active.task, return_exceptions=True)
            if self.orphans:
                await asyncio.gather(*tuple(self.orphans),return_exceptions=True)
        self.book.db.close()

    def is_operator(self, req):
        if self.cfg.mode == 'demo' and not self.cfg.secret:
            return True
        h = req.headers.get('Authorization','')
        return hmac.compare_digest(h.encode(), ('Bearer '+self.cfg.secret).encode())

    @web.middleware
    async def guard(self, req, handler):
        if req.path.startswith('/api/'):
            if not self.is_operator(req):
                return web.json_response({'error':'Enter the operator access token.'},status=401)
            if req.method == 'POST' and req.content_type != 'application/json':
                return web.json_response({'error':'JSON required.'},status=415)
            if req.headers.get('Sec-Fetch-Site') == 'cross-site':
                return web.json_response({'error':'Cross-site requests are not allowed.'},status=403)
        try:
            response = await handler(req)
        except web.HTTPException as error:
            response = error
        if not response.prepared:
            response.headers['Cache-Control'] = 'no-store'
            response.headers['X-Content-Type-Options'] = 'nosniff'
            response.headers['X-Frame-Options'] = 'DENY'
            response.headers['Referrer-Policy'] = 'no-referrer'
            response.headers['Content-Security-Policy'] = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        if isinstance(response, web.HTTPException):
            raise response
        return response

    async def info(self, req):
        route = self.cfg.route if self.cfg.mode=='live' else DEMO_ROUTE
        return web.json_response(dict(mode=self.cfg.mode, company=route.company, department=route.department,
                                     checked=route.checked, active=self.active.run.id if self.active else None,
                                     runs=self.book.recent(self.cfg.mode)))

    async def start(self, req):
        try:
            body = await req.json()
            scenario = body.get('scenario') if isinstance(body,dict) else None
            if self.cfg.mode=='demo':
                if scenario not in SCENARIOS:
                    raise ValueError('Select a valid demo scenario.')
                route = DEMO_ROUTE
            else:
                if not isinstance(body,dict) or body != {'confirm':True} or body['confirm'] is not True:
                    raise ValueError('Confirm the single configured live call first.')
                route = read_route(self.cfg)
                if route != self.cfg.route:
                    raise ValueError('Route changed. Restart the app after reviewing it.')
        except (TypeError, KeyError, ValueError, OSError):
            return web.json_response({'error':'Invalid request or stale pilot route.'},status=400)
        if self.active:
            return web.json_response({'error':'A call is already active.'},status=409)
        now = int(time.time())
        if self.cfg.mode == 'live' and not self.book.allowed(now):
            return web.json_response({'error':'Live-call cooldown or daily cap. Try later.'},status=429)
        r = Run(str(uuid.uuid4()),self.cfg.mode,route,secrets.choice(CHALLENGES))
        job = Job(self,r,scenario)
        self.book.create(r,now,job.cap)
        self.active = job
        job.task = asyncio.create_task(job.drive())
        return web.json_response({'id':r.id},status=202)

    async def status(self, req):
        row = self.book.get(req.match_info['id'],self.cfg.mode)
        if not row:
            raise web.HTTPNotFound()
        if self.active and row['id']==self.active.run.id:
            row['seconds'] = max(0,int(time.time())-self.active.start)
        return web.json_response(row)

    async def cancel(self, req):
        if not self.active or self.active.run.id != req.match_info['id']:
            raise web.HTTPNotFound()
        self.active.enqueue(('event','cancel'))
        return web.json_response({'stopping':True},status=202)

    async def confirm(self, req):
        try:
            obj = await req.json()
            v = obj['human_confirmed']
            if type(v) is not bool:
                raise ValueError()
        except (TypeError, KeyError, ValueError):
            return web.json_response({'error':'Boolean confirmation required.'},status=400)
        row = self.book.get(req.match_info['id'],self.cfg.mode)
        if not row or row['state'] != 'connected' or not self.book.confirm(row['id'], self.cfg.mode, v):
            return web.json_response({'error':'Only a completed candidate bridge can be labeled, once.'},status=409)
        return web.json_response({'saved': True})

    async def orphan(self, run_id, cid):
        with suppress(CarrierError):
            await self.carrier.command(SimpleNamespace(id=run_id),cid,'hangup')

    async def webhook(self, req):
        if self.cfg.mode != 'live':
            raise web.HTTPNotFound()
        raw = await req.read()
        if not verify(self.cfg.pubkey,req.headers,raw):
            raise web.HTTPUnauthorized()
        try:
            event = json.loads(raw)['data']
            p = event['payload']
            kind = WEBHOOKS.get(event['event_type'])
            if not kind:
                return web.Response()
            cid,i = p['call_control_id'],event['id']
            if not (isinstance(cid,str) and 0<len(cid)<=512 and isinstance(i,str) and 0<len(i)<=128):
                return web.Response()
            job = self.active
            if p.get('connection_id') != self.cfg.connection and not (
                    'connection_id' not in p and kind in {'stream_stopped','media_lost'} and
                    job and job.legs.get('business')==cid):
                return web.Response()
            try:
                run_id,leg,tag = unstate(p.get('client_state',''))
            except (ValueError, TypeError):
                job = self.active
                leg = next((k for k,v in job.legs.items() if v==cid),None) if job else None
                if not leg:
                    return web.Response()
                run_id,tag = job.run.id,''
            good = (p.get('status')=='completed' if kind=='play_done' else
                    p.get('status')=='valid' and p.get('digits')=='1' if kind=='gather_done' else True)
        except (TypeError, KeyError, ValueError, AttributeError):
            raise web.HTTPBadRequest() from None
        job = self.active
        if job and job.run.id==run_id and job.run.state not in DONE:
            if not job.enqueue(('provider',i,kind,leg,cid,tag,good)):
                raise web.HTTPServiceUnavailable()
        elif kind in {'initiated','answered'} and len(self.orphans)<8 and self.book.get(run_id,'live'):
            t = asyncio.create_task(self.orphan(run_id,cid))
            self.orphans.add(t)
            t.add_done_callback(self.orphans.discard)
        return web.Response()

    async def ws_media(self, req):
        job = self.active
        if not job or self.cfg.mode!='live' or job.run.id!=req.match_info['id']:
            raise web.HTTPNotFound()
        token = req.match_info['token']
        if (not hmac.compare_digest(token.encode(),job.stream_token.encode()) or job.ws is not None or
                job.run.state not in MEDIA_PHASES | {'dialing'} or not verify(self.cfg.pubkey,req.headers,job.ws_url().encode())):
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(max_msg_size=8192, heartbeat=12, compress=False)
        job.ws = ws
        await ws.prepare(req)
        r = job.run
        gen, pcm, started, last = -1, bytearray(), False, -1
        chunks = asyncio.Queue(2)
        window = 24000  # 3 seconds @ 8 kHz

        async def classify():
            try:
                while True:
                    g, frames = await chunks.get()
                    if g!=r.generation or r.state not in MEDIA_PHASES:
                        continue
                    text = await self.cfg.speech.decode(frames)
                    if r.state not in MEDIA_PHASES:
                        continue
                    sig = r.classify(text)
                    del text, frames
                    if sig and (g==r.generation or sig[0]=='auth'):
                        job.enqueue(('signal',*sig,g))
            except Exception:
                job.enqueue(('event','media_lost','business'))
                await ws.close()

        t = asyncio.create_task(classify())
        try:
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    break
                obj = json.loads(msg.data)
                kind = obj['event']
                if kind=='start':
                    p = obj['start']
                    fmt = p['media_format']
                    expected, leg, _ = unstate(p['client_state'])
                    ccid = p['call_control_id']
                    if (started or expected!=r.id or leg!='business' or not isinstance(ccid,str) or not 0<len(ccid)<=512 or
                            job.legs.get('business',ccid)!=ccid or
                            (fmt.get('encoding'),fmt.get('sample_rate'),fmt.get('channels'))!=('PCMU',8000,1)):
                        break
                    job.legs.setdefault('business',ccid)
                    started = True
                elif kind=='media' and started and r.state in MEDIA_PHASES:
                    media = obj['media']
                    if media['track']!='inbound':
                        continue
                    chunk = int(media['chunk'])
                    if chunk <= last:
                        continue
                    if gen!=r.generation:
                        gen=r.generation
                        pcm.clear()
                    last=chunk
                    pcm.extend(base64.b64decode(media['payload'],validate=True))
                    if len(pcm)>=window:
                        if chunks.full():
                            # Falling behind makes callbacks unsafe; terminate rather than skip prompts.
                            break
                        chunks.put_nowait((gen,bytes(pcm[:window])))
                        del pcm[:window-2400]  # 300ms overlap for phrases split across windows.
                elif kind=='stop' or (r.state not in MEDIA_PHASES | {'dialing'}):
                    break
        except (KeyError, TypeError, ValueError, AttributeError):
            pass
        finally:
            pcm.clear()
            t.cancel()
            if r.state in MEDIA_PHASES or r.state=='dialing':
                job.enqueue(('event','media_lost','business'))
            while not chunks.empty():
                chunks.get_nowait()
            await asyncio.gather(t,return_exceptions=True)
        return ws

    async def index(self, req):
        return web.FileResponse(ROOT/'index.html')

    async def script(self, req):
        return web.FileResponse(ROOT/'ui.js')

    async def style(self, req):
        return web.FileResponse(ROOT/'ui.css')

    async def audio(self, req):
        name = req.match_info['name']
        if self.cfg.mode!='live' or name not in CLIPS:
            raise web.HTTPNotFound()
        return web.FileResponse(ROOT/'audio'/(name+'.wav'))

    def webapp(self):
        app = web.Application(client_max_size=32768,middlewares=[self.guard])
        app.cleanup_ctx.append(self.lifecycle)
        app.add_routes([web.get('/',self.index),web.get('/ui.js',self.script),web.get('/ui.css',self.style),
                        web.get('/api/info',self.info),web.post('/api/calls',self.start),
                        web.get('/api/calls/{id}',self.status),web.post('/api/calls/{id}/cancel',self.cancel),
                        web.post('/api/calls/{id}/confirm',self.confirm),web.post('/telnyx/events',self.webhook),
                        web.get('/telnyx/media/{id}/{token}',self.ws_media),web.get('/audio/{name}.wav',self.audio)])
        return app


if __name__=='__main__':
    os.umask(0o077)
    cfg = config_from_env()
    web.run_app(Service(cfg).webapp(),host='127.0.0.1',port=cfg.port,access_log=None)
