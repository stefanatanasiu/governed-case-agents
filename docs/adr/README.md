# Architecture decision records

The full ADRs are written for the capstone engagement (the Lithuanian courts). Generic versions will be copied into this folder as each decision is confirmed. The table shows which **Confirmation** criteria from each ADR are already implemented as tests in this repository.

| ADR | Decision | Confirmation implemented in v0.1 |
|---|---|---|
| 001 | One deterministic state graph per matter; agents at the nodes; humans at the gates | Gate invariant by exhaustive search (`test_graph.py`). Resume from a checkpoint in a new runtime, with no duplicate side effect (`test_resume_after_restart_sends_the_notice_once`, `test_replaying_the_gate_after_a_crash_does_not_send_twice`). An audit event for every transition. *Open:* the 10,000-matter property test, the 30-day wait, and load |
| 002 | Container Apps, one app and identity per agent | Not yet (no deployment in v0.1) |
| 003 | Defence in depth: capability absence, ceilings, allow-lists, policy middleware, identity, isolation, detection | Truth table over every level, class and mode (`test_policy.py`). Manifests checked against ceilings. Stop button. A policy decision with its version before every tool call. Injection containment. *Open:* the identity bypass test (layer 5) |
| 004 | Commit–reveal verifiable allocation draw, anchored in Confidential Ledger | Next slice |
| 005 | Solver-generated hearing slots and bounded negotiation | Later slice |
| 006 | Translation in four tiers | Later slice |
| 007 | Template-constrained drafting with a verifier | Later slice. The Form B notice already renders from a versioned template |
| 008 | Model bake-off per task | Harness in place (`gca eval --model ...`); no live runs yet |
| 009 | EU-region sovereign hosting, with a path to Azure Local | Not yet |
| 010 | Three audit tiers | Tier 2: hash chain, tamper detection, hashes instead of contents, party-view redaction (`test_audit.py`). *Open:* tier 3 ledger anchors |
| 011 | Proposals embedded in the existing case-management UI | CLI stand-in only |
| 012 | Signed, versioned rule packs filtered by effective date | Versioned rule pack, with its version recorded on every event. *Open:* signing and effective-date filtering |
