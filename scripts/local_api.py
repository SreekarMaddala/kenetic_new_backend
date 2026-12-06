"""Run the local Kinetic API with mocked AWS services or persistent DynamoDB Local."""
import argparse
import importlib
import json
import os
import re
import secrets
import socket
import sys
import time
from email import policy
from email.parser import BytesParser
from hmac import compare_digest, digest
from http.server import BaseHTTPRequestHandler, HTTPServer as BaseHTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

import boto3
import yaml
from botocore.exceptions import ClientError, EndpointConnectionError
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from kinetic.shared import model
from kinetic.shared.database import get_dynamo_resource
from kinetic.domains.workforce import identity as worker_identity
from local_database import table_definitions

ACCOUNTS = {
    "local.superadmin@example.test": ("Local Super Admin", "super_admin", "local-super-admin"),
    "local.admin@example.test": ("Local Operations Admin", "operations_admin", "local-operations-admin"),
    "ravi@gmail.com": ("Ravii", "supervisor", "local-supervisor"),
}
ORG = model.new_id("organization", "local")
PROJECT = model.new_id("project", "local")
DOCUMENTS_BUCKET = "kinetic-local-documents"
DOCUMENT_LIMIT = 20 * 1024 * 1024


def seed_cognito():
    client = boto3.client("cognito-idp")
    pool = client.create_user_pool(
        PoolName="kenetic-local",
        UsernameAttributes=["email"],
        AdminCreateUserConfig={"AllowAdminCreateUserOnly": True},
        Schema=[{"Name": "org_id", "AttributeDataType": "String", "Mutable": False}],
    )["UserPool"]["Id"]
    for _, role, _ in ACCOUNTS.values():
        client.create_group(UserPoolId=pool, GroupName=role)
    os.environ["COGNITO_USER_POOL_ID"] = pool


def seed_database():
    dynamodb = get_dynamo_resource()
    for definition, variable in table_definitions():
        os.environ[variable] = definition["TableName"]
        try:
            dynamodb.create_table(**definition)
        except dynamodb.meta.client.exceptions.ResourceInUseException:
            pass

    pk = f"ORG#{ORG}"
    supervisor_ids = [model.employee_id(subject) for _, role, subject in ACCOUNTS.values()
                      if role == "supervisor"]
    records = [
        ("ORGANIZATIONS_TABLE", f"ORGANIZATION#{ORG}", "organization", {"name": "Local Construction"}),
        ("PROJECTS_TABLE", f"PROJECT#{PROJECT}", "project", {
            "projectId": PROJECT, "name": "Sample Construction Site", "supervisorIds": supervisor_ids,
            "budget": 100000, "spent": 0,
        }),
    ]
    for email, (name, role, subject) in ACCOUNTS.items():
        employee_id = model.employee_id(subject)
        records.append(("USERS_TABLE", f"USER#{employee_id}", "user", {
            "employeeId": employee_id, "cognitoSub": subject, "cognitoUsername": email,
            "email": email, "name": name, "role": role,
        }))
    for table, sk, entity, fields in records:
        item = model.index_item(dict(PK=pk, SK=sk, orgId=ORG, entityType=entity, status="Active", **fields))
        try:
            dynamodb.Table(os.environ[table]).put_item(
                Item=item, ConditionExpression="attribute_not_exists(PK)",
            )
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise


def load_routes(template):
    routes = []
    for resource in template["Resources"].values():
        if resource["Type"] != "AWS::Serverless::Function":
            continue
        properties = resource["Properties"]
        module, name = properties["Handler"].rsplit(".", 1)
        handler = getattr(importlib.import_module(module), name)
        for event in properties.get("Events", {}).values():
            if event["Type"] != "HttpApi":
                continue
            path = event["Properties"]["Path"]
            segments = path.split("/")
            pattern = "/".join(
                ".+" if segment == "{proxy+}" else "[^/]+" if segment.startswith("{") else re.escape(segment)
                for segment in segments
            )
            priority = (path.count("{") == 0, sum(bool(s) and not s.startswith("{") for s in segments),
                        "{proxy+}" not in segments, len(segments))
            routes.append((priority, event["Properties"]["Method"].upper(), re.compile(pattern), handler))
    return sorted(routes, key=lambda route: route[0], reverse=True)


class LocalHTTPServer(BaseHTTPServer):
    def server_bind(self):
        if sys.platform == "win32":
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class AwsDevHTTPServer(ThreadingMixIn, LocalHTTPServer):
    daemon_threads = True


