"""Capture AWS DynamoDB metadata and compare or reproduce its key and index schema locally."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from kinetic.shared.resource_names import table_names

INDEX_TYPES = ("GlobalSecondaryIndexes", "LocalSecondaryIndexes")
TABLE_SETTINGS = ("BillingModeSummary", "TableClassSummary", "DeletionProtectionEnabled",
                  "StreamSpecification", "SSEDescription")
NETWORK_CONFIG = Config(connect_timeout=4, read_timeout=8, retries={"total_max_attempts": 2})


def structure(table):
    result = {
        "KeySchema": table["KeySchema"],
        "AttributeDefinitions": sorted(table["AttributeDefinitions"], key=lambda key: key["AttributeName"]),
    }
    for kind in INDEX_TYPES:
        indexes = []
        for index in sorted(table.get(kind, []), key=lambda index: index["IndexName"]):
            projection = dict(index["Projection"])
            if "NonKeyAttributes" in projection:
                projection["NonKeyAttributes"] = sorted(projection["NonKeyAttributes"])
            indexes.append({"IndexName": index["IndexName"], "KeySchema": index["KeySchema"],
                            "Projection": projection})
        if indexes:
            result[kind] = indexes
    return result


def capture(read_metadata, environment):
    tables = {}
    for name in table_names(environment).values():
        table = read_metadata("describe-table", name)["Table"]
        ttl = read_metadata("describe-time-to-live", name)["TimeToLiveDescription"]
        backups = read_metadata("describe-continuous-backups", name)["ContinuousBackupsDescription"]
        pitr = backups.get("PointInTimeRecoveryDescription", {})
        settings = {key: table[key] for key in TABLE_SETTINGS if key in table}
        settings["TimeToLiveDescription"] = ttl
        settings["PointInTimeRecovery"] = {key: pitr[key] for key in
                                           ("PointInTimeRecoveryStatus", "RecoveryPeriodInDays") if key in pitr}
        tables[name] = {"structure": structure(table), "awsSettings": settings}
    return {"environment": environment, "tables": tables}


def read_aws_metadata(operation, name, region, profile):
    aws = shutil.which("aws")
    if not aws and os.name == "nt":
        installed = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Amazon/AWSCLIV2/aws.exe"
        if installed.is_file():
            aws = str(installed)
    if not aws:
        raise ValueError("AWS CLI is required to capture metadata")
    command = [aws, "dynamodb", operation, "--table-name", name, "--region", region,
               "--output", "json", "--no-cli-pager", "--no-cli-auto-prompt",
               "--cli-connect-timeout", "4", "--cli-read-timeout", "8"]
    if profile:
        command.extend(["--profile", profile])
    env = {**os.environ, "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true"}
    result = subprocess.run(command, env=env, capture_output=True, text=True, encoding="utf-8", timeout=35)
    if result.returncode:
        raise ValueError(f"{operation} {name}: {result.stderr.strip()}")
    return json.loads(result.stdout)


def inspect_local(client, expected):
    missing, drift = [], []
    for name, definition in expected.items():
        try:
            actual = structure(client.describe_table(TableName=name)["Table"])
        except client.exceptions.ResourceNotFoundException:
            missing.append(name)
            continue
        fields = [field for field in sorted(actual.keys() | definition.keys())
                  if actual.get(field) != definition.get(field)]
        if fields:
            drift.append(name)
            print(f"{name}: differs in {', '.join(fields)}")
            for field in fields:
                print(f"  AWS:   {json.dumps(definition.get(field))}")
                print(f"  Local: {json.dumps(actual.get(field))}")
        else:
            print(f"{name}: matches")
    return missing, drift


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("capture", "compare", "clone-local"))
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--environment", choices=("dev", "prod"), default="dev")
    parser.add_argument("--region", default="ap-south-1")
    parser.add_argument("--profile", help="AWS CLI profile for capture")
    parser.add_argument("--local-port", type=int, default=8000)
    args = parser.parse_args()
    if args.action == "capture":
        manifest = capture(lambda operation, name: read_aws_metadata(operation, name, args.region, args.profile),
                           args.environment)
        manifest["region"] = args.region
        args.manifest.write_text(json.dumps(manifest, indent=2, default=str) + "\n", encoding="utf-8")
        print(f"Captured metadata for {len(manifest['tables'])} tables in {args.manifest}")
        return

    manifest = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
    expected_names = set(table_names(manifest["environment"]).values())
    if set(manifest["tables"]) != expected_names:
        raise ValueError("Manifest must contain exactly the project tables for its environment")
    expected = {name: structure(entry["structure"]) for name, entry in manifest["tables"].items()}
    if not 1 <= args.local_port <= 65535:
        parser.error("--local-port must be between 1 and 65535")
    client = boto3.client("dynamodb", endpoint_url=f"http://127.0.0.1:{args.local_port}",
                          region_name=args.region, aws_access_key_id="local", aws_secret_access_key="local",
                          config=NETWORK_CONFIG)
    missing, drift = inspect_local(client, expected)
    if drift:
        raise SystemExit("Existing table definitions differ. Use a separate DynamoDB Local data directory to clone.")
    if args.action == "compare" and missing:
        raise SystemExit("Missing local tables: " + ", ".join(missing))
    for name in missing:
        client.create_table(TableName=name, BillingMode="PAY_PER_REQUEST", **expected[name])
        print(f"{name}: created locally")
    if missing:
        uncreated, mismatches = inspect_local(client, expected)
        if uncreated or mismatches:
            raise SystemExit("The resulting local schema did not match the manifest")


if __name__ == "__main__":
    try:
        main()
    except (BotoCoreError, ClientError, OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise SystemExit(str(error)) from error
