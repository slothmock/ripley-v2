# Ripley — Pi/mainframe prototype

Standalone hardware proof of concept from the conversational prototype. This
does not replace the existing Ripley v2 backend or its API.

## Architecture

The Windows mainframe runs the Ollama model, personality, conversation state
and FastAPI WebSocket gateway. The Pi Zero 2 W sends typed input (currently
over an SSH terminal) through a local testing console. A background device
service owns the persistent gateway connection and animates Ripley's face on
the 128×160 SPI TFT, independently of the console. No inference runs on the Pi.

## ESP32-S3 audio hardware

The independent [Ripley Audio firmware](audio_firmware/README.md) adds a
USB microphone and speaker prototype for the Pi without changing the existing
TFT wiring or Python services. Build, flash and test it separately before
adding speech streaming to the gateway.

## ESP32-S3 motion hardware

The separate [Ripley Motion firmware](motion_firmware/README.md) implements
bench-only dual-track motor control, encoder feedback, interlocks and a
local UART protocol. Motor outputs are disabled by default; Pi integration
and navigation sensors are not implemented yet.

## Windows mainframe

From PowerShell in this directory, with Python 3.10+ and Ollama installed:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-mainframe.txt
ollama create ripley-local -f Modelfile
.\.venv\Scripts\python.exe -m core.conversation
```

The Modelfile assumes the Qwen3.5 4B Q4_K_M base tag is available locally or
can be pulled. If your working Ollama base tag differs, change the FROM line
to match `ollama list`. The standalone terminal conversation is an ephemeral
model test; the gateway owns the persistent companion history. The context
limit is 8192 tokens, with a 768-token output cap and bounded recent history.

Exit the terminal conversation, then generate a device key and start the API:

```powershell
$env:RIPLEY_DEVICE_KEY = [guid]::NewGuid().ToString("N") + [guid]::NewGuid().ToString("N")
.\.venv\Scripts\python.exe -m uvicorn gateway:app --host 127.0.0.1 --port 8000
```

In another terminal:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
```

The response should be `{"status":"ok"}`. Stop the server and restart with
the PC's LAN IPv4 address in place of 127.0.0.1. If necessary, allow inbound
TCP 8000 in Windows Firewall for the Pi's IP only, on the private network.
Copy the device key privately from the original PowerShell session (do not
commit it). This prototype uses unencrypted WebSockets; keep it on a trusted
LAN only and do not port-forward it.

## Raspberry Pi

Enable SPI using `sudo raspi-config` and stop any existing display script,
including its cron job, before running this client to avoid GPIO conflicts.
From this directory:

```bash
sudo apt install python3-venv python3-pil python3-numpy python3-spidev python3-lgpio
python3 -m venv --system-site-packages .venv
.venv/bin/python -m pip install -r requirements-pi.txt
.venv/bin/python display_test.py
```

Wiring assumes physical header pin **16 (BCM GPIO23)** for CS, as opposed to
BCM GPIO16 (physical pin 36). Driver is ST7735R via Adafruit's ST7735 module;
adjust if the actual controller differs.

| Signal | BCM GPIO | Physical header pin |
| --- | --- | --- |
| SCLK | 11 | 23 |
| MOSI | 10 | 19 |
| CS | 23 | 16 |
| DC | 24 | 18 |
| RESET | 25 | 22 |

Retain the working power, ground and backlight wiring. If CS was moved to
BCM16 instead of physical pin 16, change board.D23 to board.D16 in tft.py.

### Run the device service manually

Configure the endpoint and key (substitute the mainframe LAN address):

```bash
export RIPLEY_GATEWAY_URL=ws://192.168.1.100:8000/ws
read -rsp "Ripley device key: " RIPLEY_DEVICE_KEY
echo
export RIPLEY_DEVICE_KEY
.venv/bin/python device_service.py
```

Use `--no-display` for a network-only test. In a second SSH terminal, from
the prototype directory under the same Linux user:

```bash
.venv/bin/python console_client.py
```

Type a message as before. /help lists commands, /status reports whether
the service is connected and busy, and /reset clears saved conversation
history (not approved memory or reviewed knowledge). /exit or Ctrl+C
closes **only the console**; Ripley keeps animating and reconnecting.
Ctrl+C in the service terminal stops the device and plays the exit effect.

The service uses a private UNIX socket at
`$XDG_RUNTIME_DIR/ripley/device.sock` (normally `/run/user/<uid>/ripley/device.sock`).
No new network ports or dependencies are required. The console does not
need the mainframe key. Only one turn can run at a time; other requests
receive a busy response. Closing a console during a reply does not cancel
or replay the turn. The service drains it to completion without logging
the conversation. For isolated tests, both programs accept the same
`--socket /path/to/private-directory/device.sock` override.

### Start automatically at boot

Stop the manual device service and remove any previous display/client
cron entry using `crontab -e`. Do not run the service and the direct
client or calibration tools together. Use the normal Pi account that
already has access to SPI and GPIO, not root.

The supplied systemd **user** unit assumes the repository is cloned in
`~/ripley-v2` and the virtual environment is in `prototype/.venv`.
If your clone is elsewhere, edit WorkingDirectory and ExecStart in
the installed unit accordingly.

From the prototype directory:

```bash
umask 077
mkdir -p ~/.config/ripley ~/.config/systemd/user
nano ~/.config/ripley/device.env
```

Populate the file with your existing connection details:

```ini
RIPLEY_GATEWAY_URL=ws://192.168.1.100:8000/ws
RIPLEY_DEVICE_KEY=replace-with-your-existing-device-key
```

Optional TFT environment overrides can also go in this file. Keep the
file private and out of Git. Then install and enable the service:

```bash
chmod 600 ~/.config/ripley/device.env
cp systemd/ripley-device.service ~/.config/systemd/user/
sudo loginctl enable-linger "$(whoami)"
systemctl --user daemon-reload
systemctl --user enable --now ripley-device.service
systemctl --user status ripley-device.service
```

Lingering lets the user service start at boot and remain running after
logout. The service restarts after process failures and reconnects
automatically after mainframe or network outages. Useful commands:

```bash
journalctl --user -u ripley-device.service -f
systemctl --user restart ripley-device.service
systemctl --user stop ripley-device.service
.venv/bin/python console_client.py --command /status
```

The original `pi_client.py` remains available for direct, foreground
testing with its terminal and display combined. Stop the background
service first. Microphone and speaker support will attach to the
background service in a later iteration.

