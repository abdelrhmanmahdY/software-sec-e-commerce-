import csv
import json
import secrets
import time

from django.conf import settings as django_settings
from django.contrib import messages
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.models import User
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.timezone import now, timedelta
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from audit.models import AuditLog
from audit.utils import (
    clear_throttle,
    get_client_ip,
    is_totp_locked_out,
    record_totp_failure,
)
from carts.models import Cart, CartItem
from orders.models import Order
from products.models import Category, Product
from users.forms import (
    CustomPasswordChangeForm,
    CustomUserCreationForm,
    OrderForm,
    ProductForm,
    UserUpdateForm,
)
from users.models import (
    Coupon,
    NewsletterSubscriber,
    UserProfile,
    get_user_role,
    sync_user_role,
)
from users.permissions import policy_required
from users.policies import PolicyAction, authorize, evaluate_policy
from users.totp import (
    consume_recovery_code,
    consume_totp_code,
    encrypt_totp_secret,
    generate_recovery_codes,
    generate_totp_secret,
    get_matching_totp_counter,
    get_otpauth_uri,
    hash_recovery_codes,
)


def _apply_no_store_headers(response):
    response["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response["Pragma"] = "no-cache"
    response["Expires"] = "0"
    return response


def _post_login_redirect(user):
    role = get_user_role(user)
    if role in {UserProfile.Role.ADMIN, UserProfile.Role.STAFF}:
        return redirect("dashboard_home")
    return redirect("shop")


@login_required
@policy_required(PolicyAction.DASHBOARD_VIEW)
def admin_dashboard(request):
    period = request.GET.get("period", "all")
    today = now().date()
    start_date = None
    if period == "day":
        start_date = today
    elif period == "week":
        start_date = today - timedelta(days=7)
    elif period == "month":
        start_date = today.replace(day=1)
    orders = Order.objects.all().order_by("-created_at")
    if start_date:
        orders = orders.filter(created_at__date__gte=start_date)
    total_sales = sum(order.total_amount for order in orders)
    sales_by_month = []
    for month in range(1, 13):
        monthly_orders = orders.filter(created_at__month=month)
        month_total = sum(sum(item.price * item.quantity for item in order.items.all()) for order in monthly_orders)
        sales_by_month.append(float(month_total))
    categories = Category.objects.all()
    revenue_data = []
    for category in categories:
        category_total = sum(
            item.price * item.quantity
            for order in orders
            for item in order.items.all()
            if item.product.category == category
        )
        revenue_data.append(float(category_total))
    context = {
        "users_count": User.objects.count(),
        "products_count": Product.objects.count(),
        "orders_count": orders.count(),
        "total_sales": float(total_sales),
        "period": period,
        "recent_orders": orders[:5],
        "sales_by_month_json": json.dumps(sales_by_month),
        "revenue_labels_json": json.dumps([c.name for c in categories]),
        "revenue_data_json": json.dumps(revenue_data),
        "user_role": get_user_role(request.user),
    }
    return render(request, "dashboard/admin_dashboard.html", context)


@login_required
@policy_required(PolicyAction.REPORTS_VIEW)
def reports_view(request):
    orders = Order.objects.all().order_by("-created_at")
    total_sales = sum(sum(item.price * item.quantity for item in order.items.all()) for order in orders)
    return render(request, "dashboard/reports.html", {"orders": orders, "total_sales": total_sales})


@login_required
@policy_required(PolicyAction.USER_LIST)
def users_list(request):
    users = User.objects.select_related("profile").all().order_by("username")
    month_start = now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    context = {
        "users": users,
        "total_users": users.count(),
        "admin_count": users.filter(is_superuser=True).count(),
        "staff_count": users.filter(is_staff=True, is_superuser=False).count(),
        "user_count": users.filter(is_staff=False, is_superuser=False).count(),
        "recent_users": users.filter(date_joined__gte=month_start).count(),
    }
    return render(request, "dashboard/users.html", context)


@login_required
@policy_required(PolicyAction.USER_UPDATE_ROLE)
def user_update_role(request, pk):
    target_user = get_object_or_404(User.objects.select_related("profile"), pk=pk)
    old_role = get_user_role(target_user)
    if request.method == "POST":
        new_role = (request.POST.get("role") or "").strip().lower()
        authorize(
            request.user,
            PolicyAction.USER_UPDATE_ROLE,
            resource=target_user,
            request=request,
            context={"new_role": new_role},
        )
        sync_user_role(target_user, new_role)
        if old_role != new_role:
            AuditLog.record(
                AuditLog.Action.ROLE_CHANGED,
                request=request,
                object_type="User",
                object_id=str(target_user.pk),
                object_repr=str(target_user),
                changes={"role": [old_role, new_role]},
            )
        messages.success(
            request,
            f"Role for {target_user.username} updated to {new_role} successfully!",
        )
        return redirect("users_list")
    return render(
        request,
        "dashboard/user_role_form.html",
        {
            "target_user": target_user,
            "current_role": old_role,
            "role_choices": UserProfile.Role.choices,
        },
    )


@login_required
@policy_required(PolicyAction.USER_DELETE)
def admin_user_delete(request, pk):
    target_user = get_object_or_404(User, pk=pk)
    if request.method == "POST":
        authorize(
            request.user,
            PolicyAction.USER_DELETE,
            resource=target_user,
            request=request,
        )
        target_user.delete()
        messages.success(request, "User deleted successfully!")
        return redirect("users_list")
    return render(request, "dashboard/user_confirm_delete.html", {"target_user": target_user, "user": target_user})


@never_cache
def login_view(request):
    if request.method == "POST":
        form = AuthenticationForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            profile = getattr(user, "profile", None)
            if profile and profile.has_totp_configured:
                request.session.cycle_key()
                request.session["pre_2fa_user_id"] = user.pk
                request.session["pre_2fa_backend"] = getattr(
                    user,
                    "backend",
                    django_settings.AUTHENTICATION_BACKENDS[0],
                )
                request.session["pre_2fa_issued_at"] = int(time.time())
                request.session.pop("mfa_verified", None)
                request.session.pop("mfa_verified_at", None)
                return redirect("totp_verify")

            request.session.pop("pre_2fa_user_id", None)
            request.session.pop("pre_2fa_backend", None)
            request.session.pop("pre_2fa_issued_at", None)
            request.session.pop("mfa_verified", None)
            request.session.pop("mfa_verified_at", None)
            login(request, user)
            return _post_login_redirect(user)
        if getattr(request, "_login_locked", False):
            messages.error(
                request,
                f"Too many failed attempts. Try again in {django_settings.LOGIN_LOCKOUT_MINUTES} minutes.",
            )
    else:
        form = AuthenticationForm()
    return _apply_no_store_headers(render(request, "dashboard/login.html", {"form": form}))


def _clear_pre_2fa_session(request):
    request.session.pop("pre_2fa_user_id", None)
    request.session.pop("pre_2fa_backend", None)
    request.session.pop("pre_2fa_issued_at", None)


@never_cache
def totp_verify(request):
    user_id = request.session.get("pre_2fa_user_id")
    issued_at = request.session.get("pre_2fa_issued_at")

    if not user_id:
        return redirect("login")

    challenge_ttl = getattr(django_settings, "TOTP_CHALLENGE_TTL_SECONDS", 300)
    if not isinstance(issued_at, (int, float)) or (time.time() - issued_at) > challenge_ttl:
        _clear_pre_2fa_session(request)
        messages.error(request, "Your verification session expired. Please sign in again.")
        return redirect("login")

    user = get_object_or_404(User, pk=user_id)
    profile = getattr(user, "profile", None)

    if not user.is_active or not profile or not profile.has_totp_configured:
        _clear_pre_2fa_session(request)
        return redirect("login")

    ip = get_client_ip(request)
    lockout_minutes = getattr(django_settings, "TOTP_LOCKOUT_MINUTES", 10)

    if is_totp_locked_out(user.pk, ip):
        if request.method == "POST":
            AuditLog.record(
                AuditLog.Action.TOTP_LOCKED,
                request=request,
                user=user,
                object_type="UserProfile",
                object_id=str(profile.pk),
                object_repr=str(profile),
                changes={"channel": "web", "reason": "TOTP lockout active"},
            )
        messages.error(
            request,
            f"Too many verification attempts. Try again in {lockout_minutes} minutes.",
        )
        response = render(
            request,
            "dashboard/totp_verify.html",
            {
                "username": user.username,
                "locked": True,
                "has_recovery_codes": bool(profile.recovery_codes),
            },
            status=429 if request.method == "POST" else 200,
        )
        if request.method == "POST":
            response["Retry-After"] = str(lockout_minutes * 60)
        return _apply_no_store_headers(response)

    if request.method == "POST":
        code = request.POST.get("code", "").strip()
        recovery_code = request.POST.get("recovery_code", "").strip()

        verified = False
        method_used = "totp"
        if recovery_code:
            method_used = "recovery_code"
            verified = consume_recovery_code(profile, recovery_code)
        elif code:
            verified = consume_totp_code(profile, code, require_enabled=True)

        if verified:
            clear_throttle("totp_user", user.pk)
            backend = request.session.get(
                "pre_2fa_backend",
                django_settings.AUTHENTICATION_BACKENDS[0],
            )
            _clear_pre_2fa_session(request)
            login(request, user, backend=backend)
            request.session["mfa_verified"] = True
            request.session["mfa_verified_at"] = int(time.time())
            AuditLog.record(
                AuditLog.Action.TOTP_SUCCESS,
                request=request,
                user=user,
                object_type="UserProfile",
                object_id=str(profile.pk),
                object_repr=str(profile),
                changes={"channel": "web", "method": method_used},
            )
            if method_used == "recovery_code":
                messages.warning(
                    request,
                    f"Signed in with a one-time recovery code. {len(profile.recovery_codes)} recovery codes remaining.",
                )
            return _post_login_redirect(user)

        result = record_totp_failure(user_id=user.pk, ip=ip)
        AuditLog.record(
            AuditLog.Action.TOTP_FAILED,
            request=request,
            user=user,
            object_type="UserProfile",
            object_id=str(profile.pk),
            object_repr=str(profile),
            changes={
                "channel": "web",
                "method": method_used,
                "user_failures": result["user"]["failures"],
                "ip_failures": result["ip"]["failures"],
            },
        )

        if result["locked"]:
            AuditLog.record(
                AuditLog.Action.TOTP_LOCKED,
                request=request,
                user=user,
                object_type="UserProfile",
                object_id=str(profile.pk),
                object_repr=str(profile),
                changes={
                    "channel": "web",
                    "user_locked": result["user"]["locked"],
                    "ip_locked": result["ip"]["locked"],
                },
            )
            messages.error(
                request,
                f"Too many failed attempts. Try again in {lockout_minutes} minutes.",
            )
            response = render(
                request,
                "dashboard/totp_verify.html",
                {
                    "username": user.username,
                    "locked": True,
                    "has_recovery_codes": bool(profile.recovery_codes),
                },
                status=429,
            )
            response["Retry-After"] = str(lockout_minutes * 60)
            return _apply_no_store_headers(response)

        messages.error(
            request,
            "Invalid verification code. Please try again.",
        )

    return _apply_no_store_headers(
        render(
            request,
            "dashboard/totp_verify.html",
            {
                "username": user.username,
                "locked": False,
                "has_recovery_codes": bool(profile.recovery_codes),
            },
        )
    )


@login_required
@policy_required(PolicyAction.PROFILE_MANAGE)
@never_cache
def totp_setup(request):
    profile = request.user.profile
    ip = get_client_ip(request)
    lockout_minutes = getattr(django_settings, "TOTP_LOCKOUT_MINUTES", 10)

    if request.method == "POST":
        action = (request.POST.get("action") or "enable").strip().lower()

        if action == "regenerate" and not profile.has_totp_configured:
            request.session["pending_totp_secret"] = generate_totp_secret()
            messages.info(request, "Generated a new setup secret key.")
            return redirect("totp_setup")

        if is_totp_locked_out(request.user.pk, ip):
            AuditLog.record(
                AuditLog.Action.TOTP_LOCKED,
                request=request,
                user=request.user,
                object_type="UserProfile",
                object_id=str(profile.pk),
                object_repr=str(profile),
                changes={"channel": "totp_setup", "action": action},
            )
            messages.error(
                request,
                f"Too many verification attempts. Try again in {lockout_minutes} minutes.",
            )
            response = render(
                request,
                "dashboard/totp_setup.html",
                {
                    "totp_enabled": profile.has_totp_configured,
                    "remaining_recovery_codes": len(profile.recovery_codes or []),
                    "locked": True,
                },
                status=429,
            )
            response["Retry-After"] = str(lockout_minutes * 60)
            return _apply_no_store_headers(response)

        if action == "disable":
            if not profile.has_totp_configured:
                return redirect("totp_setup")

            current_password = request.POST.get("current_password", "")
            code = request.POST.get("code", "").strip()
            recovery_code = request.POST.get("recovery_code", "").strip()

            password_ok = bool(current_password and request.user.check_password(current_password))
            otp_ok = False
            if password_ok:
                if recovery_code:
                    otp_ok = consume_recovery_code(profile, recovery_code)
                elif code:
                    otp_ok = consume_totp_code(profile, code, require_enabled=True)

            if password_ok and otp_ok:
                with transaction.atomic():
                    locked_profile = UserProfile.objects.select_for_update().get(pk=profile.pk)
                    locked_profile.totp_enabled = False
                    locked_profile.totp_secret = ""
                    locked_profile.last_totp_counter = None
                    locked_profile.recovery_codes = []
                    locked_profile.save(
                        update_fields=[
                            "totp_enabled",
                            "totp_secret",
                            "last_totp_counter",
                            "recovery_codes",
                        ]
                    )
                clear_throttle("totp_user", request.user.pk)
                request.session.pop("mfa_verified", None)
                request.session.pop("mfa_verified_at", None)
                request.session.pop("pending_totp_secret", None)
                AuditLog.record(
                    AuditLog.Action.TOTP_DISABLED,
                    request=request,
                    user=request.user,
                    object_type="UserProfile",
                    object_id=str(profile.pk),
                    object_repr=str(profile),
                )
                messages.success(request, "Two-Factor Authentication (2FA) has been disabled.")
                return redirect("totp_setup")

            result = record_totp_failure(user_id=request.user.pk, ip=ip)
            AuditLog.record(
                AuditLog.Action.TOTP_FAILED,
                request=request,
                user=request.user,
                object_type="UserProfile",
                object_id=str(profile.pk),
                object_repr=str(profile),
                changes={
                    "channel": "totp_disable",
                    "user_failures": result["user"]["failures"],
                    "ip_failures": result["ip"]["failures"],
                },
            )
            messages.error(
                request,
                "To disable 2FA, you must enter your current password and a valid 6-digit code (or recovery code).",
            )
            return redirect("totp_setup")

        # Enable 2FA using the session-staged pending secret (never persisted until verified)
        pending_secret = request.session.get("pending_totp_secret") or (
            profile.get_totp_secret() if not profile.totp_enabled and profile.totp_secret else ""
        )
        code = request.POST.get("code", "").strip()
        matched_counter = get_matching_totp_counter(pending_secret, code) if pending_secret else None

        if matched_counter is not None:
            recovery_codes = generate_recovery_codes()
            hashed_codes = hash_recovery_codes(recovery_codes)
            with transaction.atomic():
                locked_profile = UserProfile.objects.select_for_update().get(pk=profile.pk)
                locked_profile.totp_secret = encrypt_totp_secret(pending_secret)
                locked_profile.totp_enabled = True
                locked_profile.last_totp_counter = matched_counter
                locked_profile.recovery_codes = hashed_codes
                locked_profile.save(
                    update_fields=[
                        "totp_secret",
                        "totp_enabled",
                        "last_totp_counter",
                        "recovery_codes",
                    ]
                )
            clear_throttle("totp_user", request.user.pk)
            request.session.pop("pending_totp_secret", None)
            request.session["new_totp_recovery_codes"] = recovery_codes
            request.session["mfa_verified"] = True
            request.session["mfa_verified_at"] = int(time.time())
            AuditLog.record(
                AuditLog.Action.TOTP_ENABLED,
                request=request,
                user=request.user,
                object_type="UserProfile",
                object_id=str(profile.pk),
                object_repr=str(profile),
            )
            messages.success(
                request,
                "Two-Factor Authentication (2FA) is now enabled! Save your one-time recovery codes below.",
            )
            return redirect("totp_setup")

        result = record_totp_failure(user_id=request.user.pk, ip=ip)
        AuditLog.record(
            AuditLog.Action.TOTP_FAILED,
            request=request,
            user=request.user,
            object_type="UserProfile",
            object_id=str(profile.pk),
            object_repr=str(profile),
            changes={
                "channel": "totp_enable",
                "user_failures": result["user"]["failures"],
                "ip_failures": result["ip"]["failures"],
            },
        )
        messages.error(
            request,
            "Invalid 6-digit code. Make sure your authenticator app time is synced.",
        )

    new_recovery_codes = request.session.pop("new_totp_recovery_codes", None)
    context = {
        "totp_enabled": profile.has_totp_configured,
        "remaining_recovery_codes": len(profile.recovery_codes or []),
        "new_recovery_codes": new_recovery_codes,
        "locked": is_totp_locked_out(request.user.pk, ip),
    }
    if not profile.has_totp_configured:
        pending_secret = request.session.get("pending_totp_secret")
        if not pending_secret:
            pending_secret = generate_totp_secret()
            request.session["pending_totp_secret"] = pending_secret
        context["totp_secret"] = pending_secret
        context["otpauth_uri"] = get_otpauth_uri(request.user.username, pending_secret)

    return _apply_no_store_headers(render(request, "dashboard/totp_setup.html", context))


@login_required
def logout_view(request):
    logout(request)
    return redirect("login")


def signup_view(request):
    if request.method == "POST":
        form = CustomUserCreationForm(request.POST)
        if form.is_valid():
            user = form.save(commit=False)
            user.is_active = False
            user.save()
            token = signing.dumps(user.pk, salt="account-confirmation")
            confirmation_url = request.build_absolute_uri(f"/dashboard/confirm/{token}/")
            send_mail(
                "Confirm your account",
                f"Hi {user.first_name or user.username},\n\nConfirm your account: {confirmation_url}\n\n"
                "The link is valid for 3 days. If you did not sign up, ignore this e-mail.",
                None,
                [user.email],
                fail_silently=True,
            )
            messages.success(request, "Account created! Check your e-mail for the confirmation link.")
            if django_settings.DEBUG:  # convenience for local development only
                messages.info(request, confirmation_url)
            return redirect("login")
        else:
            messages.error(request, "Please fix the errors below.")
    else:
        form = CustomUserCreationForm()
    return render(request, "dashboard/signup.html", {"form": form})


@login_required
@policy_required(PolicyAction.PROFILE_MANAGE)
def profile(request):
    return render(
        request,
        "dashboard/profile.html",
        {
            "user": request.user,
            "user_role": get_user_role(request.user),
        },
    )


@login_required
@policy_required(PolicyAction.PROFILE_MANAGE)
def settings(request):
    if request.method == "POST":
        form = UserUpdateForm(request.POST, instance=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, "Settings updated successfully!")
            return JsonResponse({"status": "success", "message": "Settings updated successfully"})
        else:
            errors = {field: errs for field, errs in form.errors.items()}
            return JsonResponse(
                {"status": "error", "message": "Please correct the errors in the form", "errors": errors},
                status=400,
            )
    else:
        form = UserUpdateForm(instance=request.user)
    password_form = CustomPasswordChangeForm(user=request.user)
    return render(request, "dashboard/settings.html", {"form": form, "password_form": password_form})


@login_required
@policy_required(PolicyAction.PROFILE_MANAGE)
def password_change(request):
    if request.method == "POST":
        form = CustomPasswordChangeForm(user=request.user, data=request.POST)
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)
            messages.success(request, "Password changed successfully!")
            return JsonResponse({"status": "success", "message": "Password changed successfully"})
        else:
            errors = json.loads(form.errors.as_json())
            return JsonResponse(
                {"status": "error", "message": "Please correct the errors in the form", "errors": errors},
                status=400,
            )
    return JsonResponse({"status": "error", "message": "Invalid request method"}, status=400)


