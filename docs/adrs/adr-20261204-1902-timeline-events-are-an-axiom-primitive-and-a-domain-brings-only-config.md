# ADR-20261204-1902: Timeline events are an Axiom primitive; a domain brings only a source and a mapping

<!-- Filename: docs/adrs/adr-20261204-1902-timeline-events-are-an-axiom-primitive-and-a-domain-brings-only-config.md -->

**Status:** Proposed (2026-12-04). Not accepted. Nothing is built yet. The owner answered Q1, Q3 and Q4 on 2026-12-04 (recorded in place below); Q2 is open.
**Related:** [ADR-214](adr-214-one-chart-spec-for-native-and-imported-charts.md) (one chart spec: the marks this adds are part of it), [ADR-265](adr-265-everything-the-system-learns-is-an-observation-sensing-and-signals-are-two-families-of-one-path.md) (observations: an event is a statement about an interval, see Q1), [ADR-128](adr-128-medallion-tier-boundaries.md) (serving reads gold), [ADR-052](adr-052-database-tenancy-schema-per-extension.md) (each extension keeps its own schema), [ADR-210](adr-210-a-feature-flag-is-declared-by-its-extension-and-resolved-default-env-node-account-user.md) (the rollout flag), `tests/test_axiom_names_no_domain.py` (the guard D7 extends), `charts/kinds_group.py` (`states`, which D6 folds in).

## Context

A time chart shows values. A person reading it also needs to know what the system was *doing* at each moment: holding steady, changing state, running a deliberate test, tripping, or switched off. Without that, a reader guesses the mode from the shape of the line, and two people read the same chart differently.

Every domain has such modes, under its own names. A research facility has startups, steady power, deliberate transients and trips. A building has occupied hours, setback, defrost cycles and alarm trips. A production line has runs, changeovers, calibration runs and fault stops. A training job has warm-up, training, evaluation passes and divergence. Axiom's own nodes have deploys, restarts and maintenance windows.

Today Axiom has no general concept for any of this. The nearest things are:

- chart `states` in `kinds_group`: bands derived from one value crossing fixed thresholds, drawn only on that chart;
- per-instrument readings events: instants on one instrument's journal, not intervals and not drawn on charts.

The first real need comes from one consumer, which detects operating segments in its own schema and wants them on every time chart of a chart group. If that consumer builds its own drawing, the next domain builds another, and the vocabulary of the first leaks into the substrate. Design mocks of the behaviour (a mode ribbon, a hover spotlight, selection carried across synced charts) were reviewed on 2026-12-04, and the owner chose that design and asked that it be generic: Axiom owns it, and a domain contributes configuration only.

## Decision