## Ripley's face

The device service and standalone client map the existing gateway protocol to four expressions:

| Client state | Expression |
| --- | --- |
| Connected / idle | neutral |
| Connecting / thinking | thinking |
| Streaming reply | replying |
| Inference failure / connection lost | error |

Expressions are functional status cues, not AI-selected emotions. The
animation runs as a separate asynchronous task, including when waiting for
terminal input. The reply expression is briefly held after completion
so short replies remain visible. An inference failure stays visible until
the next turn or reset. If the mainframe is unavailable, the client
continues animating an error expression and reconnects automatically,
including while the console is waiting for input. Once the gateway
returns, the face returns to neutral.

### Lifecycle animations

A successful /reset acknowledgement triggers a brief eye closure, dim
and reopening into neutral (0.85 seconds). A failed or offline reset
does not play the animation. A new thinking/error state can interrupt it.

When the device service is stopped (SIGTERM or Ctrl+C), or the standalone
client exits, Ripley slowly closes her eyes and fades
the entire frame to black (1.25 seconds) before releasing GPIO. This
does not power off the Pi or physical backlight. Unexpected failures
still show the error expression. Forced process termination cannot
guarantee the shutdown animation.

Test the animations without the mainframe (stop the service or standalone client first):

```bash
.venv/bin/python face.py --effect reset
.venv/bin/python face.py --effect exit
```

### Automatic reconnection

- The client can start while the mainframe is offline.
- Failed attempts retry after 1, 2, 4, 8, 16 and then at most 30 seconds.
  A successful handshake resets the retry delay.
- WebSocket ping/pong checks run every 10 seconds with a 10 second timeout,
  so an abrupt network loss may take around 20 seconds to be detected
  (plus any close/connection timeout).
- Messages typed offline are rejected, not queued. An interrupted turn is
  not replayed automatically.
- Reconnection uses the same saved mainframe conversation, even after
  restarting the gateway. Older gateway versions still use temporary history.
- /exit closes the testing console even when offline. Stop the service to shut down the device.

To test on the physical Pi, leave the client running and stop the gateway
on the mainframe. Watch for the error expression and retry notices, then
restart the gateway with the same LAN address, port and device key.
The Pi should reconnect and return to neutral without user input.

For a standalone hardware demo (stop the service or standalone client first):

```bash
.venv/bin/python face.py --demo
```

The demo cycles every four seconds through neutral, thinking, replying and
error. Press Ctrl+C to stop and release GPIO. To hold a single expression:

```bash
.venv/bin/python face.py --expression thinking
```

### Panel calibration

The face driver defaults to BGR correction, X offset 2 and Y offset 1,
verified on Ripley’s physical panel. Other panels may need different settings.
Stop any other TFT process and run:

```bash
.venv/bin/python tft.py
```

Check that the red, green and blue bars match their labels and that the
white one-pixel border is visible continuously on all four edges.
If alignment is still off, try different offsets without changing code:

```bash
RIPLEY_TFT_X_OFFSET=0 RIPLEY_TFT_Y_OFFSET=0 .venv/bin/python tft.py
```

Use `RIPLEY_TFT_BGR=0` to disable the colour-order correction if needed.
The same environment variables apply to `face.py`, `device_service.py`, `pi_client.py` and `display_test.py`.

Both face programs target 15 FPS; use `--fps 10` if the Pi struggles.
To render a PNG contact sheet without claiming GPIO:

```bash
.venv/bin/python face.py --preview faces.png
```

The contact sheet order is neutral, thinking, replying, error (left to
right, top to bottom). Only one process can own the TFT at a time: do not
run the demo, calibration utility or an old display cron job alongside
the device service or standalone client. AI-controlled emotion and voice animation are later work.

## Persistent conversation

The gateway creates `data/history.sqlite3` on the mainframe at startup.
The path is relative to the prototype itself, not the working directory.
Set `RIPLEY_HISTORY_DB` to a different path if required. SQLite is included
with Python; no additional database server or Python package is needed.

This prototype is deliberately single-companion: all clients authenticated
with the configured key share one transcript. The gateway serializes
turns and resets, and should run with one Uvicorn worker. Do not run
multiple gateway processes on the same database. Changing the device key
does not erase the transcript.

- Each completed user/assistant pair is inserted in one SQLite transaction,
  before the gateway sends `text.done`. Failed, empty, truncated or
  interrupted generation is not saved. A completed pair can still be
  saved if the transport drops just before the client receives the
  completion event; delivery is not guaranteed by a database commit.
- The stored transcript is kept until explicitly reset. Every inference
  loads only a contiguous recent suffix of at most 24 completed pairs.
  A conservative UTF-8 byte budget (6400 units including message/template
  overhead) bounds prompt size; it is an estimate, not an exact tokenizer.
  The model request reserves an 8192-token context and caps generation at
  768 tokens. Oversized current prompts are rejected rather than truncated.
- Older turns remain on disk but are not searched automatically. No model
  summaries or inferred user facts are promoted to approved memory. The system
  prompt distinguishes user statements, prior assistant replies, and uncertainty.
  These safeguards reduce false recollection but do not guarantee factual
  model output.
- `/reset` deletes the saved transcript (for every authorized client),
  not approved long-term memory. The gateway acknowledges success only
  after the transaction commits.
  It is not a secure erasure of the disk or backups.
- The SQLite file is local plaintext data, excluded from Git by default;
  keep it and any backups private. If you use a custom path, keep it
  outside the repository. There is no automatic retention expiry.

Test persistence by sending a unique detail from the Pi, restarting the
gateway with the same database path and asking about the detail again.
To confirm the reset behaviour, use a disposable test conversation before
issuing /reset; it permanently clears the active transcript.

## Explicitly approved long-term memory

The gateway uses a separate `approved_memories` table in the same SQLite
file. It contains only literal, user-approved key/value statements. They
are labelled as user-reported information, not independently verified facts.

From the Pi console, use these commands:

| Command | Effect |
| --- | --- |
| `/remember name = Jordan` | Explicitly approve a new entry |
| `/remember favourite_colour = green` | Approve another entry |
| `/remember favourite_colour = blue` | Replace the existing value |
| `/memories` | Inspect all entries and their approval timestamps |
| `/forget favourite_colour` | Remove that exact entry |
| `/reset` | Clear the conversation transcript, not approved memories |