@login_required
def user_delete(request, pk):
    if request.method == "POST":
        target_user = get_object_or_404(User, pk=pk)
        decision = evaluate_policy(
            request.user,
            PolicyAction.USER_DELETE_SELF,
            resource=target_user,
            request=request,
        )
        if not decision.allowed:
            request._policy_denial = decision.to_audit_dict()
            return JsonResponse({"status": "error", "message": decision.reason}, status=403)
        target_user.delete()
        logout(request)
        messages.success(request, "Account deleted successfully!")
        return JsonResponse({"status": "success", "message": "Account deleted successfully"})
    return JsonResponse({"status": "error", "message": "Invalid request"}, status=400)


@login_required
@policy_required(PolicyAction.PRODUCT_MANAGE)
def products_list(request):
    products = Product.objects.all().select_related("category")
    categories = Category.objects.all()
    search = request.GET.get("search", "")
    category = request.GET.get("category", "")
    stock = request.GET.get("stock", "")
    if search:
        products = products.filter(name__icontains=search)
    if category:
        products = products.filter(category__name=category)
    if stock == "inStock":
        products = products.filter(stock__gt=10)
    elif stock == "lowStock":
        products = products.filter(stock__gt=0, stock__lte=10)
    elif stock == "outOfStock":
        products = products.filter(stock=0)
    in_stock = products.filter(stock__gt=10).count()
    low_stock = products.filter(stock__gt=0, stock__lte=10).count()
    out_of_stock = products.filter(stock=0).count()
    paginator = Paginator(products, 5)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)
    context = {
        "page_obj": page_obj,
        "categories": categories,
        "in_stock": in_stock,
        "low_stock": low_stock,
        "out_of_stock": out_of_stock,
        "request": request,
    }
    return render(request, "dashboard/products.html", context)


