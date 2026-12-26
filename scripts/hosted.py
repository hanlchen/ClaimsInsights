"""The hosted app. Han runs this on his Mac.

uv run python scripts/hosted.py install        everything the first time. Safe to run again
uv run python scripts/hosted.py release        put the committed version on the server, after the tests pass
uv run python scripts/hosted.py back           return to the version before
uv run python scripts/hosted.py test           ask the 12 test questions on the server (about $0.08) and show its health
uv run python scripts/hosted.py data           publish the claims data and its catalog again
uv run python scripts/hosted.py save           copy the question log and the AI spending to the Mac
uv run python scripts/hosted.py down           save, then get ready for terraform destroy. The app stops working
uv run python scripts/hosted.py invite EMAIL   let someone in. AWS emails them a first password

Passwords and keys are never printed and never written on the Mac. They go straight to /etc/claims on the server."""

import getpass
import json
import os
import secrets
import shlex
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg import sql as S

from claims import publish
from claims.agents.model import BedrockModel
from claims.runs import LOGGER

ROOT = Path(__file__).resolve().parents[1]
REGION, AWS_USER, TUNNEL = "us-east-2", "claims-insights", 15432
CA = "https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem"
SSH = ["-i", str(Path.home() / ".ssh/claims-insights"), "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=accept-new",
       "-o", "ControlMaster=auto", "-o", "ControlPath=~/.ssh/claims-%C", "-o", "ControlPersist=15m"]


def run(*command, **more) -> str:
    done = subprocess.run(command, cwd=ROOT, text=True, stdout=subprocess.PIPE, **more)
    if done.returncode:
        sys.exit(f"Stopped: {' '.join(command[:3])} failed.\n{done.stdout[-1500:]}")
    return done.stdout.strip()


def aws(*command) -> dict:
    return json.loads(run("aws", *command, "--region", REGION, "--profile", "claims-admin", "--output", "json") or "{}")


