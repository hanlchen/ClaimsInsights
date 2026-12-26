# Claims Insights: design (Stage 0)

Status: **approved (A1), 2026-12-23.** See `docs/approvals.md`.

Evidence: `profiling/profile.py`, full output in `docs/profile-output.txt`.

## 1. What the data showed

Row and column counts match the brief: members 500 x 44, providers 150 x 7, medical 12,845 x 54, pharmacy 18,310 x 35, adherence 10,627 x 7. All keys are unique and not null, and every claim has a member.

### Where the data contradicts the build instructions

| # | Finding | Effect | Proposal |
|---|---|---|---|
| D1 | `plan_paid` is already **after** DIR fees: it equals gross - copay - DIR (floored at 0) on all 18,310 rows. The brief says "before DIR fees". | Label is wrong. Reported total is $11.71M; DIR fees are $0.60M | Keep the sum of `plan_paid`, and describe it as "after DIR fees" |
| D2 | `n_chronic_conditions` matches the count of `ccw_*` flags for only 101 of 500 members. "3 or more" means 124 members by the column, 211 by the flags. | Test question 7 is 27.1% or 49.9% of total cost, depending on the choice | Use the column. Do not expose the flags |
| D3 | **Pended** claims carry $406,713 of `paid_amount` (4.2% of medical paid). | Affects every medical cost metric | Exclude: a pended claim is not settled. The brief's definition includes them, so this is a change |
| D4 | `denial_reason_desc` is blank on every row. Only the code exists (CO-15 and so on). | Question 2 would return bare codes | Add a 10-row lookup of standard code meanings, checked against the official X12 list |
| D5 | Everyone is enrolled for all of 2021 to 2023. | Member months are always 500 a month, 18,000 in total. PMPM moves only with cost | Still calculate it from enrollment dates |
| D6 | No specialty falls below 30 claims or 10 members (smallest: Diagnostic Radiology, 68 decided claims, 4 denied). No payer/network group does either. | The small-group rule never fires on questions 3 and 4 | Keep the rule, and also show counts next to rates. See D7 |
| D7 | Denial-rate differences by specialty, network and year are no larger than chance (chi-square 26.0 on 24 df, 1.3 on 1, 0.4 on 2). Payer type shows a weak difference (10.8 on 3). | A ranking of specialties is correct arithmetic but mostly noise | Add a code-calculated caveat: "differences this size could be chance". **New item, needs a yes** |

D1 to D3 are metric definitions, so their final approval is A3. D7 changes the answer format, so I am asking now.

### The [verify] items

| Item | Result |
|---|---|
| Adherence key | Confirmed: member + therapeutic class is unique |
| `prescriber_npi`, `pharmacy_npi` match providers | No match at all. Each is different on every row, so neither can be used for grouping. Hidden |
| `plan_id` changes per member | Confirmed: 3 to 50 different plans per member, 26 on average. Hidden |
| Zip does not match state | Confirmed: 8 of 102 California members have a California zip. Hidden |
| Diagnosis unrelated to procedure | Confirmed: statistically independent (chi-square/df 0.98) |
| `auth_number` blank | Blank on **every** claim, so it carries no information. Hidden |
| `end_date` in pharmacy | Always fill date + days supply: the day the supply runs out |
| Inpatient marker | `claim_type = 'Institutional-IP'` (1,931 claims, all with a DRG and a length of stay). Place of service 21 is wrong for this: it adds 604 professional claims |

### Known traps, checked on the full data

- Member cost above allowed: 1,569 claims (12.2%), $54,326 in excess.
- Paid + member cost does not equal allowed on 2,674 claims. All non-denied cases are explained by paid being floored at zero and by coordination of benefits.
- Denied claims have $0 paid but still show $139,317 of member cost. Any member-cost figure must exclude them.
- `age_band` is blank for exactly the 2 members aged 0. `fraud_pattern_type` "None" is on 12,198 rows.
- PDC and MPR are identical and divide by 1,096 days.
- 111 of 150 providers carry the same emergency-medicine taxonomy code.
- Clean: no bad date order, no paid above allowed, no allowed above billed, no mismatch between claim and provider record, no service outside enrollment. 36 claims were adjudicated before the stay ended.