@login_required
@policy_required(PolicyAction.PRODUCT_MANAGE)
def product_create(request):
    if request.method == "POST":
        form = ProductForm(request.POST, request.FILES)
        if form.is_valid():
            form.save()
            messages.success(request, "Product added successfully!")
            return redirect("products_list")
    else:
        form = ProductForm()
    return render(request, "dashboard/product_form.html", {"form": form})


@login_required
@policy_required(PolicyAction.PRODUCT_MANAGE)
def product_update(request, pk):
    product = get_object_or_404(Product, pk=pk)
    if request.method == "POST":
        form = ProductForm(request.POST, request.FILES, instance=product)
        if form.is_valid():
            form.save()
            messages.success(request, "Product updated successfully!")
            return redirect("products_list")
    else:
        form = ProductForm(instance=product)
    products_count = Product.objects.count()
    active_products_count = Product.objects.filter(is_active=True).count()
    low_stock_count = Product.objects.filter(stock__lte=10).count()
    recent_products = Product.objects.order_by("-created_at")[:5]
    context = {
        "form": form,
        "products_count": products_count,
        "active_products_count": active_products_count,
        "low_stock_count": low_stock_count,
        "recent_products": recent_products,
    }
    return render(request, "dashboard/product_form.html", context)


@login_required
@policy_required(PolicyAction.PRODUCT_DELETE)
@require_POST
def product_delete(request, pk):
    product = get_object_or_404(Product, pk=pk)
    product.delete()
    messages.success(request, "Product deleted successfully!")
    return redirect("products_list")


