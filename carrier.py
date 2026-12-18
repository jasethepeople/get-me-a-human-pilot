"""Telnyx boundary. Only configured numbers and fixed, locally synthesized clips."""
import asyncio
import base64
import time
import uuid
from urllib.parse import quote

import aiohttp
from cryptography.exceptions import InvalidSignature


def verify(key, headers, payload, now=None):
    try:
        stamp = headers['telnyx-timestamp']
        if len(stamp) > 12 or abs(int(stamp) - (time.time() if now is None else now)) > 300:
            return False
        sig = base64.b64decode(headers['telnyx-signature-ed25519'], validate=True)
        key.verify(sig, stamp.encode('ascii') + b'|' + payload)
        return True
    except (KeyError, ValueError, InvalidSignature):
        return False


def state(run_id, leg, tag=''):
    return base64.b64encode(f'{run_id}:{leg}:{tag}'.encode()).decode()


def unstate(text):
    run, leg, tag = base64.b64decode(text, validate=True).decode().split(':')
    if str(uuid.UUID(run)) != run or leg not in {'business', 'callback'} or len(tag) > 32:
        raise ValueError('Invalid call state')
    return run, leg, tag


class CarrierError(Exception):
    pass


class Carrier:
    def __init__(self, http, config):
        self.http, self.cfg = http, config

    async def post(self, path, body, command_id):
        try:
            async with self.http.post(
                'https://api.telnyx.com/v2' + path, json={**body, 'command_id': command_id},
                headers={'Authorization': 'Bearer ' + self.cfg.key}, allow_redirects=False,
            ) as resp:
                if resp.status < 200 or resp.status >= 300:
                    raise CarrierError(f'Carrier returned HTTP {resp.status}.')
                return (await resp.json())['data']
        except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, ValueError, TypeError):
            # A timed-out dial may still have been accepted. Never redial automatically.
            raise CarrierError('Carrier response unavailable; no automatic retry.') from None

    async def dial(self, r, leg, stream_url):
        business = leg == 'business'
        body = dict(connection_id=self.cfg.connection, to=r.route.number if business else self.cfg.callback,
                    client_state=state(r.id, leg), webhook_url=self.cfg.origin + '/telnyx/events',
                    timeout_secs=45 if business else 25, time_limit_secs=self.cfg.cap)
        body['from'] = self.cfg.caller
        if business:
            body.update(stream_url=stream_url, stream_track='inbound_track', stream_codec='PCMU')
        data = await self.post('/calls', body, str(uuid.uuid5(uuid.UUID(r.id), 'dial:' + leg)))
        cid = data.get('call_control_id')
        if not isinstance(cid, str) or not 0 < len(cid) <= 512:
            raise CarrierError('Carrier did not return a call control ID.')
        return cid

    async def command(self, r, cid, name, tag='', **args):
        if name == 'hangup':
            tag = cid
        command_id = str(uuid.uuid5(uuid.UUID(r.id), f'{name}:{tag}'))
        return await self.post('/calls/' + quote(cid, safe='') + '/actions/' + name, args, command_id)