### Other limits worth knowing

- 115 of 143 Medicare Advantage members are under 65, and some conditions do not fit the member's sex. No conclusions about age and payer.
- Denial codes do not match the claims: 209 of 241 "authorization" denials (CO-15) are on claims that needed no authorization, and none of the 138 "duplicate" denials (CO-18) has a matching claim. The app may count codes, but must not explain root causes from them.
- Inpatient stays cost about as much as office visits, and admissions run near 1,290 per 1,000 members. Neither is realistic.
- Empty columns, dropped after raw: `dx3` to `dx5`, `modifier1`, `modifier2`. `billing_npi` always equals `rendering_npi`.

## 2. Architecture

```
 Streamlit UI  |  command line
        \         /
     ask(question, context)          <- the only entry point; no Streamlit imports below here
              |
        LangGraph graph
  Planner -> SQL Analyst -> Checker -> Insight Writer -> Number check -> answer
     |           ^             |              ^               |
  clarify /      +-- retry x2 -+              +- rewrite x1 --+
  decline
              |
   SQL guard -> DuckDB (read-only, mart views only)
              |
   run log (JSON lines) + spend ledger
```

**State:** question, previous question and clarification, plan, SQL list, results, check results, retry count, draft answer, number-check result, model calls, cost, status.

**Routing** is ordinary code reading typed fields, never the model's free text:

| After | Condition | Next |
|---|---|---|
| Planner | needs clarification, or unsupported | end with a question, or a decline plus nearest alternative |
| SQL Analyst | guard rejects, or query fails | back to the analyst; counts as a retry |
| Checker | fail, fewer than 2 retries | SQL Analyst, with the specific reason |
| Checker | fail, no retries left | end, saying what could not be verified |
| Number check | fail, first time | Insight Writer once; a second failure ends without the numbers |
| Any | 10 calls or $0.25 reached | end with a clear message |

The longest path is 9 model calls (1 plan, 3 SQL, 3 checks, 2 writes). If the app first has to ask, that adds 1, which reaches the limit of 10 for the question as a whole.

**Missing period (Han, 2026-12-23):** if a question does not say which period it covers, the app asks and offers 2021, 2022, 2023, all three years combined, or each year side by side. It never assumes one. Anything else unclear goes into the same single question.

A clarification ends the run; the user's reply starts a new one that carries the first question. This avoids storing paused graphs.

**Checks done in code**
- *Before the checker model:* metric SQL matches `metrics.yml`, period and filters match the plan, no join that repeats claims, results not empty, rates within 0 to 100%, small groups flagged.
- *Reference check (added in Stage 3a):* code works out every planned metric itself from `metrics.yml` and refuses the analyst's result if any value or group differs.
- *Number check (changed in Stage 3a):* code turns the checked results into numbered facts, including changes between years. The writer refers to a fact by its ID and code puts the number in. A typed number is accepted only if it is exactly a fact's text. Any other digit or number word is refused, and so is a rise described as a fall or a claim about causes.
- *Known gap:* code does not yet check that a number is attached to the right group's name in the text. The table beside it is always built by code.
- *Drivers:* calculated in Python, not by a model. Volume = change in claims x old average. Mix = shift between groups at old group averages. Average cost = change in group averages at new counts. The three add up exactly to the total change.

**SQL safety:** parse with sqlglot; one SELECT; mart views only; no file or system functions; row limit added. DuckDB opens read-only with external access off, extensions off and settings locked. DuckDB has no query timeout, so a timer interrupts at 10 seconds. I tested this lockdown on DuckDB 2.0.1: writes, file reads, `ATTACH`, `COPY`, `INSTALL` and setting changes were all blocked, and the interrupt worked.

### Changes since A1 (version 2, step 1, 2026-12-23)

Requirements and approved decisions are in `docs/requirements-v2.md`. Where this section differs from the text above, this section is right.

