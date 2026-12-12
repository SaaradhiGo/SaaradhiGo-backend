"""Who may read and manage fleets. Staff hold `fleet.*` at a place (the owner's node); a partner's
`fleet_manager` assignment holds `fleet.read`/`fleet.cash_confirm` for its one fleet owner only."""
from rest_framework.permissions import SAFE_METHODS

from servers.admin_access.access import fleet_permissions, has_permission_at, is_super_admin
from servers.admin_access.bridge import ScopedPermission


def owner_node(owner):
    if owner is None:
        return None
    if owner.home_node_id:
        return owner.home_node
    from servers.approvals.scope import country_node

    return country_node(owner.country)


def may(user, permission, owner=None):
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    if is_super_admin(user):
        return True
    if owner is None:
        return False
    node = owner_node(owner)  # None would mean "any of the user's places": fail closed
    if node is not None and has_permission_at(user, permission, node):
        return True
    return permission in fleet_permissions(user, owner.pk)


class FleetPermission(ScopedPermission):
    """`ScopedPermission` with a read permission for GET; also lets a Super Admin in before the role
    rows are re-seeded. Each view still filters every row through `may` for its owner."""

    def __init__(self, permission, read=None):
        super().__init__(permission)
        self.read = read

    def has_permission(self, request, view):
        if is_super_admin(request.user):
            return True
        if self.read and request.method in SAFE_METHODS:
            return ScopedPermission(self.read).has_permission(request, view)
        return super().has_permission(request, view)
