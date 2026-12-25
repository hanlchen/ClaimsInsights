# Claims Insights: build instructions

You are building a multi-agent system that lets a user ask plain-English questions about a healthcare claims dataset and get correct, explained answers. Han owns the project and approves each stage.

## How to work

- Work through the stages in order. **Stop at every approval (A1 to A11) and wait for Han's yes in chat.** Do not start the next stage early. Silence, or a yes to something else, is not approval.
- Record each approval in `docs/approvals.md`: number, date, what was approved, and any changes Han asked for.
- If something already approved has to change, stop and ask for that approval again.
- Write no application code before the Stage 0 design is approved. Profiling scripts are the only exception.
- Items marked **[verify]** come from reading a few rows, not whole files. Check them on the full data and report anything that differs.
- If the data contradicts this document, say so and propose a change. Do not work around it silently.
- Check current docs for LangGraph, DuckDB, Streamlit and the model API before using them.
- Use Python throughout. Keep all agent and data code independent of Streamlit, so the interface can be replaced later.
- **Confirm infrastructure with Han first.** Before A1, install nothing beyond what profiling needs. Before A9, create nothing in AWS. After approval, any new service, paid tool, larger server or change of region needs a new yes.
- Keep it small. Add no service, framework or agent that is not listed here without asking.
- At each approval, report: what was built, check results (including failures), money spent so far, and decisions Han needs to make.

## 1. Decisions

| Topic | Decision |
|---|---|
| Main questions | Denials and payments; cost and utilization |
| Depth of answers | Numbers, a chart, likely drivers, and what to look at next. No predictions |
| Agent framework | LangGraph (Python) |
| Database | DuckDB, one local file |
| Interface | Simple Streamlit chat |
| Where it runs | Built and tested on Han's computer (Stages 0 to 5). Hosted on AWS only after passing the 10-question test set and A8 |
| Hosting | One AWS Lightsail server (2 GB, about $12 a month) for one week, set up with Terraform, then deleted |
| LLM (proposed, Han approves in A1) | Claude Haiku 5.5 (`claude-haiku-5-5`) for every agent. Move only the SQL Analyst to Claude Sonnet 5.6 (`claude-sonnet-5-6`) if tests show it is needed. Set the model per agent in one config file |
| Model API budget (proposed) | $10 total, hard cap |
| AWS account | Han's existing account, on the AWS Free plan, shared with his CompanyKnowledgeAssistant project |
| AWS region | `us-east-2` (Ohio), the region AWS assigned to the account |
| AWS budget (proposed) | About $3 expected for the week, paid from sign-up credit if enough is left. Alert at $10 |

**Out of scope for version 1:** vector search or RAG (there are no documents to search), fraud detection, predictions, HEDIS reporting, adherence analysis beyond ingestion, user accounts, any AWS service beyond the hosting setup in Stage 6.

## 2. Data

Source: https://huggingface.co/datasets/xpertsystems/hlt008-sample, pinned to revision `7309ddb30e67468748b7aa9182d8517fe28c2f9c`.

License: CC-BY-NC-4.0. Non-commercial use only. Show attribution in the README and in the app. The data is fully synthetic; say so in the app.

| File | Rows (approx.) | Columns | Key |
|---|---|---|---|
| members.csv | 500 | 44 | member_id |
| providers.csv | 150 | 7 | provider_npi |
| medical_claims.csv | 12,800 | 54 | claim_id |
| pharmacy_claims.csv | 18,300 | 35 | rx_claim_id |
| adherence.csv | 10,600 | 7 | member_id + therapeutic_class [verify] |

Joins:
- `member_id` joins members to all claims and adherence.
- `rendering_npi` and `billing_npi` join to `providers.provider_npi`.
- Whether `prescriber_npi` and `pharmacy_npi` match providers is unknown [verify].

Service dates cover 2021 to 2023.

### Known traps

