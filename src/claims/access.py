"""Who may use the page.

Sign-in is set up in .streamlit/secrets.toml, which is never saved to git:

[auth]                 the sign-in service (see Streamlit's st.login)
[people]
allowed = ["..."]      email addresses that may ask questions
admins = ["..."]       may also open the monitoring page

Without it the page opens only when the data is on this same computer. With data on a server it refuses to run."""

import hashlib
from dataclasses import dataclass

from psycopg.conninfo import conninfo_to_dict

HERE = {"localhost", "127.0.0.1", "::1"}


@dataclass(frozen=True)
class Visitor:
    may_ask: bool
    admin: bool = False
    who: str = ""       # a short code for the run log, so that it holds no email address
    problem: str = ""   # "sign_in", "not_allowed" or "not_set_up"


def on_this_computer(address: str | None) -> bool:
    if not address:
        return True  # the local file
    given = conninfo_to_dict(address)
    hosts = [h for k in ("host", "hostaddr") for h in str(given.get(k) or "").split(",") if h]
    return bool(hosts) and all(h.startswith("/") or h in HERE for h in hosts)


def visitor(secrets: dict, user: dict, address: str | None) -> Visitor:
    if not secrets.get("auth"):
        return Visitor(True, True, "local") if on_this_computer(address) else Visitor(False, problem="not_set_up")
    if not user.get("is_logged_in"):
        return Visitor(False, problem="sign_in")
    people = secrets.get("people") or {}
    admins, allowed = ({str(e).strip().lower() for e in people.get(k, [])} for k in ("admins", "allowed"))
    email = str(user.get("email") or "").strip().lower()
    # An address counts only if the sign-in service has checked that it belongs to this person.
    if not email or str(user.get("email_verified")).lower() != "true" or email not in admins | allowed:
        return Visitor(False, problem="not_allowed")
    return Visitor(True, email in admins, hashlib.sha256(email.encode()).hexdigest()[:10])
