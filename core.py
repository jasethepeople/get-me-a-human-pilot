"""Single-call policy. No carrier I/O, free-form speech, or transcript storage."""
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

PHONE = re.compile(r'\+1[2-9]\d{2}[2-9]\d{6}', re.ASCII)
TOLL_FREE = {'800', '833', '844', '855', '866', '877', '888'}
CHALLENGES = ('green lantern', 'silver mountain', 'purple garden', 'orange bicycle')
AUTH = re.compile(r'\b(pin|pass ?code|password|account (?:number|id)|social security|security question|verification code|one time code|credit card|debit card|card (?:number|details)|payment details|date of birth|zip code|billing address|confirm your identity|verify your identity|verify your account|confirm your phone number)\b')
HOLD = re.compile(r'\b(please hold|stay on the line|your call is important|estimated wait|next available|thank you for (?:holding|waiting)|all (?:our )?(?:agents|representatives) are busy)\b')
END = re.compile(r'\b(leave a message|after the (?:tone|beep)|mailbox|we are (?:currently )?closed|our offices are closed|we cannot take your call)\b')
HUMAN = re.compile(r'\b(?:my name is \w+|this is \w+ (?:speaking|how)|how (?:may|can) i (?:help|assist) you)\b')
BOT = re.compile(r'\b(?:virtual assistant|automated assistant|automated system|say a few words|tell me why you are calling)\b')


def norm(s):
    return ' '.join(re.findall(r'[a-z0-9]+', s.lower()))


@dataclass(frozen=True)
class Step:
    phrase: str
    digits: str


@dataclass(frozen=True)
class Route:
    company: str
    department: str
    number: str
    source: str
    checked: str
    steps: tuple[Step, ...] = ()

    @classmethod
    def load(cls, obj):
        out = cls(obj['company'], obj['department'], obj['number'], obj['source'], obj['checked'],
                  tuple(Step(norm(s['phrase']), s['digits']) for s in obj['steps']))
        d = date.fromisoformat(out.checked)
        if not PHONE.fullmatch(out.number) or out.number[2:5] not in TOLL_FREE:
            raise ValueError('Pilot target must be a US-format toll-free number.')
        if not date.today() - timedelta(days=30) <= d <= date.today():
            raise ValueError('Recheck ownership of the toll-free number (30-day limit).')
        if not out.source.startswith('https://') or not out.company.strip() or not out.department.strip():
            raise ValueError('Set the business, department, and official source URL.')
        if len(out.steps) > 10 or any(len(s.phrase) < 8 or not re.fullmatch(r'[0-9*#]', s.digits) or AUTH.search(s.phrase) for s in out.steps):
            raise ValueError('Each menu step needs a distinct prompt and one non-sensitive DTMF key.')
        if len({s.phrase for s in out.steps}) != len(out.steps):
            raise ValueError('Menu prompts must be distinct.')
        return out


MEDIA_PHASES = {'disclosing', 'navigating', 'requesting', 'holding', 'challenge_playing', 'challenge_wait'}
DONE = {'connected', 'auth_handoff', 'no_connection', 'cancelled', 'timed_out', 'failed', 'interrupted'}


