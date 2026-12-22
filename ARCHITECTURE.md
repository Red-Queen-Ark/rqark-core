# Architecture Overview

`rqark-core` is a stateless AI agent engine library for Python (3.14+), part of the Red Queen Ark (RQArk) ecology system. It ships an agent chat loop on top of the OpenAI-compatible streaming protocol, a toolkit of built-in tools, a set of base prompts, and a unified streaming event interface (`chunk`, `message`, `plan`).

## 1. Project Structure

```text
rqark-core/
├── .gitea/                  PR template and PyPI release workflows (workflows/pypi*.yaml)
├── example/                 Usage examples built on AgentCore
├── src/rqark_core/
│   ├── core.py              AgentCore: chat loop, history, streaming, tool iteration
│   ├── _core/               Internal chat-loop machinery (event emission, stream/tool handling)
│   ├── func/                Epistemic URL grading, image MIME helpers
│   ├── libs/                Generic event emitter, .gitignore matcher
│   ├── prompts/             Base prompt set (datetime, platform, role, subagent, …)
│   ├── tools/               Built-in tools (files, exec, web, subagent, plan)
│   │   └── git/             GitHub / GitLab / Gitea tools over shared BaseGitTool
│   └── types/               Message, chunk, prompt, tool, provider, event types
├── tests/                   pytest suite
├── pyproject.toml           Package metadata, dependencies, tool configuration
├── uv.lock                  Locked dependency graph
├── README.md                Usage overview
├── CONTRIBUTING.md          Commit, branch, PR, versioning, release rules
├── AGENTS.md                Local agent/coding rules
├── LICENSE                  MIT License
├── .python-version          Pins Python 3.14
└── dist/                    Built wheels/sdists (ignored artifacts)
```

## 2. High-Level System Diagram

```text
                 +--------------------------------------------------+
                 |                    Caller                        |
                 |   (rqark-app / rqark-tui / any Python code)      |
                 +----------------------+---------------------------+
                                        |  AgentCore.chat(provider, messages, prompts, tools)
                                        v
+---------------------------------------------------------------------------+
|                              AgentCore (core.py)                          |
|  stateless chat loop:                                                     |
|   - builds system prompt head (sorted by priority)                        |
|   - rebuilds tool prompts each iteration                                  |
|   - streams OpenAI-compatible chat completions                            |
|   - runs tool calls, loops until no tool_calls remain                     |
+------+--------------------+----------------------+------------------------+
       |                    |                      |
       v                    v                      v
 +-----------+     +---------------+      +------------------+
 | Prompts   |     |  Tools        |      | Event Emitter    |
 | BasePrompt|     |  BaseTool     |      | on_chunk         |
 | priority  |     |  get_schema() |      | on_message       |
 | get_msgs()|     |  run(ctx)     |      | on_plan          |
 +-----------+     +-------+-------+      +---------+--------+
                           |                        ^
                           v                        |
                 +---------------------+     +------+----------------+
                 |   ToolHandler       |     |  ChunkHandler         |
                 |  concurrent tool    |     |  assembles stream     |
                 |  execution + timeout|---->|  deltas -> Chunk      |
                 +---------------------+     |  events + message     |
                           |                 +-----------------------+
                           v
                 +---------------------+
                 |  Tool implementations|
                 |  files / exec / web  |
                 |  git / subagent /plan|
                 +----------+----------+
                            |
                            v
                 +---------------------+
                 | External services   |
                 | OpenAI-compatible   |
                 | LLM endpoint        |
                 | DuckDuckGo, GitHub  |
                 | GitLab, Gitea, HTTP |
                 +---------------------+
```

Data flow of one turn:

