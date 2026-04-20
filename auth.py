"""
Auth Blueprint — invite system + 2FA for Conde Derivatives dashboard.

Flow:
  Owner generates invite → friend clicks link → sets password + scans TOTP QR
  Login: POST /auth/login (email+password) → POST /auth/verify-2fa (TOTP) → session
"""

import io
import os
import base64
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from functools import wraps

try:
    import bcrypt
except ImportError:
    bcrypt = None

try:
    import pyotp
except ImportError:
    pyotp = None

try:
    import qrcode
except ImportError:
    qrcode = None

from flask import (
    Blueprint, request, jsonify, session,
    render_template, redirect, url_for, flash,
)

from db import (
    create_user, get_user_by_email, get_user_by_id,
    update_user_last_login, mark_totp_verified, deactivate_user,
    update_user_profile, update_user_role, update_user_theme, list_users, owner_count,
    create_invite_token, get_invite_token, consume_invite_token,
    audit_log,
)

log = logging.getLogger(__name__)

if not bcrypt:
    log.warning("bcrypt not installed — password auth disabled")
if not pyotp:
    log.warning("pyotp not installed — 2FA disabled")
if not qrcode:
    log.warning("qrcode not installed — QR codes will not be generated")

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")

SESSION_TTL = 8 * 3600  # 8 hours


# ─────────────────────────────────────────────
# TOTP helpers
# ─────────────────────────────────────────────

def generate_totp_secret() -> str:
    if not pyotp:
        raise RuntimeError("pyotp not installed")
    return pyotp.random_base32()


def get_totp_uri(secret: str, email: str) -> str:
    if not pyotp:
        raise RuntimeError("pyotp not installed")
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name="Conde Derivatives")


def verify_totp(secret: str, code: str) -> bool:
    if not pyotp:
        return False
    return pyotp.TOTP(secret).verify(code, valid_window=1)


def totp_qr_base64(uri: str) -> str:
    if not qrcode:
        return ""
    img = qrcode.make(uri)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


# ─────────────────────────────────────────────
# Password helpers
# ─────────────────────────────────────────────

def hash_password(password: str) -> str:
    if not bcrypt:
        raise RuntimeError("bcrypt not installed")
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=12)).decode()


def check_password(password: str, hashed: str) -> bool:
    if not bcrypt:
        return False
    try:
        return bcrypt.checkpw(password.encode(), hashed.encode())
    except Exception:
        return False


# ─────────────────────────────────────────────
# Auth decorators
# ─────────────────────────────────────────────

def require_auth(f):
    """Require a fully authenticated session. API → 401; browser → redirect."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if session.get("auth_step") == "authenticated":
            if time.time() - session.get("login_time", 0) <= SESSION_TTL:
                return f(*args, **kwargs)
        if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"error": "Authentication required"}), 401
        return redirect(url_for("auth.login"))
    return decorated


def require_owner(f):
    """Require authenticated session with role == owner."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if session.get("auth_step") != "authenticated":
            return jsonify({"error": "Authentication required"}), 401
        if time.time() - session.get("login_time", 0) > SESSION_TTL:
            return jsonify({"error": "Session expired"}), 401
        if session.get("role") != "owner":
            return jsonify({"error": "Owner access required"}), 403
        return f(*args, **kwargs)
    return decorated


def _client_ip() -> str:
    return request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()


# ─────────────────────────────────────────────
# Routes
# ─────────────────────────────────────────────

@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return render_template("login.html")

    data = request.get_json(silent=True) or request.form
    email    = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    if not email or not password:
        if request.is_json:
            return jsonify({"error": "Email and password required"}), 400
        flash("Email and password required")
        return render_template("login.html"), 400

    user = get_user_by_email(email)
    if not user or not check_password(password, user["password_hash"]):
        audit_log("login_failed", _client_ip(), None, "/auth/login", False, f"email={email}")
        if request.is_json:
            return jsonify({"error": "Invalid credentials"}), 401
        flash("Invalid email or password")
        return render_template("login.html"), 401

    # Step 1 complete — set partial session, require 2FA next
    session.clear()
    session["auth_step"]  = "2fa_pending"
    session["user_id"]    = user["id"]
    session["login_time"] = time.time()
    session.permanent     = True

    audit_log("login_step1", _client_ip(), user["id"], "/auth/login", True)

    if request.is_json:
        return jsonify({"status": "2fa_required"})
    return redirect(url_for("auth.verify_2fa"))


