# Ripley motion controller — ESP32-S3 bench prototype

A separate ESP-IDF project for a **second ESP32-S3**, leaving the audio
controller and Pi device service unchanged. The controller owns the two
track motors and encoder loop; the Pi will eventually request bounded
velocities, not raw PWM. No wireless network or AI integration is enabled.

**Default firmware cannot drive motors.** Treat this as an unvalidated bench
prototype, not a safety-rated controller. No distance/cliff/tilt sensing,
battery monitoring, current feedback, navigation or Pi motion service is
implemented. The duty and velocity limits do not guarantee safe physical
motion. Do not use the bench-enabled build on a free-moving robot.

## Build and flash

Use ESP-IDF 5.4.x (or compatible 5.x), in its configured terminal:

```sh
cd prototype/motion_firmware
idf.py set-target esp32s3
idf.py build
idf.py -p COM5 flash monitor
```

Replace COM5 with the motion board's actual Windows serial port (or the
Linux /dev/ttyACM* or /dev/ttyUSB* device). The normal IDF monitor is for
logs; commands use **UART1**, not the programming/monitor port.

Keep the motor supply physically disconnected while testing the default
build. Verify telemetry and switches before connecting motor power.

## Proposed hardware interface

GPIO numbers are ESP32-S3 chip GPIOs, not physical header positions. Check
the actual development board pinout before wiring. The separate audio S3
can use its own GPIO assignment.

| Signal | GPIO | Interface |
|---|---:|---|
| Left PWM / direction | 4 / 6 | Sign-magnitude driver input |
| Right PWM / direction | 5 / 7 | Sign-magnitude driver input |
| Left encoder A / B | 8 / 9 | Quadrature inputs |
| Right encoder A / B | 10 / 13 | Quadrature inputs |
| UART1 TX / RX | 11 / 12 | 3.3 V UART, cross TX/RX with Pi |
| Motor permit feedback | 14 | Low = external hardware permits motion |
| Physical bench arm switch | 15 | Low = switch closed |
| Front left / right bumpers | 16 / 17 | Low = normally closed contacts intact |
| Rear left / right bumpers | 18 / 21 | Low = normally closed contacts intact |

All input voltages must be within the ESP32-S3's 3.3 V logic limits. Use
suitable level translation for encoders or drivers with incompatible
logic levels; check the actual component specifications. Inputs for the
switches have pull-ups; a disconnected wire reads unsafe/open. Provide
external pull-ups as appropriate for the wiring environment.

The intended driver is a dual sign-magnitude PWM/DIR module such as the
Cytron MDD10A, with its mode and logic-level compatibility verified against
the actual board revision. Direction and encoder polarity are configurable.
External pull-downs (e.g. 10 kΩ) on both PWM lines must hold them low while
the MCU resets or is unpowered. The firmware cannot independently verify
whether the driver actually stopped.

The 3S LiPo motor circuit requires a fuse, independent emergency motor
power cutoff, suitable current limit, correctly rated motor driver,
cell-level low-voltage protection and compatible charging arrangements.
Use regulated logic power and appropriate common signal ground. The
external motor cutoff must work regardless of MCU or Pi state; GPIO14
only monitors its permit feedback. Do not bypass the physical cutoff or
wire GPIO14 permanently low.

## UART protocol (v1)

115200 baud, 8N1, newline-terminated ASCII, optional CR before LF. Use a
3.3 V USB-TTL adapter for the initial bench tests. For the default build,
send STATUS and verify `bench:false`, `armed:false` and zero duty.

| Command | Behaviour |
|---|---|
| STATUS | Request current status |
| ARM | Arm only after physical arm switch release/re-close; bench-enabled build and all checks required |
| DRIVE seq left right | Set signed track speed targets in mm/s, each -80 through +80; strictly increasing uint32 sequence since boot |
| STOP | Immediately command zero duty, disarm; release/re-close required before a new ARM |
| RESET | Clear recoverable faults while physically disarmed, stationary and other checks safe |

