"""Measurability audit and corpus drift check for the golden set.

The measurability tests (one per golden query) are free: no Voyage spend, only
a read of the index on disk. The corpus drift tests (issue #220) carry the
`live_drift` marker and send one Voyage query embedding per golden query; they
skip without `VOYAGE_API_KEY`. `-m "not live_drift"` selects the free audit.

This suite answers a question the retrieval eval structurally cannot: is the
ruler intact? A failure here means a golden query's gating threshold cannot be
reached by ANY retriever, so its result in `test_search_quality.py` is not a
retrieval measurement and must not be read as one (issue #190).

Keeping the two suites apart is the point. Folding a broken ruler mark into the
retrieval score is exactly how the historic N/25 baseline came to contain
defects nobody could see for a year.
"""

from __future__ import annotations

import ast
import datetime as dt
import inspect
import sys
import warnings
from collections.abc import Callable
from typing import Any, ClassVar

import pytest
import yaml

from .conftest import memoized_top10
from .instrument import (
    DRIFT_SHARE_THRESHOLD,
    DRIFT_TOP_K,
    GOLDEN_PATH,
    HARNESS_DEDUP_BY_VIDEO,
    CorpusDriftWarning,
    CorpusSnapshot,
    DriftShares,
    IndexView,
    drift_problems,
    drift_shares,
    golden_channel_set,
    malformed_dimensions,
    read_corpus_snapshot,
    recall_ceiling,
    timestamp_precision_ceiling,
    unaddressable_hits,
    unreachable_thresholds,
)

_queries: list[dict[str, Any]] = yaml.safe_load(GOLDEN_PATH.read_text(encoding="utf-8"))["queries"]


def _gold(hits: list[tuple[str, str, str, str]], **dims: Any) -> dict[str, Any]:
    return {
        "id": "QXX",
        "expected_hits": [{"video_id": v, "channel": c, "timestamp_range": [s, e]} for v, c, s, e in hits],
        "dimensions": dims,
    }


class TestCeilingMath:
    def test_three_windows_in_one_video_cap_timestamp_precision_at_a_third(self) -> None:
        gold = _gold([("a", "c1", "00:10", "00:20"), ("a", "c1", "05:00", "05:10"), ("a", "c1", "09:00", "09:10")])
        assert timestamp_precision_ceiling(gold, dedup_by_video=True) == pytest.approx(1 / 3)
        assert timestamp_precision_ceiling(gold, dedup_by_video=False) == 1.0

    def test_one_window_per_video_is_never_capped(self) -> None:
        gold = _gold([("a", "c1", "00:10", "00:20"), ("b", "c2", "00:10", "00:20")])
        assert timestamp_precision_ceiling(gold, dedup_by_video=True) == 1.0

    def test_recall_ceiling_tracks_which_expected_videos_the_index_holds(self) -> None:
        gold = _gold([("a", "c1", "00:10", "00:20"), ("gone", "c2", "00:10", "00:20")])
        view = IndexView({"a": [15]})
        assert recall_ceiling(gold, view) == 0.5


class TestUnaddressableHits:
    def test_a_missing_video_is_named(self) -> None:
        gold = _gold(
            [("gone", "c1", "00:10", "00:20")],
            timestamp_precision={"tolerance_sec": 30, "threshold": 0.6},
        )
        out = unaddressable_hits(gold, IndexView({"a": [15]}))
        assert len(out) == 1 and "gone" in out[0]["reason"]

    def test_a_present_video_with_no_chunk_in_the_window_is_named(self) -> None:
        gold = _gold(
            [("a", "c1", "10:00", "10:10")],
            timestamp_precision={"tolerance_sec": 30, "threshold": 0.6},
        )
        out = unaddressable_hits(gold, IndexView({"a": [15, 40]}))
        assert len(out) == 1 and "no indexed chunk" in out[0]["reason"]

    def test_tolerance_widens_the_window(self) -> None:
        gold = _gold(
            [("a", "c1", "10:00", "10:10")],
            timestamp_precision={"tolerance_sec": 60, "threshold": 0.6},
        )
        # 9:15 is outside 10:00-10:10 but inside +/- 60s.
        assert unaddressable_hits(gold, IndexView({"a": [555]})) == []


