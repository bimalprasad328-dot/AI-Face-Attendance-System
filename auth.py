"""
FaceAttend AI - Auth & OTP Verification Module
===============================================
Supports three college roles:
  - admin   (College Administrative)
  - teacher (Teacher)
  - student (Student)
Includes College ID + Password + 6-digit OTP verification.
"""

import csv
import io
import os
import re
import secrets
import smtplib
import sqlite3
import time
from datetime import datetime
from email.message import EmailMessage
from functools import wraps

from flask import Blueprint, current_app, jsonify, request, send_file, session
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "faceattend.db")
OTP_LOG_PATH = os.path.join(BASE_DIR, "otp_log.txt")

ALLOWED_ROLES = ("admin", "teacher", "student")
OTP_TTL_SECONDS = 300
OTP_MAX_ATTEMPTS = 5

auth_bp = Blueprint("auth", __name__)


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_auth_schema(conn=None):
    """Idempotently upgrades users table for 3 roles + college_id/email/otp_enabled
    and creates the otp_codes table."""
    own_conn = conn is None
    if own_conn:
        if not os.path.exists(DB_PATH):
            return
        conn = get_db()

    cur = conn.cursor()
    row = cur.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'users'"
    ).fetchone()

    if row and row[0]:
        table_sql = row[0]
        cols = {c[1] for c in cur.execute("PRAGMA table_info(users)").fetchall()}
        needs_rebuild = (
            "'student'" not in table_sql
            or "college_id" not in cols
            or "email" not in cols
            or "otp_enabled" not in cols
        )
        if needs_rebuild:
            cur.execute("PRAGMA foreign_keys = OFF")
            cur.execute("BEGIN")
            cur.execute(
                """
                CREATE TABLE users_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('admin', 'teacher', 'student')),
                    full_name TEXT,
                    college_id TEXT UNIQUE,
                    email TEXT,
                    otp_enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            has_college_id = "college_id" in cols
            has_email = "email" in cols
            has_otp = "otp_enabled" in cols
            cur.execute(
                f"""
                INSERT INTO users_new (id, username, password_hash, role, full_name, college_id, email, otp_enabled, created_at)
                SELECT id,
                       username,
                       password_hash,
                       CASE WHEN role IN ('admin', 'teacher', 'student') THEN role ELSE 'student' END,
                       full_name,
                       {"COALESCE(NULLIF(TRIM(college_id), ''), username)" if has_college_id else "username"},
                       {"email" if has_email else "NULL"},
                       {"COALESCE(otp_enabled, 1)" if has_otp else "1"},
                       created_at
                FROM users
                """
            )
            cur.execute("DROP TABLE users")
            cur.execute("ALTER TABLE users_new RENAME TO users")
            cur.execute("COMMIT")
            cur.execute("PRAGMA foreign_keys = ON")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS otp_codes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            otp_hash TEXT NOT NULL,
            expires_at INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            used INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (user_id) REFERENCES users(id)
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_otp_user ON otp_codes(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_users_college_id ON users(college_id)")
    conn.commit()

    if own_conn:
        conn.close()


def _serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="otp-login-challenge")


def _mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    if not domain:
        return "***"
    prefix = local[:2] if len(local) > 2 else local[:1]
    return f"{prefix}***@{domain}"


def _deliver_otp(user, otp: str) -> tuple[str, str]:
    """Send OTP via SMTP when configured and user has an email; otherwise log locally."""
    smtp_host = (os.environ.get("SMTP_HOST") or "").strip()
    smtp_user = (os.environ.get("SMTP_USER") or "").strip()
    smtp_pass = os.environ.get("SMTP_PASSWORD") or ""
    smtp_port = int(os.environ.get("SMTP_PORT") or 587)
    smtp_from = (os.environ.get("SMTP_FROM") or smtp_user or "noreply@faceattend.local").strip()
    user_email = (user["email"] or "").strip() if "email" in user.keys() else ""

    if smtp_host and smtp_user and smtp_pass and user_email:
        msg = EmailMessage()
        msg["Subject"] = "FaceAttend AI - Login Verification OTP"
        msg["From"] = smtp_from
        msg["To"] = user_email
        msg.set_content(
            f"Hello {user['full_name'] or user['username']},\n\n"
            f"Your one-time verification code for College ID '{user['college_id']}' "
            f"({user['role']}) is: {otp}\n\n"
            f"This code expires in {OTP_TTL_SECONDS // 60} minutes. "
            "Do not share it with anyone.\n"
        )
        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10) as server:
                server.login(smtp_user, smtp_pass)
                server.send_message(msg)
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
                server.starttls()
                server.login(smtp_user, smtp_pass)
                server.send_message(msg)
        return "email", f"6-digit OTP sent to {_mask_email(user_email)}"

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_line = (
        f"[{stamp}] OTP={otp} | Role={user['role']} | "
        f"CollegeID={user['college_id']} | User={user['username']}\n"
    )
    print(f"[FaceAttend OTP] {log_line.strip()}")
    try:
        with open(OTP_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(log_line)
    except OSError:
        pass
    dest = _mask_email(user_email) if user_email else "registered ID holder"
    return (
        "local_console",
        f"OTP generated for {dest}. Enter the 6-digit code from the server console or otp_log.txt.",
    )


def _issue_otp_challenge(conn, user) -> dict:
    otp = f"{secrets.randbelow(900000) + 100000}"
    expires_at = int(time.time()) + OTP_TTL_SECONDS
    conn.execute("UPDATE otp_codes SET used = 1 WHERE user_id = ? AND used = 0", (user["id"],))
    conn.execute(
        "INSERT INTO otp_codes (user_id, otp_hash, expires_at) VALUES (?, ?, ?)",
        (user["id"], generate_password_hash(otp), expires_at),
    )
    conn.commit()

    delivery_mode, delivery_msg = _deliver_otp(user, otp)
    token = _serializer().dumps({
        "uid": user["id"],
        "role": user["role"],
        "cid": user["college_id"],
    })
    return {
        "otp_required": True,
        "challenge_token": token,
        "delivery": delivery_mode,
        "message": delivery_msg,
        "role": user["role"],
        "college_id": user["college_id"],
        "expires_in": OTP_TTL_SECONDS,
    }


def _establish_session(user):
    session.clear()
    session["user_id"] = user["id"]
    session["username"] = user["username"]
    session["role"] = user["role"]
    session["college_id"] = user["college_id"]
    session["full_name"] = user["full_name"] or user["username"]


# ---------- Decorators ----------

def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            return jsonify({"error": "Not logged in"}), 401
        return f(*args, **kwargs)
    return wrapper


def role_required(*roles):
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            if "user_id" not in session:
                return jsonify({"error": "Not logged in"}), 401
            if session.get("role") not in roles:
                return jsonify({"error": "Not authorized for this action"}), 403
            return f(*args, **kwargs)
        return wrapper
    return decorator


# ---------- Routes ----------

@auth_bp.route("/api/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    identifier = (data.get("collegeId") or data.get("identifier") or data.get("username") or "").strip()
    password = data.get("password") or ""
    role = (data.get("role") or "").strip().lower()

    if role not in ALLOWED_ROLES:
        return jsonify({
            "error": "Select a valid college role: admin (College Administrative), teacher, or student."
        }), 400
    if not identifier or not password:
        return jsonify({"error": "College ID and password are required."}), 400

    conn = get_db()
    ensure_auth_schema(conn)
    user = conn.execute(
        """SELECT * FROM users
           WHERE role = ?
             AND (LOWER(COALESCE(college_id, '')) = LOWER(?) OR username = ?)
           LIMIT 1""",
        (role, identifier, identifier),
    ).fetchone()

    if not user or not check_password_hash(user["password_hash"], password):
        conn.close()
        return jsonify({"error": "Invalid College ID, role, or password."}), 401

    otp_enabled = bool(user["otp_enabled"]) if "otp_enabled" in user.keys() else True
    if not otp_enabled:
        _establish_session(user)
        conn.close()
        return jsonify({
            "otp_required": False,
            "logged_in": True,
            "message": "Logged in",
            "username": user["username"],
            "role": user["role"],
            "college_id": user["college_id"],
            "full_name": user["full_name"] or user["username"],
        })

    try:
        payload = _issue_otp_challenge(conn, user)
    except Exception as exc:
        conn.close()
        return jsonify({"error": f"Failed to send OTP: {exc}"}), 500
    conn.close()
    return jsonify(payload)


@auth_bp.route("/api/login/verify-otp", methods=["POST"])
def verify_otp():
    data = request.get_json(silent=True) or {}
    challenge_token = (data.get("challenge_token") or "").strip()
    otp = (data.get("otp") or "").strip()

    if not challenge_token or not otp:
        return jsonify({"error": "Challenge token and 6-digit OTP are required."}), 400

    try:
        claims = _serializer().loads(challenge_token, max_age=OTP_TTL_SECONDS)
    except SignatureExpired:
        return jsonify({"error": "OTP challenge expired. Request a new OTP."}), 401
    except BadSignature:
        return jsonify({"error": "Invalid OTP challenge."}), 401

    conn = get_db()
    ensure_auth_schema(conn)
    user = conn.execute(
        "SELECT * FROM users WHERE id = ? AND role = ?",
        (claims.get("uid"), claims.get("role")),
    ).fetchone()
    if not user:
        conn.close()
        return jsonify({"error": "Account not found."}), 401

    otp_row = conn.execute(
        """SELECT * FROM otp_codes
           WHERE user_id = ? AND used = 0
           ORDER BY id DESC LIMIT 1""",
        (user["id"],),
    ).fetchone()

    if not otp_row:
        conn.close()
        return jsonify({"error": "No active OTP found. Request a new OTP."}), 401

    if int(time.time()) > int(otp_row["expires_at"]):
        conn.execute("UPDATE otp_codes SET used = 1 WHERE id = ?", (otp_row["id"],))
        conn.commit()
        conn.close()
        return jsonify({"error": "OTP has expired. Request a new OTP."}), 401

    if int(otp_row["attempts"]) >= OTP_MAX_ATTEMPTS:
        conn.execute("UPDATE otp_codes SET used = 1 WHERE id = ?", (otp_row["id"],))
        conn.commit()
        conn.close()
        return jsonify({"error": "Too many incorrect OTP attempts. Request a new OTP."}), 429

    if not check_password_hash(otp_row["otp_hash"], otp):
        new_attempts = int(otp_row["attempts"]) + 1
        mark_used = 1 if new_attempts >= OTP_MAX_ATTEMPTS else 0
        conn.execute(
            "UPDATE otp_codes SET attempts = ?, used = ? WHERE id = ?",
            (new_attempts, mark_used, otp_row["id"]),
        )
        conn.commit()
        conn.close()
        remaining = max(0, OTP_MAX_ATTEMPTS - new_attempts)
        return jsonify({"error": f"Invalid OTP code. {remaining} attempt(s) remaining."}), 401

    conn.execute("UPDATE otp_codes SET used = 1 WHERE id = ?", (otp_row["id"],))
    conn.commit()
    conn.close()

    _establish_session(user)
    return jsonify({
        "logged_in": True,
        "message": "OTP verified. Signed in.",
        "username": user["username"],
        "role": user["role"],
        "college_id": user["college_id"],
        "full_name": user["full_name"] or user["username"],
    })


@auth_bp.route("/api/login/resend-otp", methods=["POST"])
def resend_otp():
    data = request.get_json(silent=True) or {}
    challenge_token = (data.get("challenge_token") or "").strip()
    if not challenge_token:
        return jsonify({"error": "Challenge token is required."}), 400

    try:
        claims = _serializer().loads(challenge_token, max_age=OTP_TTL_SECONDS * 2)
    except (SignatureExpired, BadSignature):
        return jsonify({"error": "Session challenge expired. Sign in again with your College ID."}), 401

    conn = get_db()
    ensure_auth_schema(conn)
    user = conn.execute(
        "SELECT * FROM users WHERE id = ? AND role = ?",
        (claims.get("uid"), claims.get("role")),
    ).fetchone()
    if not user:
        conn.close()
        return jsonify({"error": "Account not found."}), 401

    try:
        payload = _issue_otp_challenge(conn, user)
    except Exception as exc:
        conn.close()
        return jsonify({"error": f"Failed to resend OTP: {exc}"}), 500
    conn.close()
    return jsonify(payload)


@auth_bp.route("/api/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"message": "Logged out"})


@auth_bp.route("/api/session", methods=["GET"])
def session_info():
    if "user_id" not in session:
        return jsonify({"logged_in": False})
    return jsonify({
        "logged_in": True,
        "username": session.get("username"),
        "role": session.get("role"),
        "college_id": session.get("college_id"),
        "full_name": session.get("full_name") or session.get("username"),
    })


@auth_bp.route("/api/change-credentials", methods=["POST"])
@login_required
def change_credentials():
    data = request.get_json(silent=True) or {}
    current_password = data.get("currentPassword") or ""
    new_username = (data.get("newUsername") or "").strip()
    new_password = data.get("newPassword") or ""

    conn = get_db()
    ensure_auth_schema(conn)
    user = conn.execute(
        "SELECT * FROM users WHERE id = ?", (session["user_id"],)
    ).fetchone()

    if not user or not check_password_hash(user["password_hash"], current_password):
        conn.close()
        return jsonify({"error": "Current password is incorrect"}), 401

    if not new_username and not new_password:
        conn.close()
        return jsonify({"error": "Provide a new username and/or new password"}), 400

    if new_username:
        clash = conn.execute(
            "SELECT 1 FROM users WHERE username = ? AND id != ?",
            (new_username, user["id"]),
        ).fetchone()
        if clash:
            conn.close()
            return jsonify({"error": f"Username '{new_username}' is already taken"}), 400
        conn.execute("UPDATE users SET username = ? WHERE id = ?", (new_username, user["id"]))
        session["username"] = new_username

    if new_password:
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (generate_password_hash(new_password), user["id"]),
        )

    conn.commit()
    conn.close()

    return jsonify({"message": "Credentials updated successfully"})


# ---------- Role-filtered attendance download ----------

@auth_bp.route("/api/attendance/download", methods=["GET"])
@login_required
def download_attendance():
    date = (request.args.get("date") or "").strip()  # expected format: YYYY-MM-DD
    if not date:
        return jsonify({"error": "date query param is required"}), 400
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return jsonify({"error": "date must be in YYYY-MM-DD format"}), 400

    conn = get_db()
    role = session.get("role")

    if role == "admin":
        rows = conn.execute(
            """SELECT a.timestamp, a.name, a.status
               FROM attendance a
               WHERE a.timestamp LIKE ?
               ORDER BY a.timestamp""",
            (f"{date}%",),
        ).fetchall()
    elif role == "teacher":
        rows = conn.execute(
            """SELECT a.timestamp, a.name, a.status
               FROM attendance a
               JOIN students s ON a.reg_no = s.reg_no
               WHERE a.timestamp LIKE ? AND s.teacher_id = ?
               ORDER BY a.timestamp""",
            (f"{date}%", session["user_id"]),
        ).fetchall()
    elif role == "student":
        rows = conn.execute(
            """SELECT a.timestamp, a.name, a.status
               FROM attendance a
               WHERE a.timestamp LIKE ? AND a.reg_no = ?
               ORDER BY a.timestamp""",
            (f"{date}%", session.get("college_id")),
        ).fetchall()
    else:
        conn.close()
        return jsonify({"error": "Not authorized"}), 403

    conn.close()

    if not rows:
        return jsonify({"error": f"No records found for {date}"}), 404

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Timestamp", "Name", "Status"])
    for r in rows:
        writer.writerow([r["timestamp"], r["name"], r["status"]])

    mem = io.BytesIO(buffer.getvalue().encode("utf-8"))
    return send_file(
        mem,
        mimetype="text/csv",
        as_attachment=True,
        download_name=f"attendance_records_{date}.csv",
    )