class Hosted:
    def __init__(self):
        state = json.loads(run("terraform", "-chdir=infra", "show", "-json"))["values"]
        self.out = {k: v["value"] for k, v in state["outputs"].items()}
        self.found = {r["address"]: r["values"] for r in state["root_module"]["resources"]}
        self.host = self.out["page"].removeprefix("https://")
        self.db = self.out["database_host"]
        self.pool = self.found["aws_cognito_user_pool.people"]["id"]
        self.admin = self.found["aws_sns_topic_subscription.email"]["endpoint"]

    def ssh(self, command: str, **more) -> str:
        return run("ssh", *SSH, f"ubuntu@{self.host}", command, **more)

    def put(self, name: str, text: str):
        """Write one secret file on the server. It travels inside SSH, not on a command line."""
        self.ssh(f"sudo install -o root -g claims -m 640 /dev/stdin /etc/claims/{name}", input=text)

    def has(self, name: str) -> bool:
        return self.ssh(f"sudo test -s /etc/claims/{name} && echo yes || echo no") == "yes"

    # ---------- the parts ----------

    def setup(self):
        print("1. The server's programs (a few minutes)")
        version = run("uv", "--version").split()[1]
        print("  ", self.ssh(f"sudo bash -s -- {self.host} {version}", input=(ROOT / "infra/server/setup.sh").read_text()).splitlines()[-1])

    @contextmanager
    def owner(self):
        """The address of the database owner, through SSH: the database itself is closed to the internet."""
        ca = ROOT / "data" / "rds.pem"
        run("curl", "-fsS", CA, "-o", str(ca))
        self.ssh("true")  # opens the shared connection that carries the tunnel
        self.ssh_forward("forward")
        try:
            os.environ["PGPASSWORD"] = getpass.getpass("   The database password (db_password): ")
            address = f"postgresql://claims_owner@{self.db}:{TUNNEL}/claims?hostaddr=127.0.0.1&sslmode=verify-full&sslrootcert={ca}&connect_timeout=15"
            with psycopg.connect(address):
                pass
            yield address
        except psycopg.OperationalError as e:
            sys.exit(f"Stopped: the database cannot be reached. {str(e).splitlines()[-1]}")
        finally:
            os.environ.pop("PGPASSWORD", None)
            self.ssh_forward("cancel")

    def data(self, logins: bool = False):
        print("2. The claims data")
        with self.owner() as address:
            for view, n in publish.publish(address).items():
                print(f"   {view}: {n:,} rows")
            if logins:
                new = {role: secrets.token_urlsafe(32) for role in (publish.READER, LOGGER)}
                with psycopg.connect(address) as con:
                    for role, password in new.items():
                        coded = con.pgconn.encrypt_password(password.encode(), role.encode(), b"scram-sha-256").decode()
                        con.execute(S.SQL("ALTER ROLE {} PASSWORD {}").format(S.Identifier(role), S.Literal(coded)))
                url = lambda role: f"postgresql://{role}:{new[role]}@{self.db}:5432/claims?sslmode=verify-full&sslrootcert=/etc/claims/rds.pem"
                self.put("app.env", f"CLAIMS_DATABASE_URL={url(publish.READER)}\nCLAIMS_LOG_URL={url(LOGGER)}\nAWS_PROFILE=server\nAWS_REGION={REGION}\n"
                                    "AWS_SHARED_CREDENTIALS_FILE=/etc/claims/aws\nHOME=/opt/claims\nPYTHONDONTWRITEBYTECODE=1\n")

    def key(self):
        print("3. The server's AWS key")
        if self.has("aws"):
            print("   already there")
            return
        if aws("iam", "list-access-keys", "--user-name", AWS_USER)["AccessKeyMetadata"]:
            sys.exit(f"Stopped: the AWS user {AWS_USER} already has a key, but it is not on the server. Delete that key in the AWS console first.")
        k = aws("iam", "create-access-key", "--user-name", AWS_USER)["AccessKey"]
        self.put("aws", f"[server]\naws_access_key_id = {k['AccessKeyId']}\naws_secret_access_key = {k['SecretAccessKey']}\n")

    def people(self):
        """Everyone in the Cognito list may ask. Only Han's address also opens Monitoring."""
        print("4. Sign-in")
        users = aws("cognito-idp", "list-users", "--user-pool-id", self.pool)["Users"]
        emails = {a["Value"].lower() for u in users if u["Enabled"] for a in u["Attributes"] if a["Name"] == "email"}
        if self.admin.lower() not in emails:
            self.create_admin(self.admin.lower())
            emails.add(self.admin.lower())
        client = self.found["aws_cognito_user_pool_client.page"]
        cookie = self.ssh("sudo sed -n 's/^cookie_secret = \"\\(.*\\)\"$/\\1/p' /etc/claims/secrets.toml 2>/dev/null || true") or secrets.token_hex(32)
        self.put("secrets.toml", f"""[auth]
redirect_uri = "{self.out['page']}/oauth2callback"
cookie_secret = "{cookie}"
client_id = {json.dumps(client['id'])}
client_secret = {json.dumps(client['client_secret'])}
server_metadata_url = "{self.out['sign_in_settings']}"
client_kwargs = {{ prompt = "login" }}
[people]
allowed = {json.dumps(sorted(emails))}
admins = {json.dumps([self.admin.lower()])}
""")

    def create_admin(self, email: str):
        """Han picks a password here, so there is no email to wait for."""
        import boto3
        pool = boto3.Session(profile_name="claims-admin", region_name=REGION).client("cognito-idp")
        while True:
            password = getpass.getpass(f"   Choose the sign-in password for {email} (12 or more, with a capital, a small letter and a number): ")
            if len(password) < 12 or not (any(c.isupper() for c in password) and any(c.islower() for c in password) and any(c.isdigit() for c in password)):
                print("   That one does not fit the rules.")
            elif password != getpass.getpass("   Again: "):
                print("   The two are different.")
            else:
                break
        pool.admin_create_user(UserPoolId=self.pool, Username=email, MessageAction="SUPPRESS",
                               UserAttributes=[{"Name": "email", "Value": email}, {"Name": "email_verified", "Value": "true"}])
        pool.admin_set_user_password(UserPoolId=self.pool, Username=email, Password=password, Permanent=True)

    def create(self, email: str):
        aws("cognito-idp", "admin-create-user", "--user-pool-id", self.pool, "--username", email, "--desired-delivery-mediums", "EMAIL",
            "--user-attributes", f"Name=email,Value={email}", "Name=email_verified,Value=true")
        print(f"   AWS has emailed a first password to {email}. It works for 3 days.")

    def ledger(self):
        """The spending limit covers everything since the start, so the server begins where the Mac is now."""
        spent = BedrockModel().ledger.spent()
        self.ssh(f"sudo -u claims test -e /opt/claims/shared/logs/spend.jsonl || echo {shlex.quote(json.dumps({'type': 'opening', 'id': 'opening', 'dollars': spent}))}"
                 " | sudo -u claims tee /opt/claims/shared/logs/spend.jsonl >/dev/null")

    def release(self):
        print("5. The app")
        if run("git", "status", "--porcelain"):
            sys.exit("Stopped: there are changes that are not saved to git. Only a saved version can be released.")
        version = run("git", "rev-parse", "--short=10", "HEAD")
        files = subprocess.run(["git", "archive", "HEAD"], cwd=ROOT, stdout=subprocess.PIPE, check=True).stdout
        self.ssh("sudo install -m 755 /dev/stdin /opt/claims/release.sh", input=(ROOT / "infra/server/release.sh").read_text())
        done = subprocess.run(["ssh", *SSH, f"ubuntu@{self.host}", f"sudo /opt/claims/release.sh {version}"], input=files)
        if done.returncode:
            sys.exit("Stopped: the new version was not taken into use.")

    def save(self):
        """The questions and reports go to logs/hosted/. The spending is added to the Mac's own record, so the $15 limit still counts it."""
        code = ("import json,os,psycopg; c=psycopg.connect(os.environ['CLAIMS_LOG_URL']); "
                "runs=[r[0] for r in c.execute('SELECT row FROM ops.run ORDER BY at')]; "
                "reports=[dict(zip(('run_id','at','who','note'),map(str,r))) for r in c.execute('SELECT run_id,at,who,note FROM ops.report ORDER BY at')]; "
                "money=[json.loads(x) for x in open('logs/spend.jsonl')]; print(json.dumps({'runs':runs,'reports':reports,'money':money}))")
        found = json.loads(self.ssh("sudo systemd-run --quiet --pipe --wait --collect -p User=claims -p EnvironmentFile=/etc/claims/app.env "
                                    f"-p WorkingDirectory=/opt/claims/current /opt/claims/current/.venv/bin/python -c {shlex.quote(code)}"))
        source = self.found["aws_db_instance.claims"]["resource_id"]
        folder = ROOT / "logs" / "hosted"
        folder.mkdir(parents=True, exist_ok=True)
        file = folder / f"{source}.json"
        file.write_text(json.dumps(found, indent=1))
        used = spent_there(found["money"])
        BedrockModel().ledger.add_from_elsewhere(source, used)
        print(f"Saved {len(found['runs'])} questions and {len(found['reports'])} reports in {file.relative_to(ROOT)}. "
              f"The server spent ${used:.2f} on the AI model, ${BedrockModel().ledger.spent():.2f} in total.")

    def down(self):
        self.save()
        self.ssh("sudo systemctl disable --now claims-health.timer claims.service")
        # Terraform cannot delete the server's AWS user while it has a key that Terraform did not make.
        for k in aws("iam", "list-access-keys", "--user-name", AWS_USER)["AccessKeyMetadata"]:
            aws("iam", "delete-access-key", "--user-name", AWS_USER, "--access-key-id", k["AccessKeyId"])
        subprocess.run(["ssh", *SSH, "-O", "exit", f"ubuntu@{self.host}"], stderr=subprocess.DEVNULL)
        subprocess.run(["ssh-keygen", "-R", self.host], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print("\nThe app is off and its AWS key is deleted. The server and database still cost money until you run:\n  cd infra\n  terraform destroy")

    def test(self):
        as_app = ("sudo systemd-run --quiet --pipe --wait --collect -p User=claims -p EnvironmentFile=/etc/claims/app.env "
                  "-p WorkingDirectory=/opt/claims/current /opt/claims/current/.venv/bin/python ")
        print("The server's health")
        subprocess.run(["ssh", *SSH, f"ubuntu@{self.host}", f"{as_app} -m claims.health --report {self.out['page']}"])
        print("The 12 test questions, on the server (about a minute)")
        subprocess.run(["ssh", *SSH, f"ubuntu@{self.host}", f"{as_app} tests/exam/run.py main"])

    def ssh_forward(self, what: str):
        run("ssh", *SSH, "-O", what, "-L", f"127.0.0.1:{TUNNEL}:{self.db}:5432", f"ubuntu@{self.host}", stderr=subprocess.DEVNULL)


def spent_there(money: list[dict]) -> float:
    """What the server itself spent: everything except the opening amount, which the Mac has already counted."""
    last = {r["id"]: float(r["dollars"]) for r in money if r["id"] != "opening"}
    return round(sum(last.values()), 6)


def tests():
    print("Tests first")
    if subprocess.run([sys.executable, "scripts/check.py"], cwd=ROOT).returncode:
        sys.exit(1)


def main():
    what = sys.argv[1] if len(sys.argv) > 1 else ""
    if what not in ("install", "release", "back", "data", "invite", "test", "save", "down") or (what == "invite") != (len(sys.argv) == 3):
        sys.exit(__doc__)
    if what in ("install", "release"):
        tests()
    h = Hosted()
    if what == "install":
        h.setup()
        h.data(logins=not h.has("app.env"))
        h.key()
        h.people()
        h.ledger()
        h.release()
    elif what == "release":
        h.setup()  # the server's own settings belong to the version too
        h.release()
    elif what == "test":
        h.test()
    elif what == "back":
        print(h.ssh("sudo /opt/claims/release.sh --back"))
    elif what == "save":
        h.save()
    elif what == "down":
        h.down()
        return
    elif what == "data":
        h.data()
    else:
        h.create(sys.argv[2].strip().lower())
        h.people()
        h.ssh("sudo systemctl restart claims.service")
    if what in ("install", "release"):
        h.ssh("sudo systemctl start claims-health.service || true")  # do not wait 5 minutes for the first signal
    print(f"\nDone. {h.out['page']}")


if __name__ == "__main__":
    main()