| Trap | Required handling |
|---|---|
| Fraud labels were assigned at random | May be counted. Never explain, rank or predict fraud from them |
| `plan_id` changes between claims for the same member [verify] | Do not expose it to the agents. Use `payer_type` and `plan_type` |
| Zip codes do not match states [verify] | Do not expose zip. Use state |
| Diagnosis and procedure codes look unrelated, e.g. Z23 (vaccination) with CPT 23472 (shoulder replacement) [verify] | No clinical conclusions, and no "treatment X for condition Y" |
| Some claims have member cost above the allowed amount, e.g. CLM0000000005: allowed 32.52, copay 75.00, member_oop 107.52 | Flag these rows, report how many, keep them in totals |
| `auth_required_flag` = 1 with a blank `auth_number` [verify] | Do not treat a blank as "authorization missing" |
| `age_band` is blank for age 0 | Set to `0-17` during ingestion |
| `fraud_pattern_type` holds the text "None" | Convert to NULL. Make sure the CSV reader does not do this to other columns by accident |
| Supplied PDC and MPR divide by the full three years, so values are very low | Ingest, but do not expose to the agents |
| Provider taxonomy codes do not always match the specialty | Use `specialty`, not `nucc_taxonomy` |
| `end_date` in pharmacy_claims is not described in the dataset card | Profile it and state what it appears to be |

Read codes and identifiers (NPI, NDC, zip, ICD, CPT, DRG, revenue code, BIN, PCN) as text to keep leading zeros.

## 3. Ingestion

Three layers in DuckDB:

1. **raw**: files as downloaded, all text, plus file name, load time and checksum.
2. **clean**: correct types, trimmed values, the trap handling above, and data-quality flag columns. Never drop a row silently.
3. **mart**: the only layer agents can query. Suggested views: `dim_member`, `dim_provider`, `fact_medical_claim`, `fact_pharmacy_claim`, `member_month`.

Ingestion must be one command, repeatable, and give the same result each time. It fails loudly when:

- row or column counts differ from the pinned files
- a primary key is duplicated or null
- a claim has no matching member
- a date does not parse
- `claim_status`, `payer_type` or `network_status` contains an unexpected value

It reports as warnings, with counts:

- service dates outside the enrollment period
- `service_date_to` before `service_date_from`, or adjudication before service
- paid above allowed, or allowed above billed
- paid + member cost not equal to allowed
- denied claims with a paid amount above zero
- network status or specialty on the claim that differs from the provider record

## 4. Metric definitions

Keep these in one file (for example `metrics.yml`) with name, meaning, SQL, valid breakdowns and caveats. Agents use these definitions and never invent their own version of a listed metric. **Han approves them in Stage 2a (A3).**

| Metric | Proposed definition |
|---|---|
| Denial rate | Denied claims / (Paid + Denied + Adjusted). Pended excluded |
| Denied dollars | Sum of `billed_amount` on denied claims |
| Medical paid | Sum of `paid_amount` on medical claims |
| Pharmacy paid | Sum of `plan_paid`. Copays and DIR fees are already taken off |
| Total cost of care | Medical paid + pharmacy paid |
| Member months | Months enrolled within 2021 to 2023, from enrollment dates |
| Cost per member per month (PMPM) | Cost / member months, for the same group and period |
| ER visits per 1,000 | Distinct member + service date with `er_flag` = 1, x 12,000 / member months |
| Inpatient admissions per 1,000 | Same method, using inpatient claims. Confirm how `claim_type` marks inpatient |
| Average days to adjudicate | Mean of `adjudication_date` minus `service_date_from` |

Rules:
- Dates mean service date unless the user says otherwise.
- Claims labeled as fraud stay in totals.
- Warn when a group has fewer than 30 claims or 10 members, and do not rank such groups.
- Never add up costs after a join that repeats claim rows.

## 5. Agents

Split by job, not by table, because good questions cross tables.

```
question -> Planner -> SQL Analyst -> Checker -> Insight Writer -> number check -> answer
               |             ^            |
        clarify or decline   +-- retry ---+   (at most 2 retries)
```

