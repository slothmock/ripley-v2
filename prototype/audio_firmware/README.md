# Ripley Audio — ESP32-S3 prototype

Independent USB sound card firmware for the Pi Zero 2 W. It exposes one
microphone and one speaker through Espressif's USB Audio Class (UAC) component.
The Pi remains the only networked device endpoint; STT/TTS, wake words, and
mainframe streaming are not included here. No Wi-Fi, persistent recordings,
inference, or API keys on the ESP32.

**Status:** initial firmware; PCM utilities have host tests. Compile/flash
and USB/I2S validation on actual hardware are required before integration.

## Hardware

ESP32-S3 N8R8 or N16R8 development board with **native USB OTG** (not the
USB-to-UART connector), INMP441 I2S mic, Adafruit MAX98357A I2S mono amp,
4-ohm 3-W speaker, regulated 5 V supply and common ground. Verify the
particular dev board's silkscreen; all numbers below are ESP32 GPIO numbers.

| Function | ESP32-S3 | INMP441 | MAX98357A |
| --- | --- | --- | --- |
| Bit clock | GPIO4 | SCK | BCLK |
| Word select | GPIO5 | WS | LRC |
| Capture data | GPIO6 | SD | — |
| Playback data | GPIO7 | — | DIN |
| Mic supply | 3V3 | VDD | — |
| Ground | GND | GND, L/R | GND |
| Amp supply | separate 5 V branch | — | VIN |
| Speaker | — | — | SPK+ and SPK− to speaker |

Connect both modules' ground to the shared 5 V supply ground. Leave the
Adafruit amplifier GAIN/SD pins unconnected (default 9 dB gain and stereo
average at 5 V). Do not ground either speaker output. Place 470 uF between
amp VIN and GND, observing polarity. Check for the INMP441's recommended
100 nF decoupling capacitor and 100 kOhm SD pulldown on the breakout, and add
them if missing. Keep I2S wires short.

Use the Pi's data micro-USB port with an OTG adapter and a data cable to
the S3 **native USB** port (GPIO19/20 reserved). Use a single suitably rated
regulated 5 V supply with separate Pi and amplifier branches; do not add
another supply to the USB-powered S3. The existing TFT GPIO wiring is
unchanged. During development, use the USB-to-UART port for programming
and logs, and connect only one USB power source at a time unless your exact
board's power routing has been checked.

Optional active-low firmware microphone mute: switch between GPIO9 and GND;
an internal pull-up means unwired/open = normal capture. This is **not** a
hardware privacy disconnect. GPIO8 is reserved for future push-to-talk.

## Build and flash

Install ESP-IDF **5.4 or 5.5** with ESP32-S3 tools using Espressif's installer
or the VS Code ESP-IDF extension. Open the ESP-IDF terminal and change into
this folder (not the Python prototype root). The component manager downloads
the pinned `espressif/usb_device_uac` 1.3.2 dependency on the first build.

```sh
idf.py set-target esp32s3
idf.py build
idf.py -p COM5 flash monitor
```

Replace COM5 with the board's USB-to-UART port (e.g. /dev/ttyUSB0 on Linux).
If flashing fails, hold BOOT, tap RESET, release BOOT and retry. Exit the
monitor with Ctrl+]. The native USB port is reserved for UAC, not logging.
The firmware only uses internal RAM and does not require PSRAM or a special
flash partition. Default SDK flash size is adequate; select the actual
8/16 MB flash in menuconfig if desired. Keep the configured UAC PCM format
and ESP32-S3 target. If changing SDK defaults after an earlier build,
regenerate sdkconfig (back it up if you have local settings).

## Audio behavior

- USB: 48 kHz, signed 16-bit little-endian mono capture and playback.
- I2S: Philips standard, 48 kHz, two 32-bit slots, shared BCLK/WS.
  INMP441's left slot is converted to 16-bit PCM; mono playback is duplicated
  into both slots for the amplifier.
- Dedicated RX and TX tasks drain and fill I2S continuously. Each endpoint
  has a bounded 40 ms PCM ring; overflow drops the oldest samples, underrun
  supplies zeros. USB task callbacks do not block on I2S.
- Speaker defaults to 30% digital gain, capped at 75% of PCM amplitude
  even if the USB host requests higher volume. USB speaker mute is honored.
  Start the host at low volume. Physical output may differ by amp/enclosure.
- Initial half-duplex policy: nonzero playback suppresses microphone
  samples, clears its buffer, and holds capture muted for 250 ms after
  the last nonzero playback block. Silent playback does not keep capture
  muted. This is intentionally **not** acoustic echo cancellation.
- USB device descriptors use the UAC component defaults; identify the actual
  ALSA device by enumeration, not a hard-coded card number or name.
- The firmware sends microphone PCM to a USB host that opens capture.
  It does not store recordings or send audio over the network.

## Bring-up on Raspberry Pi OS

After flashing, disconnect the programming USB cable. With correct power
wiring, plug the S3 native USB into the Pi OTG host. The amp may remain
disconnected for initial enumeration. Install the ALSA test tools:

```sh
sudo apt install alsa-utils usbutils
lsusb
arecord -l
aplay -l
```

Find the new USB audio card ID in the output. Substitute that ID and device
number below (capture and playback may have different device numbers).

```sh
arecord -D hw:CARD=USB_CARD_ID,DEV=0 -f S16_LE -r 48000 -c 1 -d 5 /tmp/ripley-mic.wav
aplay -D hw:CARD=USB_CARD_ID,DEV=0 /tmp/ripley-mic.wav
```

Speak while recording; do not hold the microphone mute switch. Start at
low volume (use alsamixer -c CARD_NUMBER if the device provides a mixer).
Verify intelligible audio and no resets or clipping. Do not run any speech
recognition service yet.

Acceptance checks:
- Both ALSA endpoints enumerate and support 48 kHz mono S16_LE.
- Record speech and play it back; repeat with the Pi display service running.
- Record while playing non-silent content: capture should become silent and
  recover shortly after playback ends. Test an open playback stream sending
  silence too; capture should recover in that case.
- Optional GPIO9 switch makes capture silent and open switch restores it.
- Test USB mute and volume, then unplug/replug and reopen ALSA handles.
- Run several minutes of speech and check for discontinuities/underruns,
  echo leakage, USB stability, heat and brownouts. Verify actual clock
  drift and host compatibility; bounded buffering is not proof of
  long-running glitch-free synchronization.

Capture/transport is still independent from Ripley's gateway. Do not change
the existing Python device service until these tests pass.

## Portable PCM tests

From this directory on a PC with a C compiler:

```sh
cc -std=c11 -Wall -Wextra -Werror -fsanitize=undefined -Imain \
  main/pcm.c tests/test_pcm.c -o /tmp/ripley-pcm-test
/tmp/ripley-pcm-test
```

Tests cover ring wraparound, overflow/underrun, clearing, signed PCM
conversion, little-endian encoding and all 65536 signed 16-bit values.
They do not substitute for an ESP-IDF target build or hardware tests.

References: [ESP-IDF I2S](https://docs.espressif.com/projects/esp-idf/en/v5.4/esp32s3/api-reference/peripherals/i2s.html),
[Espressif UAC component](https://components.espressif.com/components/espressif/usb_device_uac/versions/1.3.2/readme),
[INMP441 datasheet](https://invensense.tdk.com/wp-content/uploads/2015/02/INMP441.pdf),
[MAX98357A breakout](https://learn.adafruit.com/adafruit-max98357-i2s-class-d-mono-amp/pinouts).
