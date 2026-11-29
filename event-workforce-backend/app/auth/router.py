import logging
import re
from html import escape

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import HTMLResponse

from app.core.config import RECOVERY_REDIRECT_URL, CONFIRM_EMAIL_REDIRECT_URL
from app.auth.deps import get_current_user
from app.auth.schemas import (
    CompletePasswordResetRequest,
    EmailRequest,
    LoginRequest,
    RefreshRequest,
    RegisterRequest,
    RoleSelectionRequest,
)
from app.services.supabase_client import create_supabase_client, supabase
from app.auth.db import admin_db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["Authentication"])


def _log_auth_error(action: str, exc: Exception) -> None:
    """Log useful diagnostics locally without returning secrets to API clients."""
    logger.exception("%s failed (%s)", action, type(exc).__name__)
    for attribute in ("message", "status", "code", "details", "hint"):
        value = getattr(exc, attribute, None)
        if value:
            logger.error("Supabase %s: %s", attribute, value)


def _public_auth_error(exc: Exception) -> tuple[int, str]:
    """Map common Supabase Auth errors to safe, user-facing responses."""
    message = str(exc).lower()

    if "email rate limit exceeded" in message or "rate limit" in message:
        return 429, "Email rate limit reached. Wait before trying again."
    if "invalid login credentials" in message:
        return 401, "Invalid email or password."
    if "email not confirmed" in message:
        return 401, "Please confirm your email before logging in."
    if "already registered" in message or "already been registered" in message:
        return 409, "An account with this email may already exist."
    if "password" in message and ("weak" in message or "short" in message):
        return 400, "The password does not meet the requirements."
    return 400, "The authentication request could not be completed. Check the server logs."



@router.post("/register", status_code=status.HTTP_201_CREATED)
def register(payload: RegisterRequest):
    try:
        response = supabase.auth.sign_up(
            {
                "email": str(payload.email),
                "password": payload.password,
                "options": {
                    "data": {"full_name": payload.full_name},
                    "redirect_to": CONFIRM_EMAIL_REDIRECT_URL,
                },
            }
        )

        user = response.user
        if not user:
            raise HTTPException(
                status_code=400,
                detail="Registration could not be completed.",
            )

        return {
            "message": (
                "Registration successful. Check your email to confirm your account."
                if response.session is None
                else "Registration successful."
            ),
            "user": {"id": str(user.id), "email": user.email},
            "requires_email_confirmation": response.session is None,
        }
    except HTTPException:
        raise
    except Exception as exc:
        _log_auth_error("Registration", exc)
        http_status, message = _public_auth_error(exc)
        raise HTTPException(status_code=http_status, detail=message) from exc


@router.post("/login")
def login(payload: LoginRequest):
    try:
        response = supabase.auth.sign_in_with_password(
            {"email": str(payload.email), "password": payload.password}
        )

        if not response.user or not response.session:
            raise HTTPException(
                status_code=401,
                detail="Login failed. Check your credentials and email confirmation.",
            )

        return {
            "message": "Login successful.",
            "user": {
                "id": str(response.user.id),
                "email": response.user.email,
            },
            "access_token": response.session.access_token,
            "refresh_token": response.session.refresh_token,
            "token_type": "bearer",
            "expires_in": response.session.expires_in,
        }
    except HTTPException:
        raise
    except Exception as exc:
        _log_auth_error("Login", exc)
        http_status, message = _public_auth_error(exc)
        raise HTTPException(status_code=http_status, detail=message) from exc


@router.get("/me")
def get_me(user=Depends(get_current_user)):
    """Return the authenticated Supabase user and their application profile."""
    try:
        result = (
            admin_db.table("profiles")
            .select("id, full_name, phone, gender, role, role_selected, created_at, updated_at")
            .eq("id", str(user.id))
            .limit(1)
            .execute()
        )
    except Exception as exc:
        _log_auth_error("Profile lookup", exc)
        raise HTTPException(
            status_code=503,
            detail="Could not load your profile. Please try again.",
        ) from exc

    if not result.data:
        raise HTTPException(
            status_code=404,
            detail="Your application profile was not found. Please contact support.",
        )

    return {
        "id": str(user.id),
        "email": user.email,
        "profile": result.data[0],
        "role_selected": result.data[0]["role_selected"],
    }


