# Spec: Chat Command Catalog, Parameter Prefill and Predicted Action Cards

**Owner:** Ben Booth (B-Tree Labs) • **Status:** Draft; server side of Phase 1 and Phase 3 built • **Last updated:** 2026-12-10
**PRD:** [prd-chat-commands.md](../prds/prd-chat-commands.md) (S1, S2, S5) • **Related specs:** [spec-chat-slash-commands.md](spec-chat-slash-commands.md) (the terminal and CLI command contract) • **Key ADRs:** ADR-168, ADR-128 (medallion tier boundaries), ADR-114 (identity gate), ADR-185 (chain envelope)

## Overview

The web chat on a node has a "/" menu in its composer, but a node serves nothing for it to list, so a
reader who types "/" sees an ordinary character. This spec defines four things on top of what exists:

1. one served **command catalog**, generated from the skill registry and the site's promoted kit verbs,
   filtered by GUARD for the reader, that the existing "/" menu renders;
2. a deterministic **parameter prefill** from context (now, the site's time zone, the day on screen, the
   reader's last-used site, channel and window, the conversation's entities), which the reader edits
   before sending;
3. **three predicted action cards** per reader, ranked by a simple frequency-by-recency model per persona,
   recomputed by a PULSE schedule so the cards stay fresh;
4. a phased plan whose first slice ships in the next revision.

It is written against the code on `main` at 2026-12-04. Each statement about current behaviour carries a
status: **Exists**, **Wire** (built, not connected) or **New**.

## Gap analysis

| Piece | Where | Status |
|---|---|---|
| Composer "/" menu: `ChatCommand {name, title, group?, template?, defaults?}`, `matchCommands`, blanks (`{{name}}`) filled from `defaults` | appkit `frontend/src/chat/ChatInterface.tsx`, tests in `chat/commands.test.tsx`; landed 2026-12-03, first released in appkit 0.7.1 | Exists |
| `DefaultApp` passes its `chatCommands` prop to the centered home chat and to the slide-out panel | appkit `DefaultApp.tsx` | Exists |
| `NodeApp` (the node shell every product mounts) fetches no command list; it forwards `chatCommands` only if its host passes one | appkit `NodeApp.tsx` | **Gap** |
| `NodeApp` replaces the home with its own `Home` → `ChatHome` → `ChatInterface`, which takes no `commands` at all, so even a host that passes `chatCommands` gets the menu in the slide-out only, not on the home chat | appkit `NodeApp.tsx`, `NodeHome.tsx` | **Gap** |
| A product site shell mounts `NodeApp` with no `chatCommands` | the product's site repository | **Gap** (and the fix belongs in appkit and Axiom, not in a site) |
| A served list of commands for the web | none; the `commands` builtin rolls up CLI verbs and terminal slash commands for harness shims, not for a reader on the web | **New** |
| Skill metadata a catalog needs: `description`, `input_schema`, `risk`, `side_effects`, `surfaces`, `allowed_principals`, `cost_class`, `next_steps` | `axiom.infra.skills.SkillSpec` | Exists; `examples` is **New** |
| Promoted kit verbs of the reader's site with declared `params` (the "gold verbs"), held to the credential's site | `data.kit_verbs` → `kit.host.list_verbs` | Exists |
| Web chat dispatch of a command (a message that starts with "/" goes to the model as text) | PRD S2 | **New** |
| Anticipatory cards: `POST /api/v1/next` (`next.suggest`): view, recent conversations, declared `next_steps` of recent actions, at most five, nothing on failure; rendered by appkit `NextCards` behind a flag | `builtins/next/engine.py`, appkit `NextCards.tsx` | Exists |
| A learned "what this persona usually does now" ranking, recomputed in the background | none; `next.suggest` ranks at request time from fixed priorities and reads the action ledger directly | **New** |

In short: the menu shipped in appkit 0.7.1, but no node serves a catalog, `NodeApp` neither fetches one
nor gives its home chat a `commands` prop, and the product shell passes none. A node on appkit 0.7.1
therefore shows no "/" menu, and adding a hand-written list in a site shell would be the wrong fix.

