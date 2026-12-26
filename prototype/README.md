# Ripley — Pi/mainframe prototype

Standalone hardware proof of concept from the conversational prototype. This
does not replace the existing Ripley v2 backend or its API.

## Architecture

The Windows mainframe runs the Ollama model, personality, conversation state
and FastAPI WebSocket gateway. The Pi Zero 2 W sends typed input (currently
over an SSH terminal), receives streamed text in the console. The same Pi client animates Ripley's face on the 128×160 SPI TFT. No inference runs on the Pi.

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
to match `ollama list`. The context limit is 8192 tokens; persistent memory and
automatic history trimming are not implemented yet.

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

Configure the endpoint and key (substitute the mainframe LAN address):

```bash
export RIPLEY_GATEWAY_URL=ws://192.168.1.100:8000/ws
read -rsp "Ripley device key: " RIPLEY_DEVICE_KEY
echo
export RIPLEY_DEVICE_KEY
.venv/bin/python pi_client.py --no-display
```

Once networking works, launch the normal client to animate the face while all chat stays in the console:

```bash
.venv/bin/python pi_client.py
```

Type a message, /reset to clear history, or /exit to disconnect.
This interactive version is not suitable for cron: it needs terminal stdin.
Automatic startup, microphone input and speakers are later work.

## Ripley's face

The normal client maps the existing gateway protocol to four expressions:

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

### Automatic reconnection

- The client can start while the mainframe is offline.
- Failed attempts retry after 1, 2, 4, 8, 16 and then at most 30 seconds.
  A successful handshake resets the retry delay.
- WebSocket ping/pong checks run every 10 seconds with a 10 second timeout,
  so an abrupt network loss may take around 20 seconds to be detected
  (plus any close/connection timeout).
- Messages typed offline are rejected, not queued. An interrupted turn is
  not replayed automatically.
- Each new WebSocket has a fresh conversation: reconnection does not
  restore the old in-memory history.
- /exit still works when offline, and Ctrl+C stops the client.

To test on the physical Pi, leave the client running and stop the gateway
on the mainframe. Watch for the error expression and retry notices, then
restart the gateway with the same LAN address, port and device key.
The Pi should reconnect and return to neutral without user input.

For a standalone hardware demo (stop the normal client first):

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
The same environment variables apply to `face.py`, `pi_client.py` and `display_test.py`.

Both face programs target 15 FPS; use `--fps 10` if the Pi struggles.
To render a PNG contact sheet without claiming GPIO:

```bash
.venv/bin/python face.py --preview faces.png
```

The contact sheet order is neutral, thinking, replying, error (left to
right, top to bottom). Only one process can own the TFT at a time: do not
run the demo, calibration utility or an old display cron job alongside
the normal client. AI-controlled emotion and voice animation are later work.

## Protocol

Authenticated WebSocket at /ws. Authorization: Bearer device key.
Clients send JSON objects such as {"type":"chat","text":"Hello"} or
{"type":"reset"}. The gateway streams state (idle/thinking), text.delta,
text.done, and error events. Each connection has an independent in-memory
conversation. GET /health checks the gateway process, not Ollama readiness.

## Tests

From this directory on the mainframe, install the test dependencies and run:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-test.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Tests exercise conversation state, mocked gateway protocol, hardware-free face animation,
and live local WebSocket disconnect/reconnect and interrupted-turn behaviour. Live Ollama,
network and TFT tests must be performed on the actual hardware.