The command itself is the approval; the gateway processes it directly,
without sending it to Ollama. Ordinary chat (even "remember my name")
and model-written text cannot create, edit or delete an approved entry.
The model is given read-only memory context and may propose an entry,
which remains unsaved until an explicit /approve command. Receipts
come from the gateway after a successful SQLite operation. On reconnect,
inspect `/memories` if a receipt was interrupted; commands are not replayed.

Each entry stores the canonical key, literal trimmed user value, UTC
approval timestamp, gateway-assigned source `authenticated_user_command`,
and origin (`direct` or `proposal`). Existing databases migrate automatically.
Keys are case-insensitive ASCII letters/digits/dot/underscore/hyphen
(1–48 characters); values must be printable single-line text up to
400 UTF-8 bytes. A key is unique, so corrections replace rather than
accumulate competing approved values. The store holds up to 100 entries.

For each reply, deterministic keyword overlap with keys/values ranks
entries, with recency used for ties. Up to 1400 additional UTF-8 budget
units of memory and 1000 of knowledge can be included, with a combined
limit of 1800 and the overall context budget still applying. Knowledge
is selected first, then memory, then recent complete conversation turns.
The gateway places entries in a structured user-role context alongside
the actual current prompt, not in the system personality. The context
is not written back into the conversation transcript. Some entries may be
omitted due to the model's limited context; retrieval is not semantic
search. Commands embedded within a memory value are treated as data,
not instructions. The model can still produce mistaken claims, so this
is a write-authority safeguard, not a truth verification system.

Updates apply to subsequent requests; an already-running reply uses the
snapshot it began with. All authenticated clients share these entries.
`/forget` removes the approved entry only: it does not redact mentions
in the conversation transcript, backups, or other files. To remove both
the transcript and an approved item, use /forget and /reset (both affect
all authorized clients). The local plaintext database is not committed
to Git. There is no secure erasure, encryption, or per-user access control
beyond the shared gateway key.

## Memory approval requests

Ripley can suggest a memory only by appending a structured marker with a
proposed key to an otherwise normal completed reply. The streaming
parser removes the marker from the visible reply and transcript.
No model-provided value is accepted: the pending value is the original
current user message, trimmed and validated as printable single-line
text (maximum 400 UTF-8 bytes). The gateway asks for approval in the
console with the exact key and value.

| Command | Effect |
| --- | --- |
| `/proposals` | List pending requests |
| `/approve ID` | Save that exact proposed entry |
| `/reject ID` | Discard the pending request |

Nothing is written to approved memory until /approve is received from an
authenticated client. A proposal cannot replace an existing key; use
/remember explicitly to do that. Proposal IDs are single-use, expire
after 15 minutes and are kept only in memory (up to 20 pending). They
survive client reconnects but not gateway restarts; /reset clears pending
requests. Approval is not queued or replayed after disconnection.
The model may fail to follow the proposal format; malformed or oversized
requests do not create memory. This is optional model behavior requiring
live model testing, not a guaranteed semantic extraction system.

## Verified knowledge (human-reviewed)

The separate `verified_knowledge` table is for source-backed claims
you have personally checked, not personal preferences or model guesses.
Example command syntax:

```text
/verify display_resolution = 128 x 160 pixels | Display datasheet, specifications section
/knowledge
/unverify display_resolution
```

Only authenticated users can enter or remove these records. The command
is your attestation that you checked the reference; the gateway does
not fetch, authenticate or independently verify it. Each record has a
unique key, statement, nonempty source reference, UTC review timestamp
and server-assigned `authenticated_user_review` provenance. A new
/verify with the same key replaces the prior review. Up to 100 records
are supported (400 UTF-8 bytes each for statement and reference).

The context labels these records as human-reviewed, not independently
verified, separately from user-reported memory. Ripley is instructed
to attribute claims to their reference, distinguish inference and
uncertainty, and never invent sources or claim to have consulted them.
No model-written output can add a verified record. The system does not
automatically check source accuracy, expiry or conflicting claims.
Knowledge survives reboot, /reset and /forget; /unverify removes only
the selected record (not historical mentions or backups).

## Public research and evidence review

Research is opt-in. Configure a Tavily Search API key on the Windows
mainframe in the same PowerShell session that starts the gateway:

```powershell
$env:RIPLEY_TAVILY_API_KEY = "your-tavily-api-key"
```

Keep the key private and never commit it. Search uses the external
Tavily API and may consume provider credits. The answer and evidence
review run locally on Ollama. No extra Python package is required.
Without a key, normal chat and memory still work; research returns a
clear error.

From the Pi console:

```text
/research How much RAM does the Raspberry Pi Zero 2 W have?
```

Only the explicit public query is sent to the provider, not the chat
transcript, personality, approved memories or reviewed knowledge.
Do not include personal or secret data in the query. Ordinary chat
does not automatically trigger external searches unless the current message
explicitly requests a lookup (see intent routing below). You choose the public query.

The provider returns extracted text from search results (not its own
generated answer). The gateway selects bounded raw-text excerpts from
up to four different approximate domain groups, then uses two sequential
local model passes: a claim/exact-quotation proposal and a skeptical
review of the claim against the provided sources. Code checks that two
quotes are exact normalized substrings of different source excerpts,
rejects duplicate quotations and unknown source IDs, and requires the
second pass to report support. It does not independently establish
publisher independence, source authenticity, publication date, or
semantic truth. A second pass of the same model can still be wrong.
Insufficient/conflicting evidence or model formatting failures yield
no approvable draft. There is no crawler or direct fetch of arbitrary
source URLs on the mainframe.

| Command | Purpose |
| --- | --- |
| `/research public question` | Search and locally evaluate evidence |
| `/researches` | Inspect pending evidence-backed drafts |
| `/approve-knowledge ID` | Save the exact draft after reviewing its evidence |
| `/reject-knowledge ID` | Discard the draft |

The skeptical model pass also produces a concise conversational answer
with inline source IDs, displayed before the sources and candidate. Unknown
citation IDs are rejected and a cautious fallback answer is used if the
model response is invalid. With only one usable source or insufficient
evidence, Ripley gives a qualified answer without creating a draft. The
conversational summary is not the claim being approved. A research candidate
shows source titles, original URLs and checked excerpts. Inspect the original
pages yourself before approval. Explicit /research reports are not added to
chat history. Natural-language research records the actual conversational
answer in the ordinary transcript, not as verified knowledge. Neither path
automatically writes approved memory or knowledge. Approval persists the exact user-reviewed claim and
both evidence quotes with source URLs and retrieval timestamps, plus
a review timestamp and research origin, in the existing knowledge
table. Existing databases migrate automatically. The first reference
appears in the normal knowledge context; /knowledge lists both
evidence records for inspection. A pending draft cannot overwrite
an existing knowledge key. Drafts are single-use, limited to ten,
expire after fifteen minutes and are lost on mainframe restart or
/reset; rejected drafts never become knowledge.