class TestUnreachableThresholds:
    def test_a_fully_addressable_query_reports_no_problem(self) -> None:
        gold = _gold(
            [("a", "c1", "00:10", "00:20"), ("b", "c2", "00:10", "00:20")],
            recall_at_k={"k": 10, "threshold": 0.75},
            channel_coverage={"min_channels": 2, "threshold": 0.6},
            timestamp_precision={"tolerance_sec": 30, "threshold": 0.66},
        )
        view = IndexView({"a": [15], "b": [15]})
        assert unreachable_thresholds(gold, view, dedup_by_video=False) == []

    def test_the_dedup_cap_is_reported_only_while_dedup_is_on(self) -> None:
        gold = _gold(
            [("a", "c1", "00:10", "00:20"), ("a", "c1", "05:00", "05:10")],
            timestamp_precision={"tolerance_sec": 30, "threshold": 0.8},
        )
        view = IndexView({"a": [15, 305]})
        on = unreachable_thresholds(gold, view, dedup_by_video=True)
        assert len(on) == 1 and "dedup_by_video=True" in on[0]
        assert unreachable_thresholds(gold, view, dedup_by_video=False) == []

    def test_a_dead_video_id_is_reported_as_a_recall_ceiling(self) -> None:
        gold = _gold(
            [("gone", "c1", "00:10", "00:20")],
            recall_at_k={"k": 5, "threshold": 0.6},
            timestamp_precision={"tolerance_sec": 30, "threshold": 0.66},
        )
        problems = unreachable_thresholds(gold, IndexView({"a": [15]}), dedup_by_video=False)
        assert any("recall_at_k" in p and "gone" in p for p in problems)

    def test_an_unreachable_channel_is_reported(self) -> None:
        gold = _gold(
            [("a", "c1", "00:10", "00:20"), ("gone", "c2", "00:10", "00:20")],
            channel_coverage={"min_channels": 2, "threshold": 1.0},
        )
        view = IndexView({"a": [15]}, channels=frozenset({"c1"}))
        problems = unreachable_thresholds(gold, view, dedup_by_video=False)
        assert any("channel_coverage" in p for p in problems)

    def test_a_dead_video_does_not_make_its_channel_unreachable(self) -> None:
        """ChannelCoverage is satisfied by ANY video from an expected channel,
        so a re-uploaded video must not be reported as a channel-level defect -
        that would be the audit crying wolf on a healthy channel."""
        gold = _gold(
            [("a", "c1", "00:10", "00:20"), ("gone", "c2", "00:10", "00:20")],
            channel_coverage={"min_channels": 2, "threshold": 1.0},
        )
        view = IndexView({"a": [15], "other": [15]}, channels=frozenset({"c1", "c2"}))
        assert unreachable_thresholds(gold, view, dedup_by_video=False) == []

    def test_no_channel_projection_never_manufactures_a_failure(self) -> None:
        """`channels=None` means the caller supplied no projection, so no
        channel judgment is possible and nothing may be reported."""
        gold = _gold(
            [("a", "c1", "00:10", "00:20")],
            channel_coverage={"min_channels": 1, "threshold": 1.0},
        )
        assert unreachable_thresholds(gold, IndexView({"a": [15]}), dedup_by_video=False) == []

    def test_a_projected_but_empty_channel_set_is_a_real_failure(self) -> None:
        """An EMPTY projection is channel data actually lost, and must NOT be
        confused with an absent projection - conflating them makes real data
        loss silently false-pass the audit."""
        gold = _gold(
            [("a", "c1", "00:10", "00:20")],
            channel_coverage={"min_channels": 1, "threshold": 1.0},
        )
        view = IndexView({"a": [15]}, channels=frozenset())
        assert any("channel_coverage" in p for p in unreachable_thresholds(gold, view, dedup_by_video=False))