```
question -> Planner -+-> approved metric, or part of a rate -> code writes the SQL ----------+-> code checks -> Writer -> number check
                     +-> custom calculation -> SQL Analyst -> code checks -> Checker --------+
                     +-> ask, or decline with a reason that code accepts
```

- **Declining:** a missing metric is never accepted as a reason. The planner must name a data rule from a fixed list, or information the data does not have. Before "the data does not have it" is accepted, the planner has to look a second time.
- **Checks on every result:** rates 0 to 100%, groups add up (claims and dollars), joins repeat no claims, small groups flagged.
- **Extra checks on custom calculations:** claim statuses follow the A3 rules, a year is the service or fill year, members are counted once in averages about members, fraud labels are only counted in total, weekdays are names.
- **Number check:** a number must also be in the same sentence as the name of the group it belongs to.
- **Column guide:** `config/columns.yml` says what every column means. The Planner and Analyst read all of it, the Checker the tables a query uses.
- **Claims and members behind a result** are counted by code (`src/claims/lineage.py`), not by the model.
- **"Which one" questions** can return an ID with its amount. Claims labeled as fraud cannot be listed this way.
- **Cost** means what the plan paid, enforced in code unless the user names another amount.
- **Own SQL:** `uv run claims-sql` runs read-only queries without any model.
- **Limits of this:** a custom calculation has no approved definition to compare with, and the Checker model has passed wrong queries. The code checks catch the kinds of mistake listed here, not every possible one.

### Several steps per question (version 2, step 3, 2026-12-25)

```
question -> Planner -> run_step (code SQL) or custom_sql (Analyst, checks, Checker) -> result back to Planner -> ... -> finish -> Writer -> number check
```

- **Limits:** 5 data steps, 12 model calls and $0.25 a question. The last calls are kept back for writing the answer.
- **Thinks first:** the Planner writes its thinking before it picks an action. Picking first made it grab the nearest metric.
- **Finish** lists every part of the question with the step that answers it. Code refuses a step without a result, and a missing part without a valid reason. Parts that cannot be answered are named in the answer.
- **No stand-ins:** if the user names something specific (copays, units of service, length of stay and so on), a step in the answer has to read that column. Money never answers "how often".
- **A step the Planner rejects** is never used for the answer.
- **Ranking is done by code.** Rates and averages of small groups are left out and named. Ties at the cut-off are shown.
- **Two steps with the same measure:** each number has to share a sentence with the group or year it belongs to.
- **Claim statuses** follow the step, not the whole question, so a question that also mentions denials does not change another part.

### "Why", providers, values and definitions (version 2, step 4, 2026-12-25)

- **Why a cost changed:** `why.py` splits the change between two years into volume, mix and average cost. No model is involved. Text may say "contributed to", never "caused".
- **Providers:** each is shown with specialty and state, and compared with its own specialty. The answer also says who has the most claims.
- **Plain fallback:** for these two, code writes a plain answer. It is shown if the Writer's text fails the number check twice, and goes through the same check.
- **A number must match its words:** the group named in a sentence has to be the group the number covers, and two measures cannot be swapped.
- **Data catalog:** `config/catalog.yml` is generated with `uv run claims-catalog`. Meanings stay in `config/columns.yml`, with a check beside every fact. Tests fail if either no longer matches the data.
- **Values:** both the Planner and the Analyst see every value of text and code columns with 60 or fewer. Code checks each filter value before anything runs and suggests the closest ones.
- **Not in the data** is its own reason to decline, written by code, so it can never come out as $0.
- **Approved definitions in custom SQL:** the Analyst sees every formula. Code recognizes an approved metric by name or by shape and refuses any other formula for it.
- **Retries** show the Analyst its last query, up to 30 rows and every problem at once. If nothing is found, each filter is tried alone first.
- **Join rule, one exception:** the two claims tables may be joined only to count or list different members.
- **A provider "in Texas"** is a provider located there, wherever its patients live (Han, 2026-12-25). `provider_state` is where the provider is, `state` is where the member lives. Code refuses the wrong one.
- **Spending:** Han approved the full $10 on 2026-12-25. It stays the hard cap.
- **"Within N days of"** means from the same day up to N days after it (Han, 2026-12-25).

