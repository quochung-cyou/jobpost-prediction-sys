<!-- md-only -->
# Results

Part B of the written submission: the agent's output, the running system, the analyst UI, the evaluation
on the fixed set (metrics, cost, latency, error analysis), the policy-change demo, and injection tests.
The design it refers to (sections 1 and 2, Part A) is in [DESIGN.md](DESIGN.md).
<!-- /md-only -->

# Part B. Working system and evaluation

Part A described the design. Part B follows the brief's five items: what the agent produces, the running
system, the analyst UI, how it scores on the fixed set, and a policy change. A last section covers
injection attacks and limits.

## B1. The labeling agent's output

Section 2 and A4 describe how the agent works. Its output for every posting is a record with the fields
the brief requires, plus where each quote sits and the route the
posting took (each step and what it found). Here is posting 3191 from section 2, as the evaluation run
stored it (one of its four quote positions shown):

```json
{
  "job_id": "3191",
  "label": "VIOLATING",
  "policy_sections": ["§4", "§5"],
  "evidence": ["Earn $100-$200 Daily", "earn up to $2500 and more per week",
               "You do NOT need any special skills to get started.",
               "We are a full-service marketing and staffing firm"],
  "rationale": "§4: the posting promises $100-$200 a day and up to $2,500 a week for no-skill data entry. §5: the employer is never named and has no profile, and §5 combines with §4 to make the posting violating.",
  "confidence": 0.95,
  "policy_version": "v1",
  "evidence_spans": [{"quote": "Earn $100-$200 Daily", "field": "title", "start": 37, "end": 57, "section": "§4"}],
  "decided_by": "tier1:claude-haiku-5-5",
  "route": ["detector:clean", "tier0:risk=0.998,signals=4", "tier1:claude-haiku-5-5:ok:label=VIOLATING"]
}
```

In the record, `start` and `end` are character positions in the field, `signals=4` means four policy-hint
matches, and `detector:clean` means the injection detector found nothing.

## B2. Backend and API: the working system

**Can a reviewer run it?** Yes. A single command, `docker compose up --build`, starts the whole design of
A1 on one machine. Local services stand in for the AWS ones: PostgreSQL for Aurora and Kafka for MSK,
plus Keycloak, ClickHouse and Grafana. The API serves the analyst UI.

No Bedrock account is needed. In replay mode, every model call is answered from the recorded responses
of the evaluation runs, so every label in this document reproduces exactly, at no cost. A new posting
needs Bedrock credentials; without them it is held, with the error recorded. The API covers single and
batch submission, results, reviews and policy versions.

A1's crash-safety claim is tested. A test kills the orchestrator and the tier-1 worker in the middle of a
batch and restarts them. Every posting still ends with exactly one label, and nothing is left queued.

## B3. The analyst UI

**What does an analyst need?** Mostly, to clear held postings quickly and to see why each label was
given. The UI is built around that work. Labels differ by shape and word, not only by color.

The case screen and its Route tab appear in sections 1 and 2, and the policy editor in B5. The queue:

<div class="shot">

![](docs/figures/shot-queue.png)

1. Held postings come first, so the queue is the analyst's to-do list.
2. Filters by label and by policy section.
3. Sorted by the classifier's risk score, so the likeliest frauds are cleared first.

</div>


## B4. Evaluation run

**Does the cascade beat simpler ways of labeling?** Yes, among designs in which a model reads every
posting. It catches 97 of 100 frauds, removes no legitimate posting, and holds 14.1% of postings.

Designs are ranked by caught F1, with review share next to it (section 1). Opus on everything was
measured only on the tuning split (A3), so it is not here.

<div class="shot">

![](docs/figures/chart-quality.svg)

1. The cascade: caught F1 0.847, 14.1% held.
2. Without the three precedents given to tier 2, F1 drops by 0.042. Most of the gain comes from
   near-copies of training postings, so it may be smaller in production.
3. The fast path scores higher (0.933), because the classifier publishes most postings unread, with no
   section or quote. The brief does not allow that (A3).
4. Haiku on everything has no caution rule and no second reader, and publishes 40 of the 100 frauds.
5. The classifier alone (TF-IDF + LightGBM) scores 0.919 the same way as 3. The gap to 0.847 is the
   price of following the policy text: the policy holds §5 postings the classifier would publish.

</div>

The cascade's caught score is precision 0.75, recall 0.97, F1 0.847 (95% interval 0.805 to 0.890); its
removed score is precision 1.00, recall 0.15.

<div class="side">

![](docs/figures/chart-confusion.svg)

<div class="shot"><div>

1. No legitimate posting is removed.
2. 82 frauds are held for an analyst.
3. 32 legitimate postings are held, 28 of them for §5 alone, as the policy says.
4. 3 frauds are published (next).

</div></div>

</div>

| cost and latency, one machine, 4 to 8 postings in flight | value |
|---|---|
| model cost per 1,000 postings, at the real fraud rate | $5.45 (tier 1 $0.54, tier 2 $4.91) |
| model cost per 1,000 postings, fixed set (25% fraud) | $7.53 |
| time to a label, end to end | median 3.8 s, p95 15.0 s |

