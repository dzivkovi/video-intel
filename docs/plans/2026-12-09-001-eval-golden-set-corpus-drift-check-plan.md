---
title: Golden Set Corpus-Drift Check - Plan
type: eval
date: 2026-12-09
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ce-plan-bootstrap
execution: code
---

# Golden Set Corpus-Drift Check - Plan

## Goal Capsule

- **Objective:** the instrument audit, which the docs say to run before reading any N/25, also warns when a majority of a plain top 10 comes from outside the channels or the publication period the golden set was written against.
- **Means:** stdlib share math in `tests/evals/instrument.py`, one lazy memoized live fixture in `tests/evals/conftest.py`, warning tests in `tests/evals/test_instrument.py` behind a `live_drift` marker, a machine-readable `corpus_snapshot:` header in `tests/evals/golden_dataset.yaml`, and docs.
- **Authority:** issue #220 Phase 1 only, then the requirements and decisions in this plan (R1-R14, KTD1-KTD8), then `.claude/rules/evals.md` (issue #190 entry) and the root `CLAUDE.md` Code Review Guardrails.
- **Stop conditions:** stop and report if a requirement in R1-R14 or a Scope Boundary proves impossible in the code, if any change at or below the `queries:` line of the golden file seems needed, or if an existing test would have to change to pass.
- **Execution profile:** test-first; the corpus is read-only (no scan, no index, no transcription); the only paid call is one Voyage query embedding per golden query, made only when the live drift tests run.
- **Tail ownership:** the orchestrator commits and opens the PR, which says "Refs #220", never "Closes".

---

## Product Contract

### Summary

A drift check joins the instrument audit file. For each golden query it measures what share of a plain top 10 comes from channels outside the golden set's channel set and what share was published after the golden set's snapshot date, and it emits `CorpusDriftWarning` when either share is above one half. It never fails the suite on drift.

### Problem Frame

The golden set was written against a small corpus on a fixed date. The corpus has since grown in channels and time, so a plain top 10 now mostly holds videos the golden set's expected hits were not chosen from. A low N/25 can then reflect drift as well as retrieval quality. Nothing in the suite says so today, so the finding lives only in an issue thread.

What the check does and does not say: it measures a change in the composition of results, not relevance. Six new results can coexist with every expected video being retrieved, and a newer video from an expected channel can still satisfy channel coverage. The two shares are separate, not a union: 40% outside-channel plus 40% newer, on different hits, produces no warning.

### Requirements

- R1. `instrument.py` stays stdlib-only (no network, no deepeval, no yaml import needed by the new helpers) and gains `CorpusDriftWarning(UserWarning)`, `DRIFT_TOP_K = 10` and `DRIFT_SHARE_THRESHOLD = 0.5` (a share strictly greater than the threshold warns).
- R2. A frozen `CorpusSnapshot(date, videos, channels, chunks)` and `read_corpus_snapshot(data)` that raises `ValueError` naming the defect when the mapping is missing or malformed: a bool is rejected before the int check, a non-positive count is rejected, and the date must be a `datetime.date` or an ISO `YYYY-MM-DD` string.
- R3. `golden_channel_set(queries)` derives the channel set from every expected hit; it is never hardcoded.
- R4. A frozen `DriftShares(slots, outside_channels, after_snapshot, undated)` with `outside_share` and `after_share` properties that return `None` when `slots == 0`.
- R5. `drift_shares(hits, golden_channels, snapshot_date)`: a hit counts as after the snapshot only when its `published` date is strictly later than the snapshot date; a hit whose `published` value is empty or has no parseable ISO date counts as undated, never as after.
- R6. `drift_problems(shares)` returns message strings, one per share above the threshold; every message starts with the literal `corpus drift:` so one message filter can select them; when `undated > 0` the date message says the date share is a lower bound.
- R7. A session fixture `plain_top10` in `conftest.py` returns a callable `plain_top10(query: str) -> list[dict]` with a per-query cache. It runs `vi.hybrid_search(output_dir, query, limit=DRIFT_TOP_K, config=config)` with every other argument at its default, which is what `search --vector` runs. Fixture setup skips, never fails, when `VOYAGE_API_KEY` is unset, `voyageai` is not importable, or no index is on disk; those checks run before any call, because `hybrid_search` exits the process when the key is missing. Nothing is retrieved during fixture setup.
- R8. A retrieval failure is a skip, not a red: if a call raises (`Exception` or `SystemExit`), the callable skips that test with the exception's type name and remembers the failure, so later queries skip with the same reason without calling again. Drift never fails the suite, and neither does an outage or a bad key in this warn-only check.
- R9. A session fixture `golden_drift_context` reads the golden file once and returns the golden channel set and the corpus snapshot.
- R10. A parametrized `test_golden_query_drift(gold, plain_top10, golden_drift_context)`, marked `live_drift`, emits one `CorpusDriftWarning` per problem, in the test body, and never fails on drift; an empty result is `pytest.skip` (cannot judge).
- R11. A summary test, marked `live_drift`, aggregates all golden queries through the same callable (no second embedding), always prints one aggregate line, and warns under the same strictly-greater-than-threshold rule on the aggregate shares, with the snapshot counts beside today's index counts from the existing `index_view` fixture.
- R12. A caller-level test calls the real `test_golden_query_drift` with a stub callable and a stub context under `pytest.warns` (drifted) and under warnings-as-errors (clean), so the guard is proven to fire and proven quiet. A companion test proves the free selection is free: every test function in the module that requests `plain_top10` carries the `live_drift` marker, and the walk finds at least two.
- R13. `golden_dataset.yaml` changes in its header only: a block-style `corpus_snapshot:` mapping after `snapshot_date:` and one dated CHANGE LOG entry.
- R14. Docs ship in the same diff with an accurate cost statement: the measurability audit stays free and has its own command (`-m "not live_drift"`); the drift tests send one query embedding per golden query (a fraction of a cent for all 25) and skip without `VOYAGE_API_KEY`. The `live_drift` marker is registered in `pyproject.toml`.

