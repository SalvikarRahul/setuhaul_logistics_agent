"""Create (or update) a coordinator account for the console (/ops.html, signed in from /).

Coordinators sign in with email + password and must be in the Cognito group
named by COORDINATOR_GROUP (default "coordinators"). The group is created if
missing. Runs with an ADMIN AWS profile, like provision_drivers.py.

Usage:
    AWS_PROFILE=Rahul venv/bin/python scripts/provision_coordinator.py --email ops@example.com --name "Ops Lead"
    AWS_PROFILE=Rahul venv/bin/python scripts/provision_coordinator.py --email ops@example.com --reset-password

The password is read from COORDINATOR_PASSWORD, or prompted for (hidden).
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

import boto3
from botocore.exceptions import ClientError
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--email", required=True)
    ap.add_argument("--name", default=None, help="display name shown in the console")
    ap.add_argument("--reset-password", action="store_true", help="set the password on an existing user")
    args = ap.parse_args()

    region, pool = os.environ.get("COGNITO_REGION"), os.environ.get("COGNITO_USER_POOL_ID")
    group = os.environ.get("COORDINATOR_GROUP", "coordinators")
    if not region or not pool:
        print("COGNITO_REGION and COGNITO_USER_POOL_ID must be set in .env", file=sys.stderr)
        return 2
    email = args.email.strip().lower()
    cognito = boto3.client("cognito-idp", region_name=region)

    try:
        cognito.get_group(GroupName=group, UserPoolId=pool)
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        cognito.create_group(GroupName=group, UserPoolId=pool, Description="SetuHaul operations coordinators")
        print(f"created group {group}")

    existing = cognito.list_users(UserPoolId=pool, Filter=f'email = "{email}"', Limit=1).get("Users", [])
    password = os.environ.get("COORDINATOR_PASSWORD")
    if not existing or args.reset_password:
        password = password or getpass.getpass("Password (8+ chars, upper, lower, number, symbol): ")

    try:
        if existing:
            username = existing[0]["Username"]
            print(f"user {email} already exists")
            if args.reset_password:
                cognito.admin_set_user_password(UserPoolId=pool, Username=username, Password=password, Permanent=True)
                print("password reset")
        else:
            attrs = [{"Name": "email", "Value": email}, {"Name": "email_verified", "Value": "true"}]
            if args.name:
                attrs.append({"Name": "name", "Value": args.name})
            created = cognito.admin_create_user(UserPoolId=pool, Username=email, UserAttributes=attrs,
                                                MessageAction="SUPPRESS")
            username = created["User"]["Username"]
            cognito.admin_set_user_password(UserPoolId=pool, Username=username, Password=password, Permanent=True)
            print(f"created {email}")
        cognito.admin_add_user_to_group(UserPoolId=pool, Username=username, GroupName=group)
        print(f"{email} is in group {group}. Sign in at /?role=coordinator")
    except ClientError as e:
        err = e.response["Error"]
        print(f"FAILED {err['Code']}: {err['Message']}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