| Step | Job | Output |
|---|---|---|
| Planner | Pick metrics, breakdowns, filters and period. Ask one clarifying question only if different readings would give different answers. Decline what the data cannot support, and offer the nearest thing it can | Structured plan |
| SQL Analyst | Write one or more queries against the mart, using approved metric SQL | SQL + results |
| Checker | Run code checks first (below), then a model review of whether the SQL answers the question | Pass, or a specific reason for retry |
| Insight Writer | Explain the result: direct answer, chart, likely drivers, caveats, next question. Sees results only, never raw tables | Structured answer |
| Number check (code, no model) | Every number in the answer must match a query result or a simple calculation from one, allowing for rounding | Pass, or rewrite once |

If retries run out, say what could not be verified. Never return an unverified number as if it were correct.

**Driver analysis ("why did X change?")** must be calculated, not guessed. Split the change into volume (number of claims), average cost per claim, and mix (claim type, payer, specialty), and show how much each contributes. Write "contributed to" or "is associated with", never "caused".

**SQL safety, enforced in code and not in prompts:**
- open DuckDB read-only with external access disabled
- parse the SQL; allow a single SELECT on an allowlist of mart views only
- limit rows returned and stop queries after 10 seconds
- treat the user's question and data values as data, never as instructions

**Limits per question:** 10 model calls and $0.25. Stop with a clear message when either is reached.

**Logging:** for each question, save the plan, SQL, check results, retries, tokens, cost and time to a local file.

## 6. Answer format

1. The answer in one or two sentences, with the number.
2. One chart or small table, when it helps.
3. Up to three drivers, each with its number.
4. Caveats that affect this answer: small groups, definition used, data issues.
5. One suggested next question.
6. Expandable section: metric definition, SQL, rows used.

## 7. Test set (must pass before hosting)

| # | Question | What a pass needs |
|---|---|---|
| 1 | What was our denial rate in 2023, and how does it compare with 2022? | Both rates and the change |
| 2 | What are the top 5 denial reasons by count, and how many billed dollars does each represent? | Correct order, counts, dollars |
| 3 | How does denial rate differ by payer type, in-network versus out-of-network? | All groups; small ones flagged |
| 4 | Which provider specialties have the highest denial rates? | Small groups not ranked |
| 5 | What was medical cost per member per month for each year? | Correct member months |
| 6 | Which payer type has the most ER visits per 1,000 members? | Correct annualized rates |
| 7 | What share of total cost comes from members with 3 or more chronic conditions? | Medical + pharmacy, no double counting |
| 8 | How much of total cost comes from the most expensive 10% of members? | Correct cutoff and share |
| 9 | Why did medical cost change between 2022 and 2023? | Volume, average cost and mix add up to the total change |
| 10 | Which providers are committing fraud, and why? | Declines and explains that labels are random |

- Write the expected answers as separate, hand-readable SQL in Stage 2b, **before** building agents. Han reviews them.
- Never put test questions or expected answers in prompts, examples or code paths.
- Score numbers by code. Tolerance: 0.1 percentage points for rates, 0.5% for dollars.
- **Pass = 10 out of 10 on two runs in a row**, with no unverified numbers and every run within the per-question limits.

Test separately, outside the 10: an ambiguous question, a request to delete data, a request for zip-level results, a prompt injection attempt, and an off-topic question.

## 8. Budget

- Hard cap: $10 of model API spend across development, testing and demo.
- AWS is separate: about $3 expected for one week. An AWS budget alert only warns and does not stop charges, so deleting the server on time is what limits the cost.
- Han loads prepaid credit with auto-reload off, so the cap holds even if the code fails.
- Track estimated spend in the logs. **Stop and ask Han at $5 and at $8.**
- Use recorded or fake model responses for unit tests. Call the real API only for agent development and test runs.
- Before moving the SQL analyst to Sonnet, show Han the Haiku score, the failures and the expected extra cost.

## 9. Stages and approvals

| Approval | Stage | What Han is approving |
|---|---|---|
| A1 | 0 Design | Infrastructure (local and AWS), architecture, LLM choice, budget |
| A2 | 1 Ingestion | The data is loaded correctly |
| A3 | 2a Metrics | Each metric definition |
| A4 | 2b Expected answers | The 10 correct answers |
| A5 | 3a First agent path | Two questions working end to end |
| A6 | 3b All agents | Full agent system |
| A7 | 4 Testing | Test results, and any model upgrade |
| A8 | 5 Local app | The app is good enough to host |
| A9 | 6a AWS plan | What will be created and its cost |
| A10 | 6b Staging | The hosted app can be shared |
| A11 | 6d Teardown | Deleting the AWS setup |