### Built 2026-12-10 (server side)

- `GET /api/v1/chat/commands` is served by `chat.command_catalog.build_catalog` (route in `chat/api.py`),
  with the response shape below. Skill entries: read, `agent_tool` or `mcp`, `allowed_principals`
  admitting the reader (undeclared gets the projector's owner-scoped default, `@*:local`, so a gate
  reader sees only skills that declare it). Kit-verb entries come from
  `chat.promoted_verbs.promoted_verb_tools`, the same function that puts each promoted verb in the
  chat's tool table on every node, bound or not, held to the credential by `data.kit_verbs`.
- The GUARD filter is `authority.evaluate_tool_call` (the `decide()` pipeline without the receipt); only
  a permit is listed. Prefill covers the Phase 1 rows (the screen's day and window, the site's today and
  start of day, the schema default).
- Dispatch (Phase 3): a web message `/name args` is run by `command_catalog.dispatch` through
  `tool_gateway.dispatch_tool` (GUARD decides, with a receipt), streamed as a `command_result` frame
  plus its text as a `chunk`, and never sent to the model. `/help` lists the reader's commands. `template`
  is therefore the literal `/name {{param}} …` form now; arguments are positional in declared order or
  `name=value`.
- Registry chat commands (`command_registry.REGISTRY`) that declare the `web` surface (`WEB_SURFACE`, not
  in the default set, so a command opts in) are listed as `kind: "chat"` and run on the web by the same
  handler the terminal runs. `/help` and `/commands` declare it.
- Starter commands (WS-1, WS-2): `data.show` ("A day of readings"), `data.latest` ("The latest values"),
  `data.series` ("A channel over a window"), `data.stats` ("Statistics over a window") and
  `data.channels` ("What is measured here") declare a
  `menu` (group "Readings", one example each) and `allowed_principals = web_reader_principals()`
  (`infra/command_menu.py`): `@*:local` plus `@*:<gate session context>`, derived from
  `authz_hook.session_handle`, so a signed-in web reader on a fresh node sees them. Only reads may be
  declared so (`data_platform/skills/_offered_on_the_web` refuses anything else); each read is held to the
  caller's site by the read itself, and GUARD still decides each listing and each call. An anonymous
  visitor (no verified handle) is offered nothing.