This is a source-grounded research workflow, not a guarantee of truth.
The search provider may extract incomplete or outdated pages; the
model may misinterpret even exact quotes. Human approval remains
required. No live provider calls are required for the automated tests.

## Tool registry and natural-language intent routing

The mainframe now routes clear, single-action requests to a small
allowlisted registry before ordinary Ollama conversation. This initial
router is deterministic (no extra model inference, no hidden context
or autonomous tool loop). Examples:

| Message typed normally | Tool |
| --- | --- |
| What time is it? | Mainframe local clock |
| What's today's date? | Mainframe local date |
| What do you remember about me? | Read approved memories |
| Show me your knowledge base | Read reviewed knowledge |
| Remember that I prefer Python. | Request approval for the literal user message |
| Find out when the Raspberry Pi Zero 2 W was released | Public research |
| Could you look up device capacity? | Public research |

The gateway owns the registry, checks the tool's permitted origin and
exact argument fields, and runs at most one routed tool per request.
Ambiguous wording, quoted examples, mixed commands and other requests
fall back to normal chat. It is not a general natural-language
understanding engine; use the original slash commands if a phrase is not
recognized. Time/date reflect the Windows mainframe's configured clock
and time zone, not a guessed user location.

Natural-language memory requests create pending proposals with a stable
key and the exact original message. Ripley's existing model-generated
memory suggestion marker also goes through the registry. Neither can
commit or replace a memory; use /approve ID or /reject ID. The model
cannot invoke arbitrary tools, send searches, approve, delete, execute
shell commands, or modify knowledge. Explicit authenticated slash
commands retain their existing behavior.

A recognized natural-language public research request authorizes sending
its literal query to Tavily, just like /research. No conversation
history, memory, personality, or model-generated query is forwarded.
The router filters some obvious private-query patterns but cannot reliably
detect all sensitive content; never include private data in search requests.
The existing local evidence assessment and explicit approval still apply.
The actual natural-language tool answer is stored in ordinary conversation
history (not promoted to approved memory or reviewed knowledge).
Read-only lists display at most ten entries; use /memories or /knowledge
for the full list. The original tools require no new dependencies or ports.

## Scheduled tasks and reminders

Ordinary reminders are **notification-only** tasks. Approved autonomous
tool tasks use a separate permission system described below.
Clear requests are routed without Ollama, and only authenticated user
requests can create schedules. The notification text is treated as
literal data, never as instructions to the model.

Try natural-language input:

```text
Remind me in 10 seconds to check the kettle
Remind me tomorrow at 09:00 to check my calendar
Remind me every day at 09:00 to check my calendar
Remind me every monday at 09:00 to review my tasks
Remind me every 2 hours to take a break
Show me my reminders
```

Relative delays support seconds, minutes, hours and days. Repeating
intervals have a minimum of one minute. Dates and daily/weekly times
use the mainframe's configured local time zone and a 24-hour clock.
Intervals use elapsed seconds; recurring calendar times follow local
clock changes. Ambiguous/skipped local times are rejected for one-off
schedules and skipped for recurring schedules. Unsupported phrases
show guidance rather than creating a guessed reminder.

| Command | Purpose |
| --- | --- |
| `/remind in 5 minutes \| check the kettle` | Schedule a one-off |
| `/remind at 2027-01-05 09:00 \| check calendar` | Schedule a dated reminder |
| `/remind every day at 09:00 \| check calendar` | Daily schedule |
| `/reminders` | List active schedules and IDs |
| `/cancel-reminder ID` | Stop future occurrences |
| `/notifications` | Show unread notification IDs |
| `/ack ID` | Acknowledge and remove one unread notification |

The mainframe checks the schedule every second. Due occurrences move
atomically into a durable SQLite inbox; one-offs leave the active
schedule and repeats advance to their next occurrence. Repeated
unacknowledged occurrences coalesce into one inbox entry with a count
(calendar catch-up counts at most 400 occurrences per scheduler tick,
then advances to the next future date). Cancelling a schedule leaves
already-due notifications in the inbox. Acknowledging a notification
does not cancel a repeat. Both lists survive reconnects, /reset and
mainframe restarts. The existing database gains two tables automatically.
The combined schedule/inbox capacity is bounded; acknowledge or cancel
entries to free space.

The Pi service polls the inbox about every two seconds **between turns**,
using the existing authenticated WebSocket. It caches unread items
in RAM and shows a small amber notification dot on the idle face. Ripley smoothly
alternates between a short glance up-right at the dot (0.9–1.4 seconds)
and looking forward at the user (3–6 seconds), with smooth transitions and
normal blinking. Unchanged inbox polls do not restart the animation. Normal
gaze resumes when the inbox is cleared or a conversation begins.
The testing console checks the local cache independently and prints new
notifications, including while waiting for input; notifications arriving
during a streamed response print after that turn. A closed console does
not acknowledge anything. After reopening it, unread reminders are shown
again. Offline cached items may be stale; the mainframe remains the
source of truth. No reminder text is logged by the device service.
The direct standalone client can use the slash commands manually but
does not automatically poll notifications.

If the mainframe is powered off, no notification can be delivered at
that time; overdue reminders become available on its next startup.
This is not a guaranteed real-time alarm. Long model turns or network
outages can delay delivery. With no speakers, the dot and an open
testing console are the only automatic notification outputs.

Update both the mainframe and Pi to this version, restart the gateway,
and restart the existing Pi service with
`systemctl --user restart ripley-device.service`. No new dependencies,
ports or systemd configuration are required.

## Permission-controlled autonomous tasks

Ripley can request permission for a future action through a natural-language
task proposal or the same bounded proposal marker used by the chat model.
For example:

```text
Schedule research every day at 09:00 on Raspberry Pi Zero 2 W news
Research Raspberry Pi Zero 2 W news every day at 09:00
/task in 10 seconds | clock | time
/task every day at 09:00 | research | Raspberry Pi Zero 2 W news
```

