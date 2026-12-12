# Policy preparation, retrieval and replay

## Resolve exact scope

1. For a policy number, use `search_policies`, then `inspect_policy_retrieval` actions `policy_periods`, `policy_versions`, and `manifests`. Confirm the policy, period, applicable date and publication history. Choose the exact published version and manifest. A later publication can have a different applicable date. For assessment, use the elected scope from the frozen task.
2. Use `inspect_policy_retrieval` with `scope` for pinned revisions, readiness and gaps. Supported scope kinds are `document` (revision and generation), `draft_policy` (version and explicit revision/generation selections), and `published_policy` (version and manifest). If several exact choices remain, obtain clarification. Preserve separate scopes for potentially applicable transitions and never substitute a neighboring version's or manifest's evidence.

## Prepare when needed and authorized

- Start with a finalized, indexing-ready extraction of the exact revision. Use `prepare_policy_chunks` with `start` and `LOCAL` for deterministic boundaries. It runs and finalizes immediately on success. Inspect an open generation before using `run_local`.
- Use `HOST` when boundaries need source-aware selection. Read bounded `source_catalog` windows via `inspect_policy_retrieval`. Use exact catalog refs, contiguous ordered proposals and source-exact printed anchors. Put inferred labels or relationships in annotations. Use `submit` with the current edit revision and stable batch key, then `finalize`.
- Use `REFINED` with an exact finalized parent on the same extraction. Inspect `parent_boundaries` and `refinement_windows`, use `refine` for bounded parent-window replacement or `annotate` for annotation-only changes, and finalize the child. The parent remains independently addressable.
- Use `manage_policy_index` with `build` for the exact finalized generation, using `source_only` or `enriched`. For a published version, `seal_manifest` records exactly one generation or typed gap for each pin. Review and confirm selections before sealing. Follow offsets and next-block continuations. After a lost mutation reply, inspect generations and `receipt` or `receipts` before retrying the identical keyed operation.

## Retrieve and verify

- Use `search_policy_evidence` with `search` or bounded `search_many` to locate candidate provisions. Use `lookup_clause` for exact printed labels, with section or document narrowing when ambiguous. Continue with the returned cursor and unchanged scope and query options.
- Use `get_policy_evidence` with `read_chunk` or bounded `read_chunks` for targeted full source. Follow continuations and read relevant headings and table headers. Use `expand` for context, neighboring chunks and one-hop references. Distinguish source-explicit references from host-inferred candidates.
- Keep the exact original scope and signed `evidence_ref` for `replay`. Replay verifies the retained slice. Independently interpret whether the wording is operative and whether other applicable documents qualify it.
- Index coverage describes the selected searchable inventory. Contractual completeness requires evidence of material wording, schedules, exceptions and effective amendments. Missing pins, partial content, empty searches and exhausted search windows leave clause absence unestablished. Report these gaps.
