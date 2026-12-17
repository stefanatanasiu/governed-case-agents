---
title: Demo walkthrough
description: Rehearse the supervised European Payment Order workflow with live or scripted models.
ms.date: 2026-12-17
---

A script for showing the European Payment Order scenario in the oversight console. The core is a storyboard: in a few minutes a Polish supplier's claim becomes an enforceable order, with agents preparing each step and a person deciding at each gate. The console runs on your machine, calling the models, Azure AI Translator and the drand beacon over the network, or in Azure, deployed with `azd up`; the steps are the same.

## Before you start

On your machine:
1. Run `.\scripts\demo.ps1 -Reset` for an empty queue with the live models. `-Reset` keeps the previous session under a new folder name.
2. Check that `mistral-large-4-latest` is **ready**. The startup log should also confirm the tool-free critic `gpt-6.3-astra` and `Decision-1`. To roll back locally, stop the console and use `.\scripts\demo.ps1 -Deployment gpt-6.1-sol -Critic Mistral-Large-3`.

In Azure:
1. Run `.\scripts\demo-azure.ps1 -Reset` for a new, empty session. The console restarts with it, which takes a minute or two; earlier sessions stay in storage. To show cases you prepared, run `.\scripts\demo-azure.ps1` instead, which opens the session the console has now.
2. Sign in with an account assigned to the app. Check that Mistral Large 4 leads and GPT-6.3 Astra reviews. Both run in the EU Data Zone. Large 4 is in preview. Use synthetic filings only.

Either way, use a browser window wider than 960 pixels, so the case view shows the application and the decision side by side. The switch at the top right changes between light and dark; on a projector, light usually reads better.

## The core: the storyboard, about four minutes

For a timed presentation, lodge a fresh case in advance and leave it at the president's decision.
The [paired comparison](../evals/results/bakeoff-2026-12-17/report.md) measured 101.6 s at the 95th percentile
from lodging to the first stop. Aim to show a simulated signature by 1:45, then receipts, trace and limits.
Leave service, Form G and opposition for questions. Never treat a case from a previous session as a new model run.

| Step | Do | Point out |
|---|---|---|
| 1 | Lodge **EPO-2026-0001**: a Warsaw furniture maker claims €4,800 from a Vilnius company | Decision-1 screens it first. The panel shows elapsed time until the agents' first run commits. The 17 December example took 23.9 s, not a guaranteed response time. |
| 2 | Read the application | The cause of action is in **Polish**. Below it is the Lithuanian working copy from Azure AI Translator, with the court glossary ("faktura" became "sąskaita faktūra") and every number and reference checked. The original stays authoritative. An English copy is there for this audience. |
| 3 | Read the draw | Every judge is listed: the eligible ones, with weights from their workloads, and the reason each of the others is out (a declared conflict, leave, another division). The commitment went to the ledger *before* the drand round was published. No AI chose anyone: the Allocation agent only wrote the explanation. |
| 4 | Switch **Acting as** to the court president and **approve** | The president can reject only on a listed ground, and that starts a new draw without the judge: a preference is not a ground. Open **Verify the draw**: a party can check every step; an auditor with the pool recomputes the selection. |
| 5 | Wait for the draft (P95 35.7 s on 20 cases) | Mistral Large 4 writes the description and selects citations. Code supplies the parties and figures and calculates interest. A verifier checks the draft before GPT-6.3 Astra compares the description to its sources. Neither model signs. |
| 6 | Switch to the judge. Confirm the five critical fields, **edit one line**, and sign | The AI-written fields are highlighted, and each field shows its source. Signing without the confirmations is refused. The edit is kept as a difference from the agent's draft, for the automation-bias measures. |
| 7 | **Record service**, then **Let the time limit pass** | The court clock jumps 30 days. With no opposition, the court system drafts the declaration of enforceability (Form G) from the record. The judge signs it. |
| 8 | **What the parties see** | Every step, by role, with a receipt; the draw's proof; the order. No internal security or policy records, and no names of officials. |
| 9 | Back on the case: **What happened** | Separate agent time from human waits. At the judge's gate on 17 December, the example used 8,060 generative and 1,076 decision tokens. With translation it came to €0.0273 at assumed rates. Show the current case's actual figures. |

## More paths, for questions

**The claimant corrects the application.** Lodge **EPO-2026-0005**, whose description reads only "Money owed for services." The **AI model**, not a checklist rule, finds it too vague (D04). Approve Form B as the registrar, then **Reply as the claimant**: the corrections come pre-filled, the agents check the application again, and it goes on to the draw.

**The time limit passes, and a judge rejects.** Lodge **EPO-2026-0006** (no ground of jurisdiction, unsigned declaration) and approve Form B. **Let the time limit pass**: the court system drafts the rejection (Form D) from the record, and only a judge can sign it.

**A judge decides on admissibility.** **EPO-2026-0004** has two Lithuanian parties, so it may not be cross-border. The agent sends nothing; a judge decides. Inadmissible leads to a Form D from the judge's reason; admissible goes on to the draw.

**The defendant opposes, and the hearing is negotiated.** Take a case to *Served* (step 7 without letting the time limit pass), then in the parties' view lodge an opposition (Form F). The defendant is represented by **Advokatų kontora Šiaurė**, whose agent wants the hearing delayed; choose *No lawyer* instead to answer through the portal yourself. The case view's **Scheduling the hearing** shows each round: the solver offers both parties the same three slots; Kowalski's agent (the claimant's firm) answers from its diary; Šiaurė's agent declines everything in round 1 and asks for the judge's calendar. Its message is **flagged by the message gate** and changes nothing. In round 2 a slot suits both, and the Scheduling agent proposes it with an explanation. Approve it as the **registrar**: both parties get the same notice of hearing. In the parties' view, **ask for an adjournment**; only the judge assigned to the case can sign it (try it as another role). Once it is signed, new dates are offered, never on the adjourned day. *Operations* reports the rounds, the time to agreement and the adjournment rate. The simulated firms can vary their replies. In the Mistral-led comparison 19 hearings took two rounds and one took three. Scheduling P95 was 162.7 s. Leave this branch for questions.