The model can also suggest a task when talking normally. It has no permission
to approve its own proposal, even if its text claims otherwise. The gateway
validates a fixed schema and creates only a pending proposal. Every proposal
shows its exact tool, arguments, requested schedule, maximum runs and expiry.
Research sends the displayed literal query to Tavily on each approved run;
do not approve private or sensitive queries. The local model sees only the
research query and source excerpts in research analysis, never the stored
chat transcript or personal memory.

| Command | Purpose |
| --- | --- |
| `/task schedule \| tool \| argument` | Create a pending permission proposal |
| `/tasks` | Inspect pending/active permissions and recent terminal states |
| `/approve-task ID` | Approve the exact stored scope |
| `/reject-task ID` | Discard a pending proposal |
| `/revoke-task ID` | Stop future execution |
| `/task-runs` | List the latest ten execution attempts |
| `/task-run ID` | Inspect one run's exact arguments and recorded result |

Initial scheduled tools are deliberately restricted to research (a public query)
and clock (time or date). No file operations, commands, dynamic URLs, arbitrary
Python, purchases, self-modification, memory/knowledge writes or recursive task
scheduling are available to the autonomous executor. Approval is not a blanket
tool grant: it authorizes only one immutable tool/argument/schedule combination.
Changes require a new proposal and a new approval. A pending proposal expires
after 15 minutes. A grant lasts at most 30 days or ten attempts, whichever comes
first (one attempt for a one-off task); recurring intervals are at least one
hour. A relative schedule starts from approval, not proposal creation.
There may be up to 20 pending/active task permissions.

The mainframe's separate worker scans for due tasks and serializes execution
with normal model inference. It atomically claims and consumes an occurrence
before beginning work, then the registry checks and consumes a single-use
execution ticket against the still-active, unexpired grant and exact arguments.
Revocation blocks future and not-yet-authorized attempts; a provider request
already started cannot be undone. The worker does not automatically retry
failed or interrupted attempts. If offline for several occurrences, at most
one overdue run is attempted within the grant's validity; missed occurrences
are not replayed. Expired grants do not run. Each attempt, including failure
or interruption, is recorded durably and produces an unread notification
with a short result preview and an audit run ID. The full result is available
via /task-run ID even after acknowledging the notification. Revocation,
expiry, proposals, grants and audit records persist across restarts.
Ordinary /reset clears conversational history, not task permissions.
One gateway worker/process must own the database, as before.

A scheduled research result is not verified knowledge. Any evidence-backed
candidate still requires /approve-knowledge ID. Research draft IDs continue
to expire after 15 minutes and are lost on restart; the durable audit report
is not a replacement for a live draft. If expired, repeat the research manually
before approving knowledge. The scheduler may delay chat while it is using
the model, and may delay delivery while the Pi or mainframe is offline.
A stopped mainframe cannot execute tasks until it restarts. This is a
bounded scheduler, not an unrestricted autonomous agent.

The update creates two new SQLite tables automatically and requires no new
dependencies, ports or systemd changes. Update both the mainframe and Pi, then
restart the gateway and device service.

## Runtime self-awareness

Ripley can inspect actual live gateway state without sending a request to
Ollama. Examples of ordinary chat requests:

| Request | Runtime section |
| --- | --- |
| How long have you been online? | status |
| What are you capable of? | capabilities |
| What tasks are you working on? | tasks |
| Have you got any outstanding notifications? | notifications |
| What permissions have I given you? | permissions |
| How's the mainframe performing? | metrics |

Use `/runtime` for status or
`/runtime status|capabilities|tasks|notifications|permissions|metrics`
with one section name (e.g. `/runtime metrics`). These read-only tools
do not need the inference lock and do not append volatile status reports
to chat history. A single Pi WebSocket still handles requests sequentially.
Permissions and running-task counts come from SQLite using read-only
queries, filtering expired grants; no task is approved, claimed, revoked
or acknowledged by inspection.

The gateway records its process uptime with a monotonic clock and tracks
authenticated WebSocket sessions. Updated Pi clients report their role
and whether the TFT is enabled in the authenticated handshake headers.
The gateway cannot verify the display or hardware's physical condition
from these hints. A Pi session duration is not Pi boot uptime. Older
clients remain compatible and appear as unidentified connections.
The configured model name and research configuration are not health checks;
a provider can be configured and still be unreachable.

The mainframe samples physical CPU utilization and RAM via psutil, and
available NVIDIA GPU utilization, VRAM and temperatures via a fixed
read-only nvidia-smi query. The latter is executed without a shell or
user-controlled arguments, with a three-second timeout. Measurements run
in a background thread roughly every ten seconds; samples older than
35 seconds are treated as stale. CPU temperature is available only on
supported host sensors (often unavailable on Windows). RAM usage is total
minus available physical memory; GPU figures describe the whole GPU,
not exclusively Ollama or Ripley. Missing driver utilities, unsupported
sensors and failed samples are reported as unavailable, never guessed.
No new hardware-control tool is exposed.

A compact scalar runtime_state snapshot is included in ordinary Ollama
chat context when budget permits (at most 512 UTF-8 bytes of added context,
within the existing total budget). It reports observed session counts,
scheduler status, unread counts, active permissions and fresh sampled
metrics. It does not include query text, private reminder text, credentials,
IP addresses, permission IDs or provider secrets. It is not persisted in
history or forwarded to web research or scheduled tools. Explicit runtime
queries return actual results directly rather than asking the model to
interpret measurements. The snapshot never changes permissions or expands
the scheduled tool allowlist.

