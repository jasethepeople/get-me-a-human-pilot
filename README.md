# Get Me a Human — one-company pilot

Self-hosted Python web app for Contabo. No app store, AWS service dependency, cloud speech model, or payment account. The repository includes an offline simulator and a **private, opt-in** Telnyx adapter. No phone tree, model quality, real handoff, disclosure approval, or Telnyx account has been validated by the simulator. Nothing is billed by the app.

## Run the demo

Use Python 3.11 or 3.12 from the project directory:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest -v
python app.py
```

Open `http://127.0.0.1:8080`. Try successful connection, authentication handoff, no answer, missed callback, or closed/voicemail. This only simulates events, and it never contacts Telnyx; the tests include signed webhook and WebSocket fixtures with a fake carrier and speech engine. End-of-run operator labeling distinguishes a challenged greeting from a confirmed human. Demo and live log views are separate.

## Contabo pilot setup (live is OFF by default)

1. Pick one US toll-free business support line whose company has permitted this pilot method; verify the number on its official site. Check applicable disclosure, consent, carrier, and line-specific rules before calling; disclosure alone does not establish consent. Copy `route.example.json` to `route.json`. Replace **all** placeholders with the business, department, official contact URL and today's date. Leave the menu array empty if unmeasured. Add only manually checked, exact menu phrase → single DTMF mappings. No timed blind key sequences, sensitive steps, or user-entered destinations; entries older than 30 days refuse to dial.
2. Install `requirements-live.txt`. Keep a local, complete CTranslate2 faster-whisper English model (for example a `base.en` conversion) and local Piper ONNX voice plus its matching `.onnx.json`. Point `WHISPER_MODEL_DIR` at the former. Choose a voice permitted for your use. With `TELNYX_FROM` set to your owned caller ID, run `python make_audio.py /absolute/path/to/voice.onnx`. The script generates static, disclosed prompts; rerun if the caller ID changes. The app serves only named prompt WAVs, never call audio. The Whisper model loads on startup and never fetches a model remotely.
3. In Telnyx, configure a Voice API Application/outbound profile with your own caller ID, US-only outbound controls, spend caps, and the appropriate STIR/SHAKEN configuration. Keep carrier recording/transcription **off**. Set the **HTTPS** webhook to `https://your-origin/telnyx/events`; the business leg asks Telnyx to send signed inbound PCMU media over WSS. Use a valid certificate. Caddy terminates TLS and forwards both HTTPS and WSS; see `Caddyfile.example`. Do not log webhook bodies, authorization headers or media URLs. Keep the callback to a phone you control. On both ends start with a consenting test receiver before trying any ordinary support queue. If the carrier reports a failed or uncertain command, inspect the call in Telnyx before another attempt.
4. Put the following in a root-readable-only, mode `0600` host env file (not in Knowledge, a repo, or chat). Generate the access token locally, e.g. `openssl rand -hex 32`, and save it in your password manager. The service example reads this file and runs one process as an unprivileged `phonepilot` user. Keep the database/models readable to that service and allow only the state folder to be writable. Keep host swap disabled or encrypted and disable crash dumps for the service. Do not scale replicas: call control is intentionally single-process during this pilot.

```ini
APP_MODE=live
PILOT_ACCESS_TOKEN=<operator token>
PUBLIC_HTTPS_ORIGIN=https://phone.example.org
TELNYX_API_KEY=<Telnyx API key>
TELNYX_CONNECTION_ID=<Voice API Application ID>
TELNYX_PUBLIC_KEY=<account Ed25519 public key in base64>
TELNYX_FROM=<owned E.164 Telnyx number>
PILOT_CALLBACK_TO=<your E.164 callback phone>
PILOT_ROUTE_FILE=/opt/get-me-a-human/route.json
WHISPER_MODEL_DIR=/opt/get-me-a-human/models/base.en
PILOT_CAP_SECONDS=900
```

5. Copy the example systemd unit and point Caddy at localhost. Open the HTTPS pilot page and unlock it with the operator token. Tick the confirmation checkbox and start one call. Your callback requires you to press **1** before bridging, so voicemail cannot accept the bridge by merely answering. Use Stop call if needed. Capture the date, menu steps, time to bridge, result, and whether you really spoke with a representative. Compare against carrier events. Never publish unverified results as a fact about a company.

### Gates before a real support pilot

- Confirm the disclosure clip actually plays (`call.playback.ended` for its client-state tag). Listen for acceptable latency and for how the line handles the disclosed introduction. Calibrate prompt matching on this route. Silence/music is waited out, not proof of hold or of a human. A recognized greeting plus challenge reply is a **heuristic**, not proof; synthetic voices can answer too. Mark the actual result yourself.
- Verify `streaming.stopped` and local socket closure before the carrier dials the callback (including case where a PIN request happens mid-menu). Customer audio is not routed to the app. The pre-handoff inbound business stream is transient and can contain whatever the business says unexpectedly: **the app does not guarantee that Whisper will catch every sensitive prompt**. Don't use it with regulated/sensitive lines until independently reviewed. Decline if unsure, and never disclose credentials until directly connected.
- Verify a failed audio stream, a missed callback, a timeout, a closed line, and stopping a call don't leave either leg running. Carrier duration limits backstop process crashes; late signed calls tied to an interrupted ID are hung up on receipt. This pilot uses bounded in-process event queues, not durable webhook delivery; it deliberately does not resume an interrupted call.
- One live call at a time, at most five in 24 hours; one minute cooldown on clean hangup, or until the original cap plus a minute if cleanup is uncertain. Verify carrier-side limits too. The private SQLite log stores only route/outcome/elapsed/step metadata and the operator label, not transcripts, recordings, callback numbers or payment details. Records older than 30 days are removed on the next run. Telnyx has its own call-detail data; this app cannot make promises about carrier retention.

Not in this milestone: public directory and truth table, arbitrary numbers, customer accounts or browser calling, payment/Stripe/BTC, general conversational negotiation, or production readiness. Set price only after one real measured call and a review of costs and compliance. Describe the product and its use truthfully to every provider.
