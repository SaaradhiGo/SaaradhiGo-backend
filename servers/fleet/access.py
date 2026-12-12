"""Who may read and manage fleets. For now `fleet.read`/`fleet.manage` belong to Super Admin only
(the role template carries every permission); partner logins scoped to their own fleet are L6."""
from servers.admin_access.access import has_permission_at, is_super_admin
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
    return has_permission_at(user, permission, owner_node(owner)) if owner is not None else False


class FleetPermission(ScopedPermission):
    """`ScopedPermission` that also lets a Super Admin in before the role rows are re-seeded."""

    def has_permission(self, request, view):
        return is_super_admin(request.user) or super().has_permission(request, view)