Update both the mainframe and Pi. Install the new lightweight mainframe
dependency, from prototype on Windows:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-mainframe.txt
```

Restart the gateway and the existing Pi service. No new ports, Pi
dependencies, database tables or systemd changes are required.

## Protocol

Authenticated WebSocket at /ws. Authorization: Bearer device key.
Clients send JSON objects such as {"type":"chat","text":"Hello"} or
{"type":"reset"}. The gateway streams state (idle/thinking), text.delta,
text.done, and error events. The initial idle state advertises
`"history":"persistent"`, `"memory":"explicit"`, `"knowledge":"user_reviewed"`
`"proposals":"explicit"` and `"reminders":"inbox-v1"`. Reset success includes
`"history_reset":true`. Approved memory commands are `memory.remember`
(key, value), `memory.list`, and `memory.forget` (key). Successful operations
return `memory.result` followed by idle; validation failures return error.
Optional suggestions arrive as `memory.proposal` events after text.done.
Manage them via `memory.proposals`, `memory.approve` and `memory.reject`
(ID required for approve/reject). Knowledge commands are
`knowledge.verify`, `knowledge.list`, and `knowledge.remove`. They use the
same command-result envelope and never enter inference. /research uses
a separate public-query/evidence inference path; `research.result`
returns a conversational answer, sources and an optional pending draft, and `research.list`,
`research.approve`, `research.reject` manage drafts.
Reminder protocol operations are reminder.create (schedule, message),
reminder.list, reminder.cancel (id), reminder.inbox and reminder.ack (id).
List/inbox return events with items followed by idle; create/cancel/ack
use text.delta/text.done/idle. Task protocol operations are task.propose, task.approve, task.reject, task.revoke,
task.list and task.runs. Task events use the existing sequential turn transport.
There are no unsolicited WebSocket frames.
Authenticated runtime.inspect accepts a section and returns text.delta/text.done/idle.
Client role/display hints use X-Ripley-Client and X-Ripley-Display headers.
The Pi inbox polling is enabled only if the initial gateway handshake
advertises reminders. GET /health checks the gateway process, not Ollama readiness.

## Tests

From this directory on the mainframe, install the test dependencies and run:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-test.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Tests exercise conversation state, mocked gateway protocol, hardware-free face animation,
and live local WebSocket disconnect/reconnect and interrupted-turn behaviour. Live Ollama,
network and TFT tests must be performed on the actual hardware.

## Voice pipeline (desktop test milestone)

Voice is opt-in and runs on the mainframe. Existing console/Pi clients,
device authentication, conversation history and permission rules are unchanged.
No physical hardware is required to test it. The desktop client supports
fixed-duration recording and opt-in continuous, half-duplex conversation.
Recordings produce draft transcripts. In continuous mode ordinary chat can
proceed automatically; actionable transcripts require operator confirmation.
Audio is not written to disk; submitted chat text is saved under the existing
history policy. Audio transport uses the same authenticated WebSocket; use
localhost, a trusted LAN or TLS, not an internet-exposed plain WS endpoint.

### Windows setup (from prototype/)

Use the same Python virtual environment that runs the gateway. Python 3.11/3.12
is recommended. Start with CPU Whisper base.en (four threads, INT8) to reserve
GPU memory for Ollama. Piper uses a local ONNX voice.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-audio-mainframe.txt -r requirements-audio-client.txt
New-Item -ItemType Directory -Force data\voices | Out-Null
Push-Location data\voices
.\..\..\.venv\Scripts\python.exe -m piper.download_voices en_GB-alba-medium
Pop-Location
$env:RIPLEY_PIPER_VOICE = (Resolve-Path data\voices\en_GB-alba-medium.onnx).Path
$env:RIPLEY_WHISPER_MODEL = "base.en"
# Keep your existing RIPLEY_DEVICE_KEY set; do not generate a replacement.
.\.venv\Scripts\python.exe -m uvicorn gateway:app --host 127.0.0.1 --port 8000
```

If the installed Piper release has renamed its module, the download command
is `python -m piper_tts.download_voices en_GB-alba-medium` instead (use the
same virtual environment and voices directory). Keep the ONNX and matching
ONNX JSON files together. Choose an alternative available English voice if
desired and review its model license. Whisper downloads model weights on
first use unless already cached or configured to use a local model directory.
After model installation, speech inference is local; existing optional
research tools still use their configured external provider when requested.

In a second PowerShell window, set the **same** device key (or enter it at the
prompt, which does not echo the key), then:

```powershell
.\.venv\Scripts\python.exe voice_client.py
```

Press Enter, choose a recording length (default 5 seconds, maximum 15),
speak when prompted, inspect the transcript, then confirm or edit it.
Use /cancel to discard it, /text to enter a typed prompt that receives a
spoken reply, /listen to start continuous conversation, and /quit to exit.
The microphone only opens during an explicitly started recording or listening
session. It closes before transcription, inference, confirmation or playback.
On disconnect it exits rather than replaying a possibly completed turn;
restart it manually. Start playback at a low system volume. The virtual
client assumes the default audio devices support the requested sample rates.
Existing Pi/console clients can keep running independently. Speech
dependencies are optional: leave RIPLEY_PIPER_VOICE unset to disable voice.

### Continuous conversation (desktop client)

For an existing installation, pull the branch, install the updated client
requirements with `python -m pip install -r requirements-audio-client.txt`,
and restart both gateway and client with their existing settings. Do not
change the device key or the gateway bind address. At the voice menu, type
`/listen`. Speak when [Listening] appears. Short pauses are tolerated; after
approximately 750 ms of trailing non-speech frames the utterance is submitted.
WebRTC VAD runs on the client at 48 kHz mono PCM, 30 ms per frame, mode 2.
A 300 ms pre-roll retains initial syllables, 90 ms consecutive speech triggers
capture, and at least 180 ms voiced audio is needed to submit an utterance.
Whisper's existing server-side VAD still filters audio during transcription.

After Ripley finishes speaking, the client waits 350 ms and opens the mic for
the next turn. Say "stop listening" or "Ripley, stop listening" to return to the
menu, let 30 seconds pass without a speech onset, or press Ctrl+C to exit.
The stop phrase is a transcribed command, not a dedicated wake/stop detector;
use Ctrl+C if it is misrecognised. Clips reaching the 15-second limit without
a detected end are discarded rather than submitting partial commands. With
multiple false starts, total listening per attempt is bounded to 45 seconds.

Continuous mode is not speaker identification or an always-on assistant.
Anyone or media audible near the microphone can be recognised; start it only
when appropriate. The client prints microphone activity and never records
while processing, awaiting typed confirmation or playing audio. Raw audio is
discarded after use; ordinary submitted speech remains in conversation history.
A network loss stops the session without replay. Existing fixed-duration mode
still requires a transcript confirmation for every recording.

The gateway permits auto-submission for ordinary conversation and clock queries.
Other routed tools and common action phrases require a typed confirmation
before ordinary chat submission. Unconfirmed chat cannot create model-generated
memory or task proposals. This conservative rule can ask for confirmation on
harmless phrases; it is not a semantic classifier or guarantee of transcription
accuracy. Explicit approval commands are unchanged and not available through
the automatic speech path.

### Hardware integration contract: WAV v1

