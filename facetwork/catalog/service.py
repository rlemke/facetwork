# Copyright 2025 Ralph Lemke
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Catalog service — the logic for storing, versioning, and running Claude
workflows. Storage-agnostic: it depends on a ``CatalogStore`` (catalog +
revisions) and a ``flow_store`` (a ``PersistenceAPI`` such as ``MongoStore`` or
``MemoryStore``) that holds the materialized ``FlowDefinition``/``WorkflowDefinition``
rows and the bootstrap task that runs them.
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from typing import Any

from .entities import (
    KIND_LIBRARY,
    KIND_WORKFLOW,
    STATUS_DRAFT,
    STATUS_PUBLISHED,
    STATUS_RETIRED,
    CatalogEntry,
    CatalogRevision,
    DependencyPin,
)
from .store import CatalogStore


class CatalogError(Exception):
    """A catalog operation could not be completed."""


class CatalogRunBlocked(CatalogError):
    """A run was refused by the review gate (revision not published)."""


@dataclass
class SaveResult:
    """Outcome of ``CatalogService.save``."""

    ok: bool
    slug: str
    version: int | None = None
    revision_id: str | None = None
    flow_id: str | None = None
    deduped: bool = False  # identical content already existed; no new version
    is_valid: bool = True
    status: str = STATUS_DRAFT
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


def _now_ms() -> int:
    return int(time.time() * 1000)


