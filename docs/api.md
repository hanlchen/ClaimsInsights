# Let other programs ask (API)

Needs the data in PostgreSQL (`claims-publish`, which also makes the queue and its login `claims_queue`), and `CLAIMS_DATABASE_URL`, `CLAIMS_LOG_URL` and `CLAIMS_QUEUE_URL` set. It runs on this computer only.

```
uv run claims-api key my-program --per-day 500    # shows the key once. Needs CLAIMS_OWNER_URL
uv run claims-worker --workers 3                  # answers the questions
uv run claims-api                                 # port 8502

curl localhost:8502/questions -H "Authorization: Bearer KEY" -d '{"question": "What was the total cost in 2023?"}'
curl localhost:8502/questions/1 -H "Authorization: Bearer KEY"
```

A `clarify` answer is a question back. Reply with `{"question": "2023", "reply_to": 1}`. A follow-up works the same way.