1. Caller invokes `AgentCore.chat(provider, messages, prompts, tools)`.
2. Prompts are evaluated in priority order; each non-empty result becomes a `SystemMessage`.
3. Tool prompts are rendered into the head on every iteration (so stateful tools such as `PlanUpdate` stay fresh).
4. The request is sent to an OpenAI-compatible endpoint (`stream=True`, `stream_options.include_usage=True`).
5. `ChunkHandler` consumes stream deltas and emits `chunk` events (`reasoning_content`, `content`, `tool_calls`, `usage`).
6. The assembled `AssistantMessage` is emitted as a `message` event.
7. If `tool_calls` are present, `ToolHandler` runs each tool concurrently with per-tool timeout, emitting `tool_result` chunks and `ToolMessage` events, then the loop repeats.
8. The loop ends when the assistant returns no tool calls; the new messages (excluding the system head) and an optional error are returned.

For `SubAgent`, a child `AgentCore` is spawned and its events (`chunk`, `message`, `plan`) are forwarded to the parent emitter, with idle/absolute timeout guards and partial-turn recovery.

## 3. Core Components

### 3.1 AgentCore (`src/rqark_core/core.py`)

- **Description**: Stateless agent loop. Owns chat history assembly, provider client creation, streaming parse, tool-call iteration, cancellation partial-turn capture, and error handling.
- **Technologies**: Python 3.14, `openai` SDK (`AsyncOpenAI`, `AsyncStream`), `httpx.AsyncClient` with `certifi` SSL context, `asyncio`.
- **Deployment**: Imported as a library (`rqark_core.core.AgentCore`); runs in the caller's Python process. No server process or daemon.

### 3.2 AgentCoreEventEmitter (`src/rqark_core/_core/event.py`)

- **Description**: Typed event emitter exposing `on_chunk()`, `on_message()`, `on_plan()` decorators. Emits `AgentPayload` with `agent_id`, `path`, and payload.
- **Technologies**: Python decorators over `BaseEventEmitter` (`src/rqark_core/libs/event.py`) with `asyncio`.
- **Deployment**: In-process / library.

### 3.3 Stream Handling (`src/rqark_core/_core/stream.py`)

- **Description**: `ChunkHandler` aggregates streaming deltas (content, reasoning, tool-call fragments, usage). `ToolHandler` executes tool calls from one assistant message concurrently via `asyncio.gather`, serializes emits with a lock, and enforces per-tool timeouts.
- **Technologies**: `asyncio`, `json`, `openai` chunk types.
- **Deployment**: In-process / library.

### 3.4 Types (`src/rqark_core/types/`)

- **Description**: Data model for messages (`UserMessage`, `AssistantMessage`, `ToolMessage`, `SystemMessage`), `Chunk`, `ToolCall`, `Usage`, `Provider`, `BasePrompt`, `BaseTool`, `PlanItem`, and event payloads.
- **Technologies**: Python `dataclasses`, `typing` / PEP 695 generics, `Literal`.
- **Deployment**: Library types, imported by callers.

### 3.5 Prompts (`src/rqark_core/prompts/`)

- **Description**: Base prompt set. General: `DateTimePrompt`, `PlatformPrompt`, `WorkspacePrompt`, `AgentsMdPrompt`, `GitProjectPrompt`. Roleplay: `RolePrompt`, `CharacterPrompt`. Other: `AntiSycophancyPrompt`, `SubAgentPrompt`. Content is rebuilt on every turn (dynamic injection).
- **Technologies**: Python, `zoneinfo`, `subprocess` (git commands in `GitProjectPrompt`), `pathlib`.
- **Deployment**: In-process / library.

### 3.6 Tools (`src/rqark_core/tools/`)

- **Description**: Built-in toolkit.
  - Files: `ReadFile`, `WriteFile`, `EditFile`, `ListDir`, `Grep`, `ConvertDocument`
  - Search: `WebSearch`, `WebFetch`
  - Git: `GitHub`, `GitLab`, `Gitea` (shared `BaseGitTool`)
  - Other: `Exec`, `PlanUpdate`, `SubAgent`
- **Technologies**: Python, `asyncio`, `subprocess`, `httpx`, `ddgs` (DuckDuckGo search), `markitdown` (DOCX/PDF to Markdown), `lxml` (Windows-only constraint), custom `.gitignore` matcher (`libs/gitignore.py`).
- **Deployment**: In-process / library; tools execute in the host process (or subprocesses for `Exec` / git clone).