class CatalogService:
    """Store, version, discover, and run Claude-authored FFL workflows."""

    def __init__(self, catalog: CatalogStore, flow_store: Any) -> None:
        self._catalog = catalog
        self._flows = flow_store

    # =====================================================================
    # save — validate, merge pinned deps, compile, content-hash, version
    # =====================================================================

    def save(
        self,
        slug: str,
        *,
        ffl_source: str,
        kind: str = KIND_WORKFLOW,
        title: str = "",
        description: str = "",
        tags: list[str] | None = None,
        depends_on: list[dict] | None = None,
        entry_workflow: str | None = None,
        author: str = "claude",
        note: str = "",
        summary: str = "",
    ) -> SaveResult:
        """Create (or dedup to) an immutable revision of ``slug``.

        Resolves and pins the requested library dependencies, hashes the FFL +
        pins, and — if that exact content does not already exist — compiles the
        merged program, materializes a ``FlowDefinition`` + ``WorkflowDefinition``s,
        and records a new draft revision (version = previous + 1). Identical
        content returns the existing revision without bumping the version.
        """
        tags = tags or []
        try:
            direct_pins, dep_sources = self._resolve_deps(depends_on or [])
        except CatalogError as e:
            return SaveResult(ok=False, slug=slug, error=str(e))

        content_hash = self._content_hash(ffl_source, direct_pins)

        existing = self._catalog.find_revision_by_hash(slug, content_hash)
        if existing is not None:
            # Same body + same pinned deps — reuse it; refresh mutable metadata.
            self._upsert_entry(slug, kind, title, description, tags, author, existing.version)
            # The summary is descriptive (not part of the hash); let a re-save
            # with a better narrative update it without churning the version.
            if summary and existing.summary != summary:
                existing.summary = summary
                self._catalog.save_revision(existing)
            return SaveResult(
                ok=True,
                slug=slug,
                version=existing.version,
                revision_id=existing.revision_id,
                flow_id=existing.flow_id,
                deduped=True,
                is_valid=existing.is_valid,
                status=existing.status,
                warnings=existing.warnings,
            )

        # Compile the merged program (deepest deps first, then this source).
        try:
            program_dict, combined, is_valid, warnings = self._compile(dep_sources + [ffl_source])
        except Exception as e:  # parse error — cannot build an AST at all
            return SaveResult(ok=False, slug=slug, is_valid=False, error=f"parse error: {e}")

        from facetwork._pkg_discovery import _collect_workflow_names

        workflow_names = _collect_workflow_names(program_dict)
        entry_name, perr = self._resolve_entry(kind, workflow_names, entry_workflow)
        if perr:
            return SaveResult(ok=False, slug=slug, error=perr)

        prev = self._catalog.get_entry(slug)
        version = (prev.latest_version if prev else 0) + 1

        flow_id, workflow_id = self._materialize(
            slug, version, combined, program_dict, workflow_names, entry_name
        )

        wf_ast = self._find_wf(program_dict, entry_name) if entry_name else None
        from facetwork.capabilities import author_and_teams
        from facetwork.runtime.types import generate_id

        # Ownership from the entry workflow's `with Author(email=…)` /
        # `with Teams(names=[…])` mixins. The FFL-declared author wins over the
        # caller-supplied default.
        mixin_author, mixin_teams = author_and_teams(wf_ast.get("mixins")) if wf_ast else ("", [])
        effective_author = mixin_author or author

        rev = CatalogRevision(
            revision_id=generate_id(),
            slug=slug,
            version=version,
            content_hash=content_hash,
            ffl_source=ffl_source,
            flow_id=flow_id,
            entry_workflow=entry_name or "",
            workflow_id=workflow_id,
            workflow_names=workflow_names,
            param_schema=_param_schema(wf_ast) if wf_ast else [],
            returns_schema=_returns_schema(wf_ast) if wf_ast else [],
            facets_used=_collect_call_targets(program_dict),
            depends_on=direct_pins,
            status=STATUS_DRAFT,
            is_valid=is_valid,
            warnings=warnings,
            author=effective_author,
            teams=mixin_teams,
            note=note,
            summary=summary,
            created_at=_now_ms(),
        )
        self._catalog.save_revision(rev)
        self._upsert_entry(
            slug, kind, title, description, tags, effective_author, version, teams=mixin_teams
        )
        # A new revision starts with a verdict, so it reads current (or stale)
        # rather than "never checked". Best effort: a failed check must not
        # lose a save that has already been written.
        try:
            from .drift import checker_identity, next_record

            self._catalog.save_check(
                next_record(
                    None,
                    rev,
                    self.check_compile(rev),
                    now_ms=rev.created_at,
                    checker=checker_identity(),
                )
            )
        except Exception:  # noqa: BLE001
            pass

        return SaveResult(
            ok=True,
            slug=slug,
            version=version,
            revision_id=rev.revision_id,
            flow_id=flow_id,
            is_valid=is_valid,
            status=STATUS_DRAFT,
            warnings=warnings,
        )

    # =====================================================================
    # publish — the review gate
    # =====================================================================

    def publish(self, slug: str, version: int | None = None) -> CatalogRevision:
        """Mark a revision published so it may run unattended. Refuses an
        invalid revision."""
        rev = self._require_revision(slug, version)
        if rev.status == STATUS_RETIRED:
            raise CatalogError(
                f"{slug} v{rev.version} is retired ({(rev.retired or {}).get('note', '')}); "
                f"un-retire it first (fw ffl catalog retire {slug} --version {rev.version} --undo)"
            )
        if not rev.is_valid:
            raise CatalogError(
                f"{slug} v{rev.version} failed validation and cannot be published: "
                f"{'; '.join(rev.warnings) or 'invalid FFL'}"
            )
        rev.status = STATUS_PUBLISHED
        self._catalog.save_revision(rev)
        entry = self._catalog.get_entry(slug)
        if entry is not None:
            entry.published_version = max(entry.published_version or 0, rev.version)
            entry.updated_at = _now_ms()
            self._catalog.save_entry(entry)
        return rev

    # =====================================================================
    # retire / acknowledge — triage of drift, by a person
    # =====================================================================

    def retire(
        self,
        slug: str,
        version: int | None = None,
        *,
        note: str,
        by: str = "",
        now_ms: int | None = None,
    ) -> list[CatalogRevision]:
        """Withdraw revisions from reuse: excluded from match, search and
        unattended run, still readable and runnable attended. Without
        ``version``, every revision of ``slug`` not already retired.

        Only ``status`` and the ``retired`` record change; the FFL, flow and
        hash stay frozen, so old runs keep resolving and :meth:`unretire`
        restores exactly what was there. A note is required: a retirement
        nobody can explain later is indistinguishable from an accident.
        """
        if not note or not note.strip():
            raise CatalogError("retire needs a note saying why (e.g. 'superseded by v3')")
        targets = self._triage_targets(slug, version, want_retired=False)
        now = now_ms if now_ms is not None else _now_ms()
        for rev in targets:
            rev.retired = {"by": by, "at": now, "note": note.strip(), "prior_status": rev.status}
            rev.status = STATUS_RETIRED
            self._catalog.save_revision(rev)
            self._restamp_check_status(rev)
        self._refresh_published_version(slug)
        return targets

    def unretire(self, slug: str, version: int | None = None) -> list[CatalogRevision]:
        """Undo :meth:`retire`: restore each revision's status from before it
        was retired (a retired draft comes back a draft, never published)."""
        targets = self._triage_targets(slug, version, want_retired=True)
        for rev in targets:
            rev.status = (rev.retired or {}).get("prior_status") or STATUS_DRAFT
            rev.retired = None
            self._catalog.save_revision(rev)
            self._restamp_check_status(rev)
        self._refresh_published_version(slug)
        return targets

    def acknowledge(
        self,
        slug: str,
        version: int | None = None,
        *,
        note: str = "",
        by: str = "",
        undo: bool = False,
        now_ms: int | None = None,
    ) -> list[Any]:
        """Mark stale revisions as known, fix pending, so the standing check
        stops alarming about them. They still read ``stale`` everywhere, still
        match only as ``review`` and still refuse an unattended run; only the
        alarm is quietened. The acknowledgement clears itself when the revision
        compiles again, so a relapse is news. Without ``version``, every
        stale, non-retired revision of ``slug``. ``undo`` removes it.
        """
        if not undo and (not note or not note.strip()):
            raise CatalogError("ack needs a note (what is known, and what fixes it)")
        revs = self._catalog.get_revisions_for_slug(slug)
        if not revs:
            raise CatalogError(f"no such workflow: {slug}")
        if version is not None:
            revs = [r for r in revs if r.version == version]
            if not revs:
                raise CatalogError(f"no such version: {slug} v{version}")
        else:
            revs = [r for r in revs if r.status != STATUS_RETIRED]
        now = now_ms if now_ms is not None else _now_ms()
        out: list[Any] = []
        for rev in revs:
            rec = self._catalog.get_check(rev.revision_id)
            if rec is None or not rec.stale:
                if version is not None:
                    why = "has never been checked" if rec is None else "was not stale"
                    raise CatalogError(
                        f"{slug} v{rev.version} {why} at its last check; nothing to "
                        f"acknowledge (run: fw ffl catalog check {slug})"
                    )
                continue
            if undo and rec.acknowledged is None:
                continue
            rec.acknowledged = None if undo else {"by": by, "at": now, "note": note.strip()}
            self._catalog.save_check(rec)
            out.append(rec)
        if not out:
            what = "acknowledged" if undo else "stale"
            raise CatalogError(
                f"{slug}: no {what} revision found at the last check "
                f"(run: fw ffl catalog check {slug})"
            )
        return out

    def _triage_targets(
        self, slug: str, version: int | None, *, want_retired: bool
    ) -> list[CatalogRevision]:
        revs = self._catalog.get_revisions_for_slug(slug)
        if not revs:
            raise CatalogError(f"no such workflow: {slug}")
        if version is not None:
            revs = [r for r in revs if r.version == version]
            if not revs:
                raise CatalogError(f"no such version: {slug} v{version}")
            if (revs[0].status == STATUS_RETIRED) != want_retired:
                state = "already retired" if not want_retired else "not retired"
                raise CatalogError(f"{slug} v{version} is {state}")
            return revs
        out = [r for r in revs if (r.status == STATUS_RETIRED) == want_retired]
        if not out:
            raise CatalogError(
                f"{slug}: every revision is already retired"
                if not want_retired
                else f"{slug}: no revision is retired"
            )
        return out

    def _restamp_check_status(self, rev: CatalogRevision) -> None:
        """Keep the check record's copy of the review status in step, so a
        report read before the next check does not count a retired revision
        as a published one."""
        get_check = getattr(self._catalog, "get_check", None)
        rec = get_check(rev.revision_id) if get_check is not None else None
        if rec is not None and rec.status != rev.status:
            rec.status = rev.status
            self._catalog.save_check(rec)

    def _refresh_published_version(self, slug: str) -> None:
        entry = self._catalog.get_entry(slug)
        if entry is None:
            return
        pub = [
            r.version
            for r in self._catalog.get_revisions_for_slug(slug)
            if r.status == STATUS_PUBLISHED
        ]
        entry.published_version = max(pub) if pub else None
        entry.updated_at = _now_ms()
        self._catalog.save_entry(entry)

    # =====================================================================
    # search / get
    # =====================================================================

    def search(
        self,
        query: str = "",
        *,
        tags: list[str] | None = None,
        facet: str | None = None,
        kind: str | None = None,
        include_drafts: bool = True,
    ) -> list[dict]:
        """Rank catalog entries against a free-text query + filters. Returns
        lightweight summaries (slug, title, description, tags, versions, param
        schema of the resolved revision) so Claude can decide reuse vs. author."""
        q = query.lower().strip()
        want_tags = {t.lower() for t in (tags or [])}
        out: list[tuple[int, dict]] = []
        live = self.live_handlers()
        cache: dict = {}
        for entry in self._catalog.list_entries():
            if kind and entry.kind != kind:
                continue
            rev = self._resolve_revision(entry.slug, None, prefer_published=not include_drafts)
            if rev is None:
                continue
            if facet and facet not in rev.facets_used:
                continue
            if want_tags and not want_tags.issubset({t.lower() for t in entry.tags}):
                continue
            score = self._score(q, entry, rev)
            if q and score == 0:
                continue
            summary = self._summary(entry, rev)
            summary["drift"] = self._drift_summary(rev)
            if entry.kind != KIND_LIBRARY:
                summary["serve"] = self.serve_status(rev, live=live, cache=cache)
            out.append((score, summary))
        out.sort(key=lambda x: (-x[0], _rank_penalty(x[1]), x[1]["slug"]))
        return [s for _, s in out]

    def match(
        self,
        request: str,
        *,
        kind: str | None = None,
        include_drafts: bool = True,
        limit: int = 5,
        embedder: Any = None,
    ) -> dict:
        """Reuse-first matching: given a natural-language *request*, find the
        catalog workflow that already satisfies that request *family* — matched
        primarily by **intent** (the revision's authoring ``summary``), not just
        keywords.

        Returns ``{request, terms, verdict, best, candidates, count}`` where
        ``verdict`` is ``reuse`` (a strong match — fill ``best.param_schema`` and
        run via :meth:`run` instead of authoring), ``review`` (candidates exist;
        inspect before deciding), or ``author_new`` (no good match — author a new
        workflow, which then *joins* the catalog). Each candidate carries its
        ``summary`` (recorded intent), ``param_schema``, ``entry_workflow``, and a
        0–1 ``confidence`` (the share of request terms it covers). The
        workflow-level analogue of the facet capability index.
        """
        terms = _tokenize_request(request)
        ranked: list[tuple[int, dict]] = []
        live = self.live_handlers()
        cache: dict = {}
        pairs: list[tuple[CatalogEntry, CatalogRevision]] = []
        for entry in self._catalog.list_entries():
            if kind and entry.kind != kind:
                continue
            if entry.kind == KIND_LIBRARY and kind != KIND_LIBRARY:
                # A library has no entry workflow, so it can never be the
                # answer to "run this"; and its facets_used spans the whole
                # package, so it matches almost every request.
                continue
            rev = self._resolve_revision(entry.slug, None, prefer_published=not include_drafts)
            if rev is not None:
                pairs.append((entry, rev))

        # Semantic similarity (optional): finds a workflow that shares no word
        # with the request. Blended with word coverage, never used alone.
        sem: list[float] = [0.0] * len(pairs)
        if embedder is not None and terms and pairs:
            from facetwork.catalog import semantic

            sims = semantic.similarities(
                embedder,
                request,
                [
                    semantic.entry_text(e.slug, e.title, r.summary, e.description, e.tags)
                    for e, r in pairs
                ],
            )
            sem = [semantic.scaled(s) for s in sims]

        for (entry, rev), sem_score in zip(pairs, sem):
            score, hit, named = _match_score(terms, entry, rev)
            if terms and score == 0 and sem_score == 0:
                continue
            summary = self._summary(entry, rev)
            summary["summary"] = rev.summary
            # A word found only in the prose (summary, description) counts for
            # less than one in the name, tags or facets: long prose shares
            # incidental words with unrelated requests ("flat", "stay" with a
            # reservoir workflow). At 3/4 a request the summary answers in full
            # still reaches reuse.
            words = (
                (len(named) + _PROSE_ONLY_CREDIT * len(hit - named)) / len(terms) if terms else 0.0
            )
            summary["word_confidence"] = round(words, 2)
            if embedder is not None:
                summary["semantic"] = round(sem_score, 2)
                words = (1 - _SEMANTIC_WEIGHT) * words + _SEMANTIC_WEIGHT * sem_score
            summary["confidence"] = round(words, 2)
            summary["matched_terms"] = sorted(hit)
            summary["name_terms"] = sorted(named)
            summary["drift"] = self._drift_summary(rev)
            if entry.kind != KIND_LIBRARY:
                summary["serve"] = self.serve_status(rev, live=live, cache=cache)
            ranked.append((score, summary))

        # A stale revision ranks below a current one at equal score: it would
        # not run as recorded, so it is the weaker answer to the same request.
        # An unservable one ranks below a servable one for the same reason: a
        # run would sit pending with no runner to claim it.
        # Coverage first: a workflow matching every request word answers the
        # request better than one matching fewer words in more fields.
        ranked.sort(key=lambda x: (-x[1]["confidence"], -x[0], _rank_penalty(x[1]), x[1]["slug"]))
        candidates = [s for _, s in ranked]
        best = candidates[0] if candidates else None
        best_conf = best["confidence"] if best else 0.0
        verdict = _match_verdict(best_conf) if terms else "author_new"
        verdict_reason = ""
        # The matcher's own judgement of the words, before what the fleet and
        # the compiler say about the best candidate (what eval-match scores).
        intent_verdict = verdict
        if verdict == "reuse" and best is not None and best["drift"]["state"] == "stale":
            # Never "reuse" a body today's compiler rejects: the best it gets is
            # a look, with the reason in front of the reader.
            verdict = "review"
            first = (best["drift"].get("findings") or [{}])[0]
            verdict_reason = (
                f"best match {best['slug']} v{best.get('version')} no longer compiles "
                f"({first.get('rule_id', '?')} in {first.get('decl') or '?'}); "
                f"fix it as a new revision or author a new workflow"
            )
        elif (
            verdict == "reuse"
            and best is not None
            and (best.get("serve") or {}).get("state") == "fail"
        ):
            # It compiles, but no live runner serves a facet it reaches: a run
            # would wait pending, unclaimed, until one starts. Look first.
            verdict = "review"
            verdict_reason = (
                f"best match {best['slug']} v{best.get('version')} is unservable here: "
                f"{best['serve']['reason']}; start a runner that serves it, or "
                f"author a workflow over facets the fleet runs"
            )
        return {
            "request": request,
            "terms": terms,
            "semantic_model": getattr(embedder, "name", None),
            "verdict": verdict,
            "verdict_reason": verdict_reason,
            "intent_verdict": intent_verdict,
            "best": best,
            "candidates": candidates[: max(1, limit)],
            "count": len(candidates),
        }

    def list_all(self) -> list[dict]:
        """Every catalog entry as a summary, annotated for grouping:
        ``depends_on`` (dep slugs of the resolved revision), ``package`` (the
        first library dep, if any — i.e. the package a thin workflow belongs to),
        and ``member_count`` (workflows depending on this entry — non-zero for
        package libraries). Used by ``fw ffl catalog list`` and any UI."""
        entries = self._catalog.list_entries()
        resolved: list[tuple] = []
        members: dict[str, int] = {}
        for e in entries:
            rev = self._resolve_revision(e.slug, None, prefer_published=False, include_retired=True)
            deps = [p.slug for p in rev.depends_on] if rev else []
            for d in deps:
                members[d] = members.get(d, 0) + 1
            resolved.append((e, rev, deps))
        out: list[dict] = []
        for e, rev, deps in resolved:
            s = self._summary(e, rev)
            s["depends_on"] = deps
            s["package"] = deps[0] if deps else None
            s["member_count"] = members.get(e.slug, 0)
            out.append(s)
        out.sort(key=lambda s: (s["kind"] != KIND_LIBRARY, s["slug"]))
        return out

    def get(self, slug: str, version: int | None = None) -> dict | None:
        """Full detail for one entry + a specific (or latest) revision."""
        entry = self._catalog.get_entry(slug)
        if entry is None:
            return None
        rev = self._resolve_revision(slug, version, prefer_published=False, include_retired=True)
        detail = self._summary(entry, rev) if rev else {"slug": slug}
        if rev is not None:
            detail["ffl_source"] = rev.ffl_source
            detail["ffl_reconstructed"] = False
            detail["ffl_package"] = None
            # Thin package-imported entries store no inline FFL (the body lives
            # in the pinned library/flow they share). Rather than show an empty
            # pane, reconstruct the focused source for just this workflow from
            # the shared flow's compiled program — same renderer the
            # running-instance page uses.
            if not rev.ffl_source and rev.flow_id and rev.entry_workflow:
                recon = self._reconstruct_entry_ffl(rev)
                if recon:
                    detail["ffl_source"] = recon
                    detail["ffl_reconstructed"] = True
                    detail["ffl_package"] = rev.depends_on[0].slug if rev.depends_on else None
            detail["depends_on"] = [
                {"slug": p.slug, "version": p.version, "revision_id": p.revision_id}
                for p in rev.depends_on
            ]
            detail["all_versions"] = [
                {"version": r.version, "status": r.status, "is_valid": r.is_valid}
                for r in self._catalog.get_revisions_for_slug(slug)
            ]
            detail["flow_id"] = rev.flow_id
            detail["workflow_id"] = rev.workflow_id
            detail["author"] = entry.author
            detail["note"] = rev.note
            detail["summary"] = rev.summary
            detail["warnings"] = rev.warnings
            detail["drift"] = self._drift_summary(rev)
            if entry.kind != KIND_LIBRARY:
                detail["serve"] = self.serve_status(rev)
        return detail

    # =====================================================================
    # run — gated bootstrap submission
    # =====================================================================

    def run(
        self,
        slug: str,
        *,
        version: int | None = None,
        inputs: dict | None = None,
        allow_unpublished: bool = False,
        task_list: str | None = None,
        allow_stale: bool = False,
    ) -> dict:
        """Submit a bootstrap ``fw:execute`` task pinned to a revision.

        The review gate: unless ``allow_unpublished`` is set (an explicit
        opt-in for interactive testing), the resolved revision MUST be
        published — so unattended runs only ever execute reviewed workflows.
        Re-running with different ``inputs`` re-uses the identical pinned
        revision; the workflow body cannot change underneath it.
        """
        revs = self._catalog.get_revisions_for_slug(slug)
        if not revs:
            raise CatalogError(f"no such workflow: {slug}")
        if version is not None:
            rev = self._catalog.get_revision_by_version(slug, version)
            if rev is None:
                raise CatalogError(f"no such version: {slug} v{version}")
        elif allow_unpublished:
            live = [r for r in revs if r.status != STATUS_RETIRED]
            rev = (live or revs)[-1]
        else:
            published = [r for r in revs if r.status == STATUS_PUBLISHED]
            if not published:
                raise CatalogRunBlocked(
                    f"{slug} has no published revision (latest is v{revs[-1].version}, "
                    f"{revs[-1].status}); publish it or pass allow_unpublished=True "
                    f"for an attended test run."
                )
            rev = published[-1]
        # Per-version gate: a pinned draft or retired revision still requires
        # the opt-in.
        if rev.status == STATUS_RETIRED and not allow_unpublished:
            raise CatalogRunBlocked(
                f"{slug} v{rev.version} is retired "
                f"({(rev.retired or {}).get('note', 'no note')}); pass "
                f"allow_unpublished=True for an attended run."
            )
        if rev.status != STATUS_PUBLISHED and not allow_unpublished:
            raise CatalogRunBlocked(
                f"{slug} v{rev.version} is a {rev.status} revision; publish it "
                f"(or pass allow_unpublished=True for an attended test run) before running."
            )
        if not rev.is_valid:
            raise CatalogError(f"{slug} v{rev.version} is invalid and cannot run")
        entry = self._catalog.get_entry(slug)
        if entry and entry.kind == KIND_LIBRARY:
            raise CatalogError(f"{slug} is a library, not a runnable workflow")

        # Drift gate: recompile the frozen body with TODAY's compiler and refuse
        # it if a declaration its entry reaches no longer compiles. Computed
        # here rather than read from a stored check, because a run must not
        # trust a verdict older than the compiler. allow_stale is the attended
        # override, like allow_unpublished.
        if not allow_stale:
            verdict = self.check_compile(rev)
            if verdict.state == "fail":
                f = verdict.findings[0]
                where = f.decl or f"{f.source} line {f.line}"
                more = f" (+{len(verdict.findings) - 1} more)" if len(verdict.findings) > 1 else ""
                raise CatalogRunBlocked(
                    f"{slug} v{rev.version} no longer compiles with today's compiler: "
                    f"{f.rule_id} in {where}{more} — {f.message.splitlines()[0]} "
                    f"(see {f.docs_uri or 'the rule docs'}). Save a fixed revision, or "
                    f"pass allow_stale=True for an attended run."
                )

        # Handler preflight: every event facet the workflow calls must have a
        # loadable handler advertised by the fleet, else the run dead-letters
        # mid-flight (e.g. a declared-but-unimplemented facet). Refuse up front
        # with the offending facet names. Skipped when no registry is populated.
        missing = self._missing_handlers(rev)
        if missing:
            raise CatalogRunBlocked(
                f"{slug} v{rev.version} cannot run — no loadable handler advertised "
                f"for: {', '.join(missing)}. Start a runner that registers "
                f"{'these facets' if len(missing) > 1 else 'this facet'} "
                f"(or fix the handler), then retry."
            )

        import copy

        from facetwork.runtime.entities import (
            RunnerDefinition,
            RunnerState,
            TaskDefinition,
            TaskState,
            WorkflowDefinition,
        )
        from facetwork.runtime.types import generate_id

        # Same rule as `fw ffl run`: route the bootstrap by the workflow's
        # namespace, unless no live runner polls it. A workflow whose own
        # namespace holds no handlers (`examples.routes.*` composes osm
        # facets) would otherwise wait on an unpolled list forever.
        try:
            from facetwork.runtime.submit import _resolve_bootstrap_list

            resolved_list = task_list or _resolve_bootstrap_list(self._flows, rev.entry_workflow)
        except Exception:
            resolved_list = task_list or "default"

        runner_id = generate_id()
        task_id = generate_id()
        # Fresh EXECUTION workflow id per run. rev.workflow_id is the immutable
        # *definition* id (shared by every run of this revision); reusing it as
        # the execution scope let a prior run's steps/terminal state collide with
        # a new run. Mint a per-run WorkflowDefinition pointing at the same flow +
        # entry workflow — exactly what the CLI submit path does (a fresh wf_id
        # each run).
        exec_workflow_id = generate_id()
        now = _now_ms()

        definition = self._flows.get_workflow(rev.workflow_id)
        if definition is not None:
            run_workflow = copy.deepcopy(definition)
            run_workflow.uuid = exec_workflow_id
            run_workflow.facet_id = exec_workflow_id
        else:
            run_workflow = WorkflowDefinition(
                uuid=exec_workflow_id,
                name=rev.entry_workflow,
                namespace_id=f"claude:{slug}",
                facet_id=exec_workflow_id,
                flow_id=rev.flow_id,
                starting_step="",
                version=str(rev.version),
                date=now,
            )
        self._flows.save_workflow(run_workflow)

        self._flows.save_runner(
            RunnerDefinition(
                uuid=runner_id,
                workflow_id=exec_workflow_id,
                workflow=run_workflow,
                state=RunnerState.CREATED,
            )
        )
        self._flows.save_task(
            TaskDefinition(
                uuid=task_id,
                name=f"fw:execute:{rev.entry_workflow}",
                runner_id=runner_id,
                workflow_id=exec_workflow_id,
                flow_id=rev.flow_id,
                step_id="",
                state=TaskState.PENDING,
                created=now,
                updated=now,
                task_list_name=resolved_list,
                data={
                    "flow_id": rev.flow_id,
                    "workflow_id": exec_workflow_id,
                    "workflow_name": rev.entry_workflow,
                    "inputs": inputs or {},
                    "runner_id": runner_id,
                },
            )
        )
        return {
            "runner_id": runner_id,
            "task_id": task_id,
            "workflow_id": exec_workflow_id,
            "slug": slug,
            "version": rev.version,
            "workflow": rev.entry_workflow,
            "task_list": resolved_list,
        }

    # =====================================================================
    # rematerialize — rebuild a revision's runnable flow (used by restore)
    # =====================================================================

    def rematerialize(self, rev: CatalogRevision) -> CatalogRevision:
        """Recompile ``rev`` (own FFL + its pinned dep sources) and materialize
        a fresh FlowDefinition, returning a copy with new flow_id/workflow_id.

        Preserves identity (revision_id, version, content_hash, status,
        depends_on); only the runnable flow is regenerated. Used by restore to
        rebuild flows in a fresh database from the FFL alone. The pinned
        dependency revisions must already exist in the catalog store.

        A *thin* revision — no own FFL, exactly one ``library`` dependency — is
        a per-workflow handle onto a package library (see ``import_package``).
        It does NOT materialize its own flow; it reuses the library's single
        compiled flow and points at its own workflow within it. This keeps a
        restored N-workflow package at one shared flow instead of N copies of
        the (large) compiled program.
        """
        import copy

        thin = self._reuse_library_flow(rev)
        if thin is not None:
            return thin

        ordered: list[str] = []
        try:
            self._gather_sources(rev.depends_on, set(), ordered, set())
            program_dict, combined, is_valid, warnings = self._compile(ordered + [rev.ffl_source])
        except Exception as e:
            broken = copy.deepcopy(rev)
            broken.flow_id = ""
            broken.workflow_id = ""
            broken.is_valid = False
            broken.warnings = [f"recompile failed: {e}"]
            return broken

        from facetwork._pkg_discovery import _collect_workflow_names

        workflow_names = _collect_workflow_names(program_dict)
        entry_name = rev.entry_workflow or (workflow_names[0] if workflow_names else None)
        flow_id, workflow_id = self._materialize(
            rev.slug, rev.version, combined, program_dict, workflow_names, entry_name
        )
        out = copy.deepcopy(rev)
        out.flow_id = flow_id
        out.workflow_id = workflow_id
        out.is_valid = is_valid
        out.warnings = warnings
        return out

    # =====================================================================
    # drift — does a frozen revision still compile with today's compiler?
    # =====================================================================

    def program_sources(self, rev: CatalogRevision) -> list[tuple[str, str]]:
        """The labelled sources a revision compiles from: each pinned library
        (by slug, deepest first) then the revision's own FFL. Raises
        CatalogError when a pinned revision is missing."""
        texts: list[str] = []
        labels: list[str] = []
        self._gather_sources(rev.depends_on, set(), texts, set(), labels)
        from .drift import OWN_SOURCE

        out = list(zip(labels, texts))
        if rev.ffl_source.strip():
            out.append((OWN_SOURCE, rev.ffl_source))
        return out

    def check_compile(self, rev: CatalogRevision, *, cache: dict | None = None) -> Any:
        """Recompile ``rev`` with today's compiler and judge it on what its entry
        workflow reaches (a library on every declaration). Returns a
        :class:`facetwork.catalog.drift.CompileVerdict`; never mutates ``rev``.

        ``cache`` (optional, caller-owned) maps a program's sources to its
        compile, so revisions sharing a library compile it once.
        """
        from .drift import STATE_UNKNOWN, CompileVerdict, compile_program, judge_entry

        try:
            sources = self.program_sources(rev)
        except CatalogError as e:
            return CompileVerdict(STATE_UNKNOWN, reason=str(e))
        if not sources:
            return CompileVerdict(STATE_UNKNOWN, reason="revision has no FFL and no pinned library")
        key = hashlib.sha256(
            "\x00".join(f"{label}\x01{text}" for label, text in sources).encode("utf-8")
        ).hexdigest()
        check = cache.get(key) if cache is not None else None
        if check is None:
            check = compile_program(sources)
            if cache is not None:
                cache[key] = check
        entry = self._catalog.get_entry(rev.slug)
        is_library = entry is not None and entry.kind == KIND_LIBRARY
        return judge_entry(check, None if is_library else (rev.entry_workflow or None))

    def check_revisions(
        self,
        slugs: list[str] | None = None,
        *,
        record: bool = True,
        now_ms: int | None = None,
    ) -> list[Any]:
        """Re-validate every revision of ``slugs`` (default: the whole catalog)
        and return a :class:`CheckRecord` per revision, oldest version first.

        With ``record`` (the default) each record replaces the previous one in
        the store, carrying ``stale_since`` and ``acknowledged`` forward. Revisions
        are never touched. Revisions sharing a library compile it once.
        """
        from .drift import checker_identity, next_record

        now = now_ms if now_ms is not None else _now_ms()
        checker = checker_identity()
        wanted = slugs if slugs else sorted(e.slug for e in self._catalog.list_entries())
        cache: dict = {}
        out: list[Any] = []
        for slug in wanted:
            for rev in self._catalog.get_revisions_for_slug(slug):
                verdict = self.check_compile(rev, cache=cache)
                prev = self._catalog.get_check(rev.revision_id)
                rec = next_record(prev, rev, verdict, now_ms=now, checker=checker)
                if record:
                    self._catalog.save_check(rec)
                out.append(rec)
        return out

    def _missing_handlers(self, rev: CatalogRevision) -> list[str]:
        """Event facets this revision calls that have no loadable handler in the
        fleet's registry — calling them would dead-letter the run.

        Returns the qualified names of unservable event facets. Returns ``[]``
        (skips the preflight) when the flow store has no handler registry, the
        registry is empty (no runner has registered yet — can't assess), or the
        runtime dispatcher is unavailable.
        """
        if not hasattr(self._flows, "list_handler_registrations"):
            return []
        flow = self._flows.get_flow(rev.flow_id)
        if flow is None or not getattr(flow, "compiled_ast", None):
            return []
        # Only the event facets the ENTRY workflow transitively reaches — not
        # every facet in the (possibly large) pinned library, which other
        # workflows there might call.
        needed = _entry_event_facets(flow.compiled_ast, rev.entry_workflow)
        if not needed:
            return []
        try:
            from facetwork.runtime.dispatcher import RegistryDispatcher

            disp = RegistryDispatcher(self._flows)
            disp.preload()  # populate the registration cache (keep all)
        except Exception:
            return []
        if not disp.dispatchable_facets():
            return []  # empty registry — no runner up yet; don't false-positive
        # check_loadable imports each handler module + resolves its entrypoint,
        # catching a missing or unimportable handler before launch. (A broken
        # lazy import inside a dispatched handler body still surfaces at
        # dispatch — it can't be attributed to one facet in a shared module.)
        problems: list[str] = []
        for q in needed:
            reason = disp.check_loadable(q)
            if reason:
                problems.append(f"{q} ({reason})")
        return sorted(problems)

    def _reuse_library_flow(self, rev: CatalogRevision) -> CatalogRevision | None:
        """If ``rev`` is a thin per-workflow handle onto a package library
        (empty own FFL + exactly one library dep), return a copy bound to the
        library's already-materialized flow instead of building a new one;
        otherwise ``None`` (caller falls through to normal materialization).

        The library flow is rematerialized on demand if missing, so restore
        order does not matter.
        """
        import copy

        if rev.ffl_source.strip() or len(rev.depends_on) != 1:
            return None
        pin = rev.depends_on[0]
        dep_entry = self._catalog.get_entry(pin.slug)
        if dep_entry is None or dep_entry.kind != KIND_LIBRARY:
            return None
        lib_rev = self._catalog.get_revision(pin.revision_id)
        if lib_rev is None:
            return None
        if not lib_rev.flow_id or self._flows.get_flow(lib_rev.flow_id) is None:
            lib_rev = self.rematerialize(lib_rev)
            self._catalog.save_revision(lib_rev)
        wf_id = next(
            (
                w.uuid
                for w in self._flows.get_workflows_by_flow(lib_rev.flow_id)
                if w.name == rev.entry_workflow
            ),
            "",
        )
        out = copy.deepcopy(rev)
        out.flow_id = lib_rev.flow_id
        out.workflow_id = wf_id
        out.is_valid = lib_rev.is_valid and bool(wf_id)
        if not wf_id:
            out.warnings = [f"workflow {rev.entry_workflow!r} not found in library {pin.slug}"]
        return out

    # =====================================================================
    # internals
    # =====================================================================

    def _resolve_deps(self, depends_on: list[dict]) -> tuple[list[DependencyPin], list[str]]:
        """Pin each requested dependency to a concrete revision and gather the
        transitive FFL sources (deepest first, deduped by slug)."""
        direct: list[DependencyPin] = []
        for spec in depends_on:
            dep_slug = spec["slug"]
            dep_rev = self._resolve_revision(dep_slug, spec.get("version"), prefer_published=True)
            if dep_rev is None:
                raise CatalogError(f"dependency not found: {dep_slug} v{spec.get('version')}")
            direct.append(
                DependencyPin(
                    slug=dep_slug,
                    revision_id=dep_rev.revision_id,
                    version=dep_rev.version,
                    content_hash=dep_rev.content_hash,
                )
            )
        ordered: list[str] = []
        seen: set[str] = set()
        self._gather_sources(direct, seen, ordered, set())
        return direct, ordered

    def _gather_sources(
        self,
        pins: list[DependencyPin],
        seen: set[str],
        ordered: list[str],
        in_progress: set[str],
        labels: list[str] | None = None,
    ) -> None:
        """Append the FFL of every pinned library (deepest first, deduped by
        slug) to ``ordered``. When ``labels`` is given, the slug of each is
        appended to it in step, so a caller can tell the sources apart."""
        for pin in pins:
            if pin.slug in seen:
                continue
            if pin.slug in in_progress:
                raise CatalogError(f"dependency cycle through {pin.slug}")
            rev = self._catalog.get_revision(pin.revision_id)
            if rev is None:
                raise CatalogError(f"pinned dependency revision missing: {pin.revision_id}")
            in_progress.add(pin.slug)
            self._gather_sources(rev.depends_on, seen, ordered, in_progress, labels)
            in_progress.discard(pin.slug)
            seen.add(pin.slug)
            ordered.append(rev.ffl_source)
            if labels is not None:
                labels.append(pin.slug)

    @staticmethod
    def _content_hash(ffl_source: str, pins: list[DependencyPin]) -> str:
        key = (
            ffl_source.strip()
            + "\n--deps--\n"
            + "\n".join(f"{p.slug}:{p.content_hash}" for p in sorted(pins, key=lambda p: p.slug))
        )
        return "sha256:" + hashlib.sha256(key.encode("utf-8")).hexdigest()

    @staticmethod
    def _compile(sources: list[str]) -> tuple[dict, str, bool, list[str]]:
        import json

        from facetwork.ast import Program
        from facetwork.emitter import JSONEmitter
        from facetwork.parser import FFLParser
        from facetwork.validator import validate

        parser = FFLParser()
        programs = [parser.parse(s) for s in sources]
        merged = Program.merge(programs)
        result = validate(merged)
        warnings = [] if result.is_valid else [str(e) for e in result.errors]
        program_dict = json.loads(JSONEmitter(include_locations=False).emit(merged))
        return program_dict, "\n\n".join(sources), result.is_valid, warnings

    @staticmethod
    def _resolve_entry(
        kind: str, workflow_names: list[str], entry_workflow: str | None
    ) -> tuple[str | None, str | None]:
        if kind == KIND_LIBRARY:
            return (entry_workflow or None), None
        if not workflow_names:
            return None, "no workflow defined in the FFL (use kind='library' for facet-only libs)"
        if entry_workflow:
            for q in workflow_names:
                if q == entry_workflow or q.split(".")[-1] == entry_workflow:
                    return q, None
            return None, f"entry_workflow {entry_workflow!r} not found in {workflow_names}"
        if len(workflow_names) == 1:
            return workflow_names[0], None
        return None, f"multiple workflows {workflow_names}; specify entry_workflow"

    def _materialize(
        self,
        slug: str,
        version: int,
        combined_source: str,
        program_dict: dict,
        workflow_names: list[str],
        entry_name: str | None,
    ) -> tuple[str, str]:
        """Create the runnable FlowDefinition + WorkflowDefinitions (one
        immutable flow per revision). Returns (flow_id, entry workflow_id)."""
        from facetwork.runtime.entities import (
            FlowDefinition,
            FlowIdentity,
            SourceText,
            WorkflowDefinition,
        )
        from facetwork.runtime.types import generate_id

        flow_id = generate_id()
        now = _now_ms()
        self._flows.save_flow(
            FlowDefinition(
                uuid=flow_id,
                name=FlowIdentity(name=slug, path=f"claude:{slug}:v{version}", uuid=flow_id),
                compiled_sources=[SourceText(name="source.ffl", content=combined_source)],
                compiled_ast=program_dict,
            )
        )
        entry_workflow_id = ""
        for qname in workflow_names:
            wf_id = generate_id()
            if qname == entry_name:
                entry_workflow_id = wf_id
            self._flows.save_workflow(
                WorkflowDefinition(
                    uuid=wf_id,
                    name=qname,
                    namespace_id=f"claude:{slug}",
                    facet_id=wf_id,
                    flow_id=flow_id,
                    starting_step="",
                    version=str(version),
                    date=now,
                )
            )
        return flow_id, entry_workflow_id

    @staticmethod
    def _find_wf(program_dict: dict, name: str) -> dict | None:
        from facetwork.ast_utils import find_workflow

        return find_workflow(program_dict, name)

    def _reconstruct_entry_ffl(self, rev: CatalogRevision) -> str | None:
        """Focused FFL for one workflow, reconstructed from the shared flow's
        compiled program. Used when a thin package-imported revision has no
        inline ``ffl_source`` of its own. Returns None on any failure (the
        caller falls back to the empty-source message)."""
        try:
            flow = self._flows.get_flow(rev.flow_id)
            program = getattr(flow, "compiled_ast", None) if flow else None
            if not program:
                return None
            from facetwork.workflow_source import reconstruct_workflow_source

            src = reconstruct_workflow_source(program, rev.entry_workflow)
            return src or None
        except Exception:  # noqa: BLE001 — best-effort; never break the detail page
            return None

    def _resolve_revision(
        self,
        slug: str,
        version: int | None,
        *,
        prefer_published: bool,
        include_retired: bool = False,
    ) -> CatalogRevision | None:
        """The revision an unpinned reference means. Retired revisions are
        never chosen while a live one exists; with ``include_retired`` (listing
        and detail views) an all-retired entry still resolves, so it stays
        visible instead of vanishing."""
        if version is not None:
            return self._catalog.get_revision_by_version(slug, version)
        revs = self._catalog.get_revisions_for_slug(slug)
        if not revs:
            return None
        if prefer_published:
            pub = [r for r in revs if r.status == STATUS_PUBLISHED]
            if pub:
                return pub[-1]
            return None  # gate: nothing published
        live = [r for r in revs if r.status != STATUS_RETIRED]
        if live:
            return live[-1]
        return revs[-1] if include_retired else None

    def _require_revision(self, slug: str, version: int | None) -> CatalogRevision:
        rev = self._catalog.get_revision_by_version(slug, version) if version is not None else None
        if rev is None and version is None:
            revs = self._catalog.get_revisions_for_slug(slug)
            rev = revs[-1] if revs else None
        if rev is None:
            raise CatalogError(f"no such workflow/version: {slug} v{version}")
        return rev

    def _upsert_entry(
        self,
        slug: str,
        kind: str,
        title: str,
        description: str,
        tags: list[str],
        author: str,
        version: int,
        teams: list[str] | None = None,
    ) -> None:
        entry = self._catalog.get_entry(slug)
        now = _now_ms()
        if entry is None:
            entry = CatalogEntry(
                slug=slug,
                kind=kind,
                title=title,
                description=description,
                tags=tags,
                teams=teams or [],
                latest_version=version,
                author=author,
                created_at=now,
                updated_at=now,
            )
        else:
            if title:
                entry.title = title
            if description:
                entry.description = description
            if tags:
                entry.tags = tags
            if teams:
                entry.teams = teams
            entry.latest_version = max(entry.latest_version, version)
            entry.updated_at = now
        self._catalog.save_entry(entry)

    @staticmethod
    def _score(q: str, entry: CatalogEntry, rev: CatalogRevision) -> int:
        if not q:
            return 1
        score = 0
        if q in entry.slug.lower():
            score += 5
        if q in entry.title.lower():
            score += 3
        if q in entry.description.lower():
            score += 2
        for t in entry.tags:
            if q in t.lower():
                score += 2
        for f in rev.facets_used:
            if q in f.lower():
                score += 1
        return score

    def _drift_summary(self, rev: CatalogRevision) -> dict:
        """The recorded drift verdict for ``rev`` as a summary block.

        ``state`` is ``current``, ``stale`` or ``unknown``. A revision never
        checked is ``unknown``, not current: nothing has vouched for it under
        today's compiler. ``fw ffl catalog check`` records verdicts.
        """
        get_check = getattr(self._catalog, "get_check", None)
        rec = get_check(rev.revision_id) if get_check is not None else None
        if rec is None:
            return {"state": "unknown", "checked_at": None, "findings": []}
        compiled = rec.compile.get("state")
        state = "stale" if rec.stale else ("current" if compiled == "ok" else "unknown")
        return {
            "state": state,
            "checked_at": rec.checked_at,
            "stale_since": rec.stale_since,
            "acknowledged": rec.acknowledged,
            "findings": list(rec.compile.get("findings", []))[:3],
            "findings_total": len(rec.compile.get("findings", [])),
        }

    def live_handlers(self) -> tuple[set[str], int] | None:
        """The union of handlers advertised by live runners, and how many runners
        that is. A runner is live when its state is running and it pinged within
        ``SERVE_LIVE_MS``. ``None`` when the store cannot list servers or the
        query fails: no answer, never an empty fleet.
        """
        get_by_state = getattr(self._flows, "get_servers_by_state", None)
        try:
            if get_by_state is not None:
                servers = list(get_by_state("running"))
            elif hasattr(self._flows, "get_all_servers"):
                servers = [s for s in self._flows.get_all_servers() if str(s.state) == "running"]
            else:
                return None
        except Exception:  # noqa: BLE001 - an unreachable store is "cannot tell"
            return None
        now = _now_ms()
        live = [s for s in servers if now - int(s.ping_time or 0) <= SERVE_LIVE_MS]
        served: set[str] = set()
        for s in live:
            served.update(str(h) for h in (s.handlers or []))
        return served, len(live)

    def serve_status(
        self,
        rev: CatalogRevision,
        *,
        live: tuple[set[str], int] | None | bool = True,
        cache: dict | None = None,
    ) -> dict:
        """Can the fleet run every event facet this revision's entry reaches?

        Computed now from live runners and never stored, because a stored
        "unservable" is wrong as soon as a runner starts (design §4). ``state``
        is ``ok``, ``fail`` (a reached event facet has no live runner) or
        ``unknown`` (no live runners, servers cannot be listed, or the
        revision's compiled program is unavailable). A failing revision is
        *unservable here*: the fix is to start a runner, not to change it.

        When judging many revisions, pass ``live`` from live_handlers() and a
        shared ``cache`` dict, so the fleet is read and each program indexed once.
        """
        if live is True:
            live = self.live_handlers()
        out: dict = {
            "state": "unknown",
            "missing": [],
            "missing_total": 0,
            "prompt_only": [],
            "not_judged": [],
            "live_runners": None,
            "reason": "",
        }
        if not live:
            out["reason"] = "cannot list the fleet's runners"
            return out
        served, n_live = live
        out["live_runners"] = n_live
        if n_live == 0:
            out["reason"] = "no live runners"
            return out
        cache = cache if cache is not None else {}
        idx = cache.get(rev.flow_id)
        if idx is None and rev.flow_id not in cache:
            flow = self._flows.get_flow(rev.flow_id) if rev.flow_id else None
            program = getattr(flow, "compiled_ast", None) if flow is not None else None
            idx = _ProgramIndex.of(program) if program else None
            cache[rev.flow_id] = idx
        if idx is None or not rev.entry_workflow:
            out["reason"] = "no compiled program for this revision"
            return out
        _, events = _reach({}, rev.entry_workflow, index=idx)
        missing, skipped = [], []
        for q in sorted(events):
            if q in served or _handlerless(q):
                continue
            if idx.script_bodied(q):
                skipped.append(q)
                continue
            missing.append(q)
        out["missing"] = missing[:10]
        out["missing_total"] = len(missing)
        out["prompt_only"] = [q for q in missing if idx.prompt_bodied(q)][:10]
        out["not_judged"] = skipped
        out["state"] = "fail" if missing else "ok"
        if missing:
            more = f" (+{len(missing) - 1} more)" if len(missing) > 1 else ""
            out["reason"] = f"no live runner serves {missing[0]}{more}"
        return out

    def serve_revisions(self, slugs: list[str] | None = None) -> list[dict]:
        """``serve`` for the published, non-retired revision of each workflow
        entry (libraries have no entry workflow). Reads the fleet once."""
        live = self.live_handlers()
        cache: dict = {}
        wanted = set(slugs) if slugs else None
        out = []
        for entry in sorted(self._catalog.list_entries(), key=lambda e: e.slug):
            if entry.kind == KIND_LIBRARY or (wanted is not None and entry.slug not in wanted):
                continue
            if not entry.published_version:
                continue
            rev = self._catalog.get_revision_by_version(entry.slug, entry.published_version)
            if rev is None or rev.status != STATUS_PUBLISHED:
                continue
            out.append(
                {
                    "slug": entry.slug,
                    "version": rev.version,
                    "serve": self.serve_status(rev, live=live, cache=cache),
                }
            )
        return out

    @staticmethod
    def _summary(entry: CatalogEntry, rev: CatalogRevision | None) -> dict:
        s = {
            "slug": entry.slug,
            "kind": entry.kind,
            "title": entry.title,
            "description": entry.description,
            "tags": entry.tags,
            "latest_version": entry.latest_version,
            "published_version": entry.published_version,
        }
        if rev is not None:
            s.update(
                {
                    "version": rev.version,
                    "status": rev.status,
                    "retired": rev.retired,
                    "is_valid": rev.is_valid,
                    "entry_workflow": rev.entry_workflow,
                    "param_schema": rev.param_schema,
                    "facets_used": rev.facets_used,
                }
            )
        return s