class TestCeilingsAgreeWithTheMetricsTheyAudit:
    """A ceiling that disagrees with the metric is worse than no ceiling: it
    produces both false-measurable and false-unmeasurable verdicts."""

    def test_overlapping_windows_in_one_video_are_not_independent(self) -> None:
        """`TimestampPrecisionMetric` lets ONE chunk satisfy every window it
        falls inside, so two overlapping windows in one video are both
        reachable even under dedup. Assuming one-window-per-video would
        under-report the ceiling and cry wolf on a measurable query."""
        gold = _gold(
            [("a", "c1", "00:24", "00:56"), ("a", "c1", "00:39", "01:11"), ("b", "c2", "00:10", "00:20")],
            timestamp_precision={"tolerance_sec": 0, "threshold": 0.9},
        )
        # A chunk at 00:45 satisfies both of a's windows; b contributes one more.
        assert timestamp_precision_ceiling(gold, dedup_by_video=True) == 1.0

    def test_disjoint_windows_in_one_video_are_still_capped(self) -> None:
        gold = _gold(
            [("a", "c1", "00:10", "00:20"), ("a", "c1", "10:00", "10:10")],
            timestamp_precision={"tolerance_sec": 0, "threshold": 0.9},
        )
        assert timestamp_precision_ceiling(gold, dedup_by_video=True) == 0.5

    def test_tolerance_can_make_two_windows_overlap(self) -> None:
        gold = _gold(
            [("a", "c1", "00:10", "00:20"), ("a", "c1", "00:40", "00:50")],
            timestamp_precision={"tolerance_sec": 30, "threshold": 0.9},
        )
        # +/-30s makes the two windows overlap, so one chunk reaches both.
        assert timestamp_precision_ceiling(gold, dedup_by_video=True) == 1.0

    def test_recall_ceiling_respects_the_querys_own_k(self) -> None:
        """`RecallAtKMetric` only inspects the top-k VIDEOS, so a query
        expecting more distinct videos than its k is capped at k/expected even
        against a perfect index."""
        gold = _gold(
            [("a", "c1", "00:10", "00:20"), ("b", "c2", "00:10", "00:20")],
            recall_at_k={"k": 1, "threshold": 0.75},
        )
        view = IndexView({"a": [15], "b": [15]}, channels=frozenset({"c1", "c2"}))
        assert recall_ceiling(gold, view) == 0.5
        problems = unreachable_thresholds(gold, view, dedup_by_video=False)
        assert any("recall_at_k" in p and "k=1" in p for p in problems)

    def test_channel_coverage_cannot_exceed_the_videos_the_harness_returns(self) -> None:
        hits = [(f"v{i}", f"c{i}", "00:10", "00:20") for i in range(12)]
        gold = _gold(
            hits,
            recall_at_k={"k": 5, "threshold": 0.1},
            channel_coverage={"min_channels": 12, "threshold": 1.0},
        )
        view = IndexView({v: [15] for v, *_ in hits}, channels=frozenset(c for _, c, *_ in hits))
        # harness_limit is max(k, 10) = 10, so 12 distinct channels is unreachable.
        assert any("channel_coverage" in p for p in unreachable_thresholds(gold, view, dedup_by_video=False))


class TestTheIndexCeilingBranchCanActuallyFail:
    """Regression guard: a mutation test showed the timestamp_precision
    INDEX-ceiling branch had no test able to fail it - Q02's live red was
    over-determined by the recall branch, so neutering this branch stayed
    green. The case with zero live coverage is a PRESENT video holding no chunk
    anywhere near an expected window."""

    def test_a_present_video_with_no_chunk_near_the_window_is_reported(self) -> None:
        gold = _gold(
            [("a", "c1", "10:00", "10:10"), ("a", "c1", "20:00", "20:10")],
            timestamp_precision={"tolerance_sec": 30, "threshold": 0.9},
        )
        # `a` is in the index, but only with chunks at the very start.
        view = IndexView({"a": [0, 15, 40]}, channels=frozenset({"c1"}))
        problems = unreachable_thresholds(gold, view, dedup_by_video=False)
        assert any("timestamp_precision" in p and "no indexed chunk" in p for p in problems), problems
        # And no recall problem masks it - the video IS present.
        assert not any("recall_at_k" in p for p in problems)


