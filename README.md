# Claims Insights

Ask a question about healthcare claims in plain English. Get the answer, a chart, and the SQL behind it.

![An answer in the app, with its chart and table](docs/screenshot.jpg)

**You ask:** Why did pharmacy cost change from 2021 to 2022?

**It answers:** Pharmacy paid was $129,176 lower in 2022 than in 2021. The largest contributor was pharmacy mix (share of prescriptions in costlier drug classes), which made it $141,939 lower.

## Run it

You need a Mac or Linux computer, [uv](https://docs.astral.sh/uv/) (it installs Python 3.12 for you), and an AWS account, signed in, that can use Amazon Bedrock (it runs the AI model). In this folder:

```
uv sync
uv run claims-build
uv run python -m claims.ledger start 0
export AWS_PROFILE=your-profile-name
uv run streamlit run app/streamlit_app.py
```

The third command starts a record of AI costs. The app stops at $15, set in `config/models.yml`.

Run the tests (free): `uv run pytest`

API for other programs: [docs/api.md](docs/api.md)

## How it works

```
question -> Planner -> SQL Analyst -> Checker -> Writer -> answer
               |                                   ^
               +------- approved metrics ----------+
```

1. One agent (an AI model with one job) plans the answer.
2. If an approved metric fits, ordinary code writes the SQL. If not, a second agent writes a read-only query.
3. A third checks that query and sends mistakes back.
4. A fourth explains the result.

Before you see the answer, ordinary code checks its numbers against the query results.
More detail: [docs/design.md](docs/design.md)

**Hosting:** ran on AWS in December 2026 (Lightsail, PostgreSQL on RDS, Cognito sign-in), built with Terraform in `infra/`. Now switched off to save cost.

## Results

| | |
|---|---|
| Test questions correct | 12 of 12 |
| The same questions in new words | 21 of 24 |
| Cost per question | about $0.007 |
| Time per question | about 11 seconds |

## Limits

- The data is synthetic: 500 made-up members, 2021 to 2023. It says nothing about real patients or costs.
- It will not explain or predict fraud, because the fraud labels in the data are random.
- The numbers are checked, but a sentence about them can still be wrong. Compare it with the table.

Data: HLT-008 sample by XpertSystems.ai, CC-BY-NC-4.0, non-commercial use only.
