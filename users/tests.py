import re
import time

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from audit.models import AuditLog
from users.models import UserProfile, get_user_role, sync_user_role
from users.policies import PolicyAction, evaluate_policy, get_user_policy_summary
from users.totp import (
    ENCRYPTED_SECRET_PREFIX,
    consume_recovery_code,
    consume_totp_code,
    decrypt_totp_secret,
    encrypt_totp_secret,
    generate_recovery_codes,
    generate_totp_secret,
    get_totp_code,
    hash_recovery_codes,
)

PW = "Str0ng-Passw0rd!"


def _create_user(username, role="user"):
    user = User.objects.create_user(username, f"{username}@example.com", PW)
    sync_user_role(user, role)
    return user


class RolePolicyEngineTests(TestCase):
    def setUp(self):
        self.customer = _create_user("cust1", role="user")
        self.staff = _create_user("staff1", role="staff")
        self.admin = _create_user("admin1", role="admin")

    def test_role_sync_and_profile_summary(self):
        self.assertEqual(get_user_role(self.customer), "user")
        self.assertEqual(get_user_role(self.staff), "staff")
        self.assertEqual(get_user_role(self.admin), "admin")
        self.assertEqual(self.customer.profile.role, "user")
        self.assertEqual(self.staff.profile.role, "staff")
        self.assertEqual(self.admin.profile.role, "admin")

        self.assertEqual(get_user_policy_summary(self.customer)["clearance"], "PUBLIC")
        self.assertEqual(get_user_policy_summary(self.staff)["clearance"], "INTERNAL")
        self.assertEqual(get_user_policy_summary(self.admin)["clearance"], "RESTRICTED")

    def test_api_me_returns_role_clearance_and_allowed_actions(self):
        api = APIClient()
        api.force_authenticate(self.staff)
        resp = api.get("/api/users/me/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["role"], "staff")
        self.assertEqual(data["clearance"], "INTERNAL")
        self.assertIn("product.manage", data["allowed_actions"])
        self.assertNotIn("audit.view", data["allowed_actions"])
        self.assertNotIn("user.update_role", data["allowed_actions"])

    def test_admin_can_assign_all_three_roles_and_rejects_invalid(self):
        self.client.force_login(self.admin)

        # Promote customer -> staff
        resp = self.client.post(reverse("user_update_role", args=[self.customer.pk]), {"role": "staff"})
        self.assertEqual(resp.status_code, 302)
        self.customer.refresh_from_db()
        self.assertEqual(get_user_role(self.customer), "staff")
        self.assertTrue(self.customer.is_staff)
        self.assertFalse(self.customer.is_superuser)

        # Promote staff -> admin
        resp = self.client.post(reverse("user_update_role", args=[self.customer.pk]), {"role": "admin"})
        self.assertEqual(resp.status_code, 302)
        self.customer.refresh_from_db()
        self.assertEqual(get_user_role(self.customer), "admin")
        self.assertTrue(self.customer.is_superuser)

        # Demote back -> user
        resp = self.client.post(reverse("user_update_role", args=[self.customer.pk]), {"role": "user"})
        self.assertEqual(resp.status_code, 302)
        self.customer.refresh_from_db()
        self.assertEqual(get_user_role(self.customer), "user")
        self.assertFalse(self.customer.is_staff)

        # Invalid role name rejected (403 ABAC)
        resp = self.client.post(reverse("user_update_role", args=[self.customer.pk]), {"role": "supergod"})
        self.assertEqual(resp.status_code, 403)

    def test_rebac_blocks_deleting_or_demoting_last_active_admin(self):
        # Self-delete blocked for last active admin
        self.client.force_login(self.admin)
        resp = self.client.post(reverse("user_delete", args=[self.admin.pk]))
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(User.objects.filter(pk=self.admin.pk).exists())

        # Direct policy evaluation also blocks last-admin demotion
        decision = evaluate_policy(
            self.admin,
            PolicyAction.USER_UPDATE_ROLE,
            resource=self.admin,
            context={"new_role": "staff"},
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.model, "ReBAC")

    @override_settings(ENFORCE_PRIVILEGED_MFA=True)
    def test_abac_enforces_privileged_mfa_when_enabled(self):
        decision = evaluate_policy(self.admin, PolicyAction.AUDIT_VIEW)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.model, "ABAC")

        # Once TOTP is enabled on admin profile, policy passes (non-session eval)
        profile = self.admin.profile
        profile.set_totp_secret(generate_totp_secret())
        profile.totp_enabled = True
        profile.save()
        self.admin.refresh_from_db()
        decision_after = evaluate_policy(self.admin, PolicyAction.AUDIT_VIEW)
        self.assertTrue(decision_after.allowed)

    def test_abac_step_up_mfa_required_for_sensitive_session_actions_when_2fa_enabled(self):
        profile = self.admin.profile
        profile.set_totp_secret(generate_totp_secret())
        profile.totp_enabled = True
        profile.save()

        # Logged in without mfa_verified session attribute -> blocked on sensitive admin action
        self.client.force_login(self.admin)
        resp = self.client.post(reverse("user_update_role", args=[self.customer.pk]), {"role": "staff"})
        self.assertEqual(resp.status_code, 403)

        # Set fresh mfa_verified session state -> allowed
        session = self.client.session
        session["mfa_verified"] = True
        session["mfa_verified_at"] = int(time.time())
        session.save()

        resp_ok = self.client.post(reverse("user_update_role", args=[self.customer.pk]), {"role": "staff"})
        self.assertEqual(resp_ok.status_code, 302)


