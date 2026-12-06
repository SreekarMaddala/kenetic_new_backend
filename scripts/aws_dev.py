"""Authentication and DynamoDB request reporting for the live development launcher."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess

import boto3
from botocore.credentials import CredentialProvider, RefreshableCredentials
from botocore.session import get_session

from kinetic.shared.resource_names import table_names

REGION = "ap-south-1"
STACK = "kinetic-erp-backend-dev"
USAGE_LOG = Path(__file__).resolve().parents[1] / ".dynamodb-local/aws-dev-usage.log"
READ_OPERATIONS = {"GetItem", "BatchGetItem", "Query", "Scan", "TransactGetItems"}
WRITE_OPERATIONS = {"PutItem", "UpdateItem", "DeleteItem", "BatchWriteItem", "TransactWriteItems"}


def aws_cli(profile, *arguments):
    aws = shutil.which("aws") or str(Path(os.environ["ProgramFiles"]) / "Amazon/AWSCLIV2/aws.exe")
    env = {**os.environ, "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true"}
    run = subprocess.run([aws, *arguments, "--profile", profile, "--region", REGION,
                          "--output", "json", "--no-cli-pager", "--no-cli-auto-prompt"],
                         capture_output=True, encoding="utf-8", check=False, env=env, timeout=30)
    if run.returncode:
        raise RuntimeError(run.stderr.strip() or "AWS CLI command failed")
    return json.loads(run.stdout)


def settings(profile):
    stack, = aws_cli(profile, "cloudformation", "describe-stacks", "--stack-name", STACK)["Stacks"]
    params = {item["ParameterKey"]: item["ParameterValue"] for item in stack["Parameters"]}
    names = table_names(params["Environment"], params["ProjectName"])
    if params["Environment"] != "dev":
        raise RuntimeError("The local AWS launcher requires a development stack")
    return params["CognitoUserPoolId"], params["CognitoClientId"], names


def prepare_usage(params, model, **_):
    if model.name not in READ_OPERATIONS | WRITE_OPERATIONS:
        raise RuntimeError(f"DynamoDB {model.name} is outside local application data access")
    params["ReturnConsumedCapacity"] = "INDEXES"


def report_usage(model, parsed, http_response, **_):
    records = parsed.get("ConsumedCapacity", [])
    if isinstance(records, dict):
        records = [records]
    kind = "write" if model.name in WRITE_OPERATIONS else "read"
    usage = ", ".join(
        f"{item.get('TableName', 'table')}: {item.get('CapacityUnits', 0)} capacity units"
        for item in records
    )
    message = (f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} "
               f"AWS DynamoDB dev {kind} {model.name} HTTP {http_response.status_code} "
               f"({usage or 'capacity not reported'})")
    print(message, flush=True)
    try:
        with USAGE_LOG.open("a", encoding="utf-8") as log:
            log.write(message + "\n")
    except OSError as error:
        print(f"Could not append the local AWS usage log: {error}", flush=True)


def only_dynamodb(model, **_):
    if model.service_model.service_name != "dynamodb":
        raise RuntimeError("The live development launcher connects only to AWS DynamoDB")


def deny_s3_signing(**_):
    raise RuntimeError("S3 uploads and downloads are unavailable in live DynamoDB-only mode")


class CliCredentials(CredentialProvider):
    METHOD = "kenetic-aws-cli"

    def __init__(self, profile):
        self.profile = profile

    def refresh(self):
        result = aws_cli(self.profile, "configure", "export-credentials", "--format", "process")
        return {"access_key": result["AccessKeyId"], "secret_key": result["SecretAccessKey"],
                "token": result["SessionToken"], "expiry_time": result["Expiration"]}

    def load(self):
        return RefreshableCredentials.create_from_metadata(
            metadata=self.refresh(), refresh_using=self.refresh, method=self.METHOD,
        )


def configure(profile):
    from jwt import PyJWKClient, decode
    from jwt.exceptions import PyJWTError, PyJWKClientConnectionError

    USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
    pool, client_id, names = settings(profile)
    os.environ.update(names)
    os.environ["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] = "true"
    os.environ["KINETIC_REUSE_DYNAMODB_RESOURCE"] = "1"
    session = get_session()
    session.get_component("credential_provider").insert_before("env", CliCredentials(profile))
    session.get_credentials()
    boto3.setup_default_session(botocore_session=session, region_name=REGION)
    events = boto3.DEFAULT_SESSION.events
    events.register("before-call", only_dynamodb)
    events.register("before-sign.s3", deny_s3_signing)
    events.register("before-parameter-build.dynamodb", prepare_usage)
    events.register("after-call.dynamodb", report_usage)
    issuer = f"https://cognito-idp.{REGION}.amazonaws.com/{pool}"
    keys = PyJWKClient(f"{issuer}/.well-known/jwks.json", timeout=6)

    def authenticate(authorization):
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return None
        try:
            signing_key = keys.get_signing_key_from_jwt(token)
            claims = decode(token, signing_key.key, algorithms=["RS256"], audience=client_id,
                            issuer=issuer, leeway=5, options={"require": ["exp", "iat", "sub"]})
        except PyJWKClientConnectionError as error:
            raise RuntimeError("Could not reach Cognito to verify the session") from error
        except PyJWTError as error:
            print(f"Cognito sign-in rejected: {type(error).__name__}", flush=True)
            return None
        if claims.get("token_use") != "id":
            print("Cognito sign-in rejected: expected a Cognito ID token", flush=True)
            return None
        return claims

    return authenticate