# ---------------------------------------------------------------------------
# Reuse-first matching helpers
# ---------------------------------------------------------------------------

# Generic request words that carry no domain signal (so they don't inflate a
# match). Domain verbs like "route"/"map"-as-noun stay — only true filler drops.
_MATCH_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "of",
        "in",
        "on",
        "for",
        "to",
        "and",
        "or",
        "with",
        "by",
        "me",
        "my",
        "is",
        "are",
        "that",
        "this",
        "show",
        "give",
        "get",
        "all",
        "any",
        "please",
        "want",
        "need",
        "from",
        "at",
        "as",
        "it",
        "its",
        # question and quantity filler: present in every way of asking, so
        # never a sign of WHICH workflow is meant
        "how",
        "much",
        "many",
        "does",
        "what",
        "which",
        "where",
        "when",
        "who",
        "can",
        "there",
        "have",
        "has",
        "each",
        "every",
        "more",
        "than",
        "into",
        "over",
        "their",
        "them",
        "about",
        "across",
    }
)

# Field weights for intent matching — the authoring summary (recorded intent)
# dominates, then title/tags, then description/slug, then the facets used.
_MATCH_WEIGHTS = (
    ("summary", 6),
    ("title", 5),
    ("tags", 4),
    ("description", 3),
    ("slug", 3),
    ("facets", 2),
)


