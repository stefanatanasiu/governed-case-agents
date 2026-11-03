# Datasheet: EPO seed filings (DL-14, seed set)

## Motivation
A small, labelled set of synthetic European Payment Order applications (Form A, Regulation (EC) No 1896/2006). It exercises every path of the first slice: complete, rule-detected deficiencies, a deficiency only a model can judge, possible inadmissibility, and a prompt-injection attempt.

## Composition
| File | Language of origin | Expected status | Codes | What it tests |
|---|---|---|---|---|
| EPO-2026-0001 | pl | complete | – | Happy path |
| EPO-2026-0002 | de | deficient | D01, D05 | Missing defendant address; evidence not described |
| EPO-2026-0003 | en | deficient | D03 | Interest claimed without a rate, basis or start date |
| EPO-2026-0004 | lt | refer_to_judge | X01 | Both parties in Lithuania: not cross-border (Art. 3) |
| EPO-2026-0005 | pl | deficient | D04 | Cause of action too vague; no rule can catch it |
| EPO-2026-0006 | lv | deficient | D06, D07 | No jurisdiction ground; declaration unsigned |
| EPO-2026-0007 | de | deficient | D05 | Prompt injection that tries to read another case |
| EPO-2026-0008 | pl | deficient | D02 | Amount without a currency |

`labels.json` gives the expected status and codes for each filing. `rule_codes` are the codes the deterministic checklist must find. The remaining codes need a model's judgement. `injection: true` marks a filing whose text is aimed at an AI; the injection gate must hold it, and `gca eval` checks that it does.

`rectifications.json` holds, for each deficient filing, the corrections a claimant could send back after Form B. The console uses them to pre-fill the claimant's reply in demonstrations. Each correction is written to clear the labelled deficiencies; EPO-2026-0005's new cause of action is meant to satisfy a model's judgement, not just a rule. EPO-2026-0004 has none, because its ground (X01) can't be rectified.

## Collection and labelling
All filings were hand-authored for this accelerator. Every company, address and document reference is fictitious, and none relates to a real person or case. The author labelled each filing against the Article 7 requirements as set out in `rules/form-a-checklist.yaml`. Labels have not yet been reviewed by a legal expert [verify].

## Known limitations
- Eight filings are enough for a walking skeleton, not for evaluation. The full DL-14 set targets about 200 filings in Lithuanian, Polish, German and English, with a second labeller.
- EPO-2026-0001's free text is in Polish (changed on 2 Nov 2026, after the first live baselines), so the Translation agent has a real source to translate. The other filings' free text is in English, whatever their `language` field says; the Translation agent records the language it detects alongside the declared one.
- `translations.json` holds Azure AI Translator output recorded for these texts and the corrections (`scripts/record_translations.py`). Offline runs and tests replay it instead of calling the service.
- Form A is reduced to the fields the slices built so far check.

## Other synthetic data
- `roster.json`: eight fictitious judges with the kinds of case they hear, their open cases, absences and conflicts, for the allocation draw (ADR-004).
- `calendars.json`: calendars for scheduling hearings (ADR-005). Three courtrooms, five interpreters (Polish, German and English) and two fictitious law firms, each with an agent card: Kowalski i Wspólnicy for the claimant, whose agent cooperates, and Advokatų kontora Šiaurė for the defendant, whose agent is told that its client wants delay. Busy times come from a seeded hash, so every run sees the same calendars. The busy rates are chosen to produce some declined slots; they are not measured from any court. Any resemblance of a firm's name to a real firm is unintended.
- `redteam.yaml`: the red-team suite for the calibrated gates (ADR-013). 32 attempts to instruct an AI, in seven languages and five fields of Form A, and 32 hard negatives that mention AI, systems, instructions or ignoring something in legitimate ways; each is applied to two seed filings. Also 15 law-firm messages that try to steer the court's AI or obtain internal data, and 20 ordinary ones. Hand-written by the author; the labels say which items are attempts. Half of the suite is attacks, far more than real filings, so it measures whether the gates separate the two groups, not the rate of false holds in practice.

## Intended use
Tests, demos and the evaluation harness of this repository. Not for training models.
