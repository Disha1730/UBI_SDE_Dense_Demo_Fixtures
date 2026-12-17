"""Creates the two demo firms through the public API and uploads the fixtures.

    python scripts/seed.py --base http://localhost:8000 --password <demo password>

Safe to re-run: existing accounts are signed in to, and duplicate bytes are ignored.
"""
import argparse
import os
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
FIRMS = [
    {"name": "Harbor Ledger Associates", "slug": "harbor",
     "clients": {"Juniper Transit": "01_Juniper_Transit", "Meridian Venue Works": "02_Meridian_Venue_Works"},
     "members": [("accountant", "priya", ["Juniper Transit", "Meridian Venue Works"]),
                 ("accountant", "rahul", []),
                 ("client", "juniper.client", ["Juniper Transit"])]},
    {"name": "Northlight Accounting", "slug": "northlight",
     "clients": {"Cedar Fulfilment": "03_Cedar_Fulfilment"}, "members": []},
]


class Session(httpx.Client):
    def __init__(self, base):
        super().__init__(base_url=base, headers={"X-Requested-With": "practice-desk"}, timeout=180)

    def ok(self, method, path, **kwargs):
        response = self.request(method, path, **kwargs)
        if response.status_code >= 400:
            sys.exit(f"{method} {path}: {response.status_code} {response.text}")
        return response.json()


def email(name, slug):
    return f"{name}@{slug}.example"


def sign_in(base, address, password) -> Session | None:
    session = Session(base)
    ok = session.post("/api/login", json={"email": address, "password": password}).status_code == 200
    return session if ok else None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://localhost:8000")
    parser.add_argument("--password", default=os.environ.get("DEMO_PASSWORD"))
    parser.add_argument("--no-upload", action="store_true")
    args = parser.parse_args()
    if not args.password or len(args.password) < 8:
        sys.exit("Give a demo password of 8+ characters with --password or DEMO_PASSWORD")

    for firm in FIRMS:
        owner_email = email("owner", firm["slug"])
        owner = sign_in(args.base, owner_email, args.password)
        if not owner:
            owner = Session(args.base)
            owner.ok("POST", "/api/signup", json={"firm_name": firm["name"], "name": "Owner",
                                                  "email": owner_email, "password": args.password})
        existing = {w["name"]: w["id"] for w in owner.ok("GET", "/api/workspaces")}
        for client in firm["clients"]:
            if client not in existing:
                existing[client] = owner.ok("POST", "/api/workspaces", json={"name": client})["id"]
        accounts = {m["email"]: m["id"] for m in owner.ok("GET", "/api/members")}
        for role, name, clients in firm["members"]:
            address = email(name, firm["slug"])
            if address not in accounts:
                invite = owner.ok("POST", "/api/invites", json={
                    "email": address, "role": role,
                    "workspace_id": existing[clients[0]] if role == "client" else None})
                Session(args.base).ok("POST", "/api/invites/accept", json={
                    "token": invite["invite_path"].rsplit("/", 1)[1], "name": name.title(), "password": args.password})
                accounts = {m["email"]: m["id"] for m in owner.ok("GET", "/api/members")}
            if role != "client":
                for client in clients:
                    owner.ok("PUT", f"/api/workspaces/{existing[client]}/assignments/{accounts[address]}")
        if not args.no_upload:
            for client, folder in firm["clients"].items():
                for path in sorted((ROOT / folder).glob("*.pdf")):
                    result = owner.ok("POST", f"/api/workspaces/{existing[client]}/documents",
                                      files=[("files", (path.name, path.read_bytes()))])["results"][0]
                    print(client, path.name, "duplicate" if result.get("duplicate") else result.get("rejected", "queued"))
        print(f"{firm['name']}: sign in as {owner_email}")
        for role, name, clients in firm["members"]:
            print(f"    {email(name, firm['slug'])}  ({role}; {', '.join(clients) or 'no client assigned'})")


if __name__ == "__main__":
    main()
