"""What each pinned source file must look like, and the type of every column."""

from dataclasses import dataclass, replace
from pathlib import Path

import yaml

REVISION = "7309ddb30e67468748b7aa9182d8517fe28c2f9c"
BASE_URL = f"https://huggingface.co/datasets/xpertsystems/hlt008-sample/resolve/{REVISION}"

MONEY = "DECIMAL(12,2)"
RATE = "DECIMAL(12,4)"

ALLOWED_VALUES = {
    ("members", "payer_type"): {"commercial", "medicare_advantage", "medicaid", "self_insured"},
    ("medical_claims", "claim_status"): {"Paid", "Denied", "Adjusted", "Pended"},
    ("medical_claims", "network_status"): {"In-Network", "Out-of-Network"},
    ("providers", "network_status"): {"In-Network", "Out-of-Network"},
}


@dataclass(frozen=True)
class Source:
    name: str
    rows: int
    columns: int
    sha256: str
    key: tuple[str, ...]
    types: dict[str, str]  # anything not listed stays text


def _all(type_: str, names: str) -> dict[str, str]:
    return {n: type_ for n in names.split()}


CCW = (
    "ccw_ami ccw_alzheimer ccw_anemia ccw_asthma ccw_atrialfib ccw_cataract ccw_chrnkidn ccw_copd "
    "ccw_chf ccw_diabetes ccw_deprssion ccw_hyperl ccw_hyperp ccw_ihd ccw_mo_diabetes ccw_osteoprs "
    "ccw_ra_oa ccw_stroke_tia ccw_cancer_colorectal ccw_cancer_endometrial ccw_cancer_lung "
    "ccw_cancer_prostate ccw_cancer_breast ccw_glaucoma ccw_hip_fracture ccw_hipvteib "
    "ccw_bnign_prostate"
)

SOURCES = (
    Source(
        "members", 500, 44,
        "4b5c811048ed5966c17339490a472440cb4a792e23ab4136bd02077e6a694fc1",
        ("member_id",),
        _all("INTEGER", "age n_chronic_conditions")
        | _all("FLAG", "dual_eligible_flag lis_flag care_management_flag " + CCW)
        | _all("DATE", "enrollment_start enrollment_end")
        | {"hcc_risk_score": RATE},
    ),
    Source(
        "providers", 150, 7,
        "8a3a41e69ce6bf343066df4a883a52ac8b76d3ae1f935930e5b800dfac9b2551",
        ("provider_npi",),
        {},
    ),
    Source(
        "medical_claims", 12845, 54,
        "96ede50f98bbcdc82d0bb251945d794d934c55376cc1a0c45bbf35590578f41d",
        ("claim_id",),
        _all("DATE", "service_date_from service_date_to adjudication_date")
        | _all("INTEGER", "length_of_stay service_units")
        | _all(MONEY, "billed_amount allowed_amount paid_amount member_deductible member_copay "
                      "member_coinsurance member_oop cob_amount")
        | _all("FLAG", "auth_required_flag er_flag preventive_flag elective_flag high_cost_flag "
                       "readmission_flag_30d fraud_label hedis_bcs hedis_col hedis_cdc_a1c hedis_awv "
                       "hedis_depression"),
    ),
    Source(
        "pharmacy_claims", 18310, 35,
        "7341275cee178873267ee608bb1a5df28386fbe5b72ee39fa7b25dffdccc92c6",
        ("rx_claim_id",),
        _all("DATE", "fill_date paid_date end_date")
        | _all("INTEGER", "formulary_tier days_supply quantity_dispensed refill_number")
        | _all(MONEY, "ingredient_cost dispensing_fee gross_amount_due copay_amount plan_paid dir_fee_amount")
        | _all(RATE, "awp_per_unit nadac_per_unit")
        | _all("FLAG", "specialty_rx_flag compounded_flag early_refill_flag fraud_label_rx "
                       "diversion_flag controlled_substance_flag"),
    ),
    Source(
        "adherence", 10627, 7,
        "b89e2343d5f8f8811c99660ef319bda88e4b5f27d772498a39e746e799956653",
        ("member_id", "therapeutic_class"),
        _all("INTEGER", "total_days_supply n_fills")
        | _all(RATE, "pdc mpr")
        | _all("FLAG", "adherence_flag_pdc80"),
    ),
)

# After an approved update (claims-update), the size and checksum of each file come from here.
PINS = Path(__file__).resolve().parents[3] / "config" / "sources.yml"
if PINS.exists():
    _pins = yaml.safe_load(PINS.read_text())
    SOURCES = tuple(replace(s, **_pins.get(s.name, {})) for s in SOURCES)