### 3.7 Functions / Libs (`src/rqark_core/func/`, `src/rqark_core/libs/`)

- **Description**: `func/epistemic.py` grades URLs into source tiers and applies URL/keyword blacklists; `func/image.py` detects image MIME types and builds data URIs. `libs/event.py` provides the generic event emitter; `libs/gitignore.py` parses `.gitignore` rules for `Grep`.
- **Technologies**: Python standard library (`re`, `urlparse`, `base64`, `pathlib`).
- **Deployment**: In-process / library.

## 4. Data Stores

None. `rqark-core` is a stateless library and does not own, connect to, or persist to any database or store. Chat history is passed in and returned as Python objects; persistence is the caller's responsibility (in the RQArk ecosystem, state and storage belong to `rqark-app` / `rqark-data-cloud`). Local filesystem access occurs only through the file and git tools at the caller's direction.

## 5. External Integrations / APIs

- **OpenAI-compatible Chat Completions API**: primary LLM endpoint, configured per call via `Provider(model_name, api_base, priority, api_key=...)`; streaming with usage included. `resolve_context_window` maps model name patterns to context windows.
- **DuckDuckGo search (`ddgs`)**: `WebSearch` tool, with safe-search and result blacklist filtering.
- **Arbitrary HTTP endpoints**: `WebFetch` tool using `httpx`, HTML cleaning, and epistemic source grading.
- **GitHub REST API v3**: `GitHub` tool (`https://api.github.com`) for repos, issues, PRs, branches, releases, comments.
- **GitLab API v4**: `GitLab` tool (`https://gitlab.com`, `/api/v4`, `PRIVATE-TOKEN` auth) for projects, issues, MRs, releases, commits, compare.
- **Gitea API v1**: `Gitea` tool (`https://gitea.com`, `/api/v1`, `token` auth) for repos, issues, PRs, branches, commits, compare, releases.
- **PyPI / Gitea PyPI**: package distribution targets via Gitea Actions workflows (see below).
- **Local `git` CLI**: used by `GitProjectPrompt` and `BaseGitTool.clone_repo`.

## 6. Deployment & Infrastructure

- **Distribution**: Python package, built with `hatchling` (`uv build`), published to PyPI and to a Gitea PyPI registry.
- **Versioning**: semantic versioning per `CONTRIBUTING.md`; below 1.0.0 releases are published with the pre-release flag.
- **CI/CD**: Gitea Actions workflows under `.gitea/workflows/`:
  - `pypi.yaml` — on `v*` tag push or manual dispatch: checkout, install `uv`, install Python 3.14, `uv build`, `uv publish` to Gitea PyPI using `REGISTRY_USERNAME` / `REGISTRY_PASSWORD` secrets.
  - `pypi-hub.yaml` — same trigger and steps, publishing to PyPI using `PYPI_API_TOKEN`.
  - There is no CI test workflow; checks are run locally before pushing (per `CONTRIBUTING.md`).
- **Cloud provider**: TBD (only execution runners are GitHub-style `ubuntu-latest` runners for release workflows).
- **Monitoring**: TBD / none defined in this repository.
- **Runtime requirement**: Python `>=3.14`; HTTP SSL verification uses `certifi` CA bundle.

## 7. Security Considerations

- **Authentication**: No authentication layer in this library. Provider credentials are supplied by the caller as `Provider.api_key`. Git tools take a `token` (`Gitea` additionally requires `username` for `clone_repo`) in constructor params; if no token is configured the tool returns an error.
- **Authorization**: None enforced by `rqark-core`; it runs with the host process's permissions. Callers are responsible for deciding what tools and filesystem/subprocess access an agent receives.
- **Data encryption**: In transit only, via HTTPS/TLS; `AgentCore._get_client` builds an SSL context with `certifi.where()`. No at-rest encryption in this library.
- **Key/credential handling**: API keys and git tokens are passed as plain string parameters and are never persisted by this library. Git token support avoids printing the token in clone error output (masked as `***`); `BaseGitTool.params()` may include the token when requested by a host UI. Secrets in CI are provided via workflow secrets (`REGISTRY_USERNAME`, `REGISTRY_PASSWORD`, `PYPI_API_TOKEN`).
- **Tool execution surface**: `Exec` runs shell/commands with a command-length limit and timeout; git clone restricts the destination to `<cwd>/repos` and rejects path traversal outside that directory; `Grep` respects `.gitignore`; `Grep`/`ListDir` skip common dependency/cache directories (SKIP_DIRS). `WebSearch` and `WebFetch` apply URL/keyword blacklists and epistemic grading to reduce untrusted content. These are safeguards, not sandboxing — isolation is expected from the host (e.g. `rqark-sandbox`).
- **Supply chain**: dependency versions are locked in `uv.lock`; package builds are reproducible through `uv`.

