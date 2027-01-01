# ADR-20261204-1702: A video event keeps a short clip on its node, with what its trigger read drawn on it

<!-- Filename: docs/adrs/adr-20261204-1702-a-video-event-keeps-a-clip-on-its-node-with-what-its-trigger-read-drawn-on-it.md -->

**Status:** Proposed (2026-12-04).
**Extends:** [ADR-240](adr-240-a-video-source-is-a-connector-with-a-kind-and-a-trigger-is-a-registered-contract.md) (the trigger contract does not change; a trigger may also say what it read), [ADR-264](adr-264-a-video-trigger-can-take-the-events-of-the-triggers-before-it-on-its-source.md) (a clip shows what the triggers before its trigger read too), [ADR-267](adr-267-a-video-trigger-states-the-sensitivity-of-what-it-writes.md) (a clip carries its event's class).
**Related:** [prd-video](../prds/prd-video.md) Phase 8 (VID-039..045), [spec-video](../specs/spec-video.md) §Clips, code in `src/axiom/extensions/builtins/video/clips.py`, `proof.py`, `drawing.py`.

## Context

A video event is a row: a time, a kind, an incident key and a detail. A person checking
whether a trigger was right has to find the footage of that moment somewhere else, if
anyone kept it, and then guess what the trigger looked at. ADR-240 left recording out of
scope and made the event ledger the only record, and prd-video listed "recording,
storage of frames" as out of scope.

A trigger already computes what would answer the question: the part of the view it
watched, the pixels that changed, the patch of a marker's color and where its centre
fell, a region's best reference and its score. It throws that away after each frame.

## Decision

### D1. A source can keep a clip of each event, on its node

A source whose connector file has a `[connector.params.clips]` table keeps a short,
compressed clip of each event its triggers write: from `pre_s` seconds before it to
`post_s` seconds after it. One episode (`started` to `ended`) is one clip, up to `max_s`
long. A heartbeat makes no clip, and neither does an `ended` the capture service wrote
for an episode it closed. A source with no table keeps no frame, as before.

The clip is a file on the node, beside the journal: `<state>/video/clips/<source>/`, an
MP4 and a JSON file that names its event, its trigger and version, its time span, its
settings and its checksum. It is not sent anywhere: like the journal (VID-026), sending
it later is a separate decision.

### D2. The margin before an event comes from recent frames kept in memory, already reduced

The capture service keeps the source's last `pre_s` seconds of frames, at the clip's
frame rate and reduced by a whole factor to at most the clip's width. When an event
comes, its clip starts with them; the frames after it are written as they arrive, so a
long clip does not grow in memory. The source is still held once: the clip is made from
the frames the triggers see, not from a second connection or a copy of the stream.

### D3. A trigger may say what it read, and the clip draws it

A trigger may implement `proof()`: what the frame it last read showed it, as marks in
fractions of the frame (a box, a grid of cells over a box, a point, a line of text), each
with a role from a fixed set (`watched`, `zone`, `masked`, `found`, `missed`). It never
draws and never picks a color: the clip draws every trigger's marks the same way. The
runner asks only on sources that keep clips, so a trigger costs nothing more elsewhere.
A clip shows the marks of its event's trigger and of the triggers it is `on` (ADR-264),
each held until that trigger reads the next frame, with the frame's time. The three
built-in triggers implement it.

### D4. A clip carries its event's class, and the oldest clip goes first

A clip is labelled with the sensitivity class of the trigger whose event it records
(ADR-267), as its event is: whoever may read the event may see the clip. A source keeps
clips for `keep_days` and within `max_gb`; past either, its oldest clips are deleted
first, whatever their class. The journal keeps the event, so a deleted clip leaves its
event and the record that it was made.

### D5. Clips never stop capture or a trigger

Making a clip runs on its own thread with its own subscription to the source's frames;
a clip that cannot be written (no encoder, a full disk) is counted in the source's
status with its fix, and capture and the triggers go on.

## Options considered

- **Keep the camera's own compressed stream on disk, and cut clips from it.** Full
  resolution and little CPU, but it writes the disk without pause, needs a second output
  from the decoder whose timestamps line up with the decoded frames only by the clock, and
  works only for a source kind that has a compressed stream. Lost to D2: the marks must
  line up exactly with the frame the trigger read.
- **Keep every decoded frame at full size.** A 4K frame is 25 MB: ten seconds at 5 frames
  a second is over a gigabyte per source.
- **Let each trigger draw its own picture.** Every trigger would need a drawing library
  (prd-video: no OpenCV) and would draw differently; a description of marks is small,
  testable and drawn one way.
- **A separate class for a source's pictures, stricter than its events'.** A clip shows
  everything in view, not only what the trigger reads. Deferred: today a clip is as open
  as the readings and events of the same node; a site that must control what a camera
  sees does not turn clips on until a class for pictures exists.

## Consequences

- prd-video's "recording, storage of frames" leaves its out-of-scope list; "a browser or
  any playback surface" stays in it. A clip is opened as a file.
- A source that keeps clips costs memory for its margin (about 180 MB at 1280 pixels
  wide, 5 frames a second and 10 seconds, with the 3 seconds it holds besides), a
  reduction of each kept frame (about 27 ms for a 4K frame, 14 % of a core at 5 frames a
  second) and an `ffmpeg` encoder per clip being written. `ffmpeg` must have the
  chosen encoder; the source's status names the fix when it does not.
- The trigger contract gains one optional method; a consumer's trigger without it makes
  clips with the frame's time and no marks.
- `<cli> instrument video clips` lists a node's clips; `revoke` keeps them, as it keeps
  the journal.
- Open: whether a clip should be sent with its event once events are sent, and a class
  for a source's pictures.
