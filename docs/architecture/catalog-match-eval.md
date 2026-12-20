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

## After the matcher fix (2026-12-19)

| | cases | top-1 | top-5 | verdict | false reuse |
|--|--:|--:|--:|--:|--:|
| all | 64 | 67% | 77% | 59% | 0 |
| literal | 22 | 100% | 100% | 100% | 0 |
| paraphrase | 30 | 43% | 60% | 17% | 0 |
| negative | 12 | - | - | 92% | 0 |

Same on `--live`. What changed in `CatalogService.match`:

- **Words, not substrings.** Every field is split into words, qualified names
  and CamelCase included (`FindLowElevationTrails` → find, low, elevation,
  trail), so a slug says what it is named for and `low` no longer hits
  `workflows`.
- **A small stemmer** on both sides (`amenities`/`amenity`, `routes`/`route`)
  and a short synonym table of vocabulary facts (`bike`/`bicycle`/`cycle`,
  `rail`/`train`, `walk`/`hike`/`trail`, …), kept general on purpose.
- **Bare numbers and question filler are dropped** (`500`, `how`, `much`,
  `which`): they are in every way of asking and say nothing about which
  workflow is meant.
- **Ranked by coverage first**, then the weighted score: a workflow matching
  every request word beats one matching fewer words in more fields (it put
  `water-level-vs-extent` above the Lake Mead workflow).
- **A word found only in the prose counts 3/4.** Long summaries share
  incidental words with unrelated requests ("flat walks that stay below 500
  feet" reused a reservoir workflow on `flat`, `stay`, `feet`). At 3/4 a
  request that the summary answers in full still reaches `reuse`, so filling in
  summaries is not penalised; at 1/2 it never could.
- **Libraries are not candidates** unless `kind="library"` is asked. A
  library has no entry workflow, and its `facets_used` spans the whole package,
  so once facet names were split into words `osm-geocoder` matched almost
  every request: 6 false reuses on `--live` that the first snapshot, which held
  no libraries, could not show. The snapshot now holds them.

Two ideas measured and rejected: counting only request words some workflow
knows (so a place name does not dilute coverage) took false reuse from 2 to
**16**, since a negative's one shared word then reads as full coverage; and
capping `reuse` when nothing in the name or tags matched changed no case.

What is left is mostly cause 1: 12 paraphrases share no word with the workflow
that answers them ("driving directions" vs `RouteViaAPI`). That needs intent
text in the catalog, not a better matcher.

## After the summary backfill (2026-12-19)

`fw ffl catalog backfill-summaries --apply` filled 169 empty workflow summaries
(every stored revision, not only the 144 the cases use) from each entry
workflow's own doc comment; 3 have none (`osm.planet.PublishRegions`,
`PublishReplicationDiffs`, `RefreshContinents`). It never overwrites a
summary and never changes a body or a version. `import-package` now stores the
doc comment as the summary itself, keeping one a person wrote.

| | cases | top-1 | top-5 | verdict | false reuse |
|--|--:|--:|--:|--:|--:|
| all | 64 | 75% | 90% | 55% | 0 |
| literal | 22 | 100% | 100% | 100% | 0 |
| paraphrase | 30 | 57% | 83% | 17% | 0 |
| negative | 12 | - | - | 67% | 0 |

The right workflow is found much more often (paraphrase top-5 60% → 83%) and
nothing is reused wrongly. The verdict did not improve: most paraphrases name a
place no workflow mentions ("Zurich", "Denver"), so they rarely cover enough
words for `reuse`. And 4 negatives instead of 1 now get `review` ("count the
words in a text file" meets an OSM report on `count` and `file`), which costs
a person a look, not a wrong run. Accepted deliberately, and recorded as the
new baseline.

Measured and rejected on the way: adding each workflow's call targets to
`facets_used` (worse on every metric) and weighting request words by rarity
(negatives 100%, but paraphrase verdict 17% → 7% and one false reuse).

## Semantic similarity (2026-12-20)

`fw_catalog_match` can blend in an embedding score
(`facetwork/catalog/semantic.py`): a local model (fastembed, ONNX, no torch;
`BAAI/bge-small-en-v1.5`, about 67 MB, downloaded once) embeds each workflow's
name, summary, description and tags. Requests never leave the machine.
Optional: `pip install -e '.[semantic]'`; without it, or with
`FW_CATALOG_SEMANTIC=0`, matching is by words alone and the result's
`semantic_model` is `null`. The MCP tool uses it when it is there; each
candidate then carries `word_confidence`, `semantic` and the blended
`confidence`.

Similarity alone cannot decide reuse. Right answers to paraphrases scored
0.57-0.83 and requests nothing answers reached 0.68, so similarity is scaled
(0.5 → 0, 0.85 → 1) and blended with word coverage at weight 0.5:

| weight | para top-1 | para top-5 | para verdict | negatives | false reuse |
|--:|--:|--:|--:|--:|--:|
| 0 (words only) | 57% | 83% | 17% | 67% | 0 |
| 0.2 | 67% | 87% | 20% | 67% | 0 |
| 0.4 | 70% | 90% | 20% | 75% | 0 |
| **0.5** | **77%** | **90%** | **23%** | **75%** | **0** |
| 0.6 | 77% | 93% | 27% | 75% | 0 |
| 0.7 | 73% | 93% | 27% | 75% | 0 |
| 1.0 (similarity only) | 60% | 90% | 33% | 67% | **2** |

0.5 is the middle of the range where nothing is reused wrongly, not its best
point, because the weight and the scaling were both chosen on these 64 cases.
`eval-match --semantic` measures it against its own baseline
(`baseline.semantic.json`); the word-only baseline stays the gate that always
runs, since CI does not install the model. Same numbers on `--live`.

What is left: 16 paraphrases find the right workflow first but stay at
`review` (blended confidence 0.3-0.58), and 3 negatives get `review`. Both are
the cheap failure. Lowering the reuse threshold would be the next lever; it was
not tried, because every false reuse so far has come from a confident wrong
match, and the threshold is what stops them.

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