### Follow-ups (version 2, step 5, 2026-12-25)

- **How it works:** the Planner first writes the follow-up as a full question, using the last question, its settings and its answer. The user sees it as "I read this as: ...". It is one small extra call, not a new agent.
- **Only that part changes:** code compares the full question with the last one. A dropped group, a changed period or a name nobody mentioned is refused. When the follow-up only names a group or a year, the plan must also match the last one in everything else.
- **New questions** go through exactly as typed. If a follow-up cannot be read after two tries, the app asks for a full question.
- **Period:** the last period is kept. If nobody has named one, the app asks.
- **Memory:** only the last question and answer, and only while the terminal session is open.
- **Small groups:** a rate or average of a group that is too small to rank cannot be called highest or lowest in the text either.
- **Age limits:** "over 65" leaves out members who are exactly 65, so it uses age and not age bands.

### Full test (version 2, step 6, started 2026-12-25)

- **How to run it:** `tests/exam/run.py main 2`, then `rewordings`, then `tests/exam/extra.py`. Numbers are scored by code against the locked answers. The answers are also read, because scoring misses some wrong wording.
- **Plain fallback for every question** (Han, 2026-12-25): if the Writer's text fails twice, code's own plain sentences are shown, after the same check.
- **More wording checks:** "most" and "highest" must be true within the step, a gap in one measure cannot be told as another, and a level cannot be told as a change.
- **Cost** without "medical" always means medical plus pharmacy. Code refuses the wrong one.
- **Comparisons are worked out by code** (Han, 2026-12-26): for a table split two ways, such as payer type and sex, code tells the Writer which side is
  higher for each group. The model still writes the answer. On 12 test tables, false comparisons went from 3 to 0. GLM 5 alone still made 3.
- **Custom SQL:** lists joined with nothing linking them are refused, a percent must be out of 100, and "top 10%" is a count of members.
- **Plans:** code puts small slips right (a repeated filter, a missing second year) instead of refusing them. "Best" or "worst" gets a question back.
- **Results on 2026-12-26 with Qwen3 235B:** 12 of 12 twice ($0.08 a run), 22 of 24 new rewordings (`tests/exam/fresh.yml`, $0.18), practice 35 of 35 ($0.27).
  The first run of the 12 questions scored 9. The older rewordings scored 21 three times, and 18 once the answers were read.
- **"Which year was highest, and why"** explains that year against the other year closest to it in cost.

## 3. Data model

| Layer | Contents |
|---|---|
| raw | Five tables, all text, plus file name, load time, SHA-256 |
| clean | Typed; money as DECIMAL; codes as text; `age_band` fixed; "None" to NULL in `fraud_pattern_type` only; quality flag columns |
| mart | `dim_member`, `dim_provider`, `dim_denial_code`, `fact_medical_claim`, `fact_pharmacy_claim`, `member_month` |

Not in the mart: zip, `plan_id`, prescriber and pharmacy NPI, `nucc_taxonomy`, `auth_number`, `ccw_*` flags, fraud pattern details, adherence. `fraud_label` stays, for counting only.

The expected files are pinned by dataset revision and SHA-256. Load time is excluded when checking that two builds are identical.

## 4. Models

Han's decision, 2026-12-23: **Qwen3 235B on Amazon Bedrock** for every agent. AWS refused Claude Haiku 5.5 and GPT-6 Luna on this account. The failures, and tests of six other models, are in `docs/aws-log.md`.

- **ID:** `qwen.qwen3-235b-a22b-2507-v1:0`, called in `us-east-2`. Settings, prices and limits are in `config/models.yml`.
- **Price** per million tokens, input / output: $0.22 / $0.88 (AWS price list).
- **How it is called:** boto3 and Bedrock's Converse API with a strict JSON reply format, temperature 0, an output limit on every call, and no hidden automatic retries.
- The ledger assumes one token per byte of input, which overestimates, then records the real usage from the reply.
- **If its SQL is not good enough:** compare other models from any provider for the SQL Analyst only, on practice questions. Han picks.