def _tokenize_request(text: str) -> list[str]:
    """Lowercase, split on non-alphanumerics, drop short/filler words and bare
    numbers (a number is a parameter value, never a sign of intent); de-duped."""
    seen: list[str] = []
    for tok in re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).split():
        if len(tok) > 2 and not tok.isdigit() and tok not in _MATCH_STOPWORDS and tok not in seen:
            seen.append(tok)
    return seen


def _stem(word: str) -> str:
    """A deliberately small suffix stripper, applied to BOTH sides of a match so
    that ``amenities``/``amenity`` and ``routes``/``route`` meet. It need not
    produce real words, only the same stem for the same word's forms."""
    w = word
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith(("sses", "shes", "ches", "xes", "zes")):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        w = w[:-1]
    if len(w) > 5 and w.endswith("ing"):
        w = w[:-3]
    elif len(w) > 4 and w.endswith("ed"):
        w = w[:-2]
    return w


_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _field_words(text: str) -> set[str]:
    """The stemmed WORDS of a field. Qualified names and CamelCase identifiers
    are split into their words (``FindLowElevationTrails`` -> find, low,
    elevation, trail), so a slug says what it is named for; matching is then
    word against word, never substring (``low`` inside ``workflows`` hit
    every workflow in the catalog)."""
    spaced = _CAMEL_RE.sub(" ", text or "")
    return {_stem(t) for t in re.sub(r"[^a-z0-9]+", " ", spaced.lower()).split() if len(t) > 1}


