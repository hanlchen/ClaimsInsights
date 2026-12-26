"""The only place that calls a model. Every call is limited, priced and written to the ledger first."""

import json
import os
import re
import time
from dataclasses import dataclass, field

import yaml
from pydantic import BaseModel, ValidationError

from claims.ledger import Ledger
from claims.metrics import ROOT

MODELS_FILE = ROOT / "config" / "models.yml"
OVERHEAD_TOKENS = 500  # allowance for what the service adds around our text
NOT_BILLED = {"ThrottlingException", "ValidationException", "AccessDeniedException", "ResourceNotFoundException",
              "ExpiredTokenException", "UnrecognizedClientException", "ServiceUnavailableException"}


# The sign-in is checked on this computer before anything is sent, so these cost nothing.
NOT_SIGNED_IN = re.compile(r"Login|Credential|SSO|TokenRetrieval|ProfileNotFound")


class LimitReached(Exception):
    """This question used up its calls or its money."""


class ModelFailed(Exception):
    """The model could not be reached, or did not return a usable reply."""


class NotSignedIn(ModelFailed):
    """Nothing was sent, because the AWS sign-in has expired."""


@dataclass
class Usage:
    """What one question has used so far."""
    calls: int = 0
    dollars: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    log: list = field(default_factory=list)
    ahead: tuple | None = None  # an answer being written in advance


def load_config() -> dict:
    return yaml.safe_load(MODELS_FILE.read_text())


def json_schema(reply_type: type[BaseModel]) -> dict:
    """The reply format without $ref, with every field required and no extra fields."""
    schema = reply_type.model_json_schema()
    shared = schema.pop("$defs", {})

    def tidy(x):
        if isinstance(x, list):
            return [tidy(i) for i in x]
        if not isinstance(x, dict):
            return x
        if "$ref" in x:
            return tidy(shared[x["$ref"].split("/")[-1]])
        x = {k: tidy(v) if k != "properties" else {n: tidy(p) for n, p in v.items()}
             for k, v in x.items() if k not in ("title", "default", "description")}
        if x.get("type") == "object":
            x["required"], x["additionalProperties"] = list(x["properties"]), False
        return x

    return tidy(schema)


class BedrockModel:
    works_ahead = True  # the answer may be written while the Planner is still confirming

    def __init__(self, config: dict | None = None, ledger: Ledger | None = None, client=None):
        self.config = config or load_config()
        self.limits = self.config["limits"]
        self.ledger = ledger or Ledger(self.limits["project_cap"], self.limits["approved_up_to"])
        self._client = client

    @property
    def client(self):
        if self._client is None:
            import boto3
            from botocore.config import Config
            session = boto3.Session(
                profile_name=os.environ.get("AWS_PROFILE") or self.config.get("profile"),
                region_name=self.config["region"],
            )
            # No automatic retries: a hidden retry could be billed without being in the ledger.
            self._client = session.client("bedrock-runtime", config=Config(
                read_timeout=120, connect_timeout=10, retries={"total_max_attempts": 1}))
        return self._client

    def price(self, model: str, tokens_in: int, tokens_out: int) -> float:
        p = self.config["prices"][model]  # a model with no price cannot be called
        return (tokens_in * p["input"] + tokens_out * p["output"]) / 1_000_000

    def ask(self, agent: str, system: str, message: str, reply_type: type[BaseModel], usage: Usage) -> BaseModel:
        """One reply in the given format. A reply that breaks the format is asked for once more."""
        problem = ""
        for again in (False, True):
            # At temperature 0 this model sometimes fills its reply with blank space, and would do so again. A little variation avoids that.
            text, stop = self._call(agent, system, message + problem, reply_type, usage, 0.3 if again else 0.0)
            try:
                if stop != "end_turn":
                    raise ValueError(f"reply stopped early ({stop})")
                return reply_type.model_validate(json.loads(text))
            except (ValueError, ValidationError) as e:
                problem = f"\n\nYour last reply could not be used: {str(e)[:300]}\nReply again with every field, as JSON on one line without extra spaces."
        raise ModelFailed(f"The {agent} did not return a usable reply.")

    def _call(self, agent, system, message, reply_type, usage, temperature=0.0) -> tuple[str, str]:
        import botocore.exceptions as aws

        a = self.config["agents"][agent]
        schema = json.dumps(json_schema(reply_type))
        # One token per byte is more than any real count, so this is a safe upper limit.
        most_in = len((system + message + schema).encode()) + OVERHEAD_TOKENS
        most = self.price(a["model"], most_in, a["max_tokens"])

        for attempt in range(5):
            if usage.calls >= self.limits["calls_per_question"]:
                raise LimitReached(f"This question reached its limit of {self.limits['calls_per_question']} model calls.")
            if usage.dollars + most > self.limits["dollars_per_question"]:
                raise LimitReached(f"This question reached its limit of ${self.limits['dollars_per_question']:.2f}.")
            call_id = self.ledger.reserve(most, agent=agent, model=a["model"])
            started = time.monotonic()
            try:
                r = self.client.converse(
                    modelId=a["model"],
                    system=[{"text": system}],
                    messages=[{"role": "user", "content": [{"text": message}]}],
                    inferenceConfig={"maxTokens": a["max_tokens"]} | ({} if a.get("no_temperature") else {"temperature": temperature}),
                    outputConfig={"textFormat": {"type": "json_schema", "structure": {"jsonSchema": {
                        "name": reply_type.__name__.lower(), "schema": schema}}}},
                )
            except aws.ClientError as e:
                code = e.response["Error"]["Code"]
                if code in NOT_BILLED:
                    self.ledger.settle(call_id, 0.0, error=code)
                else:  # unknown, so keep counting the full amount
                    usage.calls, usage.dollars = usage.calls + 1, usage.dollars + most
                if code in ("ThrottlingException", "ServiceUnavailableException") and attempt < 4:
                    time.sleep(2 ** attempt)
                    continue
                raise ModelFailed(f"AWS refused the model call ({code}).") from None
            except aws.BotoCoreError as e:
                if NOT_SIGNED_IN.search(type(e).__name__):
                    self.ledger.settle(call_id, 0.0, error=type(e).__name__)
                    raise NotSignedIn("Your AWS sign-in has expired. Run: aws login --profile claims-admin") from None
                usage.calls, usage.dollars = usage.calls + 1, usage.dollars + most
                raise ModelFailed(f"The model could not be reached ({type(e).__name__}).") from None
            break

        tokens_in, tokens_out = r["usage"]["inputTokens"], r["usage"]["outputTokens"]
        dollars = self.price(a["model"], tokens_in, tokens_out)
        self.ledger.settle(call_id, dollars, input_tokens=tokens_in, output_tokens=tokens_out)
        usage.calls += 1
        usage.dollars += dollars
        usage.input_tokens += tokens_in
        usage.output_tokens += tokens_out
        text = "".join(b.get("text", "") for b in r["output"]["message"]["content"])
        usage.log.append({"agent": agent, "model": a["model"], "input_tokens": tokens_in, "output_tokens": tokens_out,
                          "dollars": round(dollars, 6), "seconds": round(time.monotonic() - started, 2), "reply": text})
        return text, r["stopReason"]