@router.post("/select-role")
def select_role(payload: RoleSelectionRequest, user=Depends(get_current_user)):
    """Atomically save a user's initial role through a restricted database RPC."""
    organisation_name = (payload.organisation_name or "").strip() or None

    if payload.role == "employer" and not organisation_name:
        raise HTTPException(
            status_code=422,
            detail="organisation_name is required when selecting the employer role.",
        )
    if payload.role == "worker" and organisation_name:
        raise HTTPException(
            status_code=422,
            detail="organisation_name is only accepted for the employer role.",
        )

    try:
        result = admin_db.rpc(
            "select_initial_role",
            {
                "p_user_id": str(user.id),
                "p_role": payload.role,
                "p_organisation_name": organisation_name,
            },
        ).execute()
        data = result.data
        if isinstance(data, list) and data:
            saved = data[0]
        elif isinstance(data, dict):
            saved = data
        else:
            saved = {"role": payload.role, "role_selected": True}
        return {
            "message": "Role selected successfully.",
            "user_id": str(user.id),
            "role": saved.get("role", payload.role),
            "role_selected": saved.get("role_selected", True),
        }
    except Exception as exc:
        _log_auth_error("Role selection", exc)
        message = str(exc).lower()
        if "role_already_selected" in message or "already selected" in message:
            raise HTTPException(
                status_code=409,
                detail="Your role has already been selected and cannot be changed here.",
            ) from exc
        if "profile_not_found" in message or "no profile" in message:
            raise HTTPException(
                status_code=404,
                detail="Your application profile was not found. Please contact support.",
            ) from exc
        if "invalid_role" in message:
            raise HTTPException(
                status_code=422,
                detail="Role must be either worker or employer.",
            ) from exc
        raise HTTPException(
            status_code=503,
            detail="Role selection could not be completed. Check the database migration and try again.",
        ) from exc


@router.post("/refresh")
def refresh_session(payload: RefreshRequest):
    try:
        response = create_supabase_client().auth.refresh_session(
            payload.refresh_token
        )
        if not response.session:
            raise HTTPException(
                status_code=401,
                detail="Refresh token is invalid or expired.",
            )

        return {
            "access_token": response.session.access_token,
            "refresh_token": response.session.refresh_token,
            "token_type": "bearer",
            "expires_in": response.session.expires_in,
        }
    except HTTPException:
        raise
    except Exception as exc:
        _log_auth_error("Session refresh", exc)
        message = str(exc).lower()
        provider_status = getattr(exc, "status", None)
        invalid_refresh_markers = (
            "invalid refresh token",
            "refresh token not found",
            "refresh_token_not_found",
            "invalid grant",
            "session not found",
            "token has expired",
            "refresh token is expired",
        )
        if any(marker in message for marker in invalid_refresh_markers) and provider_status in {None, 400, 401}:
            raise HTTPException(
                status_code=401,
                detail="Your saved sign-in has expired. Please sign in again.",
            ) from exc
        if provider_status == 429:
            raise HTTPException(
                status_code=429,
                detail="Session refresh is temporarily rate limited. Please try again shortly.",
            ) from exc
        # Provider/network outages are temporary. Do not make the mobile app discard
        # a perfectly valid refresh token because Supabase could not be reached.
        raise HTTPException(
            status_code=503,
            detail="Session refresh is temporarily unavailable. Please try again.",
        ) from exc


