# Requirements, version 2 (Han, 2026-12-23)

These replace the matching parts of `BUILD_INSTRUCTIONS.md`. Ingestion, SQL safety, the $10 cap, asking for a missing period and checking every number all stay.

1. **Routing**, in this order: (a) an approved metric; (b) the top or bottom number of an approved rate; (c) SQL Analyst then Checker, if the columns exist, labelled "custom calculation" with the SQL shown; (d) decline, only if the columns do not exist or a data rule forbids it, saying which. Code rejects a decline whose only reason is a missing metric.
2. **SQL.** Code builds the SQL for approved metrics. The Analyst and Checker run only for custom calculations. Checks on every result: groups add up to the total, rates are 0 to 100%, joins repeat no claims, small groups flagged.
3. **Multi-step planner.** Plan a step, run it, look at the result, decide the next. At most 5 data steps, 12 model calls and $0.25 a question. Later steps can use earlier results. A step has action, metric, group_by, filters, period, rank and reason. Actions: run_step, custom_sql, ask_user, decline, finish. Before finish, list each part of the question and the step that answers it; run another step for a missing part, or say it could not be answered.
4. **Follow-ups.** Keep the previous request. "What about Medicaid only?" changes only that part.
5. **Writer.** Gets the question, steps with reasons, results, definitions and warnings. Never raw tables. Code checks every number.
6. **Answer rules.** Cost = paid amount, medical + pharmacy. Provider cost = medical only. Say which was used. "Highest claims" = paid dollars, and also say who leads by claim count. Provider = rendering provider, shown with specialty, state and NPI. If compared providers differ in specialty, say so and compare each with its own specialty. "Why" questions: one tested function splits the change into volume, average cost and mix. "Contributed to", never "caused".
7. **New metrics (need approval):** denied claims, claim count, cost per claim, claims per member.
8. **New tests (answers need approval).** Question 11: "What year had the highest claim cost, and what caused it?" Question 12: "Which provider has the highest claims, and how does it compare with the second highest?" Hosting needs 12 of 12, twice in a row. Two rewordings of each question, run only on the passing runs; at least 22 of 24 must match. Must also answer "How many claims were denied?", one custom calculation and two follow-ups. Never put test questions or answers in prompts or code.

## Order (approved)

1. Routing and SQL. Stop and show two traces.
2. New metrics, and the answers to 11 and 12, for approval.
3. Multi-step planner.
4. "Why" function, answer rules, writer.
5. Follow-ups.
6. Full testing.

## Decisions where points conflicted (approved)

1. Cost per claim divides by settled claims only, as question 9 already does.
2. "Claims" means medical claims unless the user says pharmacy. The answer says so.
3. The app keeps asking when no period is given. Follow-ups keep the earlier period.
4. Question 11 explains the gap between 2021 and 2022, the next highest year.
5. Totals for small groups may be ranked, with a warning. Rates and averages may not.
6. "Groups add up" is checked for claim counts and dollars, not for rates, averages or distinct members.
7. A custom calculation also states the assumptions it made.
