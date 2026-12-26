# ADR-20261217-1727: A video source's frames pass through a per-source filter stage before the bus

**Status:** Proposed (2026-12-17).
**Related:** ADR-240 D2 (decoding is an ffmpeg subprocess; no video library runs in the Axiom process), ADR-240 D3 (a trigger is the registered seam that emits events), ADR-256 (video is instrument kind `video`), ADR-220 §3 (a reload that does not build changes nothing), ADR-182 (overlap switch with a durable claim), [spec-video](../specs/spec-video.md) §Frame, §Frame filters and §Design, [prd-video](../prds/prd-video.md) Phase 9

## Context

The video pipeline decodes each frame out of process, builds a `Frame`, and
publishes it on the source's bus, where every trigger subscribes. A trigger is the
one seam between a source and processing (ADR-240 D3, VID-010): `observe(frame)`
is the only thing a trigger is given, and the frames it is given are the decoded
frames, raw.

A new kind of work does not fit that seam. A camera set just above the surface of
a deep pool sees the water's waves shimmer everything seen through them, and that
shimmer is noise to every trigger downstream: `motion` opens an episode on it,
`reference-match`'s view guard fails over it, and positions wander. The case that
motivated this is one instance of a general one — a fast oscillation in the view,
introduced by a moving medium between the camera and the scene, that every stage
after the decode has to work around. The work is not "what happened in the view"
(a trigger emits events about that); it is "what does the pipeline see" (a filter
changes the frames). There is no stage for it today.

Putting it in a trigger does not work: a trigger answers a question and emits, and
each trigger would re-derive the conditioning, while the built-in triggers would
still fire on the noise. Conditioning belongs between the decoder and the bus,
where it is applied once and every trigger and the clip recorder benefit.

## Decision

**A video source can declare a chain of frame filters. The capture service applies
them to each decoded frame before it is published on the bus, so every trigger and
the clip recorder sees the conditioned frames.**

- Filters are declared per source, inline, in the connector file:
  `[[connector.params.filters]]` tables, in order. `name` selects a registered
  filter and everything else is its config; a key a filter does not have is
  refused, so a typo is not silently ignored.
- A filter is a registered frame transformer: it sees a `Frame` and returns a
  `Frame`, and never sees the source kind, exactly like a trigger. A conditioned
  frame keeps its identity `(stream, session_id, seq)`, so a subscriber's
  drop-repeats still works.
- Everything downstream of the bus sees the conditioned frames: every trigger, and
  the clip recorder. A clip is the result of the whole pipeline, not of the raw
  decode.
- Filters are source-level configuration, like `fps_cap`: the copy holding the
  source builds the chain when it takes the claim, and a changed filter table
  applies at the next start. `connector reload` applies triggers; the reload note
  says a filter change applies on restart.
- A filter that cannot be built is refused when the connector is validated, with
  its fix. A filter that raises at runtime is counted and the frame passes through
  it unchanged: one bad filter degrades the view, never the capture, mirroring how
  one bad trigger never stops capture.
- A filter's state is per session and resets when the session changes, the way
  `motion` re-learns its background after a reconnect.
- The first built-in is `dewarp`: a temporal low-pass — an exponential moving
  average with time constant `tau_s` seconds over a region — that calms a fast
  oscillation in view while a slow change in the same region passes. It is a
  heuristic and says so: it smooths intensity over time, it does not estimate or
  undo a geometric warp, and an object moving faster than the constant leaves a
  short trail. numpy is the only array library (ADR-240 D2, prd-video §6: no
  OpenCV).
- Built-in filters live in a registry. Gated discovery of a consumer's own filter —
  a manifest block or entry point behind the portfolio gate, as for triggers — is
  deferred until a consumer needs one.

This adds a second seam beside the trigger and leaves ADR-240 D3 as it was: a
trigger is still the seam that emits events, and `observe` is still given a frame.
What changes is that the frame a trigger is given may be conditioned, and that the
conditioning is the source's declared intent.

## Options considered

- **A trigger that filters.** Rejected: a trigger emits events, it does not
  condition frames; every trigger would re-derive the conditioning and the
  built-in triggers would still fire on the noise. The seam is in the wrong place.
- **A per-trigger conditioning hook.** Rejected: it duplicates the work N ways,
  scatters it, and changes every trigger's health and latency.
- **Consumer-side only** (the consumer's trigger denoises inside `observe`).
  Rejected: the built-in triggers keep firing on the noise, and several consumer
  triggers each re-derive it. Only right if the consumer's trigger is the only
  thing that matters.
- **An ffmpeg `-vf` filter chain inside the decoder.** Attractive — it is out of
  process — but rejected for now: region-limited temporal filtering needs a
  split/overlay filtergraph, its health and cost are harder to observe, and the
  repo's per-frame pixel work is numpy (`luma.py`, `drawing.py`). It stays open for
  a whole-frame geometric filter.
- **OpenCV-based stabilization.** Rejected by ADR-240 D2 and prd-video §6 (no
  video library in the Axiom process). It would need an amendment to both plus a
  new extra; that is a decision, not a slip.
- **Filtering after the bus, per subscriber.** Rejected: N subscribers pay for N
  filterings, and the clip recorder would see raw frames.

## Consequences

- `Frame` now means "one conditioned picture", not strictly "one decoded picture".
  A source that declares filters no longer offers the raw decode on its bus: the
  conditioned view is the source's declared intent. A consumer that needs the raw
  frames declares no filter; a raw tap beside the chain is a possible follow-up,
  not built here.
- The connector file declares the conditioning, and `status` carries each filter's
  health (machine-readable now; a human-readable status line is a follow-up).
- A clip is the result of the whole pipeline, so what a person sees in a clip is
  what the triggers saw.
- Cost: a filtered frame copies the whole frame and averages the region. A
  full-frame 4K state is about 100 MB of float32; region-scoped is cheap.
- Follow-ups: spec-video §Frame filters and §Design, prd-video Phase 9
  (VID-046..049), gated consumer-filter discovery, a human-readable status line.