@login_required
@policy_required(PolicyAction.ORDER_VIEW)
def orders_list(request):
    if evaluate_policy(request.user, PolicyAction.ORDER_LIST_ALL, request=request).allowed:
        orders = Order.objects.all().order_by("-created_at")
    else:
        orders = Order.objects.filter(user=request.user).order_by("-created_at")
    paginator = Paginator(orders, 10)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)
    context = {
        "orders": page_obj,
        "total_orders": orders.count(),
        "completed": orders.filter(status="Completed").count(),
        "processing": orders.filter(status="Processing").count(),
        "pending": orders.filter(status="Pending").count(),
    }
    return render(request, "dashboard/orders.html", context)


@login_required
@policy_required(PolicyAction.ORDER_CREATE)
def order_create(request):
    if request.method == "POST":
        form = OrderForm(request.POST)
        if form.is_valid():
            order = form.save(commit=False)
            order.user = request.user
            if not evaluate_policy(request.user, PolicyAction.ORDER_UPDATE, request=request).allowed:
                order.status = "Pending"
            order.save()
            messages.success(request, "Order created successfully!")
            return redirect("orders_list")
    else:
        form = OrderForm()
    return render(request, "dashboard/order_update.html", {"form": form})


@login_required
@policy_required(PolicyAction.ORDER_UPDATE)
def order_update(request, pk):
    order = get_object_or_404(Order, pk=pk)
    if request.method == "POST":
        form = OrderForm(request.POST, instance=order)
        if form.is_valid():
            form.save()
            messages.success(request, "Order updated successfully!")
            return redirect("orders_list")
    else:
        form = OrderForm(instance=order)
    return render(request, "dashboard/order_update.html", {"order": order, "form": form})