## 8. Development & Testing Environment

- **Language / runtime**: Python 3.14 (`.python-version`), managed with `uv` (`uv.lock`).
- **Package manager / build**: `uv` with `hatchling` backend; wheel packages `src/rqark_core`.
- **Dependencies**: `openai`, `ddgs`, `httpx`, `tzdata`, `markitdown[docx,pdf]`, `lxml` (Windows only). `core.py` imports `certifi` directly without declaring it; it resolves through the dependency tree of `httpx`.
- **Dev dependencies**: `pytest`, `pytest-asyncio`, `ruff`, `ty`, `pyright`, `mypy`.
- **Testing**: `pytest` with `asyncio_mode = "auto"`, `testpaths = ["tests"]`; test modules covering chat, partial turns, tool concurrency/context, prompts, grep, git tools, subagent timeout, convert document, exec, finish reasons, usage.
- **Code quality tools**:
  - `ruff` — format and lint (`line-length = 240`, single quotes, target `py314`, rules `E,F,I,N,W`, `E501` ignored).
  - `ty` — primary type checker (excludes `tests/`, Python 3.14).
  - `pyright` / `mypy` — secondary type checks, Python 3.14.
  - Local commands (per `AGENTS.md`): `uv run ruff check --fix`, `uv run ty check --fix`, optionally `uv run pyright`, `uv run mypy`, and `uv run pytest`.
- **Conventions**: no code comments; PEP 758 `except A, B:` syntax is valid here. Commit/PR/release conventions are defined in `CONTRIBUTING.md`; merge commits only, squash merge and `git revert` prohibited.

## 9. Future Considerations / Roadmap

No roadmap is defined in this repository. Known context from the ecosystem description: `rqark-core` is the stateless engine at the bottom of the stack, wrapped by `rqark-app` (stateful sessions/agents/providers) and consumed by the application layer. Public API stability is not declared. Specific future work: TBD.

## 10. Project Identification

- **Project Name**: rqark-core (Red Queen Ark Core)
- **Primary Contact / Team**: RedQueenArk (package author); maintainers via repository issues — specific individuals TBD
- **License**: MIT

## 11. Glossary / Acronyms

- **RQArk / Red Queen Ark**: the ecology system this package belongs to; name references the AI system in Resident Evil and the Umbrella Corporation's underground facility.
- **AgentCore**: the main agent orchestration class in this package.
- **Provider**: configuration for an OpenAI-compatible LLM endpoint (model, base URL, key, reasoning/thinking options).
- **Prompt**: a `BasePrompt` implementation that renders dynamic system-prompt content each turn.
- **Tool**: a `BaseTool` implementation an agent can call (files, search, git, exec, subagent, plan).
- **SubAgent**: an isolated child agent with its own context and tools, invoked as a tool.
- **Chunk**: a streamed incremental event (`reasoning_content`, `content`, `tool_calls`, `tool_result`, `usage`, `error`).
- **Epistemic grading**: source-trust tiering of URLs (tiers 1–5 and untrusted tier 0).
- **PlanUpdate / PlanItem**: session plan tracking with statuses `pending`, `in_progress`, `completed`, `cancelled`.
- **PEP 561 (`py.typed`)**: marker indicating the package ships inline type information.
- **uv**: Python package/project manager used for installs, builds, and publishing.
- **hatchling**: the build backend used to build the package.