# Words that name the same thing in requests and in workflow names. Small and
# general on purpose: each group is a fact about the vocabulary (OSM and the
# domains' own naming), not a fit to one test request. Stemmed on use.
_MATCH_SYNONYMS: tuple[frozenset[str], ...] = tuple(
    frozenset(_stem(w) for w in group)
    for group in (
        {"bike", "bicycle", "cycle", "cycling", "cycleway"},
        {"rail", "railway", "train"},
        {"hike", "hiking", "walk", "walking", "footpath", "trail"},
        {"town", "city"},
        {"road", "street", "highway"},
        {"drive", "driving", "car"},
        {"park", "green", "playground"},
        {"geocode", "address", "coordinate"},
        {"shop", "store", "supermarket"},
        {"school", "schools"},
        {"hospital", "healthcare", "clinic", "pharmacy"},
    )
)


def _expand(term: str) -> frozenset[str]:
    """A request term's stem plus every stem it is a synonym of."""
    s = _stem(term)
    out = {s}
    for group in _MATCH_SYNONYMS:
        if s in group:
            out |= group
    return frozenset(out)


def _match_fields(entry: CatalogEntry, rev: CatalogRevision) -> dict[str, set[str]]:
    return {
        "summary": _field_words(rev.summary or ""),
        "title": _field_words(entry.title or ""),
        "tags": _field_words(" ".join(entry.tags or [])),
        "description": _field_words(entry.description or ""),
        "slug": _field_words(entry.slug or ""),
        "facets": _field_words(" ".join(rev.facets_used or [])),
    }


