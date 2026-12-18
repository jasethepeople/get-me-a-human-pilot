"""RAM-only inbound PCMU decoding and local Whisper. No customer leg is streamed."""
import asyncio


def linear(byte):
    u = (~byte) & 255
    magnitude = (((u & 15) << 3) + 132) << ((u >> 4) & 7)
    return (132 - magnitude if u & 128 else magnitude - 132) / 32768.0


class LocalSpeech:
    def __init__(self, model):
        import numpy as np
        from faster_whisper import WhisperModel
        self.np = np
        self.table = np.array([linear(i) for i in range(256)], dtype=np.float32)
        self.model = WhisperModel(model, device='cpu', compute_type='int8', local_files_only=True,
                                  cpu_threads=2, num_workers=1)
        self.lock = asyncio.Lock()

    def _decode(self, encoded):
        np = self.np
        source = self.table[np.frombuffer(encoded, dtype=np.uint8)]
        if not len(source) or np.mean(source**2) < 0.000001:
            return ''
        audio = np.empty(len(source) * 2, dtype=np.float32)
        audio[::2] = source
        audio[1:-1:2] = (source[:-1] + source[1:]) * 0.5
        audio[-1] = source[-1]
        segments, _ = self.model.transcribe(audio, language='en', beam_size=1, vad_filter=True,
                                             condition_on_previous_text=False, temperature=0.0)
        return ' '.join(s.text for s in segments if s.no_speech_prob < .75)

    async def decode(self, encoded):
        async with self.lock:
            # Shield the worker: cancellation cannot interrupt CPU inference. Wait for it
            # before another decode uses the model; discard the result on cancellation.
            work = asyncio.create_task(asyncio.to_thread(self._decode, encoded))
            try:
                return await asyncio.shield(work)
            except asyncio.CancelledError:
                await asyncio.gather(work, return_exceptions=True)
                raise