def serve(routes, password, port=3001, authenticate=None):
    tokens = {email: secrets.token_urlsafe(32) for email in ACCOUNTS} if authenticate is None else {}
    upload_secret = secrets.token_bytes(32)

    def file_signature(operation, key, content_type, expires):
        message = json.dumps([operation, key, content_type, expires]).encode()
        return digest(upload_secret, message, "sha256").hex()

    class LocalAPI(BaseHTTPRequestHandler):
        def send_result(self, status, body, headers):
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            try:
                self.wfile.write(body.encode("utf-8"))
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                return

        def send_json(self, status, body):
            self.send_result(status, json.dumps(body), {"Content-Type": "application/json"})

        def upload_file(self, body, operation):
            content_type = self.headers.get("Content-Type", "")
            message = BytesParser(policy=policy.default).parsebytes(
                f"Content-Type: {content_type}\r\n\r\n".encode() + body
            )
            if message.get_content_type() != "multipart/form-data" or not message.is_multipart():
                self.send_error(400)
                return
            parts = {part.get_param("name", header="Content-Disposition"): part
                     for part in message.iter_parts()}
            try:
                key = parts["key"].get_content()
                file_type = parts["Content-Type"].get_content()
                expires = int(parts["expires"].get_content())
                signature = parts["signature"].get_content().encode()
                uploaded = parts["file"].get_payload(decode=True)
                valid_photo = operation != "worker-photo" or file_type in worker_identity.PHOTO_TYPES
                maximum = worker_identity.MAX_PHOTO_SIZE if operation == "worker-photo" else DOCUMENT_LIMIT
                valid = (expires >= time.time() and valid_photo
                         and compare_digest(signature, file_signature(operation, key, file_type, expires).encode())
                         and 0 < len(uploaded) <= maximum)
            except (AttributeError, KeyError, TypeError, ValueError):
                valid = False
            if not valid:
                self.send_error(400)
                return
            client, bucket = ((worker_identity.client(), worker_identity.bucket()) if operation == "worker-photo"
                              else (boto3.client("s3"), DOCUMENTS_BUCKET))
            client.put_object(Bucket=bucket, Key=key, Body=uploaded, ContentType=file_type)
            self.send_result(204, "", {})

        def download_document(self, query):
            try:
                key = query["key"]
                expires = int(query["expires"])
                signature = file_signature("download", key, "", expires)
                if expires < time.time() or not compare_digest(query["signature"], signature):
                    self.send_error(403)
                    return
                data = boto3.client("s3").get_object(Bucket=DOCUMENTS_BUCKET, Key=key)["Body"]
                with data:
                    body = data.read()
            except (ClientError, KeyError, ValueError):
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", "attachment")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def dispatch(self):
            url = urlsplit(self.path)
            if authenticate is None and self.command == "GET" and url.path == "/local/document-download":
                self.download_document(dict(parse_qsl(url.query)))
                return
            local_upload = authenticate is None and self.command == "POST" and url.path in {
                "/local/worker-photo", "/local/document",
            }
            length = int(self.headers.get("Content-Length", 0))
            maximum = 21 * 1024 * 1024 if local_upload and url.path == "/local/document" else 6 * 1024 * 1024
            if length > maximum:
                self.send_error(413)
                return
            raw_body = self.rfile.read(length)
            if local_upload:
                self.upload_file(raw_body, url.path.rsplit("/", 1)[-1])
                return
            body = raw_body.decode("utf-8")
            if authenticate is None and self.command == "POST" and url.path == "/auth/local-login":
                try:
                    credentials = json.loads(body)
                    email = credentials["email"]
                    valid = (isinstance(email, str) and email in ACCOUNTS and
                             compare_digest(credentials["password"].encode("utf-8"), password.encode("utf-8")))
                except (AttributeError, KeyError, TypeError, ValueError):
                    valid = False
                if not valid:
                    self.send_json(401, {"error": {"message": "Incorrect email or password."}})
                    return
                self.send_json(200, {"token": tokens[email]})
                return

            context = {"http": {"method": self.command, "path": url.path}}
            authorization = self.headers.get("Authorization", "")
            if authenticate is not None:
                try:
                    claims = authenticate(authorization)
                except RuntimeError as error:
                    self.send_json(503, {"error": {"message": str(error)}})
                    return
                if claims is None:
                    self.send_json(401, {"error": {"message": "Sign in with your AWS development app account."}})
                    return
                context["authorizer"] = {"jwt": {"claims": claims}}
            for email, token in tokens.items():
                if compare_digest(authorization.encode(), f"Bearer {token}".encode()):
                    name, role, subject = ACCOUNTS[email]
                    claims = {"sub": subject, "custom:org_id": ORG, "cognito:groups": [role]}
                    context["authorizer"] = {"jwt": {"claims": claims}}
                    break
            for _, method, pattern, handler in routes:
                if self.command == method and pattern.fullmatch(url.path):
                    result = handler({
                        "version": "2.0", "rawPath": url.path, "body": body,
                        "headers": dict(self.headers.items()), "requestContext": context,
                        "queryStringParameters": dict(parse_qsl(url.query, keep_blank_values=True)),
                    }, None)
                    response_body = result.get("body") or ""
                    if (authenticate is None and self.command == "POST" and result["statusCode"] == 200
                            and (url.path == "/supervisor/labour/attendance" or url.path.endswith("/documents/upload"))):
                        response = json.loads(response_body)
                        data = response.get("data", {})
                        upload = data.get("upload")
                        if upload:
                            key = data["storageKey"]
                            file_type = upload["fields"]["Content-Type"]
                            operation = "document" if url.path.endswith("/documents/upload") else "worker-photo"
                            expires = int(time.time()) + 300
                            data["upload"] = {"url": "/api/local/" + operation, "fields": {
                                "key": key, "Content-Type": file_type, "expires": str(expires),
                                "signature": file_signature(operation, key, file_type, expires),
                            }}
                            response_body = json.dumps(response)
                    if (authenticate is None and self.command == "GET" and result["statusCode"] == 200
                            and re.fullmatch(r"/projects/[^/]+/documents/[^/]+/download", url.path)):
                        response = json.loads(response_body)
                        key = unquote(urlsplit(response["data"]["url"]).path.lstrip("/")).removeprefix(DOCUMENTS_BUCKET + "/")
                        expires = int(time.time()) + 300
                        response["data"]["url"] = "/api/local/document-download?" + urlencode({
                            "key": key, "expires": expires, "signature": file_signature("download", key, "", expires),
                        })
                        response_body = json.dumps(response)
                    if authenticate is None and url.path == "/auth/me" and result["statusCode"] == 200:
                        response = json.loads(response_body)
                        response["data"].update(email=email, name=name)
                        response_body = json.dumps(response)
                    self.send_result(result["statusCode"], response_body, result.get("headers", {}))
                    return
            self.send_json(404, {"error": {"message": "Unknown API route."}})

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = dispatch

    server_type = AwsDevHTTPServer if authenticate is not None else LocalHTTPServer
    with server_type(("127.0.0.1", port), LocalAPI) as server:
        print(f"Local API at http://127.0.0.1:{port}", flush=True)
        if authenticate is None:
            for email, (_, role, _) in ACCOUNTS.items():
                print(f"{role}: {email}")
            print(f"Local password for all accounts: {password}", flush=True)
        else:
            print("Connected to live AWS DynamoDB dev tables. Reads and writes can affect AWS usage.", flush=True)
        server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    database = parser.add_mutually_exclusive_group()
    database.add_argument("--dynamodb-local", action="store_true", help="Use persistent DynamoDB Local")
    database.add_argument("--aws-dev", metavar="PROFILE", help="Use real AWS dev DynamoDB tables")
    parser.add_argument("--port", type=int, default=3001, help="Loopback API port")
    parser.add_argument("--dynamodb-port", type=int, default=8000, help="Loopback DynamoDB Local port")
    args = parser.parse_args()
    if not 1 <= args.dynamodb_port <= 65535 or not 1 <= args.port <= 65535:
        parser.error("Ports must be between 1 and 65535")
    os.environ["AWS_DEFAULT_REGION"] = "ap-south-1"
    os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
    os.environ.pop("DYNAMODB_ENDPOINT_OVERRIDE", None)
    template = yaml.safe_load((ROOT / "template.yaml").read_text(encoding="utf-8"))
    if args.aws_dev:
        from aws_dev import configure
        try:
            authenticate = configure(args.aws_dev)
        except (OSError, RuntimeError, ImportError) as error:
            raise SystemExit(f"Could not start AWS development mode: {error}") from error
        serve(load_routes(template), None, args.port, authenticate)
        return
    moto_config = None
    local_url = f"http://127.0.0.1:{args.dynamodb_port}"
    if args.dynamodb_local:
        os.environ["DYNAMODB_ENDPOINT_OVERRIDE"] = local_url
        moto_config = {"core": {"passthrough": {"urls": [re.escape(local_url) + r"(?:/.*)?$"]}}}
    password = os.environ.get("KINETIC_LOCAL_PASSWORD") or secrets.token_urlsafe(12)
    with mock_aws(config=moto_config):
        os.environ["DOCUMENTS_BUCKET"] = DOCUMENTS_BUCKET
        boto3.client("s3").create_bucket(Bucket=DOCUMENTS_BUCKET,
                                        CreateBucketConfiguration={"LocationConstraint": os.environ["AWS_DEFAULT_REGION"]})
        worker_identity.client().create_bucket(
            Bucket=worker_identity.bucket(),
            CreateBucketConfiguration={"LocationConstraint": os.environ["AWS_DEFAULT_REGION"]},
        )
        seed_cognito()
        try:
            seed_database()
        except EndpointConnectionError as error:
            if not args.dynamodb_local:
                raise
            raise SystemExit(f"Could not connect to DynamoDB Local at {local_url}. Start it first.") from error
        serve(load_routes(template), password, args.port)


if __name__ == "__main__":
    main()
