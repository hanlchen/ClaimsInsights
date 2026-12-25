# Metric definitions

The definitions themselves, with their SQL, are in `config/metrics.yml`. This page explains them.

Status: **approved (A3), 2026-12-23.**

Every example uses the same small group: the **88 Texas members in 2021**. They had 794 medical claims:

| Status | Claims | Billed | Plan paid | Member cost | Days to decision, added up |
|---|---:|---:|---:|---:|---:|
| Paid | 654 | $1,143,128.45 | $583,431.92 | $74,975.36 | 16,394 |
| Adjusted | 36 | $71,234.96 | $36,011.44 | $2,602.99 | 891 |
| Denied | 81 | $144,572.41 | $0.00 | $7,936.59 | 2,131 |
| Pended | 23 | $20,716.16 | $10,843.04 | $2,375.87 | 686 |

## Denials

| Metric | Definition | Worked example |
|---|---|---|
| Denial rate | Denied / (Paid + Denied + Adjusted). Pended left out | 81 / (654 + 81 + 36) = 81 / 771 = **10.51%** |
| Denied dollars | Billed amount on denied claims | **$144,572.41** |
| Average days to adjudicate | Average days from service start to decision. Pended left out | (16,394 + 891 + 2,131) / 771 = **25.18 days** |

## Cost

| Metric | Definition | Worked example |
|---|---|---|
| Medical paid | Plan paid on medical claims. Pended left out | $583,431.92 + $36,011.44 + $0 = **$619,443.36** |
| Pharmacy paid | What the plan paid for prescriptions. Copays and DIR fees are already taken off | **$798,857.38** |
| Total cost of care | Medical paid + pharmacy paid | $619,443.36 + $798,857.38 = **$1,418,300.74** |
| Member months | Members enrolled on the first of each month, added up | 88 members x 12 months = **1,056** |
| Medical cost per member per month | Medical paid / member months | $619,443.36 / 1,056 = **$586.59** |
| Pharmacy cost per member per month | Pharmacy paid / member months | $798,857.38 / 1,056 = **$756.49** |
| Total cost per member per month | Total cost / member months | $1,418,300.74 / 1,056 = **$1,343.09** |
| Medical member cost | Deductible + copay + coinsurance on paid and adjusted claims | $74,975.36 + $2,602.99 = **$77,578.35** |

## Use of care

| Metric | Definition | Worked example |
|---|---|---|
| ER visits | Different member + service date pairs with an ER claim, any status | **28** |
| ER visits per 1,000 members | ER visits x 12,000 / member months | 28 x 12,000 / 1,056 = **318.18** |
| Inpatient admissions | Different member + service date pairs with claim type `Institutional-IP`, any status | **124** |
| Inpatient admissions per 1,000 members | Admissions x 12,000 / member months | 124 x 12,000 / 1,056 = **1,409.09** |

The 12,000 turns a monthly figure into a yearly one (12 months) for 1,000 members.

## Added 2026-12-24 (approved by Han)

| Metric | Definition | Worked example |
|---|---|---|
| Denied claims | Medical claims that were denied | **81** |
| Claim count | All medical claims, whatever their status | 654 + 36 + 81 + 23 = **794** |
| Cost per claim | Medical paid / claims, pended left out of both | $619,443.36 / 771 = **$803.43** |
| Claims per member | Claim count / member months x 12. Includes members with no claims | 794 / 1,056 x 12 = **9.02** a year |

## Rules for every metric

- Dates mean service date (fill date for pharmacy) unless the user says otherwise.
- If a question does not give a period, the app asks for one (2021, 2022, 2023, all three years combined, or each year side by side). It never picks one itself.
- Claims labeled as fraud stay in the totals.
- Groups with fewer than 30 claims or 10 members get a warning and are not ranked.
- When denial rates are compared between groups, a chi-square test runs in code. If the p-value is 0.05 or higher, the answer adds "Differences this size could be chance."
- "3 or more chronic conditions" uses the `n_chronic_conditions` column.
- Costs are never added up after a join that repeats claims. Each part of a ratio is worked out on its own table first.

## Where this differs from the brief

| # | Change | Effect |
|---|---|---|
| 1 | Pharmacy paid is described as **after** DIR fees, not before. The sum is the same | Label only |
| 2 | Pended claims are left out of **medical paid** | 2021 to 2023: $9,376,703 instead of $9,783,416. Medical cost per member per month falls by $21 to $25 |
| 3 | Pended claims are left out of **average days to adjudicate** | 25.52 days either way |
| 4 | **Medical member cost** added, leaving out denied and pended claims | New metric |
| 5 | ER visits and inpatient admissions listed as counts as well as rates | Needed to work out the rates |
