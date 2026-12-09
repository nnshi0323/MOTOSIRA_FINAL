"""MOTOSIRA — dashboard login with two roles.

    mechanic   : runs diagnoses and reads results / history / PDF reports (no technical internals)
    developer  : system status, mode switch, test captures, model & dataset metrics, raw data export

Accounts come from .env (see .env.example). Enforcement is on the SERVER: every route and every
Socket.IO event checks the role, and each role gets its own page, so a mechanic cannot reach
developer data by editing the browser.
"""
import os
from functools import wraps

from flask import jsonify, redirect, request, session, url_for  # type: ignore
from werkzeug.security import check_password_hash, generate_password_hash  # type: ignore

ROLES = ("mechanic", "developer")


def _account(role, legacy=False):
    """(username, password-hash) for a role. The old single MOTOSIRA_USER account becomes the developer."""
    p = f"MOTOSIRA_{role.upper()}"
    user = os.getenv(f"{p}_USER")
    pw_hash = os.getenv(f"{p}_PASS_HASH")
    pw = os.getenv(f"{p}_PASS")
    if legacy and not (user or pw or pw_hash) and os.getenv("MOTOSIRA_USER"):
        user, pw, pw_hash = os.getenv("MOTOSIRA_USER"), os.getenv("MOTOSIRA_PASS"), os.getenv("MOTOSIRA_PASS_HASH")
    user = user or role
    pw_hash = pw_hash or generate_password_hash(pw or f"{role}123")
    return user, pw_hash


ACCOUNTS = {"mechanic": _account("mechanic"), "developer": _account("developer", legacy=True)}


def check(username, password):
    """Return the role for valid credentials, else None."""
    for role, (user, pw_hash) in ACCOUNTS.items():
        if username == user and check_password_hash(pw_hash, password):
            return role
    return None


def current_role():
    r = session.get("role")
    return r if r in ROLES else None


def _deny(api):
    if api:
        return jsonify({"error": "not allowed for your role"}), 403
    return redirect(url_for("index"))


def role_required(*roles):
    """Login + role check. With no roles given, any logged-in user passes."""
    allowed = roles or ROLES

    def deco(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            role = current_role()
            api = request.path.startswith("/api/")
            if not role:
                if api:
                    return jsonify({"error": "not logged in"}), 401
                return redirect(url_for("login"))
            if role not in allowed:
                return _deny(api)
            return view(*args, **kwargs)
        return wrapper
    return deco


login_required = role_required()
