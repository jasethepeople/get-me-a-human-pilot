"""Generate static prompts on the host with a local Piper voice model."""
import os
import sys
import wave
from pathlib import Path

from core import CHALLENGES, PHONE


def main():
    from piper import PiperVoice
    model = sys.argv[1]
    caller = os.environ['TELNYX_FROM']
    if not PHONE.fullmatch(caller):
        raise SystemExit('TELNYX_FROM must be the owned US-format Telnyx number.')
    callback_id = ' '.join(caller[2:])
    intro = ('I am an automated assistant calling for a customer, from Get Me a Human. '
             f'Our callback number is {callback_id}. ')
    prompts = {
        'disclosure': intro,
        'representative': intro + 'Please connect me with a customer support representative.',
        'handoff': intro + 'Thank you. One moment while I connect the customer.',
        'auth_handoff': intro + 'One moment while I connect the customer to handle this step.',
        'accept': 'This is the Get Me a Human automated callback you requested. Press one to join, or hang up to decline.',
    }
    for phrase in CHALLENGES:
        prompts[phrase.replace(' ', '-')] = intro + f'If you are a live representative and can take the call, please say: {phrase}.'
    voice = PiperVoice.load(model)
    dest = Path(__file__).resolve().parent / 'audio'
    dest.mkdir(exist_ok=True)
    for name, text in prompts.items():
        temp = dest / (name + '.tmp')
        with wave.open(str(temp), 'wb') as wav:
            voice.synthesize_wav(text, wav)
        temp.replace(dest / (name + '.wav'))


if __name__ == '__main__':
    main()
