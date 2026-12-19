# Catalog match evaluation (`fw ffl catalog eval-match`)

The first, free arm of the composition evaluation harness
([agentic-landscape-2026.md](agentic-landscape-2026.md), item 7). It answers one
question with numbers: when someone asks for a workflow in their own words, does
`fw_catalog_match` find the one the catalog already has?

```bash
fw ffl catalog eval-match                 # frozen snapshot, no database (the CI gate)
fw ffl catalog eval-match --show all      # every case, not only the failures
fw ffl catalog eval-match --live          # the catalog actually stored
fw ffl catalog eval-match --check         # exit 1 if any guarded metric is worse than the baseline
fw ffl catalog eval-match --write-baseline   # after an improvement, record it
fw ffl catalog eval-match --write-snapshot   # refresh the snapshot from the stored catalog
```

## What it measures

The gold set (`evals/catalog-match/cases.json`) holds natural-language requests,
each naming **every** stored workflow that would answer it. There are three kinds,
reported separately because they fail for different reasons:

| Kind | What it is | What it measures |
|------|-----------|------------------|
| `literal` | uses the workflow's own words ("bicycle routes map") | the floor |
| `paraphrase` | the same intent in other words ("where can I cycle? draw the bike network") | what "matched by intent" has to mean, since this is what people and models type |
| `negative` | nothing in the catalog answers it, often sharing a word ("train a neural network", "map of tidal currents") | false reuse |

Metrics:

- **top-1 / top-5**: an accepted workflow is the best candidate / among the first five.
- **verdict**: the right decision. `reuse` counts only when it names an accepted
  workflow, since reusing the wrong one is the costly mistake.
- **false reuse**: a `reuse` verdict pointing at a workflow that does not answer
  the request. It runs the wrong thing with confidence.

Each failure carries a label: `false_reuse`, `wrong_top` (the right workflow is
a candidate, not first), `not_found` (it is not a candidate at all),
`missed_reuse` (right workflow, verdict too weak), `over_cautious` (a negative
got `review`, which costs a person a look).

Verdicts are scored on the matcher's own judgement, before `match` downgrades a
reuse for a stale or unservable workflow. A downgrade is reported, not counted
as a matcher error: the request was understood, the fleet cannot run the answer.
A case whose workflow is no longer in the catalog is **unscorable**, reported
apart, never silently dropped (a dropped case raises every score).

The snapshot (`catalog_snapshot.json`) keeps only what the matcher reads: slug,
title, description, tags, summary, facets used, parameter names. FFL bodies and
parameter defaults are left out, because defaults can hold site values.

## First measurement (2026-12-19, 64 cases, 144 workflows)

| | cases | top-1 | top-5 | verdict | false reuse |
|--|--:|--:|--:|--:|--:|
| all | 64 | 54% | 69% | 50% | 2 |
| literal | 22 | 96% | 100% | 96% | 1 |
| paraphrase | 30 | 23% | 47% | 3% | 1 |
| negative | 12 | - | - | 83% | 0 |

So matching works when the request repeats the workflow's name, and almost never
when it does not: 1 of 30 paraphrases gets the right decision. Three causes,
all visible in the per-case output:

1. **The catalog has almost no intent text.** 140 of 144 workflows have no
   summary, description or tags, and most have an empty `facets_used`, so the
   slug is the only text the matcher sees. The four Sentinel-2 workflows that do
   carry a summary are the ones paraphrases find.
2. **Substring matching.** `low` matches inside `workflows`, so "low elevation
   trails" reuses `FindHighElevationHikingTrailsByRegion` at confidence 1.0;
   `has`/`how` count as hits.
3. **No stemming or synonyms.** `amenities` does not meet `amenity`, `bike`
   does not meet `bicycle`, `railway` does not meet `train`.

These are the baseline (`baseline.json`). The test
`tests/catalog/test_match_eval.py` fails if a change makes any guarded metric
worse, overall or for one kind of case.

## What is not here yet (the paid arms)

The full ablation authors the same requests three ways, (a) with
`fw_capabilities` plus the catalog, (b) with the facet library but no catalog,
(c) as free Python, and measures validity, success against a reference run
(`fw.compare`, not "it ran"), tokens and reviewer edits over several trials.
That spends model calls on every run, so it is run only on request, never on a
timer. This suite is the part that costs nothing and can gate every change.
