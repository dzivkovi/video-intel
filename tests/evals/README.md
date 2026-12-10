# Retrieval Eval Harness

Grounded-golden-dataset evaluation of `video_intel search --vector` (hybrid
BM25 + vector + RRF). Run as pytest.

For the full explainer — why DeepEval, what the 25-query dataset covers,
how to interpret the 1/25 baseline, and how to add queries — see
[`docs/testing.md`](../../docs/testing.md). For the staged KB-layer
strategy this eval gates, see
[ADR-0017](../../docs/adr/ADR-0017-kb-layer-strategy.md).

## Quick Start

```bash
# one-time
pip install deepeval
export VOYAGE_API_KEY=...
export GEMINI_API_KEY=...          # reserved for future G-Eval metrics
python scripts/video_intel.py index   # if LanceDB index doesn't exist

# full eval, ~1 min and a few cents of Voyage tokens.
# Name the module, not the directory - the measurability audit's deliberate
# failures would otherwise share the summary line and the N/25 stops being
# derivable from it.
pytest tests/evals/test_search_quality.py -v -s

# smoke (Q01 only, ~3s, for iterating on the harness)
VIDEO_INTEL_EVAL_SMOKE=1 pytest tests/evals/ -v -s
```

The `-s` flag matters — the harness prints per-metric diagnostics that
pytest otherwise hides.

## Privacy: DeepEval telemetry is opted out

`tests/evals/__init__.py` sets `DEEPEVAL_TELEMETRY_OPT_OUT=YES` before
any submodule triggers the `deepeval` import. Without that, DeepEval's
telemetry layer would ship each `metric.measure()` call's metric name
plus the developer's public IP and an anonymous unique ID to PostHog
and a Sentry heartbeat — on the order of 100 outbound events per
`pytest tests/evals/` run. The opt-out is load-bearing; do not remove
it. `.gitignore` also excludes the `.deepeval*` caches that DeepEval
writes to the repo root.

## Files

| File | Role |
| ---- | ---- |
| `golden_dataset.yaml` | 25 grounded queries, 90 timestamped expected hits across 7 channels. **Frozen contract** — edits require ADR-grade justification per ADR-0017. |
| `metrics.py` | Four DeepEval `BaseMetric` subclasses: `RecallAtKMetric`, `MRRMetric` (non-gating), `ChannelCoverageMetric`, `TimestampPrecisionMetric`. All deterministic, no LLM judge. |
| `_helpers.py` | `build_test_case()` — converts a gold entry + hybrid_search hits into a DeepEval `LLMTestCase`. Kept separate from `conftest.py` because pytest can't import conftest cross-package. |
| `conftest.py` | Session fixtures: the golden YAML, the read-only `index_view` projection, and for the drift check the golden channel set plus snapshot (`golden_drift_context`) and a lazy, cached plain top 10 (`plain_top10`). |
| `test_search_quality.py` | Parametrized pytest harness; one test per query. Gating metrics fail the test; `MRR` is informational. Runs `hybrid_search(dedup_by_video=False)` so multi-window expectations are reachable — same videos, all their windows. |
| `instrument.py` | Ceiling math for the measurability audit (what each gating metric can achieve at best, ignoring retrieval quality) and the corpus drift share math. Pure functions, no deepeval and no network. |
| `test_instrument.py` | One test per query: fails when a gating threshold is mechanically unreachable. A failure here means the RULER is broken, not the retriever. The `live_drift` tests in the same file warn (never fail) when a plain top 10 is mostly from outside the golden set's channels or period. |

## Baseline

As of 2026-09-01 (post-#190, 2,360 videos / 80,297 chunks): **1 of 25 queries
passes** (Q11). The same corpus scored 0/25 immediately before, with the
instrument defect below still in place. Primary failure mode is now recall —
19 of 25 queries retrieve none of their expected videos, and every one of the
22 distinct golden videos is in the index, so this is genuine retrieval failure
rather than corpus coverage.

**Do not compare this number to the 2026-04-19 1/25.** Different corpus,
different passing query, and a different instrument. See
[`docs/testing.md`](../../docs/testing.md) → "Is the ruler intact?".

## Run the measurability audit first

```bash
# free: no Voyage call
pytest tests/evals/test_instrument.py -m "not live_drift" -v

# corpus drift check: one Voyage query embedding per golden query
# (a fraction of a cent for all 25); skips without VOYAGE_API_KEY
pytest tests/evals/test_instrument.py -m live_drift -v -s
```

The bare `pytest tests/evals/test_instrument.py -v` runs both, so it sends the 25 query embeddings when `VOYAGE_API_KEY` is set.

`test_instrument.py` asks whether each golden query's gating thresholds are
reachable **at all** given the harness configuration and the index on disk. A
failure there is a broken ruler mark, not a retrieval result, and any N/25 read
without checking it can silently contain instrument defects — which is exactly
what happened between 2026-04-19 and 2026-09-01 (issue #190).

The drift tests warn when more than half of a plain top 10 (the same call `search --vector` makes) comes from channels outside the golden set's channel set, or was published after its snapshot date. That is a change in the composition of results, not a relevance verdict. They never fail on drift; `-W "error:corpus drift"` turns the warnings into failures. See [`docs/testing.md`](../../docs/testing.md) for what the check does and does not say.