@router.post("/logout")
def logout(user=Depends(get_current_user)):
    # This endpoint validates the access token but does not revoke the Supabase
    # session because the request-scoped client is not authenticated as that user.
    # The client must discard its tokens. Implement server-side revocation before
    # treating this endpoint as a complete logout mechanism.
    return {
        "message": "Logout acknowledged. Clear stored tokens on the client.",
        "user_id": str(user.id),
    }


@router.post("/forgot-password")
def forgot_password(payload: EmailRequest):
    try:
        supabase.auth.reset_password_for_email(
            str(payload.email),
            options={"redirect_to": RECOVERY_REDIRECT_URL},
        )
        # Same response regardless of whether the account exists.
        return {
            "message": "If the account exists, password recovery instructions will be sent."
        }
    except Exception as exc:
        _log_auth_error("Password recovery request", exc)
        message = str(exc).lower()
        if "email rate limit exceeded" in message or "rate limit" in message:
            raise HTTPException(
                status_code=429,
                detail="Supabase email rate limit reached. Wait before trying again.",
            ) from exc
        raise HTTPException(
            status_code=400,
            detail="Could not start password recovery. Check server configuration and logs.",
        ) from exc


@router.get("/recovery/callback", response_class=HTMLResponse)
def recovery_page():
    # Supabase commonly returns recovery tokens in the URL fragment. Fragments
    # are not sent to the server, so this page reads them in the browser.
    html = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Reset Password | Event Workforce</title>
