# AWS log

Errors met, with cause and fix. No account numbers or secrets.

## 2026-12-23: newest models refused on Bedrock

- **Calls:** Claude Haiku 5.5 (Han, 403) and `global.openai.gpt-6-luna` (Converse), from `us-east-2`.
- **Error (Luna):** `AccessDeniedException ... openai.gpt-6-luna is not available for this account. You can explore other available models on Amazon Bedrock. For additional access options, contact AWS Sales`
- **Cause:** AWS restricts these models for this account. Haiku 5.5 has a quota of 0. Luna's quota is 4 million tokens a minute and it was still refused, so **a quota above 0 does not prove access. Only a real call does.**
- **Fix:** use a model that answers a real call. Results below.

## 2026-12-23: which models answer, and return valid JSON

Ten identical requests each, asking for a reply in a fixed JSON format. Prices are per million tokens, from the AWS price list for `us-east-2`.

| Model | Valid JSON | Average time | Price in / out |
|---|---|---|---|
| Qwen3 235B | 10 of 10 | 1.4 s | $0.22 / $0.88 |
| Mistral Large 3 | 10 of 10 | 0.7 s | $0.50 / $1.50 |
| DeepSeek V3.2 | 10 of 10 | 3.1 s | $0.62 / $1.85 |
| Qwen3 Coder 480B | 10 of 10 | 0.8 s | price not found |
| gpt-oss-120b | **1 of 10** | 1.2 s | $0.15 / $0.60 |
| Nova 2 Lite | rejects the JSON setting | - | $0.30 / $2.50 |

This tests the reply format only, not whether the SQL is right. Total cost: about one cent.

## 2026-12-25: first `terraform apply` stopped after 11 of 18 resources

- **Error:** `InvalidInputException: Some names are already in use: claims-insights`, for the Lightsail server and the fixed address.
- **Cause:** in Lightsail, keys, servers and addresses may not share a name. The key was created first and took it. `validate` and `plan` do not check this.
- **Fix:** the server is now `claims-insights-server` and the address `claims-insights-address`. The 11 resources already created, including the database, stay as they are.

## 2026-12-26: the app was installed, but the alarm stayed on

- **Symptom:** the page worked, and CloudWatch had no "Healthy" signal at all.
- **Cause:** the health check opens the spending record for writing, to lock it. Its service had read-only access, so it crashed before sending anything.
- **Fix:** the service may write in `/opt/claims/shared`, and a record that cannot be opened is reported as a failed check.
- **Then:** `NoRegionError`. The AWS library reads `AWS_DEFAULT_REGION`, not `AWS_REGION`. The region now comes from `config/models.yml`, and the test uses the real library.