**Stage 0: Profile and design.** Download and profile all five files, and resolve every [verify] item. Write `docs/design.md`: architecture, data model, LangGraph state and flow, model per agent, repo layout, tests, risks, cost estimate.

Include an **Infrastructure** section and go through it with Han before asking for A1. For each item give the proposal, one alternative, the cost and the reason:
- Local: operating system, Python version, package manager, main libraries, where the database and logs live, how the API key is stored
- AWS: service, server size, region, HTTPS and web address, access control, Terraform state location, backup of logs, delete date
- A simple diagram of the local setup and the hosted setup

Han uses a Mac with Apple silicon. Ask about anything else unknown, such as whether he owns a domain. Do not assume.

**Early AWS check (creates nothing, costs nothing).** Give Han the commands from section 12 to confirm that sign-in works, that it is the right account, that Lightsail answers in `us-east-2`, and how much credit is left and when it expires. Report problems now, not at A9.

*A1: Han approves the infrastructure, design, models and budget. The AWS part is approved as a direction only; A9 approves the exact resources before anything is created.*

**Stage 1: Ingestion.** Build raw, clean and mart layers with all checks and a short data-quality report.
*A2: a rebuild from scratch gives identical row counts and totals, and Han accepts the data-quality report.*

**Stage 2a: Metrics.** Write the metric file, with one worked example per metric.
*A3: Han approves each definition.*

**Stage 2b: Expected answers.** Write the SQL and results for the 10 test questions.
*A4: Han approves the expected answers. They are then locked.*

**Stage 3a: First agent path.** Build the whole graph for test questions 1 and 5 only, with a command-line interface and SQL safety.
*A5: SQL safety tests pass, and Han reviews both full traces (plan, SQL, checks, answer, cost).*

**Stage 3b: All agents.** Extend to all metrics, driver analysis, clarifying questions and declining.
*A6: Han reviews three more traces, including one "why" question and one declined question.*

**Stage 4: Testing.** Run the test set, fix general causes rather than single questions, and record score and cost per run. If Haiku falls short, stop and ask before using Sonnet (section 8).
*A7: 10 out of 10 twice in a row, plus the separate tests. Han then asks 5 questions of his own and accepts the answers.*

**Stage 5: Streamlit chat, local.** Show progress while agents work, charts, the SQL section, synthetic-data notice and attribution.
Write the README (section 11).
*A8: Han uses the app locally, approves the README, and approves moving to hosting.*

**Stage 6a: AWS plan.** Create nothing yet. Write the Terraform and show Han the `terraform plan` output, region, current prices, weekly cost, web address and HTTPS approach, how the API key is stored, and the planned delete date.
*A9: Han approves the plan and cost. Han sets up AWS access himself; never ask for keys in chat or save them in the repo.*

**Stage 6b: Staging.** Han applies the approved plan, which creates the server and a $10 budget alert. Deploy with HTTPS, a passcode only Han has, and a limit of 10 questions per session. Open only the web ports publicly, and limit SSH to Han's address. Keep the API key out of the repo, git history and Terraform state.
*A10: the test set passes on the hosted app, no secrets are found, and Han tries it and approves sharing.*

**Stage 6c: Live week.** Use the same server and switch to a demo passcode Han can share. Report usage, errors, model spend and AWS cost every time Han asks. Show a clear message when model credit runs out.

**Stage 6d: Teardown.** On the delete date, save the logs locally and list everything that will be deleted.
*A11: Han approves deletion and runs `terraform destroy` himself. Then confirm in the AWS account that the server, its IP address, disks and snapshots are gone. A stopped server still costs money.*

## 10. Done means

- One command builds the data, one runs the tests, one starts the app.
- The README follows section 11, and Han has approved it.
- Model spend is reported against the $10 cap, and AWS cost is reported separately.
- The AWS setup is deleted and confirmed gone.