<style>
body{font-family:Arial,sans-serif;background:#f3f4f6;margin:0;min-height:100vh;display:grid;place-items:center;color:#111827}
.card{background:#fff;padding:30px;border-radius:16px;width:min(400px,85%);box-shadow:0 10px 35px #0001}
h1{font-size:25px;margin-top:0}
label{display:block;margin-top:16px;font-weight:600}
input{box-sizing:border-box;width:100%;padding:12px;margin-top:7px;border:1px solid #d1d5db;border-radius:8px}
ul{padding-left:22px;line-height:1.8}
button{width:100%;margin-top:22px;padding:13px;border:0;border-radius:8px;background:#2563eb;color:white;font-weight:bold;cursor:pointer}
button:disabled{opacity:.6;cursor:not-allowed}
#message{white-space:pre-wrap;line-height:1.5}
.error{color:#dc2626}.success{color:#15803d}
</style>
</head>
<body>
<main class="card">
<h1>Reset your password</h1>
<p>Choose a strong new password for your account.</p>
<form id="reset-form">
<label for="password">New password</label>
<input id="password" type="password" minlength="8" maxlength="128" autocomplete="new-password" required>
<ul>
<li id="length">At least 8 characters</li>
<li id="upper">One uppercase letter (A-Z)</li>
<li id="lower">One lowercase letter (a-z)</li>
<li id="number">One number (0-9)</li>
<li id="symbol">One special symbol</li>
</ul>
<label for="confirm">Confirm new password</label>
<input id="confirm" type="password" minlength="8" maxlength="128" autocomplete="new-password" required>
<button id="submit" type="submit">Update password</button>
<p id="message" role="status"></p>
</form>
</main>
<script>
const password = document.getElementById("password");
const confirmPassword = document.getElementById("confirm");
const submitButton = document.getElementById("submit");
const message = document.getElementById("message");
const rules = [
  ["length", p => p.length >= 8],
  ["upper", p => /[A-Z]/.test(p)],
  ["lower", p => /[a-z]/.test(p)],
  ["number", p => /[0-9]/.test(p)],
  ["symbol", p => /[^A-Za-z0-9]/.test(p)]
];
function validateStrength() {
  const p = password.value;
  for (const [id, check] of rules) {
    document.getElementById(id).style.color = check(p) ? "#15803d" : "#6b7280";
  }
}
password.addEventListener("input", validateStrength);

const params = new URLSearchParams(window.location.hash.slice(1));
const accessToken = params.get("access_token");
const refreshToken = params.get("refresh_token");
const recoveryType = params.get("type");
const hashError = params.get("error_description");

if (hashError) {
  message.textContent = "Recovery link error: " + hashError.replace(/\+/g, " ");
  message.className = "error";
} else if (!accessToken || !refreshToken || recoveryType !== "recovery") {
  message.textContent = "This recovery link is invalid, expired, or missing its recovery session. Request a fresh password-reset email.";
  message.className = "error";
} else {
  // Keep tokens in page memory and remove the fragment from the address bar.
  history.replaceState(null, "", window.location.pathname);
}

document.getElementById("reset-form").addEventListener("submit", async event => {
  event.preventDefault();
  message.textContent = "";
  message.className = "";

  if (!accessToken || !refreshToken || recoveryType !== "recovery") {
    message.textContent = "Recovery session is invalid or expired. Request a fresh email.";
    message.className = "error";
    return;
  }
  if (!rules.every(([, check]) => check(password.value))) {
    message.textContent = "Please meet all password requirements.";
    message.className = "error";
    return;
  }
  if (password.value !== confirmPassword.value) {
    message.textContent = "Passwords do not match.";
    message.className = "error";
    return;
  }

  submitButton.disabled = true;
  submitButton.textContent = "Updating...";
  try {
    const response = await fetch("/auth/reset-password", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        access_token: accessToken,
        refresh_token: refreshToken,
        new_password: password.value
      })
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.detail || "Password update failed.");
    password.value = "";
    confirmPassword.value = "";
    message.textContent = "Password updated successfully. You can now log in with your new password.";
    message.className = "success";
  } catch (error) {
    message.textContent = error.message || "Password update failed. Request a fresh recovery email.";
    message.className = "error";
  } finally {
    submitButton.disabled = false;
    submitButton.textContent = "Update password";
  }
});
</script>
</body>
</html>"""
    return HTMLResponse(content=html)


@router.get("/confirm-email", response_class=HTMLResponse)
def confirm_email_page():
    """Show a confirmation page after the user clicks the email confirmation link."""
    html = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Email Confirmed | Event Workforce</title>
<style>
body{font-family:Arial,sans-serif;background:#f3f4f6;margin:0;min-height:100vh;display:grid;place-items:center;color:#111827}
.card{background:#fff;padding:30px;border-radius:16px;width:min(400px,85%);box-shadow:0 10px 35px #0001;text-align:center}
h1{font-size:25px;margin-top:0;color:#15803d}
p{line-height:1.6;color:#4b5563}
.button{display:inline-block;margin-top:22px;padding:13px 24px;border:0;border-radius:8px;background:#2563eb;color:white;font-weight:bold;text-decoration:none}
.button:hover{background:#1d4ed8}
.hint{font-size:13px;color:#6b7280;margin-top:12px}
</style>
</head>
<body>
<main class="card">
<h1>✅ Your email is confirmed</h1>
<p>You can now log in and continue to the app.</p>
<a href="https://yourapp.com/dashboard" class="button">Continue to App</a>
<p class="hint">Replace the button link with your actual app URL.</p>
</main>
</body>
</html>"""
    return HTMLResponse(content=html)


@router.post("/reset-password")
def reset_password(payload: CompletePasswordResetRequest):
    client = create_supabase_client()
    try:
        # Establish the supplied Supabase session in this request-scoped client.
        client.auth.set_session(payload.access_token, payload.refresh_token)

        current = client.auth.get_user(payload.access_token)
        if not current.user:
            raise HTTPException(
                status_code=401,
                detail="Recovery session is invalid or expired. Request a fresh email.",
            )

        client.auth.update_user({"password": payload.new_password})
        return {"message": "Password updated successfully."}
    except HTTPException:
        raise
    except Exception as exc:
        _log_auth_error("Password update", exc)
        raise HTTPException(
            status_code=400,
            detail=(
                "Recovery session is invalid or expired, or the password update failed. "
                "Request a fresh email."
            ),
        ) from exc