@dataclass
class Run:
    id: str
    mode: str
    route: Route
    challenge: str
    state: str = 'dialing'
    step: int = 0
    requests: int = 0
    tried_challenge: bool = False
    reason: str = ''
    auth: bool = False
    human_signal: bool = False
    bridged: bool = False
    media_stopped: bool = False
    pending: str = ''
    generation: int = 0
    deferred: tuple[str,str] | None = None
    history: list = field(default_factory=list)

    def move(self, state):
        self.state = state
        self.generation += 1
        self.history.append(state)

    def finish(self, state, reason):
        self.reason = reason
        self.move(state)
        return [('hangup', 'business'), ('hangup', 'callback')]

    def play(self, name):
        self.pending = name
        return [('play', name)]

    def classify(self, speech):
        s = norm(speech[:2000])
        if not s or self.state not in MEDIA_PHASES:
            return None
        if AUTH.search(s):
            return ('auth', '')
        if END.search(s):
            return ('closed', '')
        if HOLD.search(s):
            return ('hold', '')
        if self.state == 'challenge_wait' and re.search(r'\b'+re.escape(self.challenge)+r'\b', s) and not re.search(r'\b(?:say|repeat|phrase|words)\b', s):
            return ('response', '')
        if self.state in {'disclosing', 'navigating', 'holding', 'requesting'}:
            if self.step < len(self.route.steps):
                expect = self.route.steps[self.step]
                if re.search(r'\b'+re.escape(expect.phrase)+r'\b', s):
                    return ('menu', str(self.step))
            if BOT.search(s):
                return ('bot', '')
            if HUMAN.search(s):
                return ('greeting', '')
        return None

    def signal(self, kind, detail=''):
        if self.state not in MEDIA_PHASES:
            return []
        if kind == 'auth':
            self.auth = True
            self.move('stopping_media')
            return [('stop_media', '')]
        if kind == 'closed':
            return self.finish('no_connection', 'The line said it was closed or reached voicemail.')
        # The IVR may already be speaking over our opening disclosure. Keep only
        # the classified cue, never the prompt, and do not act before disclosure ends.
        if self.state == 'disclosing' and kind in {'hold','menu','bot','greeting'}:
            if self.deferred is None:
                self.deferred = (kind,detail)
            return []
        if kind == 'hold' and self.state == 'navigating':
            self.move('holding')
        elif kind == 'menu' and self.state in {'navigating', 'holding'} and detail == str(self.step) and self.step < len(self.route.steps):
            digit = self.route.steps[self.step].digits
            self.step += 1
            self.move('navigating')
            return [('dtmf', digit)]
        elif kind == 'bot' and self.state in {'navigating', 'holding'} and self.requests < 1:
            self.requests += 1
            self.move('requesting')
            return self.play('representative')
        elif kind == 'greeting' and self.state in {'navigating', 'holding'} and not self.tried_challenge:
            self.tried_challenge = True
            self.move('challenge_playing')
            return self.play(self.challenge.replace(' ', '-'))
        elif kind == 'response' and self.state == 'challenge_wait':
            self.human_signal = True
            self.move('stopping_media')
            return [('stop_media', '')]
        return []

    def event(self, kind, leg='', tag='', ok=True):
        if self.state in DONE:
            return []
        if kind == 'expired':
            if self.bridged:
                return self.finish('auth_handoff' if self.auth else 'connected', 'Call ended at the pilot time cap.')
            return self.finish('timed_out', 'The pilot time cap was reached before a connection.')
        if kind == 'cancel':
            return self.finish('cancelled', 'Stopped by the operator.')
        if kind == 'hangup':
            if self.bridged:
                return self.finish('auth_handoff' if self.auth else 'connected', 'Call ended after the bridge.')
            return self.finish('no_connection', 'One leg ended before the bridge was confirmed.')
        if kind == 'media_lost' and self.state in MEDIA_PHASES | {'dialing'}:
            return self.finish('failed', 'Media stopped unexpectedly; the app hung up.')
        if kind == 'answered' and leg == 'business' and self.state == 'dialing':
            self.move('disclosing')
            return self.play('disclosure')
        if kind == 'play_done' and leg == 'business' and tag == self.pending and self.state in {'disclosing', 'requesting', 'challenge_playing', 'announcing'}:
            self.pending = ''
            if not ok:
                return self.finish('failed', 'Required disclosure or prompt did not play.')
            if self.state in {'disclosing', 'requesting'}:
                self.move('navigating')
                if self.deferred:
                    cue, self.deferred = self.deferred, None
                    return self.signal(*cue)
            elif self.state == 'challenge_playing':
                self.move('challenge_wait')
            else:
                self.move('calling_back')
                return [('dial', 'callback')]
        if kind == 'challenge_timeout' and self.state == 'challenge_wait':
            self.move('holding')
        if kind == 'stream_stopped' and leg == 'business' and self.state == 'stopping_media':
            self.media_stopped = True
            self.move('announcing')
            return self.play('auth_handoff' if self.auth else 'handoff')
        if kind == 'answered' and leg == 'callback' and self.state == 'calling_back':
            self.move('accept_callback')
            return [('gather', '')]
        if kind == 'gather_done' and leg == 'callback' and tag == 'accept' and self.state == 'accept_callback':
            if not ok or not self.media_stopped:
                return self.finish('no_connection', 'Callback was not accepted; nothing was bridged.')
            self.move('bridging')
            return [('bridge', '')]
        if kind == 'bridged' and leg == 'business' and self.state == 'bridging':
            self.bridged = True
            self.move('in_call')
        return []
