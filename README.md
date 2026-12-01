# Backend development

The backend has 11 synchronous HTTP Lambda functions and 16 DynamoDB tables.
Each Lambda has a dedicated entry point in `src/kinetic/domains/<domain>/handler.py`.
Public routes, AWS resource names and DynamoDB record keys are defined independently
of the Python package layout.

## Source layout

```text
src/kinetic/
  application.py         Request context and authenticated HTTP pipeline
  contracts.py           Authoritative public request schemas and contract export
  shared/                Authentication, database access, HTTP, IDs and pagination
  accounting/            Audit events, transactional writes and reconciliation
  records/               Reusable collection and versioned record workflows
  domains/
    auth/                Session introspection
    platform_admin/      Organizations, employee accounts and invitations
    projects/            Projects and supervisor assignments
    project_commercial/  Subcontractors, procurement and related analytics
    workforce/           Workers, gangs, attendance, identity and advances
    payroll/             Payroll generation, immutable entries and settlements
    field_operations/    Daily reports, material requests and logistics
    site_control/        Issues, inspections and equipment
    document_control/    Private documents, drawings and file access
    supply_chain/        Vendors, inventory and warehouse corrections
    finance/             Expenses, payments, approvals and reversals
    governance/          Settings, executive reporting and payroll HTTP routes
tests/                   Workflow, authorization, architecture and deployment tests
scripts/                 Build, provisioning, contract export and maintenance tools
```

The `payroll` package owns the business workflow; the existing governance Lambda
continues to expose its HTTP routes. This preserves the deployed resource boundary.

## Dependency direction

Handlers call the HTTP application pipeline and their own domain service. Services
call business modules and shared infrastructure. Business modules must never call a
Lambda handler or re-enter the HTTP pipeline. Shared primitives do not depend on
domain services. Cross-domain business dependencies use direct Python calls.

The record workflow delegates feature rules to optional domain service hooks:

- `authorize` and `resolve_scope` validate access or resolve organization-level URLs.
- `before_collection` handles special reads before generic collection pagination.
- `execute` handles custom workflows before generic record persistence.
- `before_create`, `initialize_item` and `after_create` customize record creation.
- `check_record` and `read_record` enforce access and prepare individual reads.
- `update_record` handles specialized account updates; `before_update` and
  `prepare_update` validate ordinary updates; `commit_update` handles transactional
  financial approvals.

HTTP hooks return a complete response or `None` to continue. Mutation hooks modify
the request data or record. Exceptions are translated at the Lambda boundary.
Public request validation is centralized in `contracts.py`; business validation
and approval transitions remain in `records/validation.py`.

## Local checks

Run these commands from the repository root:

```powershell
python -m pip install -r backend/requirements-dev.txt
python -m pytest backend/tests -q
python backend/scripts/check_architecture.py
python backend/scripts/export_contracts.py --check
python backend/scripts/deploy.py --build-only
```

Building requires AWS SAM CLI and Python 3.13 on PATH. `--build-only` does not deploy.
The development photo bucket `kenetic-workers-details` is in `ap-south-2`, while
the API runs in `ap-south-1`. Keep `WorkerPhotosRegion=ap-south-2` in deployment
parameter overrides. CloudFormation preserves an existing parameter value when
an update omits it, even if the template default changes. Upload URLs and their
signatures must use the bucket's region.
The build script prepares API routes, checks architecture and contracts, builds from
`src/`, removes bytecode caches, and imports every built handler in an isolated
process. Deployment retains one API invocation permission per path, rather than
one per method. Both the Python deployment script and `aws-setup/deploy-aws.ps1`
use this preparation/build workflow.

If schemas change, regenerate and review both contract artifacts:

```powershell
python backend/scripts/export_contracts.py
```

The contract outputs are `docs/API_CONTRACTS.json` and
`frontend/src/lib/generated/contracts.ts`. `tests/lambda_api.py` is a test-only
index of public handlers; production does not import it.

## Runtime packaging and Layers

SAM packages only `src/`. Tests, operator scripts, documentation and repository
metadata are outside that directory. Runtime code currently uses the AWS SDK
provided by the Python Lambda runtime; Pydantic was removed because it was unused.
Development tools are listed separately in `requirements-dev.txt`.

There is no Lambda Layer. The application modules are small, change together and
benefit from deployment as one versioned source package. A Layer should be added
only for a substantial dependency bundle with a clear, separately maintained
release lifecycle. It does not replace source-level domain boundaries.

## Adding an endpoint

Add the route to `template.yaml` and recognize its method/path in
`shared/routing.py`. Define its public contract and implement its workflow in the
owning domain service. Reuse record persistence where appropriate. Add workflow
and authorization coverage, regenerate contracts if needed, and run the checks
above. Avoid importing other Lambda entry points.

This structural migration preserves the existing business behavior. The access,
salary-version and attendance-date issues identified in the audit require separate
behavioral fixes and are not claimed as resolved by reorganizing the modules.