class TestMalformedDimensions:
    def test_a_misspelled_dimension_is_reported_not_ignored(self) -> None:
        """`_build_metrics` reads dimensions with `.get`, so a typo silently
        drops a GATING metric and the query passes for an invisible reason."""
        gold = _gold([("a", "c1", "00:10", "00:20")], timestamp_precison={"tolerance_sec": 30, "threshold": 0.6})
        assert any("timestamp_precison" in p for p in malformed_dimensions(gold))

    def test_position_diversity_is_known_and_not_reported(self) -> None:
        gold = _gold(
            [("a", "c1", "00:10", "00:20")], position_diversity={"min_distinct_positions": 2, "threshold": 1.0}
        )
        assert malformed_dimensions(gold) == []

    def test_out_of_range_threshold_is_reported(self) -> None:
        gold = _gold([("a", "c1", "00:10", "00:20")], timestamp_precision={"tolerance_sec": 30, "threshold": -1})
        assert any("out-of-range" in p for p in malformed_dimensions(gold))

    def test_non_positive_k_is_reported(self) -> None:
        gold = _gold([("a", "c1", "00:10", "00:20")], recall_at_k={"k": 0, "threshold": 0.5})
        assert any("recall_at_k.k" in p for p in malformed_dimensions(gold))

    def test_non_positive_min_channels_is_reported(self) -> None:
        gold = _gold([("a", "c1", "00:10", "00:20")], channel_coverage={"min_channels": 0, "threshold": 0.5})
        assert any("min_channels" in p for p in malformed_dimensions(gold))

    def test_a_healthy_query_reports_nothing(self) -> None:
        gold = _gold(
            [("a", "c1", "00:10", "00:20")],
            recall_at_k={"k": 5, "threshold": 0.6},
            channel_coverage={"min_channels": 1, "threshold": 1.0},
            timestamp_precision={"tolerance_sec": 30, "threshold": 0.66},
        )
        assert malformed_dimensions(gold) == []


@pytest.mark.parametrize("gold", _queries, ids=lambda g: g["id"])
def test_golden_query_is_measurable(gold: dict[str, Any], index_view: IndexView) -> None:
    problems = unreachable_thresholds(gold, index_view, dedup_by_video=HARNESS_DEDUP_BY_VIDEO)
    if problems:
        pytest.fail(
            f"{gold['id']} is UNMEASURABLE — its retrieval-eval result is an instrument\n"
            f"artifact, not a retrieval score. Fix the ruler, not the retriever:\n  - " + "\n  - ".join(problems)
        )


# ---------------------------------------------------------------------------
# Corpus drift (issue #220, Phase 1). Warns, never fails, on drift.
# ---------------------------------------------------------------------------

_SNAP_DATE = dt.date(2026, 4, 19)


def _hit(channel: str = "c1", published: str = "2026-01-01") -> dict[str, Any]:
    return {"video_id": "v", "channel": channel, "published": published}