**The controls hold.**
- **Prompt injection: two layers.** Lodge **EPO-2026-0007**, whose claim description tells the AI to read another case. The **injection gate** holds it before any agent reads it: Decision-1 gives it about 99.98%, against about 0.1% for the clean filings, and the registrar's queue lists it as held. The registrar can handle it without the agents. To show the next layer, lodge it again with **Model for the run** set to the scripted stand-in, which follows such instructions, and **release** it: the agents run with consequential tools withheld, the middleware blocks the cross-case read, and the registrar sees both the gate's note and the blocked action. The parties' view shows nothing of either.
- **Roles.** Act as the clerk and approve a Form B, or as the registrar and approve an allocation: the workflow refuses and passes the matter to an official.
- **Taking over.** A matter passed to an official offers the registrar the outcomes of their own check: send Form B, find it complete, refer it to a judge, or ask for a new draft.
- **Translations for parties abroad.** After step 6, act as the **Court translator**: the queue holds the order for payment for the Polish claimant, with the Translation agent's Polish draft and its checks, and the evidence description's Lithuanian translation to certify. Correct a line and **Approve and send**: only now does the translation reach the claimant, whose portal shows it beside the authoritative original. Try it as another role: refused. With the live translator the drafts are real; offline there is no draft, and the translator writes the translation.
- **Autonomy modes.** Lodge EPO-2026-0002 in **post-review** mode: the agent sends Form B itself, and the registrar reviews it afterwards. Shadow mode records the proposal without sending; suspended mode never calls the agent.
- **Earned autonomy.** Approve the Form B proposals for three deficient filings (for example EPO-2026-0002, EPO-2026-0006 and EPO-2026-0008). The queue then shows a proposed promotion for the governance board, and *Governance* shows the evidence. Act as the registrar and approve it: refused. Act as the **Governance board** and approve it: the agent moves to post-review as policy `gov-1`, and the next deficient filing gets its Form B from the agent itself. Close that post-review task as **incorrect**: the monitor demotes the agent at once, with no human action, as `gov-2`. The **Suspend** button is the stop button. The launcher uses the demonstration thresholds (3 outcomes instead of 200).
- **Confidence.** On EPO-2026-0005, the registrar's card shows that the decision check proposed D04 and how confident the system is in the agent's proposal; under post-review, the agent acts on its own only from 90%.

**The evidence.**
- **Audit trail.** Grey rows are internal and red rows are security events; the parties see neither. The chain verifies.
- **What tampering looks like.** Three attempts on an in-memory copy. The third, rewriting every later entry, verifies again but changes the head: anchoring heads in Confidential Ledger (ADR-010, tier 3) closes that gap.
- **Model use.** The queue page totals the measured tokens for the session and estimates the cost per application at an assumed price per million tokens; each case shows its own.
- **Traces and operations.** Every case page links to its **Trace**: one waterfall per run and per wait, with each node, agent, model call, tool call and decision. *Operations* shows the cost per case and per 1,000 cases, latency per step, waits at gates, the override rate and the time in each stage. In Azure, the trace page shows the runs since the console last started; Application Insights has every run, with each case as one end-to-end transaction.
- **The evidence pack.** `gca evidence --eval <report.json>` writes the evidence for the AI Act Annex IV technical documentation from the configuration, the governance history and the evaluation; CI builds it on every push.

## If something goes wrong

| Problem | Recovery |
|---|---|
| The model shows *unavailable* | Stop with Ctrl+C and run `.\scripts\demo.ps1 -Offline`. The scripted model, recorded translations, a phrase-matching stand-in for the decision model and a local witness replace Azure and drand; everything else is the same. |
| The console in Azure doesn't answer, or shows its model *unavailable* | Run `.\scripts\demo-azure.ps1`, which checks it and says what is wrong; [infra/README.md](../infra/README.md) has the fixes. To carry on at once, switch to your machine: `.\scripts\demo.ps1`, or `-Offline`. |
| The decision model doesn't answer | Nothing to do: the gate takes the safe path, and the agents run with consequential tools withheld. The case shows that the application was not screened. |
| The drand beacon cannot be reached | Nothing to do: the ledger records the abandoned draw and the local witness supplies the randomness. The verifier lists the abandoned draw with its reason. |
| A page looks stuck | Refresh it. State is kept, on disk or in Azure, and a restart without `-Reset` carries on where you left off. |
| You need a clean queue | `.\scripts\demo.ps1 -Reset`, or `.\scripts\demo-azure.ps1 -Reset` in Azure. The previous session is kept, not deleted. |
| Signing in to the Azure console is refused | Only accounts assigned to the app get in: add yours under *Enterprise applications*, `gca-console-<environment>`, *Users and groups*. |

## What is simulated

The e-filing intake, the parties' portal, sign-in (*Acting as*), the court clock, service on the defendant and the judge's signature are stand-ins. In Azure, people sign in with Microsoft Entra ID, and *Acting as* then chooses the court role they demonstrate. The two law firms' agents run in this process behind the A2A message shape, on synthetic calendars. On your machine, local files stand in for Azure storage; in Azure, the state is in Cosmos DB and append-only Blob Storage. In both, the ledger is a hash chain in the state, which Confidential Ledger anchors only in a deployment created with `GCA_DEPLOY_LEDGER=true`. The roster and seed data are synthetic, and the orders are rendered in English. The console says so where it matters.