@login_required
@policy_required(PolicyAction.ORDER_DELETE)
def order_delete(request, pk):
    order = get_object_or_404(Order, pk=pk)
    if request.method == "POST":
        order.delete()
        messages.success(request, "Order deleted successfully!")
        return redirect("orders_list")
    return render(request, "dashboard/order_confirm_delete.html", {"order": order})


@login_required
@policy_required(PolicyAction.ORDER_EXPORT)
def export_orders_csv(request):
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="orders.csv"'
    writer = csv.writer(response)
    writer.writerow(["ID", "Customer", "Date", "Total", "Status"])
    for order in Order.objects.all():
        writer.writerow([
            order.id,
            order.user.username if order.user else "Guest",
            order.created_at.strftime("%Y-%m-%d"),
            sum(i.price * i.quantity for i in order.items.all()),
            order.status,
        ])
    return response


@login_required
@policy_required(PolicyAction.CART_MANAGE)
def cart_page(request):
    cart, _ = Cart.objects.get_or_create(user=request.user)
    items = cart.items.select_related("product")
    return render(request, "dashboard/cart.html", {"cart": cart, "items": items})


@login_required
@policy_required(PolicyAction.CART_MANAGE)
def clear_cart(request):
    cart = get_object_or_404(Cart, user=request.user)
    cart.items.all().delete()
    messages.success(request, "Cart cleared successfully!")
    return redirect("cart_page")


