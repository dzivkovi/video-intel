"""Pytest conftest for the golden-dataset retrieval evaluation.

`build_test_case` lives in _helpers.py (conftest can't be imported cross-package
by pytest). This file only holds fixtures the test modules depend on.
"""

from __future__ import annotations

import importlib.util
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from .instrument import (
    DRIFT_TOP_K,
    CorpusSnapshot,
    IndexView,
    golden_channel_set,
    read_corpus_snapshot,
)

GOLDEN_PATH = Path(__file__).parent / "golden_dataset.yaml"


@pytest.fixture(scope="session")
def golden_queries() -> list[dict[str, Any]]:
    data = yaml.safe_load(GOLDEN_PATH.read_text(encoding="utf-8"))
    return data["queries"]


@pytest.fixture(scope="session")
def index_view() -> IndexView:
    """Project the live LanceDB index down to what the measurability audit needs.

    Read-only and free: one column scan, no embeddings and no Voyage call. The
    audit needs the real index because a golden expectation can only be judged
    unreachable against the corpus that actually exists (issue #190).
    """
    import video_intel as vi  # scripts/ is on sys.path via pyproject.toml pythonpath

    lancedb = vi.require_lancedb()
    config = vi.load_config()
    output_dir = vi.resolve_output_dir(config)
    db = lancedb.connect(str(vi.resolve_vector_db_dir(config, output_dir)))
    if vi.LANCEDB_TABLE not in db.list_tables().tables:
        pytest.skip("no LanceDB index on disk; run `video_intel.py index` first")

    table = db.open_table(vi.LANCEDB_TABLE)
    expected_rows = table.count_rows()
    arrow = table.search().select(["video_id", "timestamp_seconds", "channel", "source_file"]).limit(0).to_arrow()
    # `limit(0)` means "no limit" on lancedb 0.30.2 and returns the whole table
    # (verified: 80,297 rows == count_rows()). If a future version reinterprets
    # it as a page size, a partial projection would make the audit report
    # healthy videos as "not in the index" - a false UNMEASURABLE verdict, the
    # worst outcome this feature has. Fail loudly instead of quietly lying.
    if arrow.num_rows != expected_rows:
        pytest.fail(
            f"index projection returned {arrow.num_rows} of {expected_rows} rows; "
            "the measurability audit cannot run on a truncated view of the index"
        )

    by_video: dict[str, list[int]] = {}
    channels: set[str] = set()
    videos: set[str] = set()
    for vid, secs, channel, source_file in zip(
        arrow.column("video_id").to_pylist(),
        arrow.column("timestamp_seconds").to_pylist(),
        arrow.column("channel").to_pylist(),
        arrow.column("source_file").to_pylist(),
        strict=True,
    ):
        by_video.setdefault(vid, []).append(int(secs or 0))
        # Display count only: chunks with a blank video_id all share one key in
        # `by_video`, so count videos under the selector's own identity instead.
        videos.add(vi._hit_video_key({"video_id": vid or "", "source_file": source_file or ""}))
        if channel:
            channels.add(channel)
    # A projected-but-empty channel set is a real fact (channel data lost), not
    # the same as "no projection supplied" - IndexView keeps them apart, so pass
    # the frozenset unconditionally rather than defaulting to None.
    return IndexView(chunk_seconds_by_video=by_video, channels=frozenset(channels), video_count=len(videos))


def memoized_top10(retrieve: Callable[[str], Any]) -> Callable[[str], list[dict[str, Any]]]:
    """Wrap `retrieve` with a per-query cache and a remembered failure.

    A retrieval failure (`Exception` or `SystemExit`) skips the calling test,
    naming only the exception type, and every later call skips with the same
    reason without retrieving again. Module-level so a test can drive it with a
    stub (issue #220, AE5).
    """
    cache: dict[str, list[dict[str, Any]]] = {}
    failure: list[str] = []

    def fetch(query: str) -> list[dict[str, Any]]:
        if failure:
            pytest.skip(failure[0])
        if query not in cache:
            try:
                cache[query] = list(retrieve(query))
            except (Exception, SystemExit) as exc:
                failure.append(f"plain top 10 retrieval failed ({type(exc).__name__}); drift not judged")
                pytest.skip(failure[0])
        return cache[query]

    return fetch


@pytest.fixture(scope="session")
def golden_drift_context() -> tuple[frozenset[str], CorpusSnapshot]:
    """The golden channel set and corpus snapshot, read once (issue #220)."""
    data = yaml.safe_load(GOLDEN_PATH.read_text(encoding="utf-8"))
    return golden_channel_set(data["queries"]), read_corpus_snapshot(data)


@pytest.fixture(scope="session")
def plain_top10() -> Callable[[str], list[dict[str, Any]]]:
    """A lazy, memoized plain top 10 for the corpus drift check (issue #220).

    "Plain" means the same call `search --vector` makes: `limit` and `config`,
    every other argument at its default (expansion on, one chunk per video). It
    deliberately does not use the retrieval harness's `dedup_by_video=False`.

    Every check that can fail runs here, before any Voyage call, because
    `hybrid_search` exits the process when the key is missing. Nothing is
    retrieved during setup; each query is embedded at most once per session, on
    first use. A retrieval failure becomes a skip naming only the exception
    type (never its message, which could carry a key), and it is remembered so
    later queries skip without calling again. The check warns, so an outage
    must not turn it red.
    """
    if not os.environ.get("VOYAGE_API_KEY"):
        pytest.skip("VOYAGE_API_KEY is not set; the corpus drift check needs one query embedding per golden query")
    if importlib.util.find_spec("voyageai") is None:
        pytest.skip("voyageai is not installed; the corpus drift check cannot embed queries")

    import video_intel as vi  # scripts/ is on sys.path via pyproject.toml pythonpath

    lancedb = vi.require_lancedb()
    config = vi.load_config()
    output_dir = vi.resolve_output_dir(config)
    db = lancedb.connect(str(vi.resolve_vector_db_dir(config, output_dir)))
    if vi.LANCEDB_TABLE not in db.list_tables().tables:
        pytest.skip("no LanceDB index on disk; run `video_intel.py index` first")

    return memoized_top10(lambda query: vi.hybrid_search(output_dir, query, limit=DRIFT_TOP_K, config=config))
