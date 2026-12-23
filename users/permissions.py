"""Authorization helpers shared by the dashboard (session) views and the REST API.

All decorators and DRF permission classes delegate to the central PBAC engine
in `users.policies` so every door uses the same rulebook.
"""

from functools import wraps

from rest_framework.permissions import SAFE_METHODS, BasePermission

from .policies import PolicyAction, authorize, evaluate_policy


def policy_required(action: PolicyAction | str, resource_getter=None):
    """Django view decorator backed by the central PBAC policy engine.

    Use *after* @login_required so unauthenticated users redirect to login
    while unauthorized authenticated users receive a real HTTP 403 recorded
    in AuditLog with structured policy denial details.
    """

    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            resource = resource_getter(request, *args, **kwargs) if resource_getter else None
            authorize(request.user, action, resource=resource, request=request)
            return view(request, *args, **kwargs)

        return wrapper

    return decorator


def staff_required(view):
    """Requires `staff` or `admin` role via the central policy engine."""
    return policy_required(PolicyAction.DASHBOARD_VIEW)(view)


def admin_required(view):
    """Requires strict `admin` role via the central policy engine."""
    return policy_required(PolicyAction.USER_LIST)(view)


def _attach_denial(request, decision):
    raw_request = getattr(request, "_request", request)
    raw_request._policy_denial = decision.to_audit_dict()


class PolicyPermission(BasePermission):
    """DRF permission class backed by `users.policies.evaluate_policy`.

    Views can define either:
      - `policy_action = PolicyAction.ORDER_ITEM_MANAGE`
      - `policy_action_map = {"GET": PolicyAction.PRODUCT_VIEW, "POST": PolicyAction.PRODUCT_MANAGE, ...}`
    """

    def _resolve_action(self, request, view):
        action_map = getattr(view, "policy_action_map", None)
        if action_map:
            method = request.method.upper()
            if method in action_map:
                return action_map[method]
            if method in SAFE_METHODS and "SAFE" in action_map:
                return action_map["SAFE"]
            if "DEFAULT" in action_map:
                return action_map["DEFAULT"]
        return getattr(view, "policy_action", None)

    def has_permission(self, request, view):
        action = self._resolve_action(request, view)
        if action is None:
            return False
        decision = evaluate_policy(request.user, action, request=request)
        if not decision.allowed:
            _attach_denial(request, decision)
            self.message = decision.reason
        return decision.allowed

    def has_object_permission(self, request, view, obj):
        action = self._resolve_action(request, view)
        if action is None:
            return False
        decision = evaluate_policy(request.user, action, resource=obj, request=request)
        if not decision.allowed:
            _attach_denial(request, decision)
            self.message = decision.reason
        return decision.allowed


class IsAdmin(BasePermission):
    """Strict `admin` role check (excludes non-admin `staff`)."""

    def has_permission(self, request, view):
        decision = evaluate_policy(request.user, PolicyAction.API_DOCS_VIEW, request=request)
        if not decision.allowed:
            _attach_denial(request, decision)
            self.message = decision.reason
        return decision.allowed


class IsStaff(BasePermission):
    """Requires `staff` or `admin` role via the central policy engine."""

    def has_permission(self, request, view):
        decision = evaluate_policy(request.user, PolicyAction.ORDER_ITEM_MANAGE, request=request)
        if not decision.allowed:
            _attach_denial(request, decision)
            self.message = decision.reason
        return decision.allowed


class IsStaffOrCreateReadOnly(BasePermission):
    """Orders API permission:
    - GET/HEAD/OPTIONS: `user` (own orders only via DAC), `staff`, `admin`
    - POST: any authenticated role (`order.create`)
    - PUT/PATCH: `staff` or `admin` (`order.update`)
    - DELETE: `admin` only (`order.delete`)
    """

    def _action_for_method(self, method: str) -> PolicyAction:
        method = method.upper()
        if method in SAFE_METHODS:
            return PolicyAction.ORDER_VIEW
        if method == "POST":
            return PolicyAction.ORDER_CREATE
        if method == "DELETE":
            return PolicyAction.ORDER_DELETE
        return PolicyAction.ORDER_UPDATE

    def has_permission(self, request, view):
        action = self._action_for_method(request.method)
        decision = evaluate_policy(request.user, action, request=request)
        if not decision.allowed:
            _attach_denial(request, decision)
            self.message = decision.reason
        return decision.allowed

    def has_object_permission(self, request, view, obj):
        action = self._action_for_method(request.method)
        decision = evaluate_policy(request.user, action, resource=obj, request=request)
        if not decision.allowed:
            _attach_denial(request, decision)
            self.message = decision.reason
        return decision.allowed