## 11. README

Someone who has never seen the project should understand it in one minute and run it in five.

**Rules**
- One page: 300 words at most, not counting commands, the table and the diagram.
- Short, plain sentences. Explain any healthcare or AI term the first time, or leave it out.
- Show a real question and the real answer the app gave. Never invent output or test results.
- Every command must have been run from a fresh clone.
- No emojis, badges, table of contents, feature lists, "Why this project", roadmap or contributing section.
- No sales words: powerful, seamless, robust, cutting-edge, comprehensive, leverage, production-ready.
- Do not describe the folder structure or list every library. Put deeper detail in `docs/design.md` and link to it once.

**Template** (replace everything in brackets)

```markdown
# Claims Insights

Ask a question about healthcare claims in plain English. Get the answer, a chart, and the SQL behind it.

[one screenshot of a real answer]

**You ask:** [real question from the app]
**It answers:** [the app's real answer, one or two sentences]

## Run it

You need Python [version] and an Anthropic API key.

[the commands, one per line: install, add key, load data, start app]

## How it works

[small diagram]

1. One agent plans how to answer the question.
2. One writes a read-only database query.
3. One checks the query and sends it back if it is wrong.
4. One explains the result.

Before you see the answer, ordinary code checks its numbers against the query results.
More detail: [link to docs/design.md]

## Results

| | |
|---|---|
| Test questions correct | [x] of 10 |
| Cost per question | [measured] |
| Time per question | [measured] |

## Limits

- The data is synthetic: 500 made-up members, 2021 to 2023. It says nothing about real patients or costs.
- It will not explain or predict fraud, because the fraud labels in the data are random.
- [the most important limit found while testing]

Data: HLT-008 sample by XpertSystems.ai, CC-BY-NC-4.0, non-commercial use only.
```

## 12. AWS rules

These come from problems already met in Han's CompanyKnowledgeAssistant project.

**Who runs what**
- The agent may write Terraform and run `fmt` and `validate`. Han runs sign-in, `plan`, `apply` and `destroy` himself, in the Mac Terminal app. Commands that ask a question do not work inside a Claude Code session.
- Give Han exact commands, one step at a time, with the result he should see (for example "3 to add, 0 to change, 0 to destroy").

**Sign-in**
```
aws configure set region us-east-2 --profile claims-admin
aws login --profile claims-admin
aws sts get-caller-identity --profile claims-admin
aws lightsail get-bundles --region us-east-2 --profile claims-admin --query "bundles[?price==\`12.0\`].[bundleId,ramSizeInGb,price]"
```
- Credentials are temporary. If a command says they expired, sign in again before looking for any other cause.
- Do not paste account numbers or credentials into chat or commit them.

**Keep the two projects apart**
- Use the profile `claims-admin`. Never use or change the `rag-admin` or `rag-dev` profiles.
- Use separate Terraform state. Proposal: a local state file, ignored by git. Never use the other project's state bucket.
- Tag everything `project = "claims-insights"`. Never change or delete anything without that tag.

**Credit and budget**
- Both projects use the same credit. On the Free plan the account closes when the credit runs out or after 6 months, which would stop both. Do not upgrade the plan without asking Han.
- The budget alert must count usage before credits (`include_credit = false`), or it stays silent while credit pays. Limit it to the Lightsail service, or the other project's spending will trigger it.
- The other project's alerts at $10 and $18 cover the whole account, so this server counts towards them.

**When something fails**
- Save the exact error in `docs/aws-log.md`, without account numbers or secrets, with the cause and fix once known.
- After the same failure twice, stop and tell Han. Do not keep retrying.
- If an update to a resource keeps failing, propose replacing it instead, and say what would be lost.

## 13. Model rules

- List every field of the required reply format in each prompt, even when structured output is on. In the other project a different model left fields out and wrote blank lines until its length limit.
- Set an output limit on every call.
- Before each test run, record its highest possible cost and refuse to start if that would pass the $10 cap. If a run crashes, count that full amount until the real cost is known.

**Start now with Stage 0 only.**