@auth_bp.route("/verify-2fa", methods=["GET", "POST"])
def verify_2fa():
    if session.get("auth_step") != "2fa_pending":
        return redirect(url_for("auth.login"))

    if request.method == "GET":
        return render_template("verify_2fa.html")

    data = request.get_json(silent=True) or request.form
    code = (data.get("code") or "").strip()

    user = get_user_by_id(session["user_id"])
    if not user:
        session.clear()
        return redirect(url_for("auth.login"))

    if not verify_totp(user["totp_secret"], code):
        audit_log("2fa_failed", _client_ip(), user["id"], "/auth/verify-2fa", False)
        if request.is_json:
            return jsonify({"error": "Invalid 2FA code"}), 401
        flash("Invalid code — try again")
        return render_template("verify_2fa.html"), 401

    # Promote to full session
    session["auth_step"]  = "authenticated"
    session["role"]       = user["role"]
    session["email"]      = user["email"]
    session["login_time"] = time.time()

    update_user_last_login(user["id"])
    if not user.get("totp_verified"):
        mark_totp_verified(user["id"])

    audit_log("login_success", _client_ip(), user["id"], "/auth/verify-2fa", True)

    if request.is_json:
        return jsonify({"status": "authenticated", "role": user["role"]})
    return redirect("/")


@auth_bp.route("/logout", methods=["POST", "GET"])
def logout():
    user_id = session.get("user_id")
    session.clear()
    audit_log("logout", _client_ip(), user_id, "/auth/logout", True)
    return redirect(url_for("auth.login"))


@auth_bp.route("/signup", methods=["GET", "POST"])
def signup():
    token_str = request.args.get("token") or (request.get_json(silent=True) or request.form).get("token", "")

    token_row = get_invite_token(token_str) if token_str else None

    if request.method == "GET":
        if not token_row:
            return render_template("signup.html", error="Invalid or missing invite token.", token=None)
        # Validate not expired, not used
        now = datetime.now(timezone.utc).isoformat()
        if token_row.get("used_at") or token_row["expires_at"] < now:
            return render_template("signup.html", error="This invite link has expired or already been used.", token=None)
        return render_template("signup.html", error=None, token=token_str, email=token_row.get("email") or "")

    # POST — create account
    data      = request.get_json(silent=True) or request.form
    token_str = data.get("token", "")
    token_row = get_invite_token(token_str) if token_str else None

    now_iso = datetime.now(timezone.utc).isoformat()
    if not token_row or token_row.get("used_at") or token_row["expires_at"] < now_iso:
        if request.is_json:
            return jsonify({"error": "Invalid or expired invite token"}), 400
        return render_template("signup.html", error="Invalid or expired invite token.", token=None)

    email      = (data.get("email") or token_row.get("email") or "").strip().lower()
    first_name = (data.get("first_name") or "").strip() or None
    last_name  = (data.get("last_name") or "").strip() or None
    password   = data.get("password") or ""

    if not email or not password or len(password) < 8:
        if request.is_json:
            return jsonify({"error": "Email required and password must be at least 8 characters"}), 400
        return render_template("signup.html", error="Password must be at least 8 characters.", token=token_str, email=email)

    if get_user_by_email(email):
        if request.is_json:
            return jsonify({"error": "Email already registered"}), 409
        return render_template("signup.html", error="Email already registered.", token=token_str, email=email)

    totp_secret = generate_totp_secret()
    user_id = create_user(
        email=email,
        password_hash=hash_password(password),
        totp_secret=totp_secret,
        role=token_row["role"],
        first_name=first_name,
        last_name=last_name,
        invited_by=token_row.get("created_by"),
    )
    consume_invite_token(token_str, user_id)
    audit_log("signup", _client_ip(), user_id, "/auth/signup", True, f"role={token_row['role']}")

    totp_uri = get_totp_uri(totp_secret, email)
    qr_b64   = totp_qr_base64(totp_uri)

    if request.is_json:
        return jsonify({"status": "created", "totp_uri": totp_uri, "qr_base64": qr_b64})
    return render_template("signup_qr.html", email=email, qr_b64=qr_b64, totp_uri=totp_uri)


@auth_bp.route("/invite", methods=["POST"])
@require_owner
def invite():
    data  = request.get_json(silent=True) or request.form
    email = (data.get("email") or "").strip().lower() or None
    role  = data.get("role", "viewer")

    if role not in ("owner", "pro", "viewer"):
        return jsonify({"error": "role must be owner, pro, or viewer"}), 400

    token      = secrets.token_urlsafe(32)
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
    create_invite_token(
        token=token,
        expires_at=expires_at,
        role=role,
        email=email,
        created_by=session.get("user_id"),
    )

    base_url  = os.getenv("INVITE_BASE_URL", "").rstrip("/")
    invite_url = f"{base_url}/auth/signup?token={token}"
    log.info(f"Invite created — role={role} email={email} url={invite_url}")
    audit_log("invite_created", _client_ip(), session.get("user_id"), "/auth/invite", True, f"role={role}")

    return jsonify({"invite_url": invite_url, "expires_at": expires_at, "role": role})


