# Project material custody

Project → Materials now separates warehouse dispatch, acknowledged project stock,
recipient custody and consumption. Company work is available without selecting a
subcontractor. Subcontractor issues require an active assignment to that project.

New dispatches deduct central stock and create an in-transit transfer. A project
administrator or assigned supervisor acknowledges all or part of the delivery.
The destination can be the project store or an active subcontractor assigned to
the project. Subcontractor deliveries enter that recipient's holding directly on
acknowledgment, without briefly becoming project-store stock. Administrators can
cancel an unreceived quantity, which returns it to the central warehouse.

An issue deducts available project stock and creates a recipient holding. Consumption
and damage/loss reduce that holding and physical total stock. Unused returns move
material back to the project store. Project-store returns to the central warehouse
are separate movements. Recipient holdings and in-transit quantities cannot be
overdrawn. Stock in custody remains part of physical inventory until consumption
or damage is recorded.

## Material recovery

Subcontractor issues can be company supplied without recovery, or recoverable at
an agreed rate. Only consumed or damaged quantities are eligible for approval;
unused and returned quantities are excluded. An administrator approves an eligible
quantity with a reason and bill/settlement review reference. Approval can be
reversed without deleting history. Subcontractor analysis and its export include
approved and unapproved eligible amounts separately from cash payments.

Recovery approval records an adjustment for settlement review. It does not transfer
money, modify a bill or automatically deduct a payment. Existing payment approval
and bill workflows continue to record actual cash payments.

## API and integrity

GET `/supervisor/materials/stock?projectId=...&view=flow` returns project stock,
incoming transfers, holdings, active assigned contractors, recovery approvals and
movement history. POST `/supervisor/materials/grn` accepts `materialOperation` for
project-scoped movements. Central warehouse dispatches and project-store returns
also use POST `/warehouse/issue-vouchers` with `targetProjectId`.

Operations: `dispatch`, `receive`, `cancel_dispatch`, `issue`, `consume`, `return`,
`damage`, `return_warehouse`, `approve_recovery`, `reverse_recovery`.
Every mutation requires a unique request ID and date. Changes to transfers,
holdings and approvals require their displayed version. DynamoDB transactions
commit the movement, quantity changes, versioned source updates and audit event
together. Retrying an identical request returns its existing result.

Earlier warehouse issues remain acknowledged legacy project stock. No migration
or reassignment of historical recipients is performed. Existing vouchers stay in
the warehouse ledger. Stock reconciliation understands the new movement deltas,
transit quantities and company/subcontractor custody counters.

## Deployment

Deploy the backend stack including `template.yaml`, then deploy the frontend.
The field-operations function now needs read and condition-check access to the
contractor table. Subcontractor reporting needs inventory read access. These
permissions are included in the template. No new table or API Gateway path is
required. Do not deploy only the frontend against an older backend.