#: Fields that NAME a workflow, as opposed to describing it in prose.
_NAMING_FIELDS = frozenset({"title", "tags", "slug", "facets"})

#: Weight of semantic similarity in a candidate's confidence when an embedder
#: is given; the rest is word coverage (see ``CatalogService.match``).
_SEMANTIC_WEIGHT = 0.5

#: Share of a full hit for a request word found only in the summary or
#: description (see ``CatalogService.match``).
_PROSE_ONLY_CREDIT = 0.75


def _match_score(
    terms: list[str], entry: CatalogEntry, rev: CatalogRevision
) -> tuple[int, set[str], set[str]]:
    """Weighted intent score, the request terms that hit any field, and those
    that hit a field naming the workflow. A term hits a field when its stem,
    or a synonym's, is one of the field's words."""
    fields = _match_fields(entry, rev)
    score = 0
    hit: set[str] = set()
    named: set[str] = set()
    for term in terms:
        forms = _expand(term)
        for field_name, weight in _MATCH_WEIGHTS:
            if forms & fields[field_name]:
                score += weight
                hit.add(term)
                if field_name in _NAMING_FIELDS:
                    named.add(term)
    return score, hit, named


def _rank_penalty(summary: dict) -> int:
    """Tie-break at equal score: current and servable first, then unservable,
    then stale (a stale body would not run as recorded even with a runner)."""
    if summary["drift"]["state"] == "stale":
        return 2
    if (summary.get("serve") or {}).get("state") == "fail":
        return 1
    return 0