### Scope Boundaries

- Issue #220 Phases 2 and 3 (recalibrating the golden set, retrieval work) are out of scope.
- No change to any query, expected hit, dimension or threshold; no edit at or below the `queries:` line; the stale "Status: SEED" header line stays as it is.
- No threshold relaxing, no wider k, no larger candidate pool, and no `dedup_by_video` argument from the drift fixture.
- `test_golden_query_is_measurable`, the `index_view` fixture and all ceiling math stay untouched.

### Acceptance Examples

- AE1. A stubbed top 10 with 6 hits from a channel outside the set warns once on channel share; 5 such hits does not warn (strictly greater).
- AE2. A stubbed top 10 with 3 dated-after hits and 4 undated hits gives `after_share == 0.3`, no warning, and `undated == 4`; with 6 dated-after hits and 1 undated hit the message says "lower bound". A hit published on the snapshot date itself is not after.
- AE3. `read_corpus_snapshot` raises `ValueError` naming the field for: missing `corpus_snapshot`, a non-mapping, `videos: true`, `chunks: 0`, `channels: -1`, `date: "19 April"`.
- AE4. The header test reads `corpus_snapshot` from the real file and its date equals the top-level `snapshot_date`.
- AE5. With the stub callable raising on the first call, the first test skips with the type name and the second skips without a second call.

---

## Key Technical Decisions