@login_required
@policy_required(PolicyAction.CART_MANAGE)
def remove_from_cart(request, item_id):
    item = get_object_or_404(CartItem, id=item_id, cart__user=request.user)
    item.delete()
    messages.success(request, "Item removed from cart!")
    return redirect("cart_page")


@login_required
@policy_required(PolicyAction.SHOP_BROWSE)
def shop_view(request):
    products = Product.objects.filter(stock__gt=0)
    categories = Category.objects.all()
    search = request.GET.get("search", "")
    selected_category = request.GET.get("category", "all")
    max_price = request.GET.get("max_price", "")
    sort = request.GET.get("sort", "name")
    if search:
        products = products.filter(name__icontains=search)
    if selected_category != "all":
        products = products.filter(category__name=selected_category)
    if max_price:
        try:
            max_price = float(max_price)
            products = products.filter(price__lte=max_price)
        except ValueError:
            max_price = 1000
    if sort == "price-low":
        products = products.order_by("price")
    elif sort == "price-high":
        products = products.order_by("-price")
    elif sort == "newest":
        products = products.order_by("-created_at")
    elif sort == "popular":
        products = products.order_by("-views")
    else:
        products = products.order_by("name")
    paginator = Paginator(products, 20)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)
    cart, _ = Cart.objects.get_or_create(user=request.user)
    cart_items_count = cart.items.count()
    if request.method == "POST":
        product_id = request.POST.get("product_id")
        quantity = int(request.POST.get("quantity", 1))
        if product_id:
            product = get_object_or_404(Product, id=product_id, stock__gt=0)
            if quantity <= product.stock:
                cart_item, created = CartItem.objects.get_or_create(
                    cart=cart, product=product, defaults={"quantity": quantity}
                )
                if not created:
                    cart_item.quantity += quantity
                    cart_item.save()
                messages.success(request, f"Added {quantity} × {product.name} to your cart!")
            else:
                messages.error(request, f"Insufficient stock for {product.name}")
        query_params = request.GET.urlencode()
        redirect_url = f"?{query_params}" if query_params else ""
        return redirect(f"{request.path}{redirect_url}")
    context = {
        "page_obj": page_obj,
        "categories": categories,
        "selected_category": selected_category,
        "max_price": max_price,
        "sort": sort,
        "search": search,
        "cart_items_count": cart_items_count,
    }
    return render(request, "dashboard/shop.html", context)


