"""Facts that go with any provider an answer names: who they are, and how they compare with their own specialty."""

from dataclasses import dataclass

from claims.build_sql import grouped
from claims.plan import Catalog, Plan
from claims.safety.database import Database

COLUMN = "rendering_npi"
STATE = "provider_state"  # where the provider is, not where the member lives
MOST = 5  # providers that get a comparison


@dataclass
class Provider:
    npi: str
    specialty: str
    state: str
    paid: float
    claims: int
    cost_per_claim: float
    specialty_cost_per_claim: float
    specialty_rank: int
    specialty_providers: int
    claims_rank: int


def profiles(db: Database, catalog: Catalog, plan: Plan) -> dict[str, Provider]:
    """Every provider in the step's period and filters. Medical claims only, pended left out."""
    # A provider is compared with its whole specialty, wherever those providers are. Who has the most claims stays within the states asked for.
    everyone = plan.model_copy(update={"group_by": [COLUMN], "filters": [f for f in plan.filters if f.column not in (COLUMN, STATE)]})
    states = [v for f in plan.filters if f.column == STATE for v in f.values]
    here = "d.state IN (" + ", ".join("'" + v.replace("'", "''") + "'" for v in states) + ")" if states else "true"
    base = grouped(catalog, everyone, "mart.fact_medical_claim",
                   "coalesce(sum(paid_amount) FILTER (WHERE claim_status <> 'Pended'), 0) AS paid, "
                   "count(*) FILTER (WHERE claim_status <> 'Pended') AS claims")
    sql = (f"WITH p AS ({base}) SELECT p.{COLUMN}, d.specialty, d.state, paid, claims, paid / claims, "
           "sum(paid) OVER s / sum(claims) OVER s, rank() OVER (PARTITION BY d.specialty ORDER BY paid DESC), count(*) OVER s, "
           f"rank() OVER (PARTITION BY {here} ORDER BY claims DESC), {here} FROM p JOIN mart.dim_provider d ON d.provider_npi = p.{COLUMN} "
           "WHERE claims > 0 WINDOW s AS (PARTITION BY d.specialty)")
    return {r[0]: Provider(r[0], r[1], r[2], *map(float, r[3:4]), r[4], float(r[5]), float(r[6]), *r[7:10]) for r in db.run(sql).rows if r[10]}