class HardenedTotpSecurityTests(TestCase):
    def setUp(self):
        self.user = _create_user("mfa_user", role="user")

    def test_totp_secret_encrypted_at_rest_and_legacy_auto_upgrades(self):
        plain = generate_totp_secret()
        encrypted = encrypt_totp_secret(plain)
        self.assertTrue(encrypted.startswith(ENCRYPTED_SECRET_PREFIX))
        self.assertNotIn(plain, encrypted)
        self.assertEqual(decrypt_totp_secret(encrypted), plain)

        # Legacy plaintext secret still verifies and upgrades to encrypted on consume
        profile = self.user.profile
        profile.totp_secret = plain
        profile.totp_enabled = True
        profile.save()

        code = get_totp_code(plain)
        self.assertTrue(consume_totp_code(profile, code))
        profile.refresh_from_db()
        self.assertTrue(profile.totp_secret.startswith(ENCRYPTED_SECRET_PREFIX))
        self.assertEqual(profile.get_totp_secret(), plain)

        # Replay of same code in same time window is rejected
        self.assertFalse(consume_totp_code(profile, code))

    def test_recovery_codes_are_hashed_and_single_use(self):
        codes = generate_recovery_codes()
        self.assertEqual(len(codes), 8)
        hashed = hash_recovery_codes(codes)
        for raw, enc in zip(codes, hashed):
            self.assertNotIn(raw, enc)

        profile = self.user.profile
        profile.set_totp_secret(generate_totp_secret())
        profile.totp_enabled = True
        profile.recovery_codes = hashed
        profile.save()

        self.assertTrue(consume_recovery_code(profile, codes[0]))
        self.assertFalse(consume_recovery_code(profile, codes[0]))  # single-use
        profile.refresh_from_db()
        self.assertEqual(len(profile.recovery_codes), 7)

    def test_web_totp_setup_verify_expiry_and_protected_disable(self):
        self.client.force_login(self.user)

        # GET setup stages pending secret in session only (not written to DB)
        get_resp = self.client.get(reverse("totp_setup"))
        self.assertEqual(get_resp.status_code, 200)
        self.assertIn("no-store", get_resp["Cache-Control"])
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.totp_secret, "")

        pending_secret = self.client.session["pending_totp_secret"]
        code = get_totp_code(pending_secret)
        post_resp = self.client.post(reverse("totp_setup"), {"action": "enable", "code": code})
        self.assertEqual(post_resp.status_code, 302)

        self.user.profile.refresh_from_db()
        self.assertTrue(self.user.profile.totp_enabled)
        self.assertTrue(self.user.profile.totp_secret.startswith(ENCRYPTED_SECRET_PREFIX))
        self.assertEqual(len(self.user.profile.recovery_codes), 8)
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.TOTP_ENABLED, user=self.user).exists())

        # Secret is NOT exposed in template context once enabled; recovery codes shown ONCE
        after_resp = self.client.get(reverse("totp_setup"))
        self.assertNotIn("totp_secret", after_resp.context)
        recovery_codes = after_resp.context["new_recovery_codes"]
        self.assertEqual(len(recovery_codes), 8)
        second_get = self.client.get(reverse("totp_setup"))
        self.assertIsNone(second_get.context["new_recovery_codes"])

        # Disabling 2FA WITHOUT password + OTP MUST FAIL
        self.client.post(reverse("totp_setup"), {"action": "disable"})
        self.user.profile.refresh_from_db()
        self.assertTrue(self.user.profile.totp_enabled)

        # Disabling with wrong password MUST FAIL
        self.client.post(
            reverse("totp_setup"),
            {"action": "disable", "current_password": "wrong", "recovery_code": recovery_codes[0]},
        )
        self.user.profile.refresh_from_db()
        self.assertTrue(self.user.profile.totp_enabled)

        # Disabling with valid password + valid recovery code SUCCEEDS
        self.client.post(
            reverse("totp_setup"),
            {"action": "disable", "current_password": PW, "recovery_code": recovery_codes[0]},
        )
        self.user.profile.refresh_from_db()
        self.assertFalse(self.user.profile.totp_enabled)
        self.assertEqual(self.user.profile.totp_secret, "")
        self.assertEqual(self.user.profile.recovery_codes, [])
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.TOTP_DISABLED, user=self.user).exists())

    @override_settings(TOTP_CHALLENGE_TTL_SECONDS=60, TOTP_MAX_FAILURES=3)
    def test_web_totp_verify_ttl_and_lockout_returns_429(self):
        plain = generate_totp_secret()
        profile = self.user.profile
        profile.set_totp_secret(plain)
        profile.totp_enabled = True
        profile.save()

        # Login redirects to 2FA challenge
        resp = self.client.post(reverse("login"), {"username": self.user.username, "password": PW})
        self.assertRedirects(resp, reverse("totp_verify"))
        self.assertNotIn("_auth_user_id", self.client.session)

        # Expired pre-2FA challenge is rejected
        session = self.client.session
        session["pre_2fa_issued_at"] = int(time.time()) - 120
        session.save()
        expired_resp = self.client.get(reverse("totp_verify"))
        self.assertRedirects(expired_resp, reverse("login"))
        self.assertNotIn("pre_2fa_user_id", self.client.session)

        # Fresh login + 3 wrong codes -> HTTP 429 lockout
        self.client.post(reverse("login"), {"username": self.user.username, "password": PW})
        self.client.post(reverse("totp_verify"), {"code": "000000"})
        self.client.post(reverse("totp_verify"), {"code": "000001"})
        locked_resp = self.client.post(reverse("totp_verify"), {"code": "000002"})
        self.assertEqual(locked_resp.status_code, 429)
        self.assertIn("Retry-After", locked_resp)
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.TOTP_LOCKED, user=self.user).exists())

    @override_settings(TOTP_MAX_FAILURES=3)
    def test_jwt_login_enforces_totp_blocks_bypass_and_locks_out(self):
        plain = generate_totp_secret()
        codes = generate_recovery_codes()
        profile = self.user.profile
        profile.set_totp_secret(plain)
        profile.totp_enabled = True
        profile.recovery_codes = hash_recovery_codes(codes)
        profile.save()

        api = APIClient()

        # Password alone MUST NOT issue tokens (closes JWT 2FA bypass)
        no_otp = api.post("/api/auth/login/", {"username": self.user.username, "password": PW}, format="json")
        self.assertEqual(no_otp.status_code, 401)
        self.assertTrue(no_otp.json().get("totp_required"))
        self.assertNotIn("access", no_otp.json())

        # Valid TOTP code issues JWT tokens
        valid_code = get_totp_code(plain)
        ok = api.post(
            "/api/auth/login/",
            {"username": self.user.username, "password": PW, "totp_code": valid_code},
            format="json",
        )
        self.assertEqual(ok.status_code, 200)
        self.assertIn("access", ok.json())
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.TOTP_SUCCESS, user=self.user).exists())

        # Replaying the exact same TOTP code fails
        replay = api.post(
            "/api/auth/login/",
            {"username": self.user.username, "password": PW, "totp_code": valid_code},
            format="json",
        )
        self.assertEqual(replay.status_code, 401)

        # Valid one-time recovery code works once, then fails on reuse
        rec_ok = api.post(
            "/api/auth/login/",
            {"username": self.user.username, "password": PW, "recovery_code": codes[0]},
            format="json",
        )
        self.assertEqual(rec_ok.status_code, 200)
        rec_reuse = api.post(
            "/api/auth/login/",
            {"username": self.user.username, "password": PW, "recovery_code": codes[0]},
            format="json",
        )
        self.assertEqual(rec_reuse.status_code, 401)

        # Repeated bad codes trigger HTTP 429 lockout
        api.post("/api/auth/login/", {"username": self.user.username, "password": PW, "totp_code": "111111"}, format="json")
        locked = api.post(
            "/api/auth/login/",
            {"username": self.user.username, "password": PW, "totp_code": "222222"},
            format="json",
        )
        self.assertEqual(locked.status_code, 429)
        self.assertIn("Retry-After", locked)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class RegistrationConfirmationTests(TestCase):
    def test_web_signup_routes_require_email_confirmation(self):
        for path, username in (
            ("/signup/", "root_signup"),
            ("/dashboard/signup/", "dashboard_signup"),
        ):
            with self.subTest(path=path):
                response = self.client.post(
                    path,
                    {
                        "username": username,
                        "first_name": "Test",
                        "last_name": "User",
                        "email": f"{username}@example.test",
                        "password1": "Strong-Disposable-Password-927!",
                        "password2": "Strong-Disposable-Password-927!",
                    },
                )
                self.assertEqual(response.status_code, 302)

                user = User.objects.get(username=username)
                self.assertFalse(user.is_active)
                self.assertFalse(user.profile.email_confirmed)

                email = mail.outbox[-1]
                self.assertIn(user.email, email.to)
                confirmation = re.search(
                    r"https?://[^\s]+(/dashboard/confirm/[^\s]+)",
                    email.body,
                )
                self.assertIsNotNone(confirmation)
                self.client.get(confirmation.group(1))

                user.refresh_from_db()
                user.profile.refresh_from_db()
                self.assertTrue(user.is_active)
                self.assertTrue(user.profile.email_confirmed)