def _match_verdict(best_confidence: float) -> str:
    """Map the best candidate's term coverage to a reuse recommendation."""
    if best_confidence >= 0.6:
        return "reuse"
    if best_confidence >= 0.3:
        return "review"
    return "author_new"


# ---------------------------------------------------------------------------
# AST extraction helpers
# ---------------------------------------------------------------------------


def doc_summary(wf_ast: dict | None) -> str:
    """The workflow's own doc comment, as a summary of what it is for. The
    intent text a package import has to hand: without it the matcher sees only
    the slug (measured 2026-12-19: 140 of 144 stored workflows had no summary,
    137 of them a doc comment)."""
    doc = (wf_ast or {}).get("doc") or {}
    return " ".join(str(doc.get("description") or "").split())


def _param_schema(wf_ast: dict) -> list[dict]:
    out = []
    for p in wf_ast.get("params", []) or []:
        d = p.get("default")
        if isinstance(d, dict) and "value" in d:
            d = d["value"]
        out.append({"name": p.get("name"), "type": p.get("type", "Any"), "default": d})
    return out


def _returns_schema(wf_ast: dict) -> list[dict]:
    out = []
    rets = wf_ast.get("returns") or wf_ast.get("return") or []
    if isinstance(rets, dict):
        rets = rets.get("fields", []) or rets.get("params", [])
    for r in rets or []:
        if isinstance(r, dict):
            out.append({"name": r.get("name"), "type": r.get("type", "Any")})
    return out