- KTD1. **Warn, never fail** (the settled warn-not-fail decision for this phase). Today 19 of 25 queries exceed the threshold, so a failing check would be permanently red with no fix available except owner time, and would be trained to be ignored. Describe it as non-gating under the normal warning policy. The flip path for later is a message filter, `pytest -W "error:corpus drift"`, or one line in the test body; the implementer must run the filter once and confirm it turns the warnings into failures before the docs name it. A dotted-path category filter is not documented, because the test package has no `tests/__init__.py` and the category's module path is not importable when pytest parses `-W`.
- KTD2. **One definition of "plain top 10"** [core: one-definition]. The fixture calls `hybrid_search` exactly as `cmd_search` does for `search --vector` (`limit`, `config`, `expand` default true, dedup default true). It does not reuse `HARNESS_DEDUP_BY_VIDEO = False` from the retrieval harness, because drift is about which videos a user sees, and dedup decides how many chunks per video, never which videos (evals.md #190 item 1).
- KTD3. **Undated is its own bucket.** A missing or unparseable `published` cannot prove a hit is new, so counting it as after would inflate the share; counting it as before would hide drift. Reporting it separately and calling the share a lower bound keeps the number accurate.
- KTD4. **Lazy, memoized, checked before paying** [core: probe-before-pay]. The key, import and index checks run at fixture setup, before any Voyage call; each query is embedded at most once per session, on first use, so the per-query test and the summary test share it.
- KTD5. **Threshold 0.5, no margin.** One half is the majority line: above it, most of what the product returns comes from outside the represented channels or period. At the snapshot both shares are 0 by construction, and two read-only runs returned identical result sets, so there is no instrument noise to calibrate against. It is a composition signal, not a calibrated relevance rule; it is not derived from the recall thresholds, which use expected videos as their denominator where drift uses returned videos.
- KTD6. **The guard test must see what it guards** [core: real-caller]. R12 drives the real test function, not only the helper; before shipping, neuter the warning line and confirm exactly the caller-level drifted test fails.
- KTD7. **Same file, separate selection.** The drift tests live in `test_instrument.py` as the issue asks, behind a `live_drift` marker, so the free audit keeps an exact free command and the network-backed tests can be run alone. The bare file command runs both.
- KTD8. **Keep the summary test and the strict snapshot reader.** The summary line is what a reader quotes beside an N/25 and costs no extra embedding; the strict reader is a few lines and stops a malformed header from producing a silent wrong share.

---

## Implementation Units

- U1. **Share math and snapshot reader.** Files: `tests/evals/instrument.py`, `tests/evals/test_instrument.py`. Test first: unit tests for AE1, AE2, AE3, `golden_channel_set` over a two-query fixture (channels from every expected hit, deduplicated), `DriftShares` with `slots == 0` returning `None` shares, and an ISO datetime string such as `2026-05-01T10:00:00Z` counting as dated. Then add R1-R6. Parse dates with `datetime.date.fromisoformat` on the first 10 characters, catching `ValueError` and `TypeError`.
- U2. **Golden header.** File: `tests/evals/golden_dataset.yaml`. Add after `snapshot_date: 2026-04-19`: `corpus_snapshot:` with `date: 2026-04-19`, `videos: 488`, `channels: 7`, `chunks: 5294`, copied from the comment header. Add one CHANGE LOG entry dated the implementation day stating it is a header-only, machine-readable copy of the existing comment, not the Phase 2 recalibration, and that no query, expected hit, dimension or threshold changed. Then the header test (AE4).
- U3. **Live fixtures.** File: `tests/evals/conftest.py`. Add `golden_drift_context` (R9) and `plain_top10` (R7, R8, KTD4), with setup skips in this order: no `VOYAGE_API_KEY`, `voyageai` not importable, no LanceDB table (same check as `index_view`, which stays independent).
- U4. **Drift tests.** File: `tests/evals/test_instrument.py`. Add `test_golden_query_drift` (R10), the summary test (R11), the caller-level tests and the marker walk (R12, AE5). The stub callable is `lambda query: stub_hits`, matching the fixture's return shape. Update the module docstring, which says "no Voyage spend", to say which tests spend one embedding per query. Register the marker in `pyproject.toml`.
- U5. **Docs and guardrail.** Files: `docs/testing.md` (suite table row; short drift subsection under "Is the ruler intact?" with the cost line, the two selection commands, what the check does and does not say, and the flip path), `tests/evals/README.md`, the one "Free - no Voyage call" comment in `CLAUDE.md`'s Development block, and a new entry in `.claude/rules/evals.md` that protects: warn-not-fail, the plain top 10 definition, undated-as-lower-bound, retrieval-failure-is-a-skip, the marker walk, header-only golden edit, and the falsification test. `CLAUDE.md` has under 100 characters of headroom against its 80,000-character test cap, so that edit must be net-neutral or shorter; the cost detail goes in `docs/testing.md` and `evals.md`. The `evals.md` entry cites only the six known `[core: ...]` tags.

---

## Verification

- `ruff format` on changed files, then `ruff check .`
- `pytest tests/ --ignore=tests/evals -q` stays green (this includes the guardrail inventory and the `CLAUDE.md` size cap).
- `pytest tests/evals/test_instrument.py -m "not live_drift" -v`: the free audit; its result is unchanged from before this change.
- `pytest tests/evals/test_instrument.py -v` (live, read-only): drift tests pass with warnings shown in the summary; expect warnings on roughly three quarters of queries, matching the measured pre-fix run (19 of 25 at threshold 0.5).
- `pytest tests/evals/test_instrument.py -m live_drift -W "error:corpus drift"` turns the warnings into failures (proves the documented flip path).
- Falsification (KTD6): neuter the warn line, rerun, confirm only the caller-level drifted test fails, restore with `cp` from a saved copy, never `git checkout --`.
- Without `VOYAGE_API_KEY`, the drift tests skip and the free audit still runs.
- `git diff` on the golden file shows no line at or below `queries:`.

## Risks

- Warnings can be filtered by a user pytest config. Mitigation: the summary test also prints its aggregate line, and the docs state the flip path.
- `published` formats differ across sources. Mitigation: R5 treats anything unparseable as undated and reports it, so a format change shows up as a growing undated count rather than a wrong share.
- A skip on retrieval failure can hide a broken setup. Mitigation: the skip reason names the exception type and shows under `-rs`; the check is warn-only, so a skip loses a warning, never a gate.

## Deferred from document review

- Calibrating the threshold against judged relevance (a small sample of warning and non-warning queries judged by hand) is Phase 2 work and needs the owner.
- Dropping the undated bucket because none is observed today: kept, because it is the fail-safe that stops a format change from reading as drift or as no drift.

## Open Questions

- None blocking. Later: whether to flip the warning to a failure once Phase 2 recalibrates the golden set (owner decision, not this ticket).