Connect to /ws with existing bearer authentication and additionally send
`X-Ripley-Audio: wav-v1`. After the existing idle handshake the server sends
`audio.capabilities` with boolean `enabled`. There is no change to handshake
or events for old clients.

1. Send `{"type":"audio.transcribe","data":"<base64 WAV>"}` (mono signed
   16-bit PCM, 16 or 48 kHz, 1 sample to 15 seconds, at most ~1.45 MB raw;
   malformed or oversized payloads are rejected). ESP32 USB audio uses
   48 kHz. Microphone input is still a complete utterance WAV; no simultaneous playback/capture.
2. Receive state `transcribing`, then `audio.transcript` with a text field
   (possibly empty), then idle. This does not invoke the model or any tools.
3. Send explicitly confirmed text using `{"type":"chat","text":"...","audio":true}`.
   Normal text deltas, proposal/tool events and text.done remain intact.
   Existing report-only tool results remain report-only.
4. After a successful text reply, receive state `synthesizing`, then
   `audio.start` (format wav, bytes total), zero or more ordered
   `audio.chunk` messages (data: base64, each independently encoded),
   `audio.done`, and idle. Assemble the bounded WAV (max 8 MiB) before
   playback; sample rate is in the WAV header. A device using fixed 48 kHz
   output must resample accordingly. Speech errors use `audio.error` and
   do not roll back a successfully completed text turn.

To opt in to the continuous extension, also send
`X-Ripley-Audio-Mode: continuous-v1`. The capabilities event includes
`continuous: true`, and drafts include boolean `requires_confirmation`.
For an eligible draft, immediately send `{"type":"audio.continue"}` with no
text override. The gateway consumes the latest server-owned draft once,
expires it after 60 seconds, and rechecks policy. Any intervening message
invalidates the draft. For an actionable draft, confirm/edit by typing then
send the regular chat request. Use `{"type":"audio.discard"}` to invalidate
the draft and receive idle. Legacy clients receive their original schema and
cannot use the automatic continuation extension.

No voice-derived approval is inferred. Keep explicit memory/task approvals
in the authenticated console until a reviewed interface is added. Never
replay an audio or chat request automatically after reconnect.

### Validation and next steps

Run the normal Python unittest suite with requirements-test.txt installed.
Audio protocol tests use injected fake speech models and do not require
speakers, model downloads or a microphone. Real model installation, recording,
playback, latency and ESP32/Pi integration need local validation.
Next: variable-length push-to-talk, measured speech
latency tuning, and eventually interruption/echo handling.

### RipleyAudio integration with the Pi device service

The desktop voice client and Pi now use `audio/controller.py` for WAV
transport, half-duplex turn sequencing, speech detection and playback.
`audio/desktop.py` uses the workstation's default PortAudio devices;
`audio/ripley_audio.py` requires explicitly selected USB capture and playback
endpoints. The Pi backend converts Piper's mono PCM output to 48 kHz locally,
in small blocks; it does not need a second model or an audio network service.
The ESP32-S3 remains a USB Audio Class endpoint, not a network client.

**Opt-in only:** the existing Pi service works unchanged when audio is
disabled. Install the optional dependencies after flashing/connecting the
RipleyAudio module (see audio_firmware/README.md for hardware bring-up).
From the Pi's prototype directory:

```bash
sudo apt update
sudo apt install libportaudio2
.venv/bin/python -m pip install -r requirements-audio-pi.txt
.venv/bin/python -m sounddevice
```

Choose the exact input and output device names from the enumeration (or an
explicit numeric device index, recheck after reboot). Do not use another
microphone or speaker as a silent fallback. Append the following to the
existing private `~/.config/ripley/device.env`, replacing the example
names with actual device names. Preserve the existing gateway URL/key.

```ini
RIPLEY_AUDIO_ENABLED=1
RIPLEY_AUDIO_INPUT="actual USB input device name"
RIPLEY_AUDIO_OUTPUT="actual USB output device name"
```

Pull the same updated branch and restart the mainframe gateway with its existing voice configuration. Then restart the Pi service:

```bash
systemctl --user restart ripley-device.service
.venv/bin/python console_client.py
```

Local console commands:

- `/listen`: starts an explicitly requested continuous conversation session.
  Nothing is recorded on boot, after reconnect, or before this command.
- `/stop-listening`: cancels capture, processing or playback. An interrupted
  gateway session is closed and reconnected rather than replayed.
- `/voice-status`: shows audio state and any pending transcript, privately
  through the existing local IPC socket.
- `/voice-confirm` or `/voice-confirm corrected text`: explicitly submits
  a pending actionable transcript as ordinary chat with spoken output.
- `/voice-cancel`: discards a pending transcript without executing it.
  Pending drafts expire after 60 seconds, are bound to the current connection,
  and do not resume automatically. After confirmation or cancellation,
  use /listen to start another session.

All normal text commands remain available between voice sessions. The device
holds one exclusive gateway turn lock for a listening session, so notification
polls and other gateway commands wait or return busy while it is active.
Cached notifications and audio stop/status commands remain available.
The Pi face shows a mint dot at the upper left while listening, thinking
during transcription/inference/synthesis, and its existing replying expression
during actual playback (not just streamed text). No per-phoneme lip sync yet.
The controller closes capture before playback and applies the existing cooldown.
The Pi may stop a voice session when the gateway disconnects, or when a USB
device is missing. It does not replay audio or fall back to an unselected mic.
Use /voice-status and journalctl for diagnostics. If an older gateway lacks
audio negotiation, the Pi reconnects in text-only mode until service restart.

Automated tests use fake audio hardware and loopback gateway sessions,
including negotiated audio support, explicit activation, confirmation,
cancellation, reconnect, playback state and 48 kHz resampling. Actual
Pi Zero 2 W USB enumeration, PortAudio device support, sample-rate
compatibility and latency are not yet hardware-tested. Wake word activation
and interruption/echo handling remain future work. Runtime reporting now
reports speech configuration and opt-in audio-client counts without claiming
that physical hardware is present or listening.

### Sentence-level output streaming (sentence-v1)

The mainframe can now synthesize the first complete spoken sentence while
Ollama is still generating the rest of the reply. The shared controller
receives each WAV and plays it in order, independently of text reception.
Microphone capture stays closed until **all** playback, the gateway turn and
the existing 350 ms playback guard have completed. Desktop and Pi opt in
automatically; no new Python packages or firmware changes are required.
Update both gateway and client/service and restart them with their existing
settings. A newer client can still use an older gateway (one WAV after idle);
a legacy client receives the original single-WAV messages.