_DECL_KIND = {"EventFacetDecl": "event", "FacetDecl": "facet", "WorkflowDecl": "workflow"}

#: A runner counts toward ``serve`` when it pinged within this window, the
#: freshness rule `fw fleet status` and the catalog design (§3) use.
SERVE_LIVE_MS = 180_000

_HANDLERLESS_NS: tuple[str, ...] | None = None


def _handlerless_namespaces() -> tuple[str, ...]:
    """Namespaces of the built-in FFL that has NO handler on purpose
    (``fw.human.Approve`` waits for a person, never a runner). Read from the
    handler package's own declaration, so a new handler-less file is covered
    without a second list here."""
    global _HANDLERLESS_NS
    if _HANDLERLESS_NS is None:
        found: list[str] = []
        try:
            from facetwork.handlers import _HANDLERLESS_FFL, _ffl_path

            for name in _HANDLERLESS_FFL:
                try:
                    with open(_ffl_path(name), encoding="utf-8") as fh:
                        found += re.findall(r"^\s*namespace\s+([\w.]+)", fh.read(), re.M)
                except OSError:
                    continue
        except Exception:  # noqa: BLE001 - fall back to the one known today
            pass
        _HANDLERLESS_NS = tuple(found) or ("fw.human",)
    return _HANDLERLESS_NS


def _handlerless(qname: str) -> bool:
    return any(qname == ns or qname.startswith(ns + ".") for ns in _handlerless_namespaces())


def _build_call_graph(
    node: dict, prefix: str, graph: dict, kind: dict, decls: dict | None = None
) -> None:
    """Populate ``graph`` (qualified facet/workflow name -> call targets in its
    body) and ``kind`` (qualified name -> 'event' | 'facet' | 'workflow') from a
    compiled program dict. Handles nested and flat emitter shapes. When given,
    ``decls`` maps each qualified name to its declaration dict."""

    def _name(d: dict) -> str | None:
        return d.get("name") or (d.get("sig") or {}).get("name")

    for key, k in (("event_facets", "event"), ("facets", "facet"), ("workflows", "workflow")):
        for d in node.get(key, []):
            n = _name(d)
            if n:
                q = f"{prefix}{n}" if prefix else n
                graph[q] = _collect_call_targets(d)
                kind[q] = k
                if decls is not None:
                    decls[q] = d
    for decl in node.get("declarations", []):
        t = decl.get("type")
        if t in _DECL_KIND:
            n = _name(decl)
            if n:
                q = f"{prefix}{n}" if prefix else n
                graph[q] = _collect_call_targets(decl)
                kind[q] = _DECL_KIND[t]
                if decls is not None:
                    decls[q] = decl
        elif t == "Namespace":
            _build_call_graph(decl, f"{prefix}{decl['name']}.", graph, kind, decls)
    for ns in node.get("namespaces", []):
        _build_call_graph(ns, f"{prefix}{ns['name']}.", graph, kind, decls)


@dataclass
class _ProgramIndex:
    """One compiled program's call graph, built once and shared by every entry
    workflow read from it (a package library serves ~140 thin entries)."""

    graph: dict[str, list[str]]
    kind: dict[str, str]
    decls: dict[str, dict]

    @classmethod
    def of(cls, program: dict) -> _ProgramIndex:
        graph: dict[str, list[str]] = {}
        kind: dict[str, str] = {}
        decls: dict[str, dict] = {}
        _build_call_graph(program, "", graph, kind, decls)
        return cls(graph, kind, decls)

    def script_bodied(self, qname: str) -> bool:
        """An event facet whose body is a ``script {}`` block. Its task is
        claimed by ENVIRONMENT, not by a handler name (see
        persistence.claim_script_task), so the serve dimension cannot judge it."""
        return _contains_block(self.decls.get(qname), "ScriptBlock")

    def prompt_bodied(self, qname: str) -> bool:
        return _contains_block(self.decls.get(qname), "PromptBlock")


def _contains_block(node: Any, block_type: str) -> bool:
    if isinstance(node, dict):
        if node.get("type") == block_type:
            return True
        return any(_contains_block(v, block_type) for v in node.values())
    if isinstance(node, list):
        return any(_contains_block(v, block_type) for v in node)
    return False


def _reach(
    program: dict,
    entry: str,
    *,
    conservative: bool = False,
    index: _ProgramIndex | None = None,
) -> tuple[set[str], set[str]]:
    """Walk calls from ``entry`` over a compiled program dict.

    Returns ``(reached, events)``: every facet/workflow declaration visited
    (including ``entry`` and the event facets it reaches) and the subset that
    are event facets. Event facets are leaves: their bodies are not followed,
    since a run dispatches them to a handler.

    A call target is resolved by exact qualified name, else by short name,
    preferring a declaration in the caller's own namespace. When a short name
    is still ambiguous, ``conservative=False`` takes the last declaration seen
    (the handler preflight's long-standing behaviour; the registry resolves
    short names too), and ``conservative=True`` follows EVERY candidate. The
    drift check uses the latter: reaching too much can only report a revision
    stale that is not, while reaching too little would hide one that is.
    """
    idx = index or _ProgramIndex.of(program)
    graph, kind = idx.graph, idx.kind
    by_short: dict[str, list[str]] = {}
    for qn in graph:
        by_short.setdefault(qn.rsplit(".", 1)[-1], []).append(qn)

    def resolve(target: str, caller: str | None) -> list[str]:
        if target in graph:
            return [target]
        cands = by_short.get(target.rsplit(".", 1)[-1], [])
        if len(cands) <= 1:
            return cands
        if caller and "." in caller:
            ns = caller.rsplit(".", 1)[0]
            local = [c for c in cands if c.rsplit(".", 1)[0] == ns]
            if len(local) == 1:
                return local
        return list(cands) if conservative else [cands[-1]]

    starts = resolve(entry, None)
    reached: set[str] = set()
    events: set[str] = set()
    queue = list(starts)
    while queue:
        cur = queue.pop()
        if cur in reached:
            continue
        reached.add(cur)
        if kind.get(cur) == "event" and cur not in starts:
            events.add(cur)
            continue
        for target in graph.get(cur, []):
            for q in resolve(target, cur):
                if q not in reached:
                    queue.append(q)
    return reached, events


def _entry_event_facets(program: dict, entry: str) -> set[str]:
    """Qualified names of event facets transitively reachable from the entry
    workflow's body — the handlers a run of ``entry`` will actually need."""
    return _reach(program, entry)[1]


def _collect_call_targets(node: Any, acc: set[str] | None = None) -> list[str]:
    """Best-effort set of facet/workflow names this program calls (for
    discovery + a 'facets this needs' hint)."""
    if acc is None:
        acc = set()
    if isinstance(node, dict):
        if node.get("type") == "CallExpr" and isinstance(node.get("target"), str):
            acc.add(node["target"])
        for v in node.values():
            _collect_call_targets(v, acc)
    elif isinstance(node, list):
        for v in node:
            _collect_call_targets(v, acc)
    return sorted(acc)
