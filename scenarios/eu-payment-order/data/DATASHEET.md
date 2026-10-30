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

`labels.json` gives the expected status and codes for each filing. `rule_codes` are the codes the deterministic checklist must find. The remaining codes need a model's judgement.

## Collection and labelling
All filings were hand-authored for this accelerator. Every company, address and document reference is fictitious, and none relates to a real person or case. The author labelled each filing against the Article 7 requirements as set out in `rules/form-a-checklist.yaml`. Labels have not yet been reviewed by a legal expert [verify].

## Known limitations
- Eight filings are enough for a walking skeleton, not for evaluation. The full DL-14 set targets about 200 filings in Lithuanian, Polish, German and English, with a second labeller.
- Free text is in English with a `language` field recording the language of origin, because the Translation slice has not been built yet.
- Form A is reduced to the fields the first slice checks.

## Intended use
Tests, demos and the evaluation harness of this repository. Not for training models.