def confirm_email(request, token):
    try:
        user_id = signing.loads(token, salt="account-confirmation", max_age=60 * 60 * 24 * 3)
        user = get_object_or_404(User, pk=user_id)
        user.is_active = True
        user.save(update_fields=["is_active"])
        profile = getattr(user, "profile", None)
        if profile:
            profile.email_confirmed = True
            profile.save(update_fields=["email_confirmed"])
        messages.success(request, "Account confirmed. You can now log in.")
    except signing.BadSignature:
        messages.error(request, "This confirmation link is invalid or has expired.")
    return redirect("login")


def newsletter_signup(request):
    if request.method == "POST":
        if request.content_type == "application/json":
            try:
                payload = json.loads(request.body or "{}")
            except json.JSONDecodeError:
                payload = {}
            email = str(payload.get("email", "")).strip().lower()
        else:
            email = request.POST.get("email", "").strip().lower()
        if not email:
            return JsonResponse({"success": False, "error": "Email is required."}, status=400)
        try:
            validate_email(email)
        except ValidationError:
            return JsonResponse({"success": False, "error": "Invalid email address."}, status=400)
        subscriber, created = NewsletterSubscriber.objects.get_or_create(email=email)
        if created or not subscriber.coupon_code:
            coupon_code = f"NEWS-{secrets.token_hex(6).upper()}"
            Coupon.objects.get_or_create(
                code=coupon_code,
                defaults={"discount_percent": 10, "active": True},
            )
            subscriber.coupon_code = coupon_code
            subscriber.save(update_fields=["coupon_code"])
            return JsonResponse({
                "success": True,
                "message": "You are subscribed! Use your coupon at checkout.",
                "coupon_code": coupon_code,
            })
        return JsonResponse({
            "success": True,
            "message": "You are already subscribed.",
        })
    return JsonResponse({"success": False, "error": "Invalid request."}, status=405)


@login_required
@policy_required(PolicyAction.PRODUCT_VIEW)
def product_detail(request, pk):
    product = get_object_or_404(Product, pk=pk, is_active=True)
    return render(request, "dashboard/product_detail.html", {"product": product})


@login_required
@policy_required(PolicyAction.AUDIT_VIEW)
def audit_log_view(request):
    logs = AuditLog.objects.all()
    action = request.GET.get("action", "")
    username = request.GET.get("username", "").strip()
    if action:
        logs = logs.filter(action=action)
    if username:
        logs = logs.filter(username__icontains=username)
    page_obj = Paginator(logs, 25).get_page(request.GET.get("page"))
    return render(
        request,
        "dashboard/audit_log.html",
        {
            "page_obj": page_obj,
            "actions": AuditLog.Action.choices,
            "selected_action": action,
            "username": username,
        },
    )
