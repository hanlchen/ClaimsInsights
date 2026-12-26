# AWS plan for A9

Status: approved by Han (A9), created on 2026-12-25 (18 resources), and **deleted by 2026-12-26**. Nothing that costs money is left. To bring it back, see "Down and up again" below.

## What it creates

| Part | What | Cost for 7 days |
|---|---|---|
| Server | Lightsail, 2 GB, Ubuntu, `us-east-2`, with a fixed address | $2.71 |
| Database | PostgreSQL 17 on RDS, smallest size, 20 GB, encrypted, not reachable from the internet | $3.22 |
| Sign-in | Amazon Cognito, by invitation only | $0: free up to 10,000 users a month |
| Alerts | One CloudWatch alarm and one SNS email topic | $0 to about $0.10 |
| Budget alert | Email at $5 and $10, before credits, for Lightsail and RDS | $0 |
| AWS user for the server | May call the one model and report its health. Nothing else | $0 |
| **Total** | | **about $6, from credit** |

Model use is separate. The spending limit of $15 counts everything since the start, so check what is left before the week begins.

## How it fits together

```
Browser --HTTPS, sign-in--> Lightsail server (Caddy, app) --private--> RDS PostgreSQL (claims, run log)
                                   |--> Bedrock (one model)
                                   |--> every 5 minutes: "healthy" --> alarm --> email
```

- **Address:** a free name made from the server's address, such as `1-2-3-4.sslip.io`, with an automatic certificate.
- **If the server goes silent**, the alarm treats that as unhealthy and sends the email within about 15 minutes.
- **SSH** is open only to Han's address.

## What Han does by hand

1. Sign in: `aws login --profile claims-admin`
2. Let Lightsail reach the database's network: `aws lightsail peer-vpc --region us-east-2 --profile claims-admin`. This is a setting for the whole account and region. It opens nothing by itself; the database still accepts only this server.
3. Run `terraform plan`, read it, then `terraform apply`. Type the database password when asked. It is not stored in the Terraform state.
4. Create the server user's key and put it on the server. Set the passwords of `claims_reader` and `claims_logger`.
5. Invite people in Cognito, and confirm the alert email.

## Good to know

- On the server, the sign-in settings must include `client_kwargs = { prompt = "login" }`, so that signing in again after signing out asks for the password. To be tested on the server.
- The sign-in client's secret will be in the local Terraform state file. Git ignores that file. Do not share it.
- **Not tested yet:** whether the Free plan allows each part, Cognito with this page (sign-in was tested with a stand-in service), and PostgreSQL 17 (local tests ran on 14).
- `uv run python scripts/hosted.py install` installs the app; `release`, `back`, `data` and `invite EMAIL` run it afterwards.
- Limits for people who sign in: 10 questions per visit and 100 a day in total.

## If more people use it

| Step | When | What changes |
|---|---|---|
| 1. Bigger server | The page feels slow | 4 GB instead of 2 GB. No code change |
| 2. Higher model quota | AWS answers "too many requests". Seen at about 3 test scripts at once | Ask AWS. This limit is likely to come before the server's |
| 3. Several servers | One is not enough, or it must stay up when one fails | A load balancer in front. The spending record must first move from a file to PostgreSQL. The claims and run log are already shared |

## Down and up again

**Down** (stops all cost): `uv run python scripts/hosted.py down`, then `terraform destroy` in `infra/`. The first saves the question log and AI spending to `logs/hosted/`, switches the app off and deletes the server's AWS key.

**Up** (about 15 to 20 minutes): `terraform apply` in `infra/`, then `uv run python scripts/hosted.py install`.

| Comes back by itself | Changes or is gone |
|---|---|
| The app, claims data, catalog, limits and alerts | The web address: it contains the server's number |
| The AI spending so far, so the $15 limit holds | Invited people, who must be invited again |
| | The alert email needs its link clicked again |
| | Old questions stay on the Mac and do not return to the Monitoring page |

The network link (`peer-vpc`) may stay. It costs nothing.