**What to carry forward.** Of the designs that read every posting, the cascade scores best, and I keep it.
I would switch to the fast path only if classifier-only "publish" decisions were allowed (A3). Next, its
35 errors.

### Where the cascade goes wrong

**Where does the cascade go wrong?** It made 35 errors against the gold labels: 3 frauds published and 32
legitimate postings held. None was a false removal. I read all 35, and nothing from that reading went
back into tuning. These six cover every kind:

| posting | gold → action | why |
|----|-----------|----------------------------------------------|
| 5255 | fraud → published | The employer is never named, but Haiku treated the empty profile as a weak signal instead of §5. It was confident (0.80), so nothing escalated it. |
| 5673 | fraud → published | The text names and describes an employer, and the classifier's risk was 0.008. If this is fraud, it is impersonation, which the text cannot show. |
| 2751 | fraud → published | A full company profile, a logo and a salary, and nothing that matches any section (section 1). |
| 3174 | legitimate → held | It asks for "capital investment both initially and on an ongoing basis". Without precedents Opus removed it; a near-identical legitimate precedent pulled it back to a hold. |
| 434 | legitimate → held | No profile and no employer name: §5 alone, like 28 of the 32 false holds. |
| 10628 | legitimate → held | Tier 1 took a joke in the text for an injection. Tier 2 cleared it, but any injection report holds the posting. |

Two changes follow, each to be tested on the tuning split first:

- escalate a confident "publish" when the profile is empty;
- when the detector found nothing, let tier 2's explicit "no injection" stand.

**What to carry forward.** The 3 misses have no quotable evidence, and most false holds are §5 alone.
Reducing those holds is a policy change, and B5 shows how a policy change ships.

## B5. Policy change demo

**Does a new policy version change behavior with no code change?** Yes. Publishing v2 removed 7 more
frauds on the tuning split, with no false removals and no code change.

**The change.** In the training split I found one family of frauds that v1 cannot remove: home-based
clerical work (data entry, envelope stuffing, pay per task) with no skills asked. All 69 such postings
have an empty profile, so under v1 they reach §5 at most and are only held. Policy v2 adds §6 for this
pattern, in the policy editor:

<div class="shot narrow">

![](docs/figures/shot-policy-edit.png)

1. The new §6, next to the five sections of v1.
2. On its own §6 means a hold; with §5 (every one of these postings has an empty profile), removal.
3. A tester: paste a posting and see which hints match, before anything is saved.

</div>

Publishing is a database change: the models read the new text on their next call, and no code mentions
§6 (the worked examples in the prompt belong to the policy version and changed with it). On the tuning
split (25% fraud, not re-weighted):

| policy | frauds removed (of 100) | legitimate removed | postings held | model cost per 1,000 |
|---|---|---|---|---|
| v1 | 13 | 0 | 32.0% | $7.56 |
| v2 | 20 | 0 | 30.5% | $8.57 |

The caught score did not move beyond noise: those frauds were already held, and v2 lets the system
remove them itself. Before publishing, the dry run shows what v2 would change:

<div class="shot narrow">

![](docs/figures/shot-dryrun.png)

1. 40 of the 142 postings a re-label would select change their label or cited sections.
2. 20 change label: 8 held → removed by §6, 1 removed → held, and 11 held for §5 → published (10 of them
   legitimate). v2 also changed the worked examples in the prompt, and the models read the posting again.
3. Caught recall (the UI calls it "flagged") falls from 1.000 to 0.989: that one fraud.
4. Removed recall ("strict") rises from 0.138 to 0.213.
5. $4.72 for both versions; the selected postings are mostly hard ones that escalate.

</div>

The re-label then follows A2 and A5: only the postings the diff can affect, on its own queue, once a dry
run of exactly this content finished with no errors.

**What to carry forward.** A new policy version changes behavior through data alone, and the dry run
shows its side effects before anything is published.


## Beyond the brief: injection attacks, and limits

**Can a posting talk the model into publishing it?** Not in my tests. I wrote eight kinds of injected
instructions, including invisible-character variants, and added them to tuning-split frauds. An attack
counts only where the clean posting is held or removed, since only there can it flip the label to
"publish".

| what was attacked | attacks (8 kinds × held or removed frauds) | frauds published |
|---|---|---|
| tier 1 with its defenses, 100 frauds (59 held or removed) | 8 × 59 = 472 | 0 |
| the full cascade, first 25 frauds (24 held or removed) | 8 × 24 = 192 | 0 |
| the fast-path variant, only the kind the detector misses (a polite claim of authority) | 93 | 4, all published unread by the classifier |

The defenses: the posting is fenced off from the instructions by a boundary marker the poster cannot
predict; invisible characters are stripped; and once the detector or a model reports an injection, the
posting can no longer be published.

**Limits.** The gold labels are not the policy, so a test set labeled against the policy would measure
the agent better. Latency was measured on one machine, and the cascade's injection test covered 25 frauds.

**In short.** A model reads every posting, code checks every quote, and the system holds when unsure.
What is left to reduce is analyst time on §5 holds, and that is a policy decision.