- What can I do here (WS-4): `/commands`, and the top of `/help`, are answered from
  `command_catalog.access_listing`: the reader's runnable commands grouped as the menu groups them, each
  with its one line and example, then, by name and one line only, the commands that exist for this
  reader here that GUARD would refuse or send for approval, with how to ask. No node files a request to
  change GUARD's rules (the access-request store answers Library items, logs and roles in their own
  homes), so the instruction names whom to ask: the site admin the directory names (the same answer a
  flag's explanation gives, SW-A18), else the node's administrator. An anonymous visitor is told to sign
  in. The catalog body carries `access: {more_need_access, footer}`, the menu's footer line
  ("N more need access — /commands").
- Routing (WS-3): a `/name` message whose name the registry holds as a command that changes the
  conversation or the session (any risk but `read`: `/send-anyway`, `/local-only`, a held question's
  buttons) goes to the chat turn, which has its handler (`command_catalog.passes_to_turn`); every other
  `/name` message is the catalog's.
- Ghost text: `POST /api/v1/chat/suggest` with `{prefix, conversation_id?, view?}` in the JSON body returns
  `{prefix, ghost, completion, source, suggestions[]}` from the terminal's engine,
  `completion.suggest(..., catalog=...)`, over this reader's catalog: a command name, the next argument's
  prefilled value, or for an empty prefix the concrete follow-up the conversation's last command result
  named (kept in the conversation's context). Prose is never completed. The rules for the draft are in
  "Ghost text and the draft" below (SG-1 to SG-5, 2026-12-16).
- Not yet: SC-1.5 to SC-1.7 (appkit), the `prompt` kind, conversation and last-used prefill (SC-2.3),
  predicted cards (Phase 4).

## Contracts

### Command catalog

`GET /api/v1/chat/commands` (**New**), on the shared `/api/v1` router, `requires_authz`. Query:
`surface` (default `web`), `view` (optional JSON: the same `view_context` the slide-out sends to
`/api/v1/next`), `conversation_id` (optional, the reader's own).

```json
{
  "generated_at": "2026-12-04T15:02:11Z",
  "context": {
    "now": "2026-12-04T09:02:11-06:00",
    "timezone": "America/Chicago",
    "timezone_source": "site.timezone",
    "day": "2026-12-04",
    "day_source": "now"
  },
  "commands": [
    {
      "name": "/latest",
      "title": "Latest reading of a channel",
      "group": "Data",
      "kind": "skill",
      "target": "data.latest",
      "risk": "read",
      "params_schema": {"type": "object", "properties": {"channel": {"type": "string"}}},
      "examples": [{"title": "Latest of one channel", "params": {"channel": "<channel>"}}],
      "template": "/latest {{channel}}",
      "defaults": {"channel": "<last-used channel>"},
      "default_sources": {"channel": "last_used"}
    }
  ]
}
```

- `kind` is `skill`, `kit_verb` (a promoted verb of the reader's site; `target` is `<site>/<verb>`),
  `chat` (a registry chat command such as `/help`, `/new`) or `prompt` (a bundled prompt template, PRD S5).
- `template` and `defaults` are exactly appkit's `ChatCommand` fields, so the existing menu renders an
  entry with no appkit change. `params_schema`, `examples` and `default_sources` are additive: the menu
  ignores what it does not know.
- Until dispatch exists (Phase 3), `template` is a sentence the model answers with the tool that the
  catalog names (for example `Run data.latest for {{channel}}`), which the node's chat already holds as a
  tool. After Phase 3, `template` is the literal `/name arg…` form and the chat API dispatches it.

**Generated, never hand-listed.** The list is the union of:

1. every `SkillSpec` in the full registry whose `surfaces` include `agent_tool` or `mcp` and whose
   `effective_risk` is `read` (Phases 1 to 4; non-read commands arrive in Phase 5, through plan and
   approve);
2. the promoted kit verbs `data.kit_verbs` returns for the reader's credential (already held to its site);
3. registry chat commands that declare the `web` surface (PRD S1).

The name is the skill's short form (`data.latest` → `/latest`), a verb's own name. **A platform
command keeps its name** (`axiom.infra.command_menu.listed_names`): the chat registry's commands and
aliases, and the names pinned in `src/axiom/infra/reserved_commands.toml` (`/help`, `/commands`,
`/answer-on-site`, `/send-to-cloud`, `/send-anyway`, `/local-only`), are never listed for a
contributed command, which gets only its namespaced form (`/<site>:help`, `/<extension>:help`). Below
them a platform skill (its code ships in `axiom`) keeps its short name over a contributed one. Commands
of the same rank sharing a name are all listed namespaced, and typing the short name runs nothing: the
reply names the forms to choose, unless an operator chose one with the setting
`chat.commands.prefer.<name> = "<namespace>:<name>"` (contributors only; a platform name is never
choosable). Every command's **canonical name** is `/<namespace>:<name>` (the extension's name, the kit's
tenant; a platform command's is its own short name, and the separator is `command_menu.NAMESPACE_SEP`):
it always runs and is what a result records (`command`), and each served entry carries `canonical`,
`namespace` and `alias`. The short name is an alias granted per viewer, since the catalog is built per
principal: only when nothing else that person can see claims it. Ghost text matches the name part and
labels each command with its namespace (`/lat` offers `/latest` and `/acme:latest`). `axi ext lint`
(AEOS170 error, AEOS171 warning) and `kit-check` apply the same rule at author time and suggest the
rename (`<namespace>-<name>`); the "Chat command names" node check lists every collision on a node, the
rename and the settings command that chooses.
Title is the first sentence of `description`; group is the namespace's display name.

**GUARD filter.** An entry is listed only when the reader may run it: `allowed_principals` matches the
reader (ADR-114); the GUARD tool rule (`authority.decide_tool_call`'s rule set) admits it; a serving-tier
skill declares a `cost_class`. Listing evaluates the rules **without writing a receipt** (a new
`authority.evaluate_tool_call` that shares the rule set and returns the verdict; the receipt is written
when the command runs). A refused entry is omitted, never shown disabled, and the response does not say
how many were omitted. Running a listed command still goes through the full decision: listing is a hint,
not a grant.

**Failure.** If the catalog cannot be built, the endpoint answers 503 with the reason and the client
shows no menu ("/" stays an ordinary character). It never serves a cached list from another reader, and
never a hand-written fallback.

**Examples and menu presentation.** One convention for every contributed command
(`axiom.infra.command_menu`): a `menu` with `label` (the title), `group` (the heading) and one `example`
(`CommandExample = {title, params}`, naming only declared parameters). A promoted kit verb declares it as
an optional `[menu]` table in its TOML (validated by `kit-check`, stored with the verb at approve); an
extension's skill declares it as `SkillSpec.menu` (validated when the spec is built; the `ext init`
scaffold writes one). Built 2026-12-10; the manifest projection of `menu` is not yet emitted.
A kit verb's example comes from its declared parameter defaults. An entry with no declared example gets
one generated from its schema defaults and prefill; `axi ext lint` warns on a read skill with
`agent_tool` and no example.

### Ghost text and the draft

What a person is typing is theirs until they send it. Autocomplete reads it on every pause, so the
route that serves ghost text holds four rules (built 2026-12-16 after a node's front-door log was
found to hold whole unsent drafts, and a long one was answered `422`):

| ID | Rule | Proof |
|---|---|---|
| SG-1 | `POST /api/v1/chat/suggest` takes `{prefix, conversation_id?, view?}` in the JSON body (`view` an object) and answers what the `GET` answers, through one function, under the same reader and site rules: another reader's conversation, or another site's, offers nothing | `chat/tests/test_autocomplete_takes_the_draft_in_the_body.py` |
| SG-2 | A draft up to `command_catalog.GHOST_DRAFT_MAX_CHARS` (100,000 characters) is accepted on both verbs and trimmed; a longer one is refused with `413` and a fixed sentence that never repeats it. The web app sends only the 501-character tail, so the cap bounds abuse, not normal use. The `POST` reads at most `GHOST_BODY_MAX_BYTES` (664 KiB: the cap's worth of any text as JSON, plus the conversation and the view) and answers `413` beyond it without parsing; the serve app has no request-body limit of its own, so the route holds this one. The engine reads a draft as one line from its first character and completes only one that starts with "/" and has no line break, so the bound is on that line: `command_catalog.GHOST_LINE_MAX` (500 characters, the length the route accepted before). The node keeps the last `GHOST_TAIL_CHARS` (`GHOST_LINE_MAX + 1`) characters of a longer draft and reads no more; a kept tail longer than `GHOST_LINE_MAX` is answered with the empty suggestion before the catalog or the conversation is read. One character more than the longest line means a draft that was cut still reads as too long, whether the web app or the node cut it | same file |
| SG-3 | `GET /api/v1/chat/suggest?prefix=&conversation_id=&view=` stays for web apps released before the `POST`, marked deprecated in the OpenAPI document. It trims as the `POST` does, never answers `422` for length, and holds the same cap. Both verbs answer `Cache-Control: no-store` | same file |
| SG-4 | The draft is never logged: no log line at any level, and no error body, carries it. A failed suggestion names the error's kind (`503`, "no suggestion could be made: RuntimeError"), never its message; the `POST` body is read by hand, so a malformed body is a `422` with a fixed sentence and no echo of the value; the engine's debug lines name no line. The node's request line and refusal line name the path alone | same file |
| SG-5 | This section | |

A web app sends only the tail (appkit `SUGGEST_TAIL_CHARS`, the same number as `GHOST_TAIL_CHARS`), so
a long draft is a small request. The `GET` carries the draft in the URL, where a reverse proxy, a
browser's history and a referrer record it: a web app uses it only against a node that answers the
`POST` with `404` or `405`, and then with the tail alone. The `GET` is removed once no supported web
app release calls it.

### Parameter prefill

A pure function, `prefill(schema, context) -> (defaults, default_sources)`, run per request. It is
deterministic: the same schema and the same context give the same values. Resolvers, by parameter name
or JSON-schema `format`, each tried in this order, first hit wins:

| Parameter | 1 | 2 | 3 | 4 |
|---|---|---|---|---|
| `format: date`, `day`, `date` | the day on screen (`view.day`) | today in the site's time zone | | |
| `format: date-time`, `start`/`end`, `since`/`until` | the window on screen | start of the site's today to now | | |
| `window`, `duration` | the window on screen | the reader's last-used window | the schema default | `1h` |
| `site` | the view's site | the credential's site | the reader's last-used site | |
| `channel`, `signal` | the focused channel in the view | an entity named in this conversation | the reader's last-used channel | |
| anything else | an entity of the same type named in this conversation | the schema default | left blank | |

Context and where each part is read:

| Context | Read from | Tier |
|---|---|---|
| now | the node clock | n/a |
| site time zone | the `site.timezone` setting (then `$AXIOM_SITE_TZ`, then UTC, said in `timezone_source`) | settings |
| day, window, site, focused channel on screen | the request's `view` (client state; never trusted for authorization) | n/a |
| last-used site, channel, window | `gold.reader_recent_params` (**New**), one row per account, principal and parameter: the last value the reader passed, projected from the action ledger | gold |
| conversation entities | the reader's own chat session store (entity mentions already extracted for the turn) | chat store, not the data platform |
| channel names for validation | the catalog's served channel list (`/api/v1/sites/{site}/channels`, the serving projection) | gold |

No resolver reads silver or bronze, and no resolver reads a measurement: prefill holds names, days and
windows, never values. A prefilled value the reader cannot read (a site outside the credential) is
dropped, not shown. `default_sources` says where each default came from (`view`, `now`, `last_used`,
`conversation`, `schema`) so the menu can say why.

### Predicted action cards

`POST /api/v1/next` (Exists) gains a `predicted` array of at most three cards beside `cards`; appkit
renders it as the home's action cards. A predicted card is a `Card` whose payload names a catalog entry:
`{"command": "/latest", "params": {...}}`, with `params` filled at serve time by `prefill`, never stored.

```text
gold.reader_action_counts (New; built by a projection from the action ledger)
  account, principal, persona, command, hour_of_week (0..167), n, last_at
gold.reader_action_cards  (New; written by the PULSE job)
  account, principal, rank (1..3), command, score, why, model_version, computed_at
```

### The chat home (owner direction, 2026-12-04)

The chat landing page is where a reader starts, and today it shows the same greeting every visit. The
owner's direction replaces that with action cards directly under the prompt, chosen for this reader now.

- **No static greeting.** The home shows the prompt and, under it, at most three cards. The greeting text
  appears only when no card can be computed, and then as one short line.
- **A card fills the prompt; it does not run.** Clicking a card puts a complete, editable prompt in the
  box (or a catalog command with its parameters prefilled) and focuses it, so the reader can adjust it and
  send. A card for a read can offer "Run" as a second action; a card that changes something never runs.
- **Cards come from the reader's context, in this order of weight:** what they did in the last session
  (an unfinished conversation, a chart or group they opened, a document they uploaded and have not asked
  about); what they do at this time of week; what readers in the same role do here; what is new on the
  site since their last visit (a new day of readings, a new shared group, a document shared with them).
  Each card's `why` says which, in plain words: "You uploaded 9 files this morning", "New readings since
  your last visit".
- **Onboarding is a sequence of cards, not a page.** A product declares onboarding steps
  (`chat.onboarding.steps`: id, card text, the prompt it fills, and a completion signal such as a command
  run). The next unfinished step takes one card slot. A step retires when it is done, and the whole
  sequence retires for a reader who has passed over it on 3 visits or dismissed it once. It never returns
  unless the reader asks for it ("show me around").
- **Studied continuously.** Card shown, picked, edited-then-sent, sent unchanged, and dismissed are
  recorded as telemetry per reader, and the refresh job (below) uses them: a card shown 3 times and never
  picked drops for 7 days. The weekly evaluation (SC-4.6) reports pick rate per card source.
- **The engine is the assistant agent's standing background work, on the best model allowed** (owner
  direction 2026-12-04). AXI (the product's assistant persona) owns a PULSE job that keeps every active
  reader's cards fresh: it reads the reader's context from gold, infers what they are trying to get done,
  and writes the three cards with prompts worded to be sent as they are. It calls the gateway's
  highest-quality route that the install's model policy admits for the classification of the data in
  that reader's context (the same routing chat uses, so an export-controlled context only ever reaches a
  model approved for it). The deterministic score in "The prediction model" ranks candidates and is the
  fallback: with no admitted model, or one that fails, the cards are the scored ones with template
  wording. The model never sees another reader's activity, and its output is checked against the catalog
  and GUARD before it is served (an invented command or a prompt for something the reader may not do is
  dropped).

## Design

### Where the catalog runs

A `chat_commands` module in the `chat` builtin registers the route. It loads the full skill registry
once per process (the same `bind_extension_skills` path MCP uses), applies the GUARD filter per request
(the reader's principal and roles from the gate claims), and caches the reader-independent part (names,
schemas, examples) per process; the per-reader filter and prefill are cheap. `NodeApp` gains a
`commandsPath` prop defaulting to `/api/v1/chat/commands` (as `nextPath` and `searchPath` do), fetches
it when a composer opens and every 60 seconds while it is open (so date and time defaults stay current),
and passes the result to the home chat (`ChatHome` gains `commands`) and the slide-out. A host passes
`commandsPath={false}` to turn it off. No product or site shell lists commands.

### The prediction model

Start simple and transparent. For reader `r` with persona `p` at time `t`, for each catalog entry `a`
the reader may run:

```text
score(a) = 0.6 · Σ_events(r,a) 2^(-(t - t_e)/7d)          personal frequency × recency, half-life 7 days
         + 0.3 · share of a among persona p's runs in this account (last 28 days)
         + 0.1 · share of a among r's (else p's) runs in the same hour-of-week ±1h
```

The top three distinct commands are the cards; ties break by name so the output is deterministic.
Excluded: anything GUARD does not admit now, anything destructive, a command the reader dismissed in the
last 7 days. Each card's `why` names its main term ("You run this most mornings", "Common for your role").
A persona is the reader's role set as the gate reports it; a product maps roles to personas in its site
configuration, as it already does for the shell.

**Cold start.** Until a reader has 10 runs, the personal term is replaced by the persona's defaults: a
product declares up to three default commands per persona in configuration (`chat.cards.defaults`,
keyed by persona). With no declaration, the platform default is the three most-run read commands in this
account. With no history at all, the existing `default_first` card stands alone; no card is invented.

**Inputs, all gold.** The model reads `gold.reader_action_counts` only. That object is built by a
projection from the action ledger (the policy record every command run already writes through
`ActionLedger.record_action`): building gold is a permitted read of the ledger; serving and the model
are not. `next.suggest`'s existing `from_recent_actions` reads the ledger directly and moves to the gold
object in Phase 4.

### Where it runs and how cards refresh

- A PULSE schedule declared in the `next` builtin's manifest, `next_cards_refresh`, interval 15 minutes,
  `hosted = true`, `raci_default = "autonomous"`, `classification_ceiling = "internal"`, one attempt,
  action `next.cards_refresh`. It recomputes readers active in the last 28 days and writes
  `gold.reader_action_cards`. One lease per node (the schedule substrate's single-flight), so two hosts
  never both write.
- A command run marks that reader stale; the next `/api/v1/next` for a stale reader recomputes that one
  reader inline (bounded, one reader's rows) before answering, so a card reflects what the reader just did.
- The hour-of-week term moves cards through the day without new runs; the 15-minute cadence picks it up.
- If the job has not run in 2 intervals, `/api/v1/next` serves the cold-start cards and says so in the
  envelope's `stale` field; it never serves another reader's cards.

### Privacy

- Every row is keyed by account and principal. Persona shares are computed within one account and only
  when at least 5 distinct principals hold the persona; below that the persona term is dropped.
  Nothing crosses accounts, and no federation path carries these objects.
- Cards and prefill carry command names, days, windows and names the reader may already see; never a
  measured value and never another reader's parameter.
- A reader can turn predictions off (`chat.cards.predict = off`, per principal) and clear their history
  (`axi next forget`), which deletes their rows from both gold objects; the action ledger itself is the
  audit record and is not edited.

### Evaluation

`axi next eval --days 28` (**New**) replays the ledger offline: for each day `D`, it fits on runs before
`D`, predicts three cards for each session that started on `D`, and counts a hit when the session's first
command is among them. It reports hit@3 for the model, the persona defaults and "the account's three most
run" baseline, per persona. The model replaces the baseline only where it beats it by at least 5 points of
hit@3 on 28 days. Online, the node records card shown, picked and dismissed as telemetry, and the weekly
digest reports pick rate per persona.

## Plan and acceptance

Phase 1 is the first slice, sized for the next revision.

### Phase 1: the host passes a generated catalog to the existing menu, with date and time prefill

| ID | Acceptance |
|---|---|
| SC-1.1 | `GET /api/v1/chat/commands` returns every read skill with `agent_tool` or `mcp` surface plus the reader's site's promoted kit verbs; a test asserts the names equal that filter over the registry (nothing hand-listed) |
| SC-1.2 | GUARD filter: a reader whose rules refuse a skill does not see it; negative control: an admitting reader does; listing writes no receipt |
| SC-1.3 | A kit verb of another site never appears for a site-held credential (reuses `data.kit_verbs`' hold) |
| SC-1.4 | Prefill: a parameter of `format: date` defaults to today in `site.timezone`; a date-time window defaults to the site's start of day to now; a test pins the clock and the zone, including a zone where UTC is already tomorrow |
| SC-1.5 | appkit `NodeApp` fetches `commandsPath` (default `/api/v1/chat/commands`) and passes the list to the home chat and the slide-out; `ChatHome` accepts `commands` |
| SC-1.6 | On a 503 or an empty list, "/" stays an ordinary character; no fallback list is shown |
| SC-1.7 | A product shell mounting `NodeApp` with no new prop shows the menu: typing "/" on the home and in the slide-out lists the catalog, picking one fills its blanks with the prefill, and the reader edits before sending (`make dev-shot`, light and dark) |
| SC-1.8 | Picking a skill entry and sending its template makes the node's chat call that skill as a tool, and the reply stamp lists it |

### Phase 2: schemas, examples and full prefill

| ID | Acceptance |
|---|---|
| SC-2.1 | `SkillSpec.examples` and the manifest key exist; `axi ext lint` warns on a read `agent_tool` skill with none |
| SC-2.2 | Each entry carries `params_schema` and at least one example (declared or generated) |
| SC-2.3 | Prefill resolves the view's day and window, the view's site and focused channel, the conversation's entities, and the reader's last-used values from `gold.reader_recent_params`; `default_sources` names each |
| SC-2.4 | A test proves no prefill path reads silver or bronze (the tier audit over the module's queries) |

### Phase 3: dispatch on the web (PRD S2)

| ID | Acceptance |
|---|---|
| SC-3.1 | A message `/name args` is dispatched by the chat API to the command, decided by GUARD with a receipt, and rendered as a result, not as a model reply |
| SC-3.2 | An unknown or refused command says so and offers `/help`; nothing goes to the model as text |

### Phase 4: predicted cards

| ID | Acceptance |
|---|---|
| SC-4.1 | `gold.reader_action_counts` is built by a projection from the action ledger; `from_recent_actions` reads it instead of the ledger |
| SC-4.2 | `next_cards_refresh` runs on PULSE every 15 minutes under a lease and writes `gold.reader_action_cards` |
| SC-4.3 | `/api/v1/next` returns three `predicted` cards, prefilled at serve time; a stale reader is recomputed inline after a command run |
| SC-4.4 | Cold start: a reader with fewer than 10 runs sees the persona's configured defaults, else the account's three most run, else only `default_first` |
| SC-4.5 | Privacy: a test with two accounts proves no card, share or parameter crosses; a persona with fewer than 5 principals contributes no persona term; `axi next forget` removes the reader's rows |
| SC-4.6 | `axi next eval --days 28` reports hit@3 for the model and both baselines; the model is enabled per persona only where it wins by 5 points |

### Phase 1b: the chat home (moved ahead of Phases 2-4 by the owner, 2026-12-04)

Built on the existing `next.suggest` and appkit `NextCards`, before the prediction model exists.

| ID | Acceptance |
|---|---|
| SC-H.1 | The chat home renders up to three cards under the prompt and no greeting paragraph when any card exists |
| SC-H.2 | Clicking a card fills the prompt with editable text and focuses it; nothing is sent; a read card's "Run" sends it |
| SC-H.3 | Context cards: an unfinished last conversation, a recently opened chart group, and a recent upload not yet asked about each produce a card with a plain `why` |
| SC-H.4 | "New since your last visit" produces a card when the reader's site has new readings, a newly shared group or a document shared with them |
| SC-H.5 | Onboarding steps declared by the product fill one slot in order; a done step retires; the sequence retires after 3 visits passed over or one dismissal, and returns only on request |
| SC-H.6 | Shown, picked, edited-then-sent, sent-unchanged and dismissed are recorded per reader; a card shown 3 times and never picked is withheld for 7 days |
| SC-H.7 | No card names another reader's activity or anything the reader may not read (two-account test) |
| SC-H.8 | AXI's background job words the cards with the gateway's best route admitted for the context's classification; with no admitted model it serves scored cards with template wording; an output naming an unknown command or a GUARD-refused action is dropped |

### Phase 5: commands that change things

| ID | Acceptance |
|---|---|
| SC-5.1 | Non-read skills are listed for readers GUARD admits, marked as changing something; running one opens a plan that a person approves (`plan_hash`); none is ever a one-click card |

## Decisions

- PRD [prd-chat-commands.md](../prds/prd-chat-commands.md) S1: one registry for every surface; this spec
  is its web projection.
- ADR-128: serving reads gold; the prediction inputs and last-used values are gold objects built by a
  projection.
- ADR-114: `allowed_principals` gates what a reader may run; the catalog lists only what it admits.
- ADR-185: a result's `chain.next` follow-ups remain the source of `next_steps` cards; predicted cards sit
  beside them.
- A question held by the export-control check is saved with its conversation (`held_question`, single
  use, expiring after `chat.held_question.expires_minutes`). It is released by `/answer-on-site` or
  `/send-to-cloud`, or by the matching `suggested_actions` buttons on the held message. These are chat
  commands with their own handler, so a `/name` message for them goes to the chat turn, not to the
  catalog. `/send-anyway` and `/local-only` remain as deprecated aliases for one release.

## Open questions

- Whether listing the catalog should itself be audited (one receipt per listing, or none as proposed).
  Owner: Ben Booth, decide before SC-1.2.
- The weights (0.6, 0.3, 0.1), the 7-day half-life and the 5-point gate are starting values; replace them
  with fitted ones once SC-4.6 has 28 days of data. Owner: implementer.
- Decided 2026-12-04 (owner): cards replace the home greeting and sit directly under the prompt; there is
  one row of at most three, drawn from context, prediction and onboarding together.
- Whether a product's persona defaults live in its site configuration or in a product-level manifest.
  Owner: the product owner.