## 5. Infrastructure

### Local

| Item | Proposal | Alternative | Cost | Reason |
|---|---|---|---|---|
| Computer | Your Mac (Apple silicon, macOS 15.3.1, 16 GB) | Docker | $0 | Nothing here needs a container |
| Python | 3.12 (already on the Mac through uv) | 3.13 | $0 | LangGraph lists 3.11 to 3.13. The Mac's default is 3.15, so the project pins its own |
| Packages | uv 0.14 with a lock file (already installed) | pip + venv | $0 | Same versions on Mac and server |
| Libraries | langgraph 1.3, boto3 1.45, duckdb 2.0, streamlit 1.69, sqlglot 30, pydantic 2, pyyaml, altair 6, pytest | pandas charts, no parser | $0 | Smallest set that covers the brief. Skip releases under a week old when locking |
| Database | `data/claims.duckdb`, git-ignored, rebuilt by command | Postgres | $0 | One file, no server |
| Logs | `logs/runs.jsonl`, `logs/spend.jsonl`, git-ignored | SQLite | $0 | Readable and easy to copy |
| Model access | Your `claims-admin` sign-in: temporary, no key stored | A Bedrock API key in `.env` | $0 | Nothing secret in the project. Sign in again when it expires |
| Telemetry | LangSmith tracing and Streamlit usage stats off | leave on | $0 | Nothing leaves the machine except model calls |

### AWS (the first direction, replaced)

**Replaced on 2026-12-25 by [aws-plan.md](aws-plan.md):** the claims are in PostgreSQL on Amazon RDS instead of a file on the server, and people sign in instead of using a passcode. The table below is kept as the record of A1.

| Item | Proposal | Alternative | Cost | Reason |
|---|---|---|---|---|
| Service | Lightsail, one Ubuntu server | EC2 | see below | Fixed price, few parts |
| Size | 2 GB, 2 vCPU, 60 GB | 1 GB at $7 a month | $12 a month, billed hourly: **about $2.71 for 7 days** | Streamlit, DuckDB and Python together are tight in 1 GB |
| Region | `us-east-2` | `us-east-1` | $0 | Assigned to the account |
| Address | Static IP | default IP | $0 while attached; $0.005 an hour if left unattached | Survives a restart |
| HTTPS | Han has no domain, so: a free IP-based hostname (such as sslip.io) + Caddy, automatic certificate | A Let's Encrypt certificate for the bare IP, valid about 6 days so it must renew mid-week; or buy a domain | $0 | No purchase needed. Not tested yet; exact choice shown at A9 |
| Running the app | uv + systemd | Docker | $0 | Fewer parts |
| Access | Passcode; 10 questions per session; ports 80 and 443 public; SSH from your address only | Login accounts | $0 | A refresh starts a new session, so I also suggest **100 questions a day in total** (new) |
| Model access on server | A separate AWS user that can only call the approved models. You create its key by hand, put it on the server over SSH, and delete it at teardown | A Bedrock API key with an expiry date | $0 | A Lightsail server cannot use your sign-in. The key never enters Terraform state |
| Terraform state | Local file, git-ignored | S3 bucket | $0 | One operator, one week. Losing the file means deleting by hand |
| Budget alert | $10, Lightsail and this project's Bedrock use, before credits. A tagged Bedrock inference profile can separate it from the other project; settled at A9 | Account-wide | $0 | As in section 12 of the brief |
| Log backup | Copied to your Mac daily and before teardown | Snapshots, $0.05 per GB-month | $0 | Snapshots outlive the server |
| Delete date | 7 days after the server is created; exact date set at A9 | Monthly | - | Deletion is what limits the cost |

Checked in current AWS docs:
- Lightsail's old free trial is gone, so the week is paid from your credit.
- A stopped server still costs money.
- The Free plan ends, and the **account closes**, after 6 months or when credit runs out. That would also stop CompanyKnowledgeAssistant.

