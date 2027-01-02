# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A frame filter conditions every frame before the bus, so triggers and clips see it.

spec-video §Filters. A filter is a registered frame transformer: the capture
service applies a source's chain to each decoded frame before it reaches the bus,
so every trigger and the clip recorder see the conditioned frames (a clip is the
result of the whole pipeline). A filter sees a ``Frame`` and returns a ``Frame``;
it never sees the source kind, like a trigger.

``dewarp`` is the first filter: a temporal low-pass (an exponential moving
average) over a region, which calms a fast oscillation in view — the shimmer of a
refracting, moving surface — while a slow change in the same region passes. It is
a heuristic and says so: it smooths, it does not undo a geometric warp, and a fast
moving object leaves a short trail. numpy is the only array library (ADR-240 D2).

Played against synthetic frames and a fake decoder, no binaries.
"""

from __future__ import annotations

import numpy as np
import pytest

from axiom.extensions.builtins.video.capture import SourceSupervisor
from axiom.extensions.builtins.video.connector import InvalidSourceConfig, VideoConnector, validate
from axiom.extensions.builtins.video.filters import (
    DewarpFilter,
    FilterChain,
    FilterConfigError,
    build_chain,
)
from axiom.extensions.builtins.video.frame import Frame

from .fakes import EOF, FakeDecoder, FakeFrameSource, registered_kind

H, W = 48, 64
ROI = "16,12,32,24"  # x,y,w,h in source pixels
FPS = 10
N = 40


def _scene(*, session_id: str = "s", seq0: int = 0, shimmer: float = 40.0, ramp: float = 1.0):
    """Frames of a calm background, a slow ramp everywhere, and a 2 Hz shimmer in the ROI.

    The shimmer is the noise a dewarp filter exists for; the ramp is the slow
    change (an object being placed) that must survive it. Set either amplitude to 0
    to isolate one: ``shimmer=0`` for a still scene, ``ramp=0`` for a calm one.
    """
    rng = np.random.default_rng(7)
    ys, xs = np.mgrid[0:H, 0:W]
    in_roi = (xs >= 16) & (xs < 48) & (ys >= 12) & (ys < 36)
    frames = []
    for i in range(N):
        t = i / FPS
        base = 100.0 + i * ramp  # the slow ramp
        osc = shimmer * np.sin(2 * np.pi * 2.0 * t)  # the oscillation to calm
        plane = np.where(in_roi, base + osc, base)
        plane = plane + rng.integers(0, 6, size=(H, W))  # per-frame texture, so not flat
        arr = np.clip(plane, 0, 255).astype(np.uint8)
        arr = np.repeat(arr[:, :, None], 3, axis=2)
        frames.append(
            Frame(
                stream="cam",
                ts=f"2026-01-01T00:00:{i:02d}Z",
                pts=i / FPS,
                seq=seq0 + i,
                session_id=session_id,
                array=arr,
            )
        )
    return frames


def _region_std(frames):
    """Mean over ROI pixels of the temporal std, across the frames."""
    stack = np.stack([f.array[12:36, 16:48].astype(np.float64) for f in frames])
    return float(stack.std(axis=0).mean())


def _region_mean(frames):
    return np.stack([f.array[12:36, 16:48].astype(np.float64).mean() for f in frames])


def _drain(sub):
    out = []
    while (frame := sub.get_nowait()) is not None:
        out.append(frame)
    return out


# ---- the filter itself ----------------------------------------------------------


def test_dewarp_calms_a_fast_oscillation_over_a_calm_background():
    # no ramp: the only temporal variation is the shimmer, so a drop in std is the calming
    raw = _scene(ramp=0.0, shimmer=40.0)
    filt = DewarpFilter({"roi": ROI, "tau_s": 0.5})
    out = [filt.process(f) for f in raw]
    assert _region_std(out) < _region_std(raw) * 0.3, "the oscillation should be calmed"


def test_dewarp_passes_a_slow_change_that_a_calm_view_carries():
    # no shimmer: the only temporal variation is the slow ramp, which must survive
    raw = _scene(shimmer=0.0, ramp=1.0)
    filt = DewarpFilter({"roi": ROI, "tau_s": 0.5})
    out = [filt.process(f) for f in raw]
    ramp = np.arange(N, dtype=np.float64)
    assert float(np.corrcoef(_region_mean(out), ramp)[0, 1]) > 0.98, "the slow change survives"
    rise_before = _region_mean(raw)[-1] - _region_mean(raw)[0]
    rise_after = _region_mean(out)[-1] - _region_mean(out)[0]
    assert rise_after > 0.7 * rise_before, "the change is not flattened away"


def test_dewarp_leaves_pixels_outside_its_region_untouched():
    frames = _scene()
    filt = DewarpFilter({"roi": ROI, "tau_s": 0.5})
    filt.process(frames[0])
    out = filt.process(frames[1])  # second frame: the ROI is averaged, the rest is not
    ys, xs = np.mgrid[0:H, 0:W]
    inside = (xs >= 16) & (xs < 48) & (ys >= 12) & (ys < 36)
    src = frames[1].array
    assert np.array_equal(out.array[~inside], src[~inside]), "outside the ROI is copied, not touched"


def test_a_conditioned_frame_keeps_its_identity():
    frame = _scene(seq0=7)[0]
    out = DewarpFilter({"roi": ROI, "tau_s": 0.5}).process(frame)
    assert (out.stream, out.session_id, out.seq, out.pts, out.ts) == (
        frame.stream,
        frame.session_id,
        frame.seq,
        frame.pts,
        frame.ts,
    )


def test_dewarp_starts_a_new_session_from_its_first_frame():
    old = _scene(session_id="s1")
    new = _scene(session_id="s2", seq0=100)
    filt = DewarpFilter({"roi": ROI, "tau_s": 0.5})
    for f in old:
        filt.process(f)
    first = filt.process(new[0])
    # the new session's first frame carries no trace of the old one: it passes through
    assert np.array_equal(first.array[12:36, 16:48], new[0].array[12:36, 16:48])


def test_a_dewarp_setting_that_cannot_work_is_refused_with_its_fix():
    with pytest.raises(FilterConfigError) as bad_roi:
        DewarpFilter({"roi": "not-a-box"})
    assert "roi" in bad_roi.value.args[0]
    with pytest.raises(FilterConfigError) as bad_tau:
        DewarpFilter({"tau_s": 0})
    assert "tau_s" in bad_tau.value.args[0]
    with pytest.raises(FilterConfigError) as unknown:
        DewarpFilter({"bogus": 1})
    assert "bogus" in unknown.value.args[0]


# ---- the chain and its factory ---------------------------------------------------


def test_a_filter_that_raises_is_counted_and_never_stops_the_chain():
    class Raising:
        name = "raising"
        version = "0.0.0"

        def process(self, frame):
            raise RuntimeError("boom")

        def health(self):
            return {}

    frame = _scene()[0]
    chain = FilterChain([Raising(), DewarpFilter({"roi": ROI, "tau_s": 0.5})])
    out = chain.process(frame)  # must not raise
    assert out is not None
    assert chain.health()["errors"] == 1


def test_an_unknown_filter_name_is_refused_naming_what_exists():
    with pytest.raises(FilterConfigError) as exc:
        build_chain([{"name": "no-such-filter"}])
    assert "dewarp" in exc.value.args[0]


# ---- the connector file ----------------------------------------------------------


def test_filter_tables_round_trip_through_the_connector_file():
    connector = VideoConnector(
        name="cam",
        source={"kind": "rtsp", "url": "rtsp://h/s"},
        filters=({"name": "dewarp", "roi": ROI, "tau_s": 0.5},),
    )
    back = VideoConnector.from_toml(connector.as_toml())
    assert [dict(f) for f in back.filters] == [{"name": "dewarp", "roi": ROI, "tau_s": 0.5}]


def test_a_connector_with_a_filter_that_cannot_work_is_refused():
    connector = VideoConnector(
        name="cam", source={"kind": "rtsp", "url": "rtsp://h/s"}, filters=({"name": "nope"},)
    )
    with pytest.raises(InvalidSourceConfig) as exc:
        validate(connector)
    assert "dewarp" in exc.value.args[0]


# ---- the capture service ---------------------------------------------------------


def test_the_capture_service_publishes_conditioned_frames(state_dir):
    source = FakeFrameSource(replayable=True, sizes=((W, H),))
    with registered_kind(source):
        raw = _scene(ramp=0.0)  # calm background: only the shimmer varies, so a drop is calming
        decoder = FakeDecoder([[f.array.tobytes() for f in raw] + [EOF]])
        connector = VideoConnector(
            name="cam",
            source={"kind": "fake"},
            fps_cap=FPS,
            filters=({"name": "dewarp", "roi": ROI, "tau_s": 0.5},),
        )
        sup = SourceSupervisor(
            connector,
            state_dir=state_dir,
            decoder=decoder,
            sleep=lambda _s: None,
            rng=lambda: 0.0,
            poll_s=0.01,
            status_interval_s=0.0,
        )
        sub = sup.bus.subscribe("t", maxsize=N + 10)
        sup.run()  # replayable: EOF ends the source and run returns
        published = _drain(sub)
    assert len(published) == N
    assert _region_std(published) < _region_std(raw) * 0.3, "the bus sees the conditioned frames"