Axiom owns timeline events end to end: the record, the source contract, the display roles, the drawing, hover, selection, sync, layers and queries. A domain contributes one or more **families** and no rendering code. A family is a **source** (a gold view that meets the contract) plus a **mapping** (its kinds to Axiom's display roles, with labels and notes). Axiom keeps any number of families; a chart applies up to two at once, as layers a person can add and remove.

### D1. One record, with no domain vocabulary

A timeline event is an **event** in the glossary's sense: an observation (ADR-265) that something started, ended, occurred or held over a span, at stated times. It is an interval, or an instant when `end` is null. This ADR adds no new kind of record beside the observation; D1 is the shape that events take on the observation path, and the gold view a source publishes (D2) is a projection of it:

| Field | Meaning |
|---|---|
| `start`, `end` | UTC instants. `end` null means an instant. An open interval (still running) has `end` null and `open = true`. |
| `scope` | What it applies to: `site`, and optionally `feed`, `channels` or a chart group. Unscoped below site is "the whole site". |
| `kind` | The domain's own name for it. Any string. Axiom never interprets it. |
| `label` | Human text. Defaults to the mapping's label for the kind, else the kind itself. |
| `confidence` | 0–1. Null means not stated, which is not the same as 1. |
| `source` | Which registered source produced it, plus that source's own row id. |
| `basis` | Optional short text: how the source knows (logged, detected, both, and how they agree). Shown on hover. |
| `attributes` | Optional JSON the source wants carried through to hover and queries. Axiom only displays it. |

### D2. Sources are gold views that meet a contract

An extension registers a source by naming a gold view and the conformance contract it meets (`timeline_events_contract`, with the same shape of checks as the readings contract). Axiom reads registered sources through the gold door, unions them, and never learns where they come from or how they were detected. Detection stays in the domain: deciding that a stretch of data is a deliberate transient is domain knowledge.

A source that fails its contract is refused at registration with the failing column named, not dropped silently at read time.

### D3. Five display roles, fixed in Axiom

Charts draw roles, never kinds:

| Role | Meaning | Drawn as |
|---|---|---|
| `steady` | the normal held state | a light band in the layer's hue |
| `transition` | moving between states | hatched in the layer's hue |
| `notable` | short, deliberate, worth seeing | solid in the layer's hue, plus a faint tint of it behind the data |
| `fault` | an abnormal stop or trip | a red rule and a label |
| `off` | not operating | a hairline |

Ink grows with rarity: the common state costs least. An event below confidence 0.6 is drawn at half strength with a dotted edge, and hover says why. A kind with no mapping is drawn as `notable` under its raw name, so a new kind is never hidden.

The role is carried by **form** (light band, hatch, solid, red rule, hairline), so it reads the same in every layer and in greyscale. The **hue** belongs to the layer (D5), never to a kind. `fault` is red in every layer, because a trip must look like a trip whoever reports it.

The set is closed. A domain that wants a sixth role argues for it in an ADR; a domain that wants its own colour for one of its kinds does not get one, so a reader who learns the grammar on one domain can read every other.

### D4. An event family is a source plus a mapping, and is configuration

A **family** is one named set of event kinds: one source and one mapping. A domain may ship several (for example, its operating modes and, separately, its maintenance activities), and Axiom ships its own (node events, D8). A family is a TOML block, shipped in a template or site config and validated at load:

```toml
[timeline_events.families.<family>]
title = "<what a reader calls this family>"
source = "<extension>.<gold view>"

[timeline_events.families.<family>.roles]   # kind -> role
"<kind>" = "steady"                          # one line per kind the source emits

[timeline_events.families.<family>.notes]   # optional hover text per kind
"<kind>" = "One sentence a reader needs at that moment."
```

A site may override titles, labels and notes in its own config, as it does for chart roles today. Nothing else is configurable per domain.

### D5. Axiom keeps any number of families; a chart applies at most two at a time

Axiom registers, lists, scopes and retires any number of families: a family is a registered thing with an owner, like a feature or a chart group, and the registry is the single place a layer menu, chat or a query looks them up. Its management surface (who may create, rename, rescope and retire a family, and what retiring does to charts and links that name it) needs its own design and is follow-up work; this ADR fixes only that families are many and registered, not hard-coded.

A chart group names the families it shows by default, in order, and a person can add or remove one from the group's layer menu, which lists every family whose scope matches the group. The choice is kept with the person's view of the group and carried in the page link.

- **One ribbon row per family**, stacked in the stated order, the first nearest the plot. Each row has its own hue from one fixed annotation palette, assigned by slot (the first layer one hue, the second another), with the family's title at the strip's left edge in that hue and a matching chip in the layer menu, which serves as the key. The palette's hues differ in lightness as well as hue, stay clear of the red kept for `fault`, and pass contrast in light and dark themes. Hue tells the layers apart; form tells the roles apart (D3).
- **Labels once.** The group strip labels every row; the per-chart ribbons stay unlabelled, as D6 says for one row.
- **Each layer tints its own `notable` spans in its own hue**, faint enough that two overlapping tints still leave the data readable. Spotlight and selection rings take the hue of the event's layer.
- **At most two at a time.** A config or a layer choice that would apply a third is refused with that reason; the person removes one to add another. The cap is a constant to revisit when a real case for a third appears, not a property of the registry.
- **Removing every family** leaves the charts exactly as they are today.
- Events of different families may overlap freely: they are on different rows. Within one family, the contract (D2) requires that events of one scope do not overlap, so a row is always one band at a time.

### D6. Behaviour, all in Axiom

- **Ribbon.** Every time-axis chart draws a thin role ribbon above its plot. Charts with no time axis (scatter, table) draw nothing. A chart group draws one labelled strip at the top.
- **Labels once per scale.** When a group is synced, labels live on the group strip and the per-chart ribbons are unlabelled. When a chart keeps its own window, its ribbon carries the labels for that window and the group strip becomes a whole-day overview that marks each chart's window.
- **Spotlight.** Hovering or focusing an event keeps its span lit on every chart whose window holds it and dims the rest. It works by keyboard as well as pointer.
- **Selection.** Clicking an event, in the strip or on any chart's ribbon, selects it, and it is highlighted the same way on every chart on the page whose window contains it, synced or not. Selection belongs to the event (its source and id), not to an axis, so charts need only cover the same time, not share a window. Sync decides only whether windows move together; selection never moves or zooms a window. A chart whose window does not contain the selected event says so in one line and offers to bring it into view. Selection is carried in the page link.
- **Readout.** Hover and selection show the span, the label, the basis and the confidence, once. The label is omitted where the ribbon already shows it.
- **Queries.** `data` verbs and chat can list events by kind, role, scope and time ("the last three of kind X", "faults this month"), and can ask for a chart opened with one event selected.

### D7. Threshold `states` become one more source

The `states` of `kinds_group` (bands from a value crossing thresholds) are re-expressed as a built-in derived source: a value-threshold source whose kinds are the state names and whose mapping the chart config gives. Axiom then has one way to mark time on a chart, not two. Existing `states` configs keep working unchanged; they are read as that source.

### D8. Generic by construction, and tested that way

- **No domain words.** The no-domain guard (`tests/test_axiom_names_no_domain.py`) covers Axiom's source, including the charts extension; any new module for this starts clean and stays off its debt list. appkit's chart code gets the same guard as part of this work.
- **A second consumer inside Axiom.** Axiom marks its own events on its own charts: deploys, service restarts, maintenance windows and CI runs, from sources it already keeps. A node's health charts then show a restart as a `fault` rule and a deploy as a `transition`. This is the standing proof that nothing is shaped to the first domain.
- **Behaviour tests on a made-up domain.** The ribbon, labels-once, spotlight, selection and sync rules are tested against a fixture source whose kinds belong to no real domain.

## Options considered

- **Each domain draws its own.** The first consumer would ship working code soonest. It lost because every later domain repeats it, the grammar differs between them, and selection cannot cross charts owned by different extensions.
- **Axiom owns the drawing; the domain picks colours per kind.** More expressive. It lost because a reader has to relearn the colours on every surface. Colour belongs to the layer, assigned by Axiom from one palette, and role is carried by form (D3).
- **Layers told apart by position and title only, all in one neutral hue.** The first draft. It lost on review (2026-12-04): with two layers stacked, the reader could not tell at a glance which row a highlight or a tint came from.
- **Events as readings.** Store each event as a reading on a synthetic channel. It reuses storage, but an interval is not a value at an instant: start and end, open intervals, confidence and basis all have to be smuggled through, and every chart would have to know which channels are really events.
- **Full background bands, a separate state lane only, or a line coloured by mode.** Reviewed in the mocks. Bands tint the whole steady day and fight uncertainty bands; a lane alone is lost when a chart is shared on its own; colouring the line breaks series colours and fails colour-blind readers. The ribbon plus spotlight keeps the mode always present and never in the way.

## Consequences

- A domain gets mode ribbons, hover, selection and sync on every chart by publishing one gold view and a mapping, with no front-end work.
- Axiom takes on a contract it has to keep stable: the record (D1) and the five roles (D3). Changing either is an ADR.
- Selection and the chosen families join the page's view state, so the appkit chart group and the page-link format change together.
- `kinds_group` `states` gain a migration path (D7), with a test that every existing config draws the same bands before and after.
- Follow-up work, in order: the contract and the gold union; the ribbon and labels-once in appkit; spotlight; selection across the page; Axiom's own node events as the second family, which also proves layers; queries and chat; the `states` fold-in. A feature flag (ADR-210) gates the drawing until the first two sources are live.
- The first domain consumer then needs only its gold view to meet the contract and its mapping file.

## Open questions and the owner's answers

- **Q1. Is an event an observation under ADR-265?** Answered 2026-12-04: yes, they are the same thing. The glossary already defines an event as an observation that something started, ended or occurred; this ADR widens that to an event held over a span, and adds **event family** and **display role** to the glossary (`docs/reference/glossary-axiom.toml`). Should a finer distinction be needed later (an interval event against an instant), it goes to the glossary first.
- **Q2. The display-role name `notable`.** Open. The five roles in D3 are the names a chart draws by; the mocks called the third one "event". Using "event" for a role would collide with Event, the record itself, so this ADR says `notable`. Keep it, or choose another word.
- **Q3. How many families?** Answered 2026-12-04: the system creates and manages any number of families, and a chart applies at most two at a time for now (D5). The family registry's management design is follow-up work.
- **Q4. Can a person add or correct an event by hand?** Answered 2026-12-04: yes, as a future feature, closer to tagging or commenting on a stretch of a chart than to editing a source. Not designed here. When it is, a person's events are their own family with the person as their source (a `stated` observation), so they never overwrite a detector's.
