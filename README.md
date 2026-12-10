![Sera AI project banner](assets/banner.svg)

# Sera AI

A conversational assistant must handle latency and keep consequential desktop actions visible and cancellable. Sera combines voice and chat with local knowledge lookup, model routing and permission checks.

## Implemented functionality

- Audio modules cover wake word, microphone processing, transcription and speech output.
- The router classifies requests and supports configured local Ollama and cloud paths.
- A local knowledge index, history and memory support contextual requests.
- Plan validation, a tool registry, cancellation and permission policy govern supported desktop actions.

## Technology stack

Python, faster-whisper, openWakeWord, sounddevice, ONNX Runtime, Kokoro, Ollama and Windows desktop integrations.

## Architecture

```mermaid
flowchart LR
    I[Voice or desktop chat] --> C[Conversation controller]
    C --> K[Local knowledge index]
    C --> R[Reasoning router]
    K --> R
    R --> P[Validated task plan] --> G[Permission and execution guards] --> T[Registered tools]
```

## Data and execution flow

Audio and chat inputs feed the controller and a configured reasoning route. Proposed tool steps go through plan validation and the permission policy, with a separate cancellation path.

## Engineering decisions

Separating routing, planning and execution enables policy review independently of model choice. Local inference still depends on model resources and platform capabilities.

## Repository structure

| Path | Responsibility |
| --- | --- |
| [`cera_next/ui/`](cera_next/ui/) | Desktop chat and settings |
| [`cera_next/controller.py`](cera_next/controller.py) | Conversation control |
| [`cera_next/brain_router.py`](cera_next/brain_router.py) | Model selection |
| [`cera_next/knowledge.py`](cera_next/knowledge.py) | Knowledge index |
| [`cera_next/task_planning.py`](cera_next/task_planning.py) | Plan validation |
| [`cera_next/permissions.py`](cera_next/permissions.py) | Permission decisions |
| [`requirements.txt`](requirements.txt) | Dependencies |

## Setup and limitations

The Windows target, model downloads and device and provider permissions make full runtime setup environment dependent. The curated snapshot was reviewed at source level.

## Security and privacy

Protect local knowledge, conversations, credentials and browser sessions. Review the scope of desktop permissions before use.

## Developer

Nihar Thatikonda · Applied AI and Software Developer

[GitHub profile](https://github.com/polymath91) · [Developer portfolio](https://nihar-thatikonda.pages.dev)
