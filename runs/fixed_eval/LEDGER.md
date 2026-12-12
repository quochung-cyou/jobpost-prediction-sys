# Looks at the fixed evaluation set

Notes added by hand (the runner writes the table rows):

- `cascade-prec` (11:42:31) was started with the ungated configuration with precedents on, labeled 36
  of 400 items, and was stopped when the routing changed to the gated design on dev_val. Before
  2026-12-09 the runner wrote a row only when a run finished, so this look had no row; it is added
  below. Its reason was written at the time ("not a result"); that changed when the default went back
  to this configuration and the run was resumed at 12:36:08. The 36 items labeled by the code at
  3130cb5 and the 364 labeled at d4f40cb (both with uncommitted changes, as the rows show) together form
  the reported run. `cascade-prec-replay` (last row) replays all 400 from the recording at the
  committed code (3cedd90): every label, section list, quote and confidence is identical, and no item
  carries an error.
- Rows before 12:31 were written when each run finished, with the time it started, so they are in
  finishing order, not starting order. The runner now writes the row before the first item is labeled.
- `prefilter-report` and `prefilter-router-ensemble` printed tier-0 calibration and router operating
  points on fixed_eval for the record; every threshold and router point had already been fixed on
  dev_val.
- The `cascade-noprec` reason says its configuration was "fixed on dev_val as cascade-noprec". That is
  wrong: without the gate, dev_val selects precedents on (`cascade-prec`). This run used the gated
  option's precedent setting by mistake; the next row runs the dev_val choice, and both are reported.
- Fixed-eval posting 1813 was printed once while debugging the record format. It was not used for any
  prompt, threshold or routing choice.

| when (UTC) | run | engine | git | reason |
|---|---|---|---|---|
| 2026-12-09T11:29:17+00:00 | tier0-rules-final | rules | 3130cb5-dirty | tier-0 baselines final |
| 2026-12-09T11:29:33+00:00 | tier0-tfidf-final | tier0-tfidf | 3130cb5-dirty | tier-0 baselines final |
| 2026-12-09T11:29:42+00:00 | tier0-tabular-final | tier0-tabular | 3130cb5-dirty | tier-0 baselines final |
| 2026-12-09T11:29:51+00:00 | tier0-transformer-final | tier0-transformer | 3130cb5-dirty | tier-0 baselines final |
| 2026-12-09T11:30:06+00:00 | tier0-ensemble_fast-final | tier0-ensemble_fast | 3130cb5-dirty | tier-0 baselines final |
| 2026-12-09T11:30:15+00:00 | tier0-ensemble_full-final | tier0-ensemble_full | 3130cb5-dirty | tier-0 baselines final |
| 2026-12-09T11:30:37+00:00 | prefilter-report | labeler prefilter report | 3130cb5-dirty | tier-0 baselines final |
| 2026-12-09T11:31:51+00:00 | prefilter-router-ensemble | labeler prefilter router | 3130cb5-dirty | tier-0 baselines final |
| 2026-12-09T11:52:17+00:00 | cascade-gated-noprec | cascade-claude-haiku-5-5-claude-opus-5-5-noprec | 2031878-dirty | final: chosen cascade (tier-0 ensemble-fast gate at the 1% router point, tier 1 Haiku low, tier 2 Opus low without precedents; routing chosen on dev_val in experiments/06_cascade) |
| 2026-12-09T11:34:25+00:00 | single-haiku-low | single-claude-haiku-5-5-low | 3130cb5-dirty | final: single-model baseline (tier-1 model, effort low, no tier 0), chosen on dev_val in experiments/05_llm_single |
| 2026-12-09T11:42:31+00:00 | cascade-prec | cascade-claude-haiku-5-5-claude-opus-5-5-prec | 3130cb5-dirty | aborted after 36/400 items (superseded configuration; see notes); not a result |
| 2026-12-09T12:31:41+00:00 | cascade-noprec | cascade-claude-haiku-5-5-claude-opus-5-5-noprec | d4f40cb-dirty | final, policy-grounded default: ungated cascade (every posting read by the agent, tier 0 as router only), configuration fixed on dev_val as cascade-noprec; chosen for the brief's rule that a classifier must not be the only labeler, not from fixed_eval results |
| 2026-12-09T12:36:08+00:00 | cascade-prec | cascade-claude-haiku-5-5-claude-opus-5-5-prec | d4f40cb-dirty | completes the aborted look: this is the policy-grounded default chosen on dev_val (no gate, precedents on; paired dF1 +0.034, CI +0.016..+0.055 vs precedents off). The cascade-noprec look above used the gated option's precedent setting by mistake; both are reported (resumed) |
| 2026-12-09T14:50:39+00:00 | cascade-prec-replay | cascade-claude-haiku-5-5-claude-opus-5-5-prec | 3cedd90 | replay of the reported run (cascade-prec) at the committed code, from the recording: checks that the code at this commit reproduces all 400 labels, including the 36 labeled at 3130cb5; no model calls, no choice depends on it |