@auth_bp.route("/users", methods=["GET"])
@require_owner
def users():
    return jsonify(list_users())


@auth_bp.route("/users/<int:user_id>/deactivate", methods=["POST"])
@require_owner
def deactivate(user_id):
    if user_id == session.get("user_id"):
        return jsonify({"error": "Cannot deactivate yourself"}), 400
    deactivate_user(user_id)
    audit_log("user_deactivated", _client_ip(), session.get("user_id"), f"/auth/users/{user_id}/deactivate", True)
    return jsonify({"status": "deactivated"})


@auth_bp.route("/me", methods=["GET"])
@require_auth
def me():
    user = get_user_by_id(session["user_id"]) or {}
    return jsonify({
        "user_id":          session.get("user_id"),
        "email":            user.get("email") or session.get("email"),
        "first_name":       user.get("first_name"),
        "last_name":        user.get("last_name"),
        "role":             session.get("role"),
        "theme_preference": user.get("theme_preference") or "dark",
    })


@auth_bp.route("/me/theme", methods=["POST"])
@require_auth
def update_theme():
    data  = request.get_json(silent=True) or {}
    theme = data.get("theme")
    if theme not in ("dark", "light"):
        return jsonify({"error": "theme must be 'dark' or 'light'"}), 400
    update_user_theme(session["user_id"], theme)
    return jsonify({"status": "ok", "theme": theme})


@auth_bp.route("/profile", methods=["GET"])
@require_auth
def profile_page():
    user = get_user_by_id(session["user_id"]) or {}
    return render_template("profile.html", user=user)


@auth_bp.route("/profile", methods=["POST"])
@require_auth
def profile_update():
    data       = request.get_json(silent=True) or request.form
    first_name = (data.get("first_name") or "").strip() or None
    last_name  = (data.get("last_name") or "").strip() or None
    email      = (data.get("email") or "").strip().lower()

    if not email:
        if request.is_json:
            return jsonify({"error": "Email required"}), 400
        flash("Email is required")
        return redirect(url_for("auth.profile_page"))

    # Check email not taken by another user
    existing = get_user_by_email(email)
    if existing and existing["id"] != session["user_id"]:
        if request.is_json:
            return jsonify({"error": "Email already in use"}), 409
        flash("That email is already in use")
        return redirect(url_for("auth.profile_page"))

    update_user_profile(session["user_id"], first_name, last_name, email)
    session["email"] = email
    audit_log("profile_updated", _client_ip(), session.get("user_id"), "/auth/profile", True)

    if request.is_json:
        return jsonify({"status": "updated"})
    flash("Profile updated")
    return redirect(url_for("auth.profile_page"))


@auth_bp.route("/admin", methods=["GET"])
@require_owner
def admin():
    users = list_users()
    return render_template("admin.html", users=users)


@auth_bp.route("/users/<int:user_id>/role", methods=["POST"])
@require_owner
def update_role(user_id):
    data = request.get_json(silent=True) or request.form
    role = data.get("role", "")
    if role not in ("owner", "pro", "viewer"):
        return jsonify({"error": "role must be owner, pro, or viewer"}), 400
    if user_id == session.get("user_id") and role != "owner":
        return jsonify({"error": "Cannot demote yourself"}), 400
    update_user_role(user_id, role)
    audit_log("role_changed", _client_ip(), session.get("user_id"), f"/auth/users/{user_id}/role", True, f"role={role}")
    return jsonify({"status": "updated", "role": role})


# ─────────────────────────────────────────────
# Bootstrap: create first owner invite on empty DB
# ─────────────────────────────────────────────

def bootstrap_owner():
    """
    If no owner accounts exist and OWNER_EMAIL is set, create a bootstrap invite
    token and log the signup URL so the owner can complete registration.
    Called from app startup.
    """
    owner_email = os.getenv("OWNER_EMAIL")
    if not owner_email:
        return

    try:
        if owner_count() > 0:
            return  # owner already exists

        token      = secrets.token_urlsafe(32)
        expires_at = (datetime.now(timezone.utc) + timedelta(hours=72)).isoformat()
        create_invite_token(
            token=token,
            expires_at=expires_at,
            role="owner",
            email=owner_email,
            created_by=None,
        )
        base_url   = os.getenv("INVITE_BASE_URL", "").rstrip("/")
        invite_url = f"{base_url}/auth/signup?token={token}"
        log.warning(
            f"\n{'='*60}\n"
            f"BOOTSTRAP: No owner account found.\n"
            f"Complete owner signup at:\n  {invite_url}\n"
            f"Token expires: {expires_at}\n"
            f"{'='*60}"
        )
    except Exception as e:
        log.error(f"bootstrap_owner failed: {e}")
