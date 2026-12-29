# Model catalogs

Each `*.yaml` file in this directory declares one provider's model
catalog. The registry loads every YAML at boot and joins it to the
matching provider plugin under `docsgpt/llm/providers/`.

To add or edit models, you almost always only touch a YAML here — no
Python code required.

## Add a model to an existing provider

Open the provider's YAML (e.g. `anthropic.yaml`) and append two lines
under `models:`:

```yaml
models:
  - id: claude-3-7-sonnet
    display_name: Claude 3.7 Sonnet
```

Capabilities default to the provider's `defaults:` block. Override
per-model only when needed:

```yaml
  - id: claude-3-7-sonnet
    display_name: Claude 3.7 Sonnet
    context_window: 500000
```

Restart the app. The new model appears in `/api/models`.

> The model `id` is what gets stored in agent / workflow records. Once
> users start picking the model, **keep its ID stable**. Removing or
> renaming it leaves saved agent defaults and workflow steps unusable
> until their owners choose another enabled model. To retire one without
> breaking them, [hide it](#retire-a-model) first.

## Add an OpenAI-compatible provider (zero Python)

Drop a YAML in this directory (or in your `MODELS_CONFIG_DIR`) that uses
the `openai_compatible` plugin. Set the env var named in `api_key_env`
and you're done — no Python, no settings.py edit, no LLMCreator change:

```yaml
# mistral.yaml
provider: openai_compatible
display_provider: mistral             # shown in /api/models response
api_key_env: MISTRAL_API_KEY          # env var the plugin reads at boot
base_url: https://api.mistral.ai/v1
defaults:
  supports_tools: true
  context_window: 128000
  send_reasoning_content: false       # Mistral refuses reasoning_content on assistant messages
models:
  - id: mistral-large-latest
    display_name: Mistral Large
  - id: mistral-small-latest
    display_name: Mistral Small
```

`MISTRAL_API_KEY=sk-... ; restart` — Mistral models appear in
`/api/models` with `provider: "mistral"`. They route through the OpenAI
wire format (it's `OpenAILLM` under the hood) but with Mistral's
endpoint and key. A reasoning model's thinking, which Mistral streams as
typed `thinking` parts of the content, is shown as the answer's thoughts.

Multiple `openai_compatible` YAMLs coexist: each file is one logical
endpoint with its own `api_key_env` and `base_url`. Drop in
`together.yaml`, `fireworks.yaml`, etc. side by side. If an env var
isn't set, that catalog is silently skipped at boot (logged at INFO) —
no error. A server that takes no key (Ollama, llama.cpp, vLLM) needs no
`api_key_env`: leave it out and its models are always registered and
sent no key.

Working example: `examples/mistral.yaml.example`. Files inside
`examples/` aren't loaded by the registry; the glob only picks up
`*.yaml` at the top level.

## Add a provider with its own SDK

For a provider that doesn't speak OpenAI's wire format, add one Python
file to `docsgpt/llm/providers/<name>.py`:

```python
from docsgpt.llm.providers.base import Provider
from docsgpt.llm.my_provider import MyLLM

class MyProvider(Provider):
    name = "my_provider"
    llm_class = MyLLM

    def get_api_key(self, settings):
        return settings.MY_PROVIDER_API_KEY
```

Register it in `docsgpt/llm/providers/__init__.py` (one line in
`ALL_PROVIDERS`), add `MY_PROVIDER_API_KEY` to `settings.py`, and create
`my_provider.yaml` here with the model catalog.

## Schema reference

```yaml
provider: <string, required>          # matches the Provider plugin's `name`

# openai_compatible only — ignored for other providers
display_provider: <string>            # label shown in /api/models response
api_key_env: <string>                 # name of the env var carrying the key; leave out for a keyless server
base_url: <string, required>          # endpoint URL

defaults:                              # optional, applied to every model below
  supports_tools: bool                 # default false
  supports_structured_output: bool     # default true
  supports_streaming: bool             # default true
  attachments: [<alias-or-mime>, ...]  # default []
  context_window: int                  # default 128000
  input_cost_per_million: float        # USD per 1M prompt tokens; default null (unpriced)
  output_cost_per_million: float       # USD per 1M generated tokens; default null
  cached_input_cost_per_million: float # prompt-cache reads; default: the input rate
  cache_write_cost_per_million: float  # prompt-cache writes; default: the input rate
  cost_per_page: float                 # OCR models only: USD per page; default null
  reasoning_effort: <string>           # default null; none|minimal|low|medium|high|xhigh (subset is model-dependent)
  api_flavor: <string>                  # chat_completions (default) or responses
  tool_result_images: <string>          # default: by API; native (inside the tool result) or follow_up (a user message after it)
  prompt_cache_breakpoints: bool        # default false; responses only: mark explicit prompt-cache breakpoints (GPT-5.6+; earlier models reject them)
  responses_store: bool                 # default true; responses only: false sends this model's requests unchained even with OPENAI_RESPONSES_STORE on
  send_reasoning_content: bool          # default true; chat_completions only: send stored thoughts back as reasoning_content (false for Mistral, which refuses it)

models:                                # required
  - id: <string, required>             # unique registry key; persisted in agent records
    display_name: <string>             # default: id
    description: <string>              # default: ""
    enabled: bool                      # default true; false refuses the model everywhere, saved uses included
    hidden: bool                       # default false; true stops offering the model, saved uses still run
    base_url: <string>                 # optional custom endpoint for this model
    upstream_model_id: <string>        # default: id; the name actually sent to the provider
    kind: <string>                     # chat (default) or ocr; always ocr in a `provider: ocr` file
    # All `defaults:` fields above can be overridden here per-model.
```

### Retire a model

`enabled: false` refuses a model everywhere: an agent or workflow that
saved it fails until its owner picks another. `hidden: true` retires it
gradually. The model leaves every picker, and agents, workflows, sources
and requests that already name it keep running:

```yaml
  - id: gpt-5.4-mini
    display_name: GPT-5.4 Mini
    hidden: true
```

- `enabled: false` wins when both are set.
- An automatic default is never a hidden model. `LLM_NAME`,
  `FALLBACK_LLM_NAME` and `TASK_MODEL_ID` can still name one. A hidden
  model named as the default is offered as usual, because chats start on it:
  name another default to retire it.
- Hiding every model of `LLM_PROVIDER` leaves no default. Set `LLM_NAME`
  too, or agents and workflow runs without a model of their own stop.
- A person who had picked the model in chat is asked to choose another.
- The agent and workflow editors show a saved hidden model by its name, and
  an imported file can name one.
- `/api/models` leaves it out of `models` and returns it in
  `hidden_models`, for clients that show a saved choice. Hiding a model is
  not access control: a request can still name it.

An entry replaces the built-in one with the same `id`, so a
`MODELS_CONFIG_DIR` file that hides a built-in model has to repeat its other
fields too.

### Reasoning effort, and one model at multiple efforts

`reasoning_effort` is forwarded to the provider for OpenAI reasoning
models. Accepted values are `none`, `minimal`, `low`, `medium`, `high`,
and `xhigh`, but the subset each model accepts varies (older o-series
take only `low`/`medium`/`high`; GPT-5.5 adds `xhigh`) — check the model
page. Set it per-model; sending it to a non-reasoning model is rejected
by the API:

```yaml
  - id: gpt-5.4-mini
    display_name: GPT-5.4 Mini
    reasoning_effort: medium
```

To expose the *same* upstream model at two efforts, give each entry a
distinct `id` and point both at one `upstream_model_id`. The `id` is the
unique registry key (and what's stored in agent records); the
`upstream_model_id` is the name actually sent to the provider, defaulting
to `id` when omitted:

```yaml
  - id: gpt-5.4-mini-low
    display_name: GPT-5.4 Mini (Low Reasoning)
    upstream_model_id: gpt-5.4-mini
    reasoning_effort: low
  - id: gpt-5.4-mini-high
    display_name: GPT-5.4 Mini (High Reasoning)
    upstream_model_id: gpt-5.4-mini
    reasoning_effort: high
```

Both call `gpt-5.4-mini` on the wire; token usage is attributed to the
distinct `id`s, so cost dashboards split by reasoning level.

### Attachment aliases

The `attachments:` list can mix human-readable aliases with raw MIME
types. Aliases are defined in `_defaults.yaml`:

| Alias | Expands to |
|---|---|
| `image` | `image/png`, `image/jpeg`, `image/jpg`, `image/webp`, `image/gif` |
| `pdf` | `application/pdf` |
| `audio` | `audio/mpeg`, `audio/wav`, `audio/ogg` |

Use raw MIME types when you need surgical control:

```yaml
attachments: [image/png, image/webp]   # only these two
```

## OCR models

A remote OCR engine is billed like a model, so it has a catalog entry that
carries its price. `ocr.yaml` holds the built-in ones, under the provider
`ocr`:

```yaml
provider: ocr
models:
  - id: novita/deepseek/deepseek-ocr-2      # <OCR_DEEPSEEK_PROVIDER>/<model>
    display_name: DeepSeek-OCR 2 (Novita)
    upstream_model_id: deepseek/deepseek-ocr-2
    input_cost_per_million: 0.03            # an engine billed by the token
    output_cost_per_million: 0.03
  - id: my-page-ocr
    cost_per_page: 0.004                    # an engine billed by the page
```

An OCR model (`kind: ocr`) is a price record, not a model to chat with:

- `/api/models` and every model picker leave it out, it is never the
  default model, and a chat request that names one is refused.
- It needs no API key to register. The OCR engine keeps its own endpoint
  and key in the `OCR_*` settings.
- The `provider: ocr` file is the place for them. A model declared
  `kind: ocr` in another provider's file is treated the same way.

Which entry prices a deployment's OCR is `OCR_MODEL`. Unset, it follows
from `OCR_ENGINE`: for `deepseek` the id is
`<OCR_DEEPSEEK_PROVIDER>/<model sent to the endpoint>`, as above. Local
engines (tesseract, ocrmac, rapidocr) and DeepSeek-OCR on a local Ollama or
vLLM need no entry and cost nothing.

A hosted or custom endpoint whose entry is missing, or declares no rate, is
recorded at cost 0, and the app logs a `WARNING` at startup (`docsgpt
doctor` reports it too). To price it, or to change a built-in rate, declare
the same `id` in a `MODELS_CONFIG_DIR` YAML with `provider: ocr`; a rate of
`0` says the endpoint is free and silences the warning.

Free OCR is read from these rates, and it is one rule for everything: an
engine inside the worker, or a model whose every rate is `0` (a local Ollama
or vLLM nobody priced, or an entry that declares `0`), is never refused for
want of a payer or of a balance, and its usage rows record pages but no
tokens. A model with a rate above `0` is charged, counts its tokens toward
token quotas and is refused once its payer's allowance is used up. That
includes your own GPU once you price it, with `OCR_MODEL` or with an entry
under the id it already has (`ollama/deepseek-ocr:3b`). A model with no rate
at all is not free either: it is recorded at cost 0, or at
`QUOTA_UNPRICED_RATE_PER_MILLION` (which makes nothing free, even set to
`0`), and it needs a payer.

## Operator-supplied YAMLs (`MODELS_CONFIG_DIR`)

Set the `MODELS_CONFIG_DIR` env var (or `.env` entry) to a directory
path. Every `*.yaml` in that directory is loaded **after** the built-in
catalog under `docsgpt/core/models/`. Operators use this to:

- Add new `openai_compatible` providers (Mistral, Together, Fireworks,
  Ollama, ...) without forking the repo.
- Extend an existing provider's catalog with extra models — append
  models under `provider: anthropic` and they show up alongside the
  built-ins.
- Override a built-in model's capabilities — declare the same `id`
  with different fields (e.g. a higher `context_window`). Later wins;
  the override is logged as a `WARNING` so you can audit it.

Things you cannot do via `MODELS_CONFIG_DIR`:

- Add a brand-new non-OpenAI provider — that needs a Python plugin
  under `docsgpt/llm/providers/` (see "Add a provider with its own
  SDK" above). Operator YAMLs may only target a `provider:` value that
  already has a registered plugin.

### Example: Docker

Mount your model YAMLs into the container and point the env var at the
mount path:

```yaml
# docker-compose.yml
services:
  app:
    image: arc53/docsgpt
    environment:
      MODELS_CONFIG_DIR: /etc/docsgpt/models
      MISTRAL_API_KEY: ${MISTRAL_API_KEY}
    volumes:
      - ./my-models:/etc/docsgpt/models:ro
```

Then `./my-models/mistral.yaml` (the file from
`examples/mistral.yaml.example`) gets picked up at boot.

### Example: Kubernetes

Mount a `ConfigMap` containing your YAMLs at a known path and set
`MODELS_CONFIG_DIR` on the deployment. The same `examples/mistral.yaml.example`
becomes a key in the ConfigMap.

### Misconfiguration

If `MODELS_CONFIG_DIR` is set but the path doesn't exist (or isn't a
directory), the app logs a `WARNING` at boot and continues with just
the built-in catalog. The app does *not* fail to start — operators can
ship config drift without taking down the service — but the warning is
loud enough to surface in any reasonable log aggregator.

## Validation

YAMLs are parsed with Pydantic at boot. The app fails to start with a
clear error message if:

- a top-level key is unknown
- a model is missing `id`
- an attachment alias isn't defined
- the `provider:` value isn't registered as a plugin

This is intentional — silent fallbacks would mean users don't notice
their model picks broke until they hit the API.

## Reserved fields (not yet implemented)

- `aliases:` on a model — old IDs that resolve to this model. Reserved
  for future renames; the schema accepts the field but it is not yet
  acted on.

## Stream deadlines

Models and provider defaults can set `first_token_timeout` and `stall_timeout`
(seconds, positive numbers). They override `LLM_FIRST_TOKEN_TIMEOUT` (300 s)
and `LLM_STREAM_STALL_TIMEOUT` (120 s). The stall timer starts after the first
chunk; give reasoning models a longer first-token timeout. After a reasoning
(thought) chunk the longer of the two timers applies, since a model can think
silently between summary parts. A round's deadline only stops new work at a
boundary, so a call in flight finishes and the round defers afterwards; in a
continuation task both timers are capped by the time left before the task
must save. A stalled provider hands off to the fallback; a run that reaches
that cutoff stops and saves its partial answer.

Reasoning chunks keep both timers fresh, so a model that thinks without ever
answering would never trip them. `answer_timeout` (seconds) bounds the time
from the start of the stream to the first chunk that is not reasoning; past
it the call hands off to the fallback model, or fails when there is none. It
overrides `LLM_ANSWER_TIMEOUT` (600 s, `0` turns the global default off),
and the global default is never shorter than the model's first-token
timeout. Once the answer has started only the stall timer applies.

## Output-token cap

`max_output_tokens` (a positive integer, per model or in `defaults:`) bounds
how many tokens one call may generate. It is sent as `max_completion_tokens`
on Chat Completions, `max_output_tokens` on the Responses API and Gemini, and
`max_tokens` on Anthropic, where it only lowers what DocsGPT sends: 4096, or
more while the agent has a tool that asks for it (`Tool.output_tokens`). A lower
per-request limit (`max_tokens` / `max_completion_tokens` from a caller) wins;
a higher one is lowered to the cap. Unset, requests carry no limit beyond the
caller's.

A stream that stops on the output limit (`finish_reason: length`, Anthropic
`max_tokens`, Gemini `MAX_TOKENS`, a Responses `incomplete` for
`max_output_tokens`) before any answer text or tool call hands off to the
fallback model like one past its `answer_timeout`, and logs
`llm_stream_no_answer` with `reason=length_no_answer`; with no fallback the
turn fails with the `no_answer` error. A stream that has started its answer
keeps the partial answer.
