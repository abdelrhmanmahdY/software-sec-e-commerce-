from django.conf import settings
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView

from users.totp import consume_recovery_code, consume_totp_code

from .models import AuditLog
from .utils import (
    clear_throttle,
    get_client_ip,
    is_locked_out,
    is_totp_locked_out,
    record_totp_failure,
)


class AuditedTokenObtainPairView(TokenObtainPairView):
    """POST /api/auth/login/ - JWT login with lockout (429), TOTP 2FA enforcement, and audit logging."""

    def post(self, request, *args, **kwargs):
        ip = get_client_ip(request)
        username = str(request.data.get("username", "")).lower()
        if username and is_locked_out(username, ip):
            AuditLog.record(AuditLog.Action.LOGIN_LOCKED, request=request, username=username)
            response = Response(
                {"detail": "Too many failed attempts. Try again later."},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
            response["Retry-After"] = str(settings.LOGIN_LOCKOUT_MINUTES * 60)
            return response

        serializer = self.get_serializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
        except TokenError as exc:
            raise InvalidToken(exc.args[0]) from exc

        user = getattr(serializer, "user", None)
        profile = getattr(user, "profile", None) if user is not None else None

        if profile and profile.has_totp_configured:
            if is_totp_locked_out(user.pk, ip):
                AuditLog.record(
                    AuditLog.Action.TOTP_LOCKED,
                    request=request,
                    user=user,
                    object_type="UserProfile",
                    object_id=str(profile.pk),
                    object_repr=str(profile),
                    changes={"channel": "jwt", "reason": "TOTP lockout active"},
                )
                response = Response(
                    {"detail": "Too many verification attempts. Try again later."},
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                )
                response["Retry-After"] = str(getattr(settings, "TOTP_LOCKOUT_MINUTES", 10) * 60)
                return response

            totp_code = str(
                request.data.get("totp_code")
                or request.data.get("otp")
                or ""
            ).strip()
            recovery_code = str(request.data.get("recovery_code") or "").strip()

            if not totp_code and not recovery_code:
                return Response(
                    {
                        "detail": "Two-factor authentication code is required.",
                        "totp_required": True,
                    },
                    status=status.HTTP_401_UNAUTHORIZED,
                )

            verified = False
            method_used = "totp"
            if totp_code:
                verified = consume_totp_code(profile, totp_code, require_enabled=True)
            elif recovery_code:
                method_used = "recovery_code"
                verified = consume_recovery_code(profile, recovery_code)

            if not verified:
                result = record_totp_failure(user_id=user.pk, ip=ip)
                AuditLog.record(
                    AuditLog.Action.TOTP_FAILED,
                    request=request,
                    user=user,
                    object_type="UserProfile",
                    object_id=str(profile.pk),
                    object_repr=str(profile),
                    changes={
                        "channel": "jwt",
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
                            "channel": "jwt",
                            "user_locked": result["user"]["locked"],
                            "ip_locked": result["ip"]["locked"],
                        },
                    )
                    response = Response(
                        {"detail": "Too many failed verification attempts. Try again later."},
                        status=status.HTTP_429_TOO_MANY_REQUESTS,
                    )
                    response["Retry-After"] = str(getattr(settings, "TOTP_LOCKOUT_MINUTES", 10) * 60)
                    return response

                return Response(
                    {"detail": "Invalid two-factor authentication code."},
                    status=status.HTTP_401_UNAUTHORIZED,
                )

            clear_throttle("totp_user", user.pk)
            AuditLog.record(
                AuditLog.Action.TOTP_SUCCESS,
                request=request,
                user=user,
                object_type="UserProfile",
                object_id=str(profile.pk),
                object_repr=str(profile),
                changes={"channel": "jwt", "method": method_used},
            )

        AuditLog.record(AuditLog.Action.LOGIN_SUCCESS, request=request, user=user, username=username)
        return Response(serializer.validated_data, status=status.HTTP_200_OK)


class LogoutAPIView(APIView):
    """POST /api/auth/logout/ {"refresh": "<token>"} - revokes the refresh token."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            RefreshToken(request.data.get("refresh", "")).blacklist()
        except TokenError:
            return Response({"detail": "Invalid token."}, status=status.HTTP_400_BAD_REQUEST)
        AuditLog.record(AuditLog.Action.LOGOUT, request=request)
        return Response(status=status.HTTP_205_RESET_CONTENT)