### Diagrams

```
LOCAL                                      HOSTED (one week)

Browser                                    Browser
  | localhost                                | HTTPS + passcode
Streamlit -> graph -> Bedrock        Caddy -> Streamlit -> graph -> Bedrock
               |                                                  |
          claims.duckdb, logs/                              claims.duckdb, logs/
                                                                  |  daily copy
                                                             your Mac
```

### Early AWS check: result (2026-12-23)

- All five commands work. Free plan, active, **$140 credit left, plan ends 2027-04-30**. The hosted week must finish before then.
- Quotas for the newest Claude models are 0. GPT-6 Luna's is 4 million tokens a minute, but it needs a model agreement before first use. Luna was later refused as well; see `docs/aws-log.md`.

Commands used (free, create nothing):

Run these in the Mac Terminal app, one at a time. Do not paste account numbers here. The `claims-admin` profile does not exist on this Mac yet; the first command creates it.

| # | Command | You should see |
|---|---|---|
| 1 | `aws configure set region us-east-2 --profile claims-admin` | Nothing |
| 2 | `aws login --profile claims-admin` | A browser sign-in, then success |
| 3 | `aws sts get-caller-identity --profile claims-admin` | Your account number. Check it is the right account |
| 4 | the `get-bundles` command below | At least one bundle with 2.0 GB and 12.0 |
| 5 | the `get-account-plan-state` command below | Plan type, credit left, end date |

```
aws lightsail get-bundles --region us-east-2 --profile claims-admin --query "bundles[?price==\`12.0\`].[bundleId,ramSizeInGb,price]"
aws freetier get-account-plan-state --region us-east-1 --profile claims-admin --query "[accountPlanType,accountPlanStatus,accountPlanRemainingCredits.amount,accountPlanExpirationDate]"
```

The plan must end after the hosted week does. Command 4 shows that Lightsail answers, not that the Free plan allows creating a server; that is only certain at apply.

### PostgreSQL, updates, sign-in and monitoring (2026-12-25)

| Part | How it works |
|---|---|
| Data | `claims-publish` copies the finished tables into PostgreSQL. The app reads them there with a login that can only read. Without `CLAIMS_DATABASE_URL` it uses the local file |
| Catalog | Published in the same step as the data, in the table `mart.about`, with the column meanings and formulas. The app checks the version before every question, so data and catalog cannot differ. `claims-publish --back` returns both |
| New data | `claims-update --from FOLDER` lists what changed and changes nothing. `--approve` builds a trial copy, checks it, then replaces the current one. A renamed or removed column in use, a wrong type, a new claim status or a new year stops it |
| Speed | The Writer starts while the Planner is still confirming that the steps are enough. The draft is used only if the Planner finishes with exactly those steps, and goes through every check. A repeated question on the same data is answered from memory |
| Sign-in | Streamlit's own sign-in with an outside service. Only invited, verified email addresses come in. If the database is not on the same computer and sign-in is not set up, the page stays closed |
| Run log | Each question goes to `ops.run`, with a login that can add and read but not change or delete. It holds a short code for the person, not the email address |
| Monitoring | An admin page, a "Looks wrong" button, and `claims-health`, which ends with an error when a check fails |
| Release | `scripts/check.py --scored` must say "Ready to release". GitHub runs the same tests on each push once there is a GitHub copy |

### API, queue and workers (2026-12-26)

```
program -> API (saves the question, gives an id at once) -> ops.queue in PostgreSQL <- workers -> Assistant.ask() -> answer saved in the row
```

| Part | How it works |
|---|---|
| API | `src/claims/api.py`. Each program has its own key and daily limit, and sees only its own questions. Only the key's fingerprint is kept |
| Queue | `src/claims/queue.py`. No SQS: the rows are needed anyway, and PostgreSQL holds them easily. The caller with the fewest questions in progress goes first |
| Workers | `src/claims/worker.py`. `--workers N` sets how many questions are answered at once. More copies may run. A stop lets each finish its question |
| A worker disappears | After 5 minutes without a sign of life the question goes to another worker, 3 tries at most. A late answer from the first is refused |
| The AI is too busy | The question goes back with a pause of 10, 20, 40, 80 seconds, 5 tries at most, and that worker rests too, so the load falls |
| Same question again | Waits while it is being answered, then gets the same answer free. This memory is per worker program and is lost when it stops |
| Money | Every call still passes the $15 limit. When it is used up, questions fail at once and are not tried again |