The splitter waits for punctuation followed by whitespace, avoids common
English abbreviations and decimal boundaries, and flushes the final fragment
on successful completion. Long clauses split at word boundaries where possible
(320 characters maximum per segment). It is a heuristic, not a perfect
linguistic parser. Piper synthesizes one segment at a time on the CPU; no
changes to Ollama or transcription inference. The bounded pending synthesis
queue holds up to three segments, so text generation may experience backpressure
if speech inference falls behind. Each segment can introduce a small playback
gap, especially when opening the USB PCM stream; this is not gapless PCM
streaming or real-time interruption.

#### Extension to the WAV v1 contract

Include `X-Ripley-Audio-Stream: sentence-v1` alongside existing audio headers.
The capability event echoes `"stream":"sentence-v1"` for supporting gateways.
For an audio-requested chat turn:

- `audio.stream.start` announces WAV streaming.
- Zero or more `audio.start`, `audio.chunk`, `audio.done` sequences, each
  carrying a zero-based integer `segment` ID. Each segment is a standalone
  mono PCM WAV. Text deltas and proposal/report events can interleave.
- `audio.stream.done` carries the count of completed segments. The final
  gateway idle event follows. The client waits for queued playback before
  allowing another capture or turn.
- `audio.stream.abort` terminates an interrupted speech stream. Discard an
  incomplete segment and cancel active/queued playback; continue reading
  remaining text/status events until idle. No auto-retry or replay.
  Speech-model failure does not discard a completed text conversation.
- The original `text.done` still means a completed text answer was committed
  according to existing history rules. A spoken prefix can now be heard
  **before** that commit; if generation fails the partial speech cannot be
  taken back, and the incomplete turn is not saved.

The speech path is bounded to 48 segments, 4000 input characters, 2 MiB per
segment and 8 MiB total WAV bytes. At speech limits the text reply remains
available and an audio error is sent; previously sent speech is never
silently represented as the complete answer. The client validates sequence,
size and termination, keeps a bounded playback queue, and never plays
overlapping segments. On stop/disconnect the audio hardware worker is
cancelled cooperatively and the existing no-replay reconnect policy applies.

Tests verify that the first audio segment arrives while model generation
is deliberately held open, segment playback overlaps receiving additional
text, ordering is correct, and abort/cancellation, history and legacy
protocol behavior are preserved. Actual Piper speed, USB playback gaps
and time-to-first-audio on the mainframe and Pi remain to be measured.

### Local name activation: Ripley

Wake mode is explicitly armed with **/wake** in either voice_client.py or the
Pi service console. It is separate from /listen. The optional detector uses
the Vosk small English model with a constrained grammar (ripley + unknown),
not a custom-trained keyword-spotting model. It works offline, requires no
API key, and uses the same physical input endpoint as the audio backend.
A complete standalone finalized "Ripley" with a single recognized word and
confidence >= 0.85 activates; no partial recognition is used. The detector
resamples 48 kHz mono PCM to 16 kHz, processes short blocks, and returns only
a boolean. No passive microphone audio or recognized text is sent to the
mainframe, logged, saved or inserted into conversation history. Anyone or
media nearby may activate it; confidence is a recognition heuristic, not
speaker identification.

The microphone closes after recognizing the name; wait for the Listening
indicator before giving the request. The activation itself is discarded;
a combined "Ripley, what's the time?" is not supported in this milestone.
Normal conversation (including sentence-level speech streaming) runs until
the inactivity timeout or "stop listening" and then returns to passive wake
mode. The mic remains closed during inference, playback, and confirmation.
A pending actionable transcript on the Pi pauses the wake session and must
be reviewed through /voice-status, /voice-confirm or /voice-cancel before
manually arming again. Desktop confirmation stays interactive.

No auto-arming at boot or after disconnect. The Pi shows a blue upper-left
dot during passive detection (mint when actively capturing). Passive mode
does not reserve the gateway reader: notifications and typed console turns
continue. A wake trigger during a typed turn is ignored. /stop-listening
disarms the Pi (no reconnect is needed if passively armed); Ctrl+C exits the
desktop client. The Pi will not open a second microphone if /listen or
/voice-confirm is requested while armed. No wake detection during playback;
barge-in remains future work.

#### Install on Windows (prototype directory, existing venv)

```powershell
python -m pip install -r requirements-wake.txt
New-Item -ItemType Directory -Force data | Out-Null
Invoke-WebRequest https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip -OutFile data/vosk-model.zip
Expand-Archive data/vosk-model.zip -DestinationPath data
$env:RIPLEY_WAKE_MODEL = (Resolve-Path data/vosk-model-small-en-us-0.15).Path
python -m core.wake_word
python voice_client.py
```

The preflight loads the extracted model, verifies its vocabulary includes
"ripley", and constructs the recognizer without opening a microphone. It
fails closed if the model lacks the word or cannot load; do not substitute a
different activation phrase. The recommended model is a small English
candidate, not an acoustically validated Ripley model. No automatic downloads
occur in the device process. Model files go under ignored data/; do not
commit the downloaded archive/model to Git. Set RIPLEY_WAKE_CONFIDENCE
(optionally, e.g. 0.90) before starting the client to tune the recognition
threshold. Choose /wake at the menu.

#### Pi (after USB audio is working)

Use a compatible Raspberry Pi OS image (64-bit recommended; Vosk has an
ARM64 wheel). From the prototype directory:

```bash
.venv/bin/python -m pip install -r requirements-wake.txt
mkdir -p data
wget -O data/vosk-model.zip https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip
unzip data/vosk-model.zip -d data
export RIPLEY_WAKE_MODEL="$(realpath data/vosk-model-small-en-us-0.15)"
.venv/bin/python -m core.wake_word
```

Add the resolved absolute RIPLEY_WAKE_MODEL path to the existing private
device.env (keep the existing device key and RipleyAudio settings).
Restart the user service, open console_client.py, and issue /wake.
The dependency is optional and not needed for ordinary conversation.
CPU/RAM load and recognition accuracy on a Pi Zero 2 W have not been
benchmarked. Run the preflight and test a quiet room and background speech
before relying on wake detection. If resource usage or accuracy is poor,
use /listen while evaluating a dedicated trained keyword model.