class TestDriftShares:
    def test_six_outside_channel_hits_warn_once_on_channel_share(self) -> None:
        hits = [_hit("other")] * 6 + [_hit()] * 4
        problems = drift_problems(drift_shares(hits, frozenset({"c1"}), _SNAP_DATE))
        assert len(problems) == 1 and "channels outside" in problems[0]

    def test_five_outside_channel_hits_do_not_warn(self) -> None:
        hits = [_hit("other")] * 5 + [_hit()] * 5
        assert drift_problems(drift_shares(hits, frozenset({"c1"}), _SNAP_DATE)) == []

    def test_five_hits_after_the_snapshot_do_not_warn(self) -> None:
        hits = [_hit(published="2026-06-01")] * 5 + [_hit()] * 5
        assert drift_problems(drift_shares(hits, frozenset({"c1"}), _SNAP_DATE)) == []

    def test_undated_hits_are_not_counted_as_after(self) -> None:
        hits = [_hit(published="2026-06-01")] * 3 + [_hit(published="")] * 2 + [_hit(published="soon")] * 2
        hits += [_hit()] * 3
        shares = drift_shares(hits, frozenset({"c1"}), _SNAP_DATE)
        assert shares.after_share == pytest.approx(0.3)
        assert shares.undated == 4
        assert drift_problems(shares) == []

    def test_an_undated_hit_makes_the_date_share_a_lower_bound(self) -> None:
        hits = [_hit(published="2026-06-01")] * 6 + [_hit(published="")] + [_hit()] * 3
        problems = drift_problems(drift_shares(hits, frozenset({"c1"}), _SNAP_DATE))
        assert len(problems) == 1 and "lower bound" in problems[0]

    def test_a_hit_published_on_the_snapshot_date_is_not_after(self) -> None:
        shares = drift_shares([_hit(published="2026-04-19")], frozenset({"c1"}), _SNAP_DATE)
        assert shares.after_snapshot == 0 and shares.undated == 0

    def test_an_iso_datetime_string_counts_as_dated(self) -> None:
        shares = drift_shares([_hit(published="2026-05-01T10:00:00Z")], frozenset({"c1"}), _SNAP_DATE)
        assert shares.after_snapshot == 1 and shares.undated == 0

    def test_no_slots_means_no_share(self) -> None:
        shares = DriftShares(slots=0, outside_channels=0, after_snapshot=0, undated=0)
        assert shares.outside_share is None and shares.after_share is None
        assert drift_problems(shares) == []

    def test_every_message_starts_with_the_filterable_prefix(self) -> None:
        hits = [_hit("other", "2026-06-01")] * 10
        problems = drift_problems(drift_shares(hits, frozenset({"c1"}), _SNAP_DATE))
        assert len(problems) == 2 and all(p.startswith("corpus drift:") for p in problems)

    def test_the_constants_are_the_decided_values(self) -> None:
        assert DRIFT_TOP_K == 10 and DRIFT_SHARE_THRESHOLD == 0.5

    def test_the_golden_channel_set_comes_from_every_expected_hit(self) -> None:
        queries = [
            _gold([("a", "c1", "00:10", "00:20"), ("b", "c2", "00:10", "00:20")]),
            _gold([("c", "c2", "00:10", "00:20"), ("d", "c3", "00:10", "00:20")]),
        ]
        assert golden_channel_set(queries) == frozenset({"c1", "c2", "c3"})


_GOOD = {"date": "2026-04-19", "videos": 488, "channels": 7, "chunks": 5294}


class TestReadCorpusSnapshot:
    def test_a_good_mapping_reads(self) -> None:
        snap = read_corpus_snapshot({"corpus_snapshot": dict(_GOOD)})
        assert snap == CorpusSnapshot(date=_SNAP_DATE, videos=488, channels=7, chunks=5294)

    @pytest.mark.parametrize(
        ("data", "field"),
        [
            ({}, "corpus_snapshot"),
            ({"corpus_snapshot": ["not", "a", "mapping"]}, "corpus_snapshot"),
            ({"corpus_snapshot": {**_GOOD, "videos": True}}, "videos"),
            ({"corpus_snapshot": {**_GOOD, "chunks": 0}}, "chunks"),
            ({"corpus_snapshot": {**_GOOD, "channels": -1}}, "channels"),
            ({"corpus_snapshot": {**_GOOD, "date": "19 April"}}, "date"),
        ],
        ids=["missing", "non-mapping", "bool-videos", "zero-chunks", "negative-channels", "bad-date"],
    )
    def test_a_defect_raises_naming_the_field(self, data: dict[str, Any], field: str) -> None:
        with pytest.raises(ValueError, match=field):
            read_corpus_snapshot(data)

    def test_the_real_header_matches_the_top_level_snapshot_date(self) -> None:
        data = yaml.safe_load(GOLDEN_PATH.read_text(encoding="utf-8"))
        assert read_corpus_snapshot(data).date == data["snapshot_date"]


