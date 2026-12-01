"""Test convenience imports; production entry points are domain handlers."""
from kinetic.domains.auth.handler import handler as auth_handler
from kinetic.domains.platform_admin.handler import handler as platform_admin_handler
from kinetic.domains.projects.handler import handler as projects_handler
from kinetic.domains.project_commercial.handler import handler as project_commercial_handler
from kinetic.domains.workforce.handler import handler as workforce_handler
from kinetic.domains.field_operations.handler import handler as field_operations_handler
from kinetic.domains.site_control.handler import handler as site_control_handler
from kinetic.domains.document_control.handler import handler as document_control_handler
from kinetic.domains.supply_chain.handler import handler as supply_chain_handler
from kinetic.domains.finance.handler import handler as finance_handler
from kinetic.domains.governance.handler import handler as governance_handler
from kinetic.shared.http import _response, _error
from kinetic.shared.routing import _resource, _item_id