Not done: hosting it (needs a yes, a service on the server and a password for `claims_queue`), workers on several servers (the spending record must first move to PostgreSQL), and removing old rows from the queue.

Known limit: after new data is taken into use, the locked expected answers belong to the old data, so their tests fail until new ones are worked out and approved.

## 6. Repo layout

```
config/       metrics.yml, models.yml, denial_codes.csv
src/claims/   ingest/  agents/  safety/  drivers.py  checks.py  ledger.py  cli.py
app/          streamlit_app.py (the page; which chart to draw is decided in src/claims/chart.py)
tests/        unit/  safety/  answers/ (locked SQL and results)
profiling/    profile.py
infra/        Terraform (Stage 6)
docs/         design.md, approvals.md, aws-log.md
```

`src/claims` never imports Streamlit or anything in `tests/answers`; a test enforces both.

## 7. Tests

| Kind | Covers | Model cost |
|---|---|---|
| Ingestion | Counts, keys, checksums, two builds identical | $0 |
| Unit | Metrics, drivers add up, number check catches a planted wrong number, routing, limits; uses fake model replies | $0 |
| SQL safety | Writes, several statements, raw tables, file functions, hidden columns, slow query | $0 |
| 10-question set | Scored by code, twice in a row | Real calls |
| Separate tests | Ambiguous, delete request, zip-level, injection, off-topic | Real calls |

## 8. Cost

Measured in Stage 3a: **$0.0012 to $0.0017 a question**, so a run of 10 questions should cost about 2 cents.

- Before each call, the ledger reserves that call's highest possible cost and refuses to pass $0.25 a question or $10 in total. It stops at $5 and at $8 to ask you.
- A test run is refused if its highest possible cost would pass the cap.
- **Bedrock has no prepaid limit, so the $10 cap is enforced only by our own code.** AWS budget alerts arrive hours late and stop nothing. On the Free plan a runaway bug would use up the shared credit and close the account, not charge a card. The ledger is therefore saved to disk, fails closed, and is tested before any real call.
- Spending is recorded in `logs/spend.jsonl`. It opened at $0.20 to cover the model tests made before the ledger existed.

## 9. Risks

| Risk | Handling |
|---|---|
| The model writes wrong SQL | Metric SQL supplied, reference check, retries, then a comparison of other models; you choose |
| Checker approves a wrong answer | Code checks run first; the test set is scored without a model |
| App tells a story about random data | Chance caveat (D7), no causal wording, no code-based root causes |
| Hosted app is overused | Passcode, session and daily limits, the $10 ledger cap |
| Server or IP left running | Fixed delete date, `terraform destroy`, then a check that all is gone |
| Shared AWS credit runs out, closing the account and stopping CompanyKnowledgeAssistant | Ledger cap, daily limit; credit checked again at A5, A7 and A9 |
| AWS stops offering the model on this account | It answers today; five others also answered and are listed in `docs/aws-log.md` |
| Non-commercial license | Attribution and synthetic-data notice in the app and README |

## 10. Decisions for A1

1. Local setup, architecture and repo layout as above.
2. AWS direction as above.
3. GPT-6 Luna on Amazon Bedrock for all four agents (replaced by Qwen3 235B on 2026-12-23); $10 model cap; about $3 for AWS.
4. Two additions that are not in the brief: the chance caveat (D7) and the 100-questions-a-day limit.
5. The working assumptions D1 to D4, with final definitions at A3.

Answered: Han has no domain for this (2026-12-23).

GPT-6 Luna was refused on this account, so Qwen3 235B replaced it (2026-12-23).
