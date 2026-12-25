# Data-quality report

Written by `uv run claims-build`. Do not edit by hand.

Dataset revision `7309ddb30e67468748b7aa9182d8517fe28c2f9c`. Build fingerprint `b3d531f15a4b452e`: the same data and code always give the same value.

**All blocking checks passed:** checksums, row and column counts, unique and complete keys, every claim and adherence row has a member, all dates and numbers valid, no unexpected status, payer or network values, every denial code has a description, no rows lost.

## Rows

| Table | Rows |
| --- | ---: |
| clean.adherence | 10,627 |
| clean.denial_codes | 10 |
| clean.medical_claims | 12,845 |
| clean.members | 500 |
| clean.pharmacy_claims | 18,310 |
| clean.providers | 150 |
| mart.dim_denial_code | 10 |
| mart.dim_member | 500 |
| mart.dim_provider | 150 |
| mart.fact_medical_claim | 12,845 |
| mart.fact_pharmacy_claim | 18,310 |
| mart.member_month | 18,000 |
| raw.adherence | 10,627 |
| raw.medical_claims | 12,845 |
| raw.members | 500 |
| raw.pharmacy_claims | 18,310 |
| raw.providers | 150 |

## Warnings: medical claims

These rows are flagged and kept.

| Check | Rows | Share |
| --- | ---: | ---: |
| Service date outside enrollment | 0 | 0.0% |
| Service ends before it starts | 0 | 0.0% |
| Adjudicated before the service started | 0 | 0.0% |
| Adjudicated before the service ended | 36 | 0.3% |
| Paid above allowed | 0 | 0.0% |
| Allowed above billed | 0 | 0.0% |
| Member cost above allowed | 1,569 | 12.2% |
| Paid + member cost does not equal allowed | 2,674 | 20.8% |
| Denied, but has a paid amount | 0 | 0.0% |
| Denied, but has a member cost | 1,025 | 8.0% |
| Pended, but has a paid amount | 404 | 3.1% |
| Provider not in the provider file | 0 | 0.0% |
| Network status differs from the provider record | 0 | 0.0% |
| Specialty differs from the provider record | 0 | 0.0% |

## Warnings: pharmacy claims

| Check | Rows | Share |
| --- | ---: | ---: |
| Fill date outside enrollment | 0 | 0.0% |
| Paid before the fill | 0 | 0.0% |
| Copay above the gross amount | 1,495 | 8.2% |
| Plan paid is not gross - copay - DIR fees (floored at 0) | 0 | 0.0% |

## Values changed during cleaning

- `age_band` blank for age 0, set to `0-17`: 2 members.
- `fraud_pattern_type` text "None", set to NULL: 12,198 claims.

## Totals

Medical claims by service year, all statuses:

| Year | Claims | Billed | Allowed | Paid | of which Pended |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2021 | 4,280 | 7,243,693.01 | 4,162,389.78 | 3,352,363.25 | 125,440.48 |
| 2022 | 4,263 | 7,162,995.08 | 4,094,693.49 | 3,302,425.00 | 149,221.84 |
| 2023 | 4,302 | 6,847,520.72 | 3,918,140.18 | 3,128,627.52 | 132,050.34 |

Pharmacy claims by fill year. Plan paid is after DIR fees:

| Year | Claims | Gross | Copay | DIR fees | Plan paid |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2021 | 6,170 | 4,307,030.16 | 185,483.00 | 201,357.65 | 3,959,382.01 |
| 2022 | 6,139 | 4,171,474.06 | 183,198.00 | 195,761.73 | 3,830,206.16 |
| 2023 | 6,001 | 4,263,268.33 | 182,563.00 | 200,312.83 | 3,918,532.01 |

Medical claims by status:

| Status | Claims | Billed | Paid | Member cost |
| --- | ---: | ---: | ---: | ---: |
| Paid | 10,511 | 17,517,726.85 | 8,850,958.52 | 1,206,881.82 |
| Denied | 1,286 | 1,954,872.60 | 0.00 | 139,317.15 |
| Adjusted | 542 | 996,176.01 | 525,744.59 | 57,169.09 |
| Pended | 506 | 785,433.35 | 406,712.66 | 50,582.27 |

Member months:

| Year | Member months |
| --- | ---: |
| 2021 | 6,000 |
| 2022 | 6,000 |
| 2023 | 6,000 |
