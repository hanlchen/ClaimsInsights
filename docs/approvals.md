# Approvals

| Approval | Date | What was approved | Changes Han asked for |
|---|---|---|---|
| A1 | 2026-12-23 | Stage 0 design (`docs/design.md`): local setup, architecture, model, budget ($10 model cap enforced by our code), AWS direction only (about $3; nothing created until A9). Two additions to the brief: the "may be chance" caveat and a limit of 100 questions a day on the hosted app | Amazon Bedrock instead of the Anthropic API. GPT-6 Luna instead of Claude Haiku 5.5. If Luna's SQL is not good enough, compare models from any provider. No domain, so HTTPS uses a free hostname |
| A2 | 2026-12-23 | Stage 1 ingestion and the data-quality report (fingerprint `eb336e7caf4e43eb`) | None. Rows where paid + member cost does not equal allowed stay in, flagged; denied claims are left out of member-cost figures |
| A3 | 2026-12-23 | The 15 metric definitions in `config/metrics.yml`, explained in `docs/metrics.md` | None. Approved with five differences from the brief: pended claims left out of medical paid and of average days; pharmacy paid is after DIR fees; "3 or more conditions" uses the count column; medical member cost added |
| A4 | 2026-12-23 | The 10 expected answers in `tests/answers/expected.yml`, now locked. **Han approved them without checking the numbers himself.** They rest on two separate calculations, both written by the agent: SQL, and plain Python from the CSV files | The app must ask for the period when a question does not give one. No "may be chance" note on ER rates or average cost; it stays on denial rates only |

After A4 (2026-12-23): Han added "each year side by side" to the period choices. The locked answers do not change.

Change to A1 (2026-12-23): Han approved **Qwen3 235B** on Bedrock for all four agents and starting Stage 3a, after AWS refused GPT-6 Luna. The $10 cap and all other A1 decisions stay.

New requirements (2026-12-23): Han changed the requirements and approved the order of work and seven clarifications, in `docs/requirements-v2.md`. This reopens parts of A1 (flow, call limit), A3 (four new metrics) and A4 (questions 11 and 12). A5 was not given; it will be asked again.

Step 2 of the new requirements (2026-12-24): Han approved four new metrics (denied claims, claim count, cost per claim, claims per member), the answers to questions 11 and 12, and grouping pharmacy costs by drug class when explaining a change. Medical costs are grouped by claim type. The numbers were worked out twice, in SQL and in plain Python. Answers 1 to 10 did not change; the lock now covers all 12.

Column meanings (2026-12-23): Han confirmed five meanings the dataset does not explain (`care_management_flag`, `elective_flag`, `high_cost_flag`, `compounded_flag`, `early_refill_flag`), in `config/columns.yml`.

Hosting choices (2026-12-25): Han chose PostgreSQL on Amazon RDS for the claims, and Amazon Cognito for sign-in, by invitation. The AWS plan as a whole (A9) is not approved yet, and nothing has been created.

| Approval | Date | What | Notes |
|---|---|---|---|
| A7, A8 | 2026-12-25 | Han accepted the test results, the app and the README, and moving to hosting | The run log shows no questions asked by Han on the new page, so his own 5 questions are not on record |
| A9 | 2026-12-25 | The AWS plan and cost in `docs/aws-plan.md`: about $6 for 7 days, plus the model | Han runs `plan` and `apply` himself. Delete date: 7 days after `apply` |

GitHub (2026-12-25): Han approved a private copy, so that the tests run on every push.

| Approval | Date | What | Notes |
|---|---|---|---|
| A10 | not given | Sharing the hosted app | The app was taken down before it was shared |
| A11 | 2026-12-26 | Han asked for the AWS setup to be deleted, and it is gone | Checked read-only on 2026-12-26: no server, address, disk, snapshot, database, database backup, sign-in list, alarm, email topic, budget, AWS user or network rule of this project is left. The free account-wide network link (`peer-vpc`) is still on. 39 hosted questions are saved in `logs/hosted/` |

API, queue and workers (2026-12-26): Han asked for them. Built and tested on the Mac only.
