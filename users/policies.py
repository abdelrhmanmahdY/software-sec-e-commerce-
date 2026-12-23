"""
Central Policy-Based Access Control (PBAC) engine for SecureShop.

Combines all six access-control models in a single rulebook ("one rulebook,
kept in one place, used by every door"):

1. RBAC  - Role-Based Access Control (`user`, `staff`, `admin`)
2. MAC   - Mandatory Access Control (security labels & role clearance levels)
3. ABAC  - Attribute-Based Access Control (active state, MFA verification,
           step-up MFA freshness, target/resource attributes)
4. DAC   - Discretionary / Owner Access Control (own orders, cart, account)
5. ReBAC - Relationship-Based Access Control (actor != target for role changes
           & deletion, privilege hierarchy, last-active-admin protection)
6. PBAC  - Centralized policy evaluation, enforcement, and structured audit metadata
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from typing import Any

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied

from .models import UserProfile, get_user_role


class SecurityLabel(IntEnum):
    """MAC classification levels enforced by the system."""
    PUBLIC = 0
    INTERNAL = 1
    CONFIDENTIAL = 2
    RESTRICTED = 3


ROLE_CLEARANCE: dict[str, SecurityLabel] = {
    UserProfile.Role.USER: SecurityLabel.PUBLIC,
    UserProfile.Role.STAFF: SecurityLabel.INTERNAL,
    UserProfile.Role.ADMIN: SecurityLabel.RESTRICTED,
}

ROLE_RANK: dict[str, int] = {
    UserProfile.Role.USER: 1,
    UserProfile.Role.STAFF: 2,
    UserProfile.Role.ADMIN: 3,
}


class PolicyAction(StrEnum):
    # Storefront & personal account
    SHOP_BROWSE = "shop.browse"
    CART_MANAGE = "cart.manage"
    CHECKOUT_PERFORM = "checkout.perform"
    PROFILE_MANAGE = "profile.manage"
    USER_DELETE_SELF = "user.delete_self"

    # Catalog
    PRODUCT_VIEW = "product.view"
    PRODUCT_MANAGE = "product.manage"
    PRODUCT_DELETE = "product.delete"
    CATEGORY_MANAGE = "category.manage"

    # Orders
    ORDER_VIEW = "order.view"
    ORDER_LIST_ALL = "order.list_all"
    ORDER_CREATE = "order.create"
    ORDER_UPDATE = "order.update"
    ORDER_DELETE = "order.delete"
    ORDER_EXPORT = "order.export"
    ORDER_ITEM_MANAGE = "order_item.manage"

    # Operations dashboard & reports
    DASHBOARD_VIEW = "dashboard.view"
    REPORTS_VIEW = "reports.view"

    # Administration & security governance
    USER_LIST = "user.list"
    USER_UPDATE_ROLE = "user.update_role"
    USER_DELETE = "user.delete"
    AUDIT_VIEW = "audit.view"
    API_DOCS_VIEW = "api_docs.view"


@dataclass(frozen=True)
class PolicyRule:
    action: PolicyAction
    allowed_roles: frozenset[str]
    min_label: SecurityLabel
    require_owner_for_user: bool = False
    require_owner_always: bool = False
    forbid_self_target: bool = False
    protect_last_admin: bool = False
    require_step_up_mfa: bool = False
    allow_anonymous: bool = False
    description: str = ""


ALL_ROLES = frozenset({
    UserProfile.Role.USER,
    UserProfile.Role.STAFF,
    UserProfile.Role.ADMIN,
})
STAFF_AND_ADMIN = frozenset({
    UserProfile.Role.STAFF,
    UserProfile.Role.ADMIN,
})
ADMIN_ONLY = frozenset({
    UserProfile.Role.ADMIN,
})


# Central rulebook (PBAC): every dashboard view and DRF endpoint resolves here.
POLICY_RULES: dict[PolicyAction, PolicyRule] = {
    # --- Customer / Standard User capabilities ---
    PolicyAction.SHOP_BROWSE: PolicyRule(
        action=PolicyAction.SHOP_BROWSE,
        allowed_roles=ALL_ROLES,
        min_label=SecurityLabel.PUBLIC,
        description="Browse active catalog items in storefront.",
    ),
    PolicyAction.PRODUCT_VIEW: PolicyRule(
        action=PolicyAction.PRODUCT_VIEW,
        allowed_roles=ALL_ROLES,
        min_label=SecurityLabel.PUBLIC,
        allow_anonymous=True,
        description="Read catalog products and categories.",
    ),
    PolicyAction.CART_MANAGE: PolicyRule(
        action=PolicyAction.CART_MANAGE,
        allowed_roles=ALL_ROLES,
        min_label=SecurityLabel.PUBLIC,
        require_owner_always=True,
        description="View and modify own shopping cart (DAC owner-only).",
    ),
    PolicyAction.CHECKOUT_PERFORM: PolicyRule(
        action=PolicyAction.CHECKOUT_PERFORM,
        allowed_roles=ALL_ROLES,
        min_label=SecurityLabel.PUBLIC,
        require_owner_always=True,
        description="Complete checkout for own cart.",
    ),
    PolicyAction.PROFILE_MANAGE: PolicyRule(
        action=PolicyAction.PROFILE_MANAGE,
        allowed_roles=ALL_ROLES,
        min_label=SecurityLabel.PUBLIC,
        require_owner_always=True,
        description="View/update own profile, password, and 2FA settings.",
    ),
    PolicyAction.USER_DELETE_SELF: PolicyRule(
        action=PolicyAction.USER_DELETE_SELF,
        allowed_roles=ALL_ROLES,
        min_label=SecurityLabel.PUBLIC,
        require_owner_always=True,
        protect_last_admin=True,
        description="Delete own account (blocked if last active admin).",
    ),
    PolicyAction.ORDER_CREATE: PolicyRule(
        action=PolicyAction.ORDER_CREATE,
        allowed_roles=ALL_ROLES,
        min_label=SecurityLabel.PUBLIC,
        description="Create a new order for self.",
    ),
    PolicyAction.ORDER_VIEW: PolicyRule(
        action=PolicyAction.ORDER_VIEW,
        allowed_roles=ALL_ROLES,
        min_label=SecurityLabel.PUBLIC,
        require_owner_for_user=True,
        description="View own orders (user) or any order (staff/admin).",
    ),

    # --- Staff & Admin operational capabilities ---
    PolicyAction.DASHBOARD_VIEW: PolicyRule(
        action=PolicyAction.DASHBOARD_VIEW,
        allowed_roles=STAFF_AND_ADMIN,
        min_label=SecurityLabel.INTERNAL,
        description="View store operations dashboard.",
    ),
    PolicyAction.REPORTS_VIEW: PolicyRule(
        action=PolicyAction.REPORTS_VIEW,
        allowed_roles=STAFF_AND_ADMIN,
        min_label=SecurityLabel.INTERNAL,
        description="View operational sales reports.",
    ),
    PolicyAction.PRODUCT_MANAGE: PolicyRule(
        action=PolicyAction.PRODUCT_MANAGE,
        allowed_roles=STAFF_AND_ADMIN,
        min_label=SecurityLabel.INTERNAL,
        description="Create and update products.",
    ),
    PolicyAction.CATEGORY_MANAGE: PolicyRule(
        action=PolicyAction.CATEGORY_MANAGE,
        allowed_roles=STAFF_AND_ADMIN,
        min_label=SecurityLabel.INTERNAL,
        description="Create and update product categories.",
    ),
    PolicyAction.ORDER_LIST_ALL: PolicyRule(
        action=PolicyAction.ORDER_LIST_ALL,
        allowed_roles=STAFF_AND_ADMIN,
        min_label=SecurityLabel.INTERNAL,
        description="List orders across all customers.",
    ),
    PolicyAction.ORDER_UPDATE: PolicyRule(
        action=PolicyAction.ORDER_UPDATE,
        allowed_roles=STAFF_AND_ADMIN,
        min_label=SecurityLabel.INTERNAL,
        description="Update order fulfillment status.",
    ),
    PolicyAction.ORDER_ITEM_MANAGE: PolicyRule(
        action=PolicyAction.ORDER_ITEM_MANAGE,
        allowed_roles=STAFF_AND_ADMIN,
        min_label=SecurityLabel.INTERNAL,
        description="Inspect or manage individual order line items.",
    ),

    # --- Admin-only governance & destructive capabilities ---
    PolicyAction.PRODUCT_DELETE: PolicyRule(
        action=PolicyAction.PRODUCT_DELETE,
        allowed_roles=ADMIN_ONLY,
        min_label=SecurityLabel.CONFIDENTIAL,
        description="Permanently delete a product or category.",
    ),
    PolicyAction.ORDER_DELETE: PolicyRule(
        action=PolicyAction.ORDER_DELETE,
        allowed_roles=ADMIN_ONLY,
        min_label=SecurityLabel.CONFIDENTIAL,
        require_step_up_mfa=True,
        description="Permanently delete an order.",
    ),
    PolicyAction.ORDER_EXPORT: PolicyRule(
        action=PolicyAction.ORDER_EXPORT,
        allowed_roles=ADMIN_ONLY,
        min_label=SecurityLabel.CONFIDENTIAL,
        require_step_up_mfa=True,
        description="Export all orders as CSV (bulk data access).",
    ),
    PolicyAction.USER_LIST: PolicyRule(
        action=PolicyAction.USER_LIST,
        allowed_roles=ADMIN_ONLY,
        min_label=SecurityLabel.CONFIDENTIAL,
        description="View full user directory.",
    ),
    PolicyAction.USER_UPDATE_ROLE: PolicyRule(
        action=PolicyAction.USER_UPDATE_ROLE,
        allowed_roles=ADMIN_ONLY,
        min_label=SecurityLabel.CONFIDENTIAL,
        forbid_self_target=True,
        protect_last_admin=True,
        require_step_up_mfa=True,
        description="Change another user's role (user/staff/admin).",
    ),
    PolicyAction.USER_DELETE: PolicyRule(
        action=PolicyAction.USER_DELETE,
        allowed_roles=ADMIN_ONLY,
        min_label=SecurityLabel.CONFIDENTIAL,
        forbid_self_target=True,
        protect_last_admin=True,
        require_step_up_mfa=True,
        description="Delete another user's account.",
    ),
    PolicyAction.AUDIT_VIEW: PolicyRule(
        action=PolicyAction.AUDIT_VIEW,
        allowed_roles=ADMIN_ONLY,
        min_label=SecurityLabel.RESTRICTED,
        description="View security audit logs.",
    ),
    PolicyAction.API_DOCS_VIEW: PolicyRule(
        action=PolicyAction.API_DOCS_VIEW,
        allowed_roles=ADMIN_ONLY,
        min_label=SecurityLabel.RESTRICTED,
        description="View interactive Swagger/ReDoc API documentation.",
    ),
}


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    action: str
    role: str
    model: str
    reason: str

    def to_audit_dict(self) -> dict[str, str]:
        return {
            "policy_action": str(self.action),
            "role": str(self.role or "anonymous"),
            "model": str(self.model),
            "reason": str(self.reason),
        }


def _is_resource_owner(user, resource: Any) -> bool:
    if resource is None or user is None:
        return False
    if isinstance(resource, User):
        return resource.pk == user.pk
    if hasattr(resource, "user_id"):
        return resource.user_id == user.pk
    if hasattr(resource, "cart") and hasattr(resource.cart, "user_id"):
        return resource.cart.user_id == user.pk
    if hasattr(resource, "order") and hasattr(resource.order, "user_id"):
        return resource.order.user_id == user.pk
    return False


def _is_last_active_admin(target_user: User) -> bool:
    if not (target_user.is_active and target_user.is_superuser):
        return False
    other_admins = User.objects.filter(
        is_active=True,
        is_superuser=True,
    ).exclude(pk=target_user.pk)
    return not other_admins.exists()


def _check_abac_mfa(user, rule: PolicyRule, request) -> PolicyDecision | None:
    """ABAC check: enforce MFA attributes on session-authenticated requests."""
    role = get_user_role(user)
    profile = getattr(user, "profile", None)
    totp_enabled = bool(profile and profile.totp_enabled and profile.totp_secret)

    # Optional strict policy for privileged roles (staff/admin)
    if (
        getattr(settings, "ENFORCE_PRIVILEGED_MFA", False)
        and role in STAFF_AND_ADMIN
        and rule.min_label >= SecurityLabel.INTERNAL
        and not totp_enabled
    ):
        return PolicyDecision(
            allowed=False,
            action=rule.action.value,
            role=role,
            model="ABAC",
            reason="Privileged role requires TOTP 2FA to be enabled.",
        )

    if request is None or not hasattr(request, "session"):
        return None

    # Only enforce session MFA attributes when authenticated via Django session
    # (JWT API requests enforce TOTP at token issuance in AuditedTokenObtainPairView).
    is_session_auth = bool(request.session.get("_auth_user_id"))
    if not is_session_auth:
        return None

    if totp_enabled and rule.require_step_up_mfa:
        verified = bool(request.session.get("mfa_verified", False))
        verified_at = request.session.get("mfa_verified_at")
        ttl = getattr(settings, "TOTP_STEP_UP_TTL_SECONDS", 30 * 60)
        if not verified or not isinstance(verified_at, (int, float)) or (time.time() - verified_at) > ttl:
            return PolicyDecision(
                allowed=False,
                action=rule.action.value,
                role=role,
                model="ABAC",
                reason="Fresh MFA verification required for sensitive action.",
            )

    return None


def evaluate_policy(
    user,
    action: PolicyAction | str,
    *,
    resource: Any = None,
    request=None,
    context: dict[str, Any] | None = None,
) -> PolicyDecision:
    """Evaluate the central policy rulebook for (user, action, resource, context)."""
    policy_action = PolicyAction(action)
    rule = POLICY_RULES[policy_action]
    ctx = context or {}

    is_authenticated = bool(user and getattr(user, "is_authenticated", False))
    if not is_authenticated:
        if rule.allow_anonymous:
            return PolicyDecision(
                allowed=True,
                action=policy_action.value,
                role="anonymous",
                model="PBAC",
                reason="Anonymous read allowed by policy.",
            )
        return PolicyDecision(
            allowed=False,
            action=policy_action.value,
            role="anonymous",
            model="PBAC",
            reason="Authentication required.",
        )

    role = get_user_role(user)

    # 1. ABAC: Subject must be active
    if not getattr(user, "is_active", False):
        return PolicyDecision(
            allowed=False,
            action=policy_action.value,
            role=role,
            model="ABAC",
            reason="Inactive accounts are denied access.",
        )

    # 2. RBAC: Role membership check
    if role not in rule.allowed_roles:
        return PolicyDecision(
            allowed=False,
            action=policy_action.value,
            role=role,
            model="RBAC",
            reason=f"Role '{role}' is not permitted for '{policy_action.value}'.",
        )

    # 3. MAC: Clearance level must dominate resource/action security label
    clearance = ROLE_CLEARANCE.get(role, SecurityLabel.PUBLIC)
    if clearance < rule.min_label:
        return PolicyDecision(
            allowed=False,
            action=policy_action.value,
            role=role,
            model="MAC",
            reason=(
                f"Clearance '{clearance.name}' is below required label "
                f"'{rule.min_label.name}'."
            ),
        )

    # 4. DAC: Owner check
    if resource is not None:
        if rule.require_owner_always and not _is_resource_owner(user, resource):
            return PolicyDecision(
                allowed=False,
                action=policy_action.value,
                role=role,
                model="DAC",
                reason="Only the resource owner may perform this action.",
            )
        if (
            rule.require_owner_for_user
            and role == UserProfile.Role.USER
            and not _is_resource_owner(user, resource)
        ):
            return PolicyDecision(
                allowed=False,
                action=policy_action.value,
                role=role,
                model="DAC",
                reason="Standard users may only access their own resources.",
            )

    # 5. ReBAC: Actor-to-target relationship checks
    if isinstance(resource, User):
        if rule.forbid_self_target and resource.pk == user.pk:
            return PolicyDecision(
                allowed=False,
                action=policy_action.value,
                role=role,
                model="ReBAC",
                reason="Users cannot perform this administrative action on themselves.",
            )

        target_role = get_user_role(resource)
        if (
            policy_action in {PolicyAction.USER_UPDATE_ROLE, PolicyAction.USER_DELETE}
            and ROLE_RANK.get(role, 0) < ROLE_RANK.get(target_role, 0)
        ):
            return PolicyDecision(
                allowed=False,
                action=policy_action.value,
                role=role,
                model="ReBAC",
                reason="Cannot modify a user with higher privilege.",
            )

        if rule.protect_last_admin and _is_last_active_admin(resource):
            new_role = ctx.get("new_role")
            if policy_action != PolicyAction.USER_UPDATE_ROLE or (
                new_role and new_role != UserProfile.Role.ADMIN
            ):
                return PolicyDecision(
                    allowed=False,
                    action=policy_action.value,
                    role=role,
                    model="ReBAC",
                    reason="Cannot demote or delete the last active administrator.",
                )

    # 6. ABAC: Validate target role value & MFA attributes
    if policy_action == PolicyAction.USER_UPDATE_ROLE and "new_role" in ctx:
        new_role = ctx["new_role"]
        valid_roles = {c.value for c in UserProfile.Role}
        if new_role not in valid_roles:
            return PolicyDecision(
                allowed=False,
                action=policy_action.value,
                role=role,
                model="ABAC",
                reason=f"Invalid target role '{new_role}'.",
            )
        if ROLE_RANK.get(new_role, 0) > ROLE_RANK.get(role, 0):
            return PolicyDecision(
                allowed=False,
                action=policy_action.value,
                role=role,
                model="ReBAC",
                reason="Cannot assign a role higher than your own.",
            )

    mfa_denial = _check_abac_mfa(user, rule, request)
    if mfa_denial is not None:
        return mfa_denial

    return PolicyDecision(
        allowed=True,
        action=policy_action.value,
        role=role,
        model="PBAC",
        reason="Allowed by central policy.",
    )


def authorize(
    user,
    action: PolicyAction | str,
    *,
    resource: Any = None,
    request=None,
    context: dict[str, Any] | None = None,
) -> PolicyDecision:
    """Enforce central policy; attaches denial metadata to request and raises PermissionDenied."""
    decision = evaluate_policy(
        user,
        action,
        resource=resource,
        request=request,
        context=context,
    )
    if not decision.allowed:
        if request is not None:
            raw_request = getattr(request, "_request", request)
            raw_request._policy_denial = decision.to_audit_dict()
        raise PermissionDenied(decision.reason)
    return decision


def get_user_policy_summary(user) -> dict[str, Any]:
    """Return a structured summary of the user's role, MAC clearance, and permitted actions."""
    role = get_user_role(user)
    clearance = ROLE_CLEARANCE.get(role, SecurityLabel.PUBLIC)
    allowed_actions = [
        rule.action.value
        for rule in POLICY_RULES.values()
        if role in rule.allowed_roles and clearance >= rule.min_label
    ]
    return {
        "role": role or "anonymous",
        "clearance": clearance.name if role else "NONE",
        "allowed_actions": sorted(allowed_actions),
    }