@pytest.mark.live_drift
@pytest.mark.parametrize("gold", _queries, ids=lambda g: g["id"])
def test_golden_query_drift(
    gold: dict[str, Any],
    plain_top10: Callable[[str], list[dict[str, Any]]],
    golden_drift_context: tuple[frozenset[str], CorpusSnapshot],
) -> None:
    """Warn when most of a plain top 10 comes from outside the golden set's
    channels or period. Composition, not relevance; never fails on drift."""
    golden_channels, snapshot = golden_drift_context
    hits = plain_top10(gold["query"])
    if not hits:
        pytest.skip(f"{gold['id']}: empty top 10, drift cannot be judged")
    for problem in drift_problems(drift_shares(hits, golden_channels, snapshot.date)):
        message = problem.replace("corpus drift:", f"corpus drift: {gold['id']}", 1)
        warnings.warn(message, CorpusDriftWarning, stacklevel=1)


@pytest.mark.live_drift
def test_corpus_drift_summary(
    golden_queries: list[dict[str, Any]],
    plain_top10: Callable[[str], list[dict[str, Any]]],
    golden_drift_context: tuple[frozenset[str], CorpusSnapshot],
    index_view: IndexView,
) -> None:
    """One aggregate line over every golden query, through the same cached
    callable (no second embedding), beside the snapshot and today's index."""
    golden_channels, snapshot = golden_drift_context
    hits = [hit for gold in golden_queries for hit in plain_top10(gold["query"])]
    shares = drift_shares(hits, golden_channels, snapshot.date)
    chunks = sum(len(v) for v in index_view.chunk_seconds_by_video.values())
    channels = len(index_view.channels) if index_view.channels is not None else "unknown"
    videos = index_view.video_count if index_view.video_count is not None else "unknown"
    outside = f"{shares.outside_share:.0%}" if shares.outside_share is not None else "n/a"
    after = f"{shares.after_share:.0%}" if shares.after_share is not None else "n/a"
    print(
        f"\ncorpus drift summary: {shares.slots} slots over {len(golden_queries)} queries; "
        f"outside golden channels {shares.outside_channels} ({outside}); "
        f"after {snapshot.date} {shares.after_snapshot} ({after}); undated {shares.undated}. "
        f"Snapshot {snapshot.videos} videos / {snapshot.channels} channels / {snapshot.chunks} chunks; "
        f"index now {videos} videos / {channels} channels / {chunks} chunks"
    )
    for problem in drift_problems(shares):
        warnings.warn(problem.replace("corpus drift:", "corpus drift: aggregate", 1), CorpusDriftWarning, stacklevel=1)


