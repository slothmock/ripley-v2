# Ripley v2

Ripley is a conversational AI companion intended to begin as a desk-based presence and eventually become an embodied companion that can move safely and follow a designated person. The project is being built in stages so that the conversational experience, reliability, and safety model are established before physical autonomy is introduced.

## Long-term vision

Ripley should feel like a consistent, useful companion: able to hold a conversation, retain deliberately approved useful context, communicate clearly through text and voice, and later inhabit a physical desk unit and mobile robot body.

The eventual robot must be physically conservative. Language-model output may request high-level behaviours, but it must never directly control motors or other safety-critical hardware.

## Development approach

The project starts as an agent-only web application running on a nearby PC. Hardware, voice input/output, and mobility will be added after the agent core is dependable. This keeps each stage testable and avoids coupling the early product to unfinished electronics.

### Planned phases

1. **Agent core** — typed browser chat, a defined personality, streamed responses, conversation context, deliberately approved long-term memory, and clear error handling.
2. **Desk companion** — voice interaction, status indicators, a physical push-to-talk control, and a Pi Zero-based endpoint.
3. **Embodied companion** — a controlled mobile base that can follow a designated person in a bounded environment.
4. **Onboard brain** — move higher-level compute from the PC into the robot when hardware, power, and reliability justify it.

## Target architecture

### Agent layer

Runs initially on the PC and owns:

- conversation lifecycle and personality;
- model-provider integration behind a replaceable adapter;
- explicit memory policy and conversation storage;
- a browser dashboard and realtime streaming API;
- tool permissions, auditability, configuration, and service health.

The first model integration will favour a hosted provider behind a provider-agnostic interface. A local model can be added later without rewriting the agent, UI, or hardware protocol.

### Device and hardware layers

Later physical versions separate higher-level reasoning from deterministic control:

```text
Browser dashboard / companion UI
              |
      PC or onboard agent service
 conversation, memory, voice, policy
              |
       Pi Zero device endpoint
   networking, lightweight device I/O
              |
             ESP32
 real-time sensors, watchdogs, motor control
```

- **Pi Zero:** a lightweight networked desk/robot endpoint rather than the main AI computer.
- **ESP32:** real-time controller for LEDs, buttons, sensors, and later motor control.
- **Main PC initially:** conversational agent, speech services, dashboard, memory, and later vision.

## Repository layout

- `backend/` — agent API, conversation, memory, model-provider adapters, and backend tests.
- `frontend/` — browser interface and frontend tests.
- `shared/contracts/` — versioned API and device-message schemas shared between components.
- `docs/architecture/` — architecture decisions and future integration documentation.
- `scripts/` — local development and maintenance helpers.

## Current status

The backend is initialised as a Python 3.11 project managed with `uv`. It is packaged for execution and exposes a FastAPI health endpoint plus a provider-agnostic conversation endpoint. The conversation endpoint returns an explicit `503` when no model provider is configured. The current suite covers package versioning, package installation, health, provider delegation, and missing-provider behaviour. GitHub Actions runs locked dependency installation, Ruff formatting and lint checks, and the backend test suite on pushes to `main` and pull requests.

A real model-provider integration, persistent conversation state, memory, browser UI, and deployment automation have not been added yet. Deployment automation will be designed once there is a concrete deployment target.