Commands are exact and case-sensitive. A direction reversal needs a zero
target and a stationary track first. The Pi must eventually send new DRIVE
commands at a bounded cadence (e.g. 10 Hz), including zero when appropriate;
STATUS, rejected/malformed commands and repeated sequences do not refresh
the 250 ms watchdog. Stop/disarm on disconnect; do not reconnect and replay
motion from an old session. This local UART transport is unauthenticated and
must not be exposed to arbitrary remote or model-generated commands.

Replies are newline-delimited JSON snapshots, best effort, not guaranteed
one-to-one acknowledgements. Example (with inputs open):

```json
{"v":1,"cmd":1,"ok":true,"bench":false,"armed":false,"faults":3,"seq_seen":false,"seq":0,"permit":false,"arm_switch":false,"bumpers_clear":false,"encoders_ok":true,"left_mm_s":0,"right_mm_s":0,"left_duty":0,"right_duty":0,"navigation_ready":false}
```

Command identifiers: 0 invalid, 1 STATUS, 2 ARM, 3 STOP, 4 RESET, 5 DRIVE.
`ok` reports command acceptance, not confirmed physical movement.
`seq_seen` / `seq` report the last accepted DRIVE sequence; after UINT32_MAX,
reboot with motor power isolated before sending more commands. Speeds are
encoder-derived estimates, duty is signed permille, not measured voltage
or actual driver response. `encoders_ok` reports readable counters, not
verified encoder wiring/health. Navigation is always reported unavailable.

### Fault bitmask

| Bit value | Fault |
|---:|---|
| 1 | Motor permit open |
| 2 | Bumper circuit open |
| 4 | Command timeout |
| 8 | Encoder counter error or invalid configuration |
| 16 | Detected stall |
| 32 | Detected overspeed |
| 64 | Control loop timing invalid |
| 128 | PWM/GPIO driver error (requires reboot) |
| 256 | Detected wrong-direction motion |
| 512 | Serial read error or excessive RX backlog |

Faults latch and disarm both outputs. Opening the arm switch also disarms.
Recover only when the cause is corrected, with the physical arm switch
open, stationary tracks and the permit and bumper circuits safe. Clear
recoverable faults with RESET, close the physical arm switch, then ARM.
A hardware-driver fault requires a reboot with motor power isolated.

## Controller and calibration

The 100 Hz loop uses PCNT x4 quadrature decoding and LEDC 20 kHz PWM; the
provisional PI controller limits duty to 25%, target speed to 80 mm/s,
and nonzero target ramp to 100 mm/s². STOP, zero drive target and faults
remove commanded duty without a ramp. Overspeed/stall/sign checks use
raw interval encoder estimates; noisy counts, incorrect calibration and
track slip can invalidate those estimates. Zero PWM is not a promise of
instant braking or holding torque.

The default 1440 counts per sprocket revolution and 144 mm travel per
revolution are **placeholders**, not measured specifications. Measure the
complete geared encoder output in decoded counts and the actual track
advance per sprocket revolution. Change the counts and direction settings
in `idf.py menuconfig` under Ripley motion (bench prototype), and update
MOTION_PITCH_MM in main/motion.h with the measured travel. Tune the PI
only on a restrained test fixture.

Only enable the explicit bench PWM option after verifying the physical
cutoff independent of the MCU, PWM reset state, switch continuity,
encoder count direction, driver logic, current limit and battery
protection. Secure the chassis on a fixture with both tracks clear of
people and objects. Test STOP and loss of UART/interlock power before
attempting any further integration. Never leave the bench powered unattended.

## Host-side tests

The portable control logic and strict command parser can be tested
without ESP-IDF:

```sh
cc -std=c11 -Wall -Wextra -Werror -pedantic -Imain \
  main/motion.c main/protocol.c tests/test_motion.c -lm -o motion_test
./motion_test
```

The host tests do not validate ESP-IDF peripheral configuration, actual
motor current, board pinout, timing on hardware, braking or electrical
safety. Before connecting a driver, compile and flash the default build
on the actual S3 and verify the outputs with test equipment.

References: [ESP-IDF PCNT](https://docs.espressif.com/projects/esp-idf/en/v5.4/esp32s3/api-reference/peripherals/pcnt.html),
[LEDC](https://docs.espressif.com/projects/esp-idf/en/v5.4/esp32s3/api-reference/peripherals/ledc.html).