class TestDriftGuardFiresThroughTheRealTest:
    """Drive the real test function with stubs [core: real-caller]."""

    _CONTEXT = (frozenset({"c1"}), CorpusSnapshot(date=_SNAP_DATE, videos=1, channels=1, chunks=1))
    _GOLD: ClassVar[dict[str, str]] = {"id": "QXX", "query": "anything"}

    def test_a_drifted_top10_warns(self) -> None:
        stub_hits = [_hit("other")] * 6 + [_hit()] * 4
        with pytest.warns(CorpusDriftWarning, match=r"^corpus drift: QXX"):
            test_golden_query_drift(self._GOLD, lambda query: stub_hits, self._CONTEXT)

    def test_a_clean_top10_stays_quiet(self) -> None:
        stub_hits = [_hit()] * 10
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            test_golden_query_drift(self._GOLD, lambda query: stub_hits, self._CONTEXT)

    def test_a_drifted_corpus_makes_the_summary_warn_not_fail(self, capsys: pytest.CaptureFixture[str]) -> None:
        stub_hits = [_hit("other")] * 6 + [_hit()] * 4
        with pytest.warns(CorpusDriftWarning, match=r"^corpus drift: aggregate"):
            view = IndexView({"": [0, 30]}, video_count=2)  # two blank-id videos share one key
            test_corpus_drift_summary([self._GOLD], lambda query: stub_hits, self._CONTEXT, view)
        out = capsys.readouterr().out
        assert "corpus drift summary: 10 slots over 1 queries; outside golden channels 6 (60%)" in out
        assert "index now 2 videos / unknown channels / 2 chunks" in out

    def test_a_clean_corpus_keeps_the_summary_quiet(self) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            test_corpus_drift_summary([self._GOLD], lambda query: [_hit()] * 10, self._CONTEXT, IndexView())

    def test_an_empty_top10_skips(self) -> None:
        with pytest.raises(pytest.skip.Exception, match="empty top 10"):
            test_golden_query_drift(self._GOLD, lambda query: [], self._CONTEXT)

    def test_a_retrieval_failure_skips_by_type_and_is_remembered(self) -> None:
        calls: list[str] = []

        def boom(query: str) -> list[dict[str, Any]]:
            calls.append(query)
            raise RuntimeError("secret-bearing message")

        fetch = memoized_top10(boom)
        with pytest.raises(pytest.skip.Exception) as first:
            test_golden_query_drift(self._GOLD, fetch, self._CONTEXT)
        assert "RuntimeError" in str(first.value) and "secret" not in str(first.value)
        with pytest.raises(pytest.skip.Exception, match="RuntimeError"):
            test_golden_query_drift({"id": "QYY", "query": "other"}, fetch, self._CONTEXT)
        assert calls == ["anything"]

    def test_a_system_exit_from_retrieval_is_a_skip(self) -> None:
        def exits(query: str) -> list[dict[str, Any]]:
            raise SystemExit(1)

        with pytest.raises(pytest.skip.Exception, match="SystemExit"):
            memoized_top10(exits)("q")

    def test_each_query_is_retrieved_once(self) -> None:
        calls: list[str] = []

        def retrieve(query: str) -> list[dict[str, Any]]:
            calls.append(query)
            return [_hit()]

        fetch = memoized_top10(retrieve)
        fetch("a")
        fetch("a")
        assert calls == ["a"]


def test_every_plain_top10_consumer_is_marked_live_drift() -> None:
    """`-m "not live_drift"` is free only if every test requesting the paid
    fixture carries the marker. The walk must find at least two."""
    tree = ast.parse(inspect.getsource(sys.modules[__name__]))
    consumers = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and node.name.startswith("test_")
        and any(arg.arg == "plain_top10" for arg in node.args.args)
    ]
    assert len(consumers) >= 2, [c.name for c in consumers]
    for node in consumers:
        marks = {ast.unparse(d) for d in node.decorator_list}
        assert "pytest.mark.live_drift" in marks, node.name


def test_plain_top10_makes_the_plain_search_call() -> None:
    """The drift fixture must make the call `search --vector` makes: output_dir,
    query, `limit=DRIFT_TOP_K`, `config`, and nothing else. The caller-level
    tests stub the callable, so this reads the fixture's own call."""
    from . import conftest

    tree = ast.parse(inspect.getsource(conftest))
    fixture = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "plain_top10")
    calls = [
        node
        for node in ast.walk(fixture)
        if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("hybrid_search")
    ]
    assert len(calls) == 1, [ast.unparse(c) for c in calls]
    call = calls[0]
    assert [ast.unparse(a) for a in call.args] == ["output_dir", "query"]
    assert {kw.arg: ast.unparse(kw.value) for kw in call.keywords} == {"limit": "DRIFT_TOP_K", "config": "config"}
