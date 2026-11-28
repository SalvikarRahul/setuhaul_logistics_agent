"""One-off admin script: create a Cognito user for every driver in the DB.

Each driver signs in with their phone number (E.164, e.g. +919000010001)
and the password set here. The Cognito user is stamped with
custom:driver_id, which the backend trusts as the driver's identity, so
this script is the ONLY place that attribute gets written. The app client
has no write permission on it.

Runs with an ADMIN AWS profile. The running app itself needs no AWS
credentials.

Usage:
    AWS_PROFILE=Rahul venv/bin/python scripts/provision_drivers.py --dry-run
    AWS_PROFILE=Rahul venv/bin/python scripts/provision_drivers.py
    AWS_PROFILE=Rahul venv/bin/python scripts/provision_drivers.py --only DRV001

The password is read from DEMO_DRIVER_PASSWORD, or prompted for (hidden).
Re-running is safe: existing users are skipped, never overwritten. Pass
--reset-password to set the password again on existing users.
"""
from __future__ import annotations

import argparse
import getpass
import os
import re
import sqlite3
import sys
from pathlib import Path

import boto3
from botocore.exceptions import ClientError
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
DB_PATH = Path(os.environ.get("SETUHAUL_DB_PATH", ROOT / "data" / "setuhaul_freight_operations.db"))


def to_e164(phone: str) -> str:
    """'+91-9000010001' -> '+919000010001'."""
    digits = re.sub(r"\D", "", phone)
    e164 = f"+{digits}"
    if not re.fullmatch(r"\+\d{10,15}", e164):
        raise ValueError(f"cannot normalise phone {phone!r} to E.164")
    return e164


def load_drivers(only: list[str] | None) -> list[sqlite3.Row]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT driver_id, driver_name, phone, driver_status FROM drivers ORDER BY driver_id"
    ).fetchall()
    conn.close()
    if only:
        wanted = {d.upper() for d in only}
        rows = [r for r in rows if r["driver_id"] in wanted]
    return rows


def existing_driver_id(cognito, pool_id: str, phone: str) -> str | None:
    """Return custom:driver_id of the user already holding this phone, if any."""
    resp = cognito.list_users(UserPoolId=pool_id, Filter=f'phone_number = "{phone}"', Limit=1)
    users = resp.get("Users", [])
    if not users:
        return None
    attrs = {a["Name"]: a["Value"] for a in users[0].get("Attributes", [])}
    return attrs.get("custom:driver_id", "<missing>")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="show what would be created, change nothing")
    ap.add_argument("--only", nargs="+", metavar="DRIVER_ID", help="limit to these driver IDs")
    ap.add_argument("--reset-password", action="store_true", help="also set the password on existing users")
    args = ap.parse_args()

    region = os.environ.get("COGNITO_REGION")
    pool_id = os.environ.get("COGNITO_USER_POOL_ID")
    if not region or not pool_id:
        print("COGNITO_REGION and COGNITO_USER_POOL_ID must be set in .env", file=sys.stderr)
        return 2

    drivers = load_drivers(args.only)
    if not drivers:
        print("No matching drivers found.", file=sys.stderr)
        return 2

    cognito = boto3.client("cognito-idp", region_name=region)

    password = None
    if not args.dry_run:
        password = os.environ.get("DEMO_DRIVER_PASSWORD") or getpass.getpass(
            "Password to set for these drivers (8+ chars, upper, lower, number, symbol): "
        )

    created = skipped = failed = 0
    for d in drivers:
        phone = to_e164(d["phone"])
        label = f"{d['driver_id']:<7} {d['driver_name']:<22} {phone}"
        try:
            current = existing_driver_id(cognito, pool_id, phone)
            if current is not None:
                note = "" if current == d["driver_id"] else f"  !! mapped to {current}, expected {d['driver_id']}"
                if args.reset_password and not args.dry_run and current == d["driver_id"]:
                    cognito.admin_set_user_password(
                        UserPoolId=pool_id, Username=phone, Password=password, Permanent=True
                    )
                    note += "  (password reset)"
                print(f"SKIP    {label}  already exists{note}")
                skipped += 1
                continue

            if args.dry_run:
                print(f"CREATE  {label}  (dry run)")
                created += 1
                continue

            cognito.admin_create_user(
                UserPoolId=pool_id,
                Username=phone,
                UserAttributes=[
                    {"Name": "phone_number", "Value": phone},
                    {"Name": "phone_number_verified", "Value": "true"},
                    {"Name": "name", "Value": d["driver_name"]},
                    {"Name": "custom:driver_id", "Value": d["driver_id"]},
                ],
                MessageAction="SUPPRESS",  # no SMS invite, so no SNS setup or cost
            )
            cognito.admin_set_user_password(
                UserPoolId=pool_id, Username=phone, Password=password, Permanent=True
            )
            print(f"CREATE  {label}")
            created += 1
        except ClientError as e:
            err = e.response["Error"]
            print(f"FAIL    {label}  {err['Code']}: {err['Message']}", file=sys.stderr)
            failed += 1
            if err["Code"] == "InvalidPasswordException":
                print("Password does not meet the pool policy; stopping.", file=sys.stderr)
                break

    verb = "would create" if args.dry_run else "created"
    print(f"\n{verb} {created}, skipped {skipped}, failed {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
