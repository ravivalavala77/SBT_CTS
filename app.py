from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    jsonify,
    session,
    flash,
)
import sqlite3
import os
import re
import json
import secrets
import time
import math
import smtplib
import ssl
from email.message import EmailMessage
from functools import wraps
from werkzeug.security import generate_password_hash, check_password_hash

# Load local environment variables when python-dotenv is installed via requirements.txt.
try:
    from dotenv import load_dotenv

    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:
    pass

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")

# Mini-project login lockout: five consecutive failures per client IP trigger
# a temporary 60-second cooldown. The existing login flow remains unchanged
# outside the cooldown window.
LOGIN_MAX_FAILED_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 60
_LOGIN_ATTEMPTS = {}


def _client_login_key():
    return request.remote_addr or "unknown-client"


def _login_lockout_remaining(client_key=None):
    key = client_key or _client_login_key()
    state = _LOGIN_ATTEMPTS.get(key)
    if not state:
        return 0
    locked_until = float(state.get("locked_until", 0))
    now = time.time()
    if locked_until > now:
        return max(1, math.ceil(locked_until - now))
    if locked_until:
        _LOGIN_ATTEMPTS.pop(key, None)
    return 0


def _smtp_is_configured():
    return bool(
        os.environ.get("SMTP_HOST")
        and (os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USERNAME"))
    )


def _send_password_reset_code(recipient, username, code):
    """Send a short-lived one-time reset code using SMTP settings from .env."""
    host = os.environ.get("SMTP_HOST", "").strip()
    sender = (
        os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USERNAME") or ""
    ).strip()
    if not host or not sender:
        return False, "not_configured"

    try:
        port = int(os.environ.get("SMTP_PORT", "587"))
        smtp_username = os.environ.get("SMTP_USERNAME", "").strip()
        smtp_password = os.environ.get("SMTP_PASSWORD", "")
        use_ssl = os.environ.get("SMTP_USE_SSL", "false").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        use_tls = os.environ.get("SMTP_USE_TLS", "true").strip().lower() in {
            "1",
            "true",
            "yes",
        }

        message = EmailMessage()
        message["Subject"] = "Bus Tracking System password reset code"
        message["From"] = sender
        message["To"] = recipient
        message.set_content(
            f"Hello {username},\n\nYour Bus Tracking System password reset code is: {code}\n"
            "This code expires in 10 minutes and can be used only once. If you did not request a reset, ignore this email.\n"
        )

        if use_ssl:
            with smtplib.SMTP_SSL(
                host, port, timeout=10, context=ssl.create_default_context()
            ) as server:
                if smtp_username and smtp_password:
                    server.login(smtp_username, smtp_password)
                server.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=10) as server:
                if use_tls:
                    server.starttls(context=ssl.create_default_context())
                if smtp_username and smtp_password:
                    server.login(smtp_username, smtp_password)
                server.send_message(message)
        return True, None
    except Exception as e:
        app.logger.exception("Password reset email could not be sent.")
    print("SMTP ERROR:", repr(e))
    return False, "send_failed"


def csrf_token():
    """Return a per-session CSRF token for HTML forms."""
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def enforce_csrf_for_mutations():
    """Reject state-changing requests without a valid same-session CSRF token."""
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return None
    expected = session.get("_csrf_token")
    supplied = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
    if (
        not expected
        or not supplied
        or not secrets.compare_digest(str(expected), str(supplied))
    ):
        return "CSRF validation failed. Reload the page and try again.", 400
    return None


# =========================================================
# DATABASE
# =========================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DATABASE_DIR = os.path.join(BASE_DIR, "database")

DATABASE = os.environ.get("BUS_TRACKING_DATABASE") or os.path.join(
    DATABASE_DIR, "bus_tracking.db"
)

os.makedirs(DATABASE_DIR, exist_ok=True)


def get_db():

    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    # SQLite does not enforce declared foreign keys unless enabled per connection.
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def username_exists(conn, username, exclude_user_id=None):
    """Check username uniqueness without regard to letter case."""
    query = "SELECT id FROM users WHERE username = ? COLLATE NOCASE"
    params = [username]
    if exclude_user_id is not None:
        query += " AND id != ?"
        params.append(exclude_user_id)
    return conn.execute(query, params).fetchone() is not None


def email_exists(conn, email, exclude_user_id=None):
    """Check email uniqueness without regard to letter case."""
    query = "SELECT id FROM users WHERE email = ? COLLATE NOCASE"
    params = [email]
    if exclude_user_id is not None:
        query += " AND id != ?"
        params.append(exclude_user_id)
    return conn.execute(query, params).fetchone() is not None


def valid_email(email):
    email = (email or "").strip()
    return len(email) <= 254 and bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email))


def valid_stop_name(name):
    name = str(name or "").strip()
    return bool(name) and len(name) <= 100 and not any(ord(ch) < 32 for ch in name)


def log_activity(action, details="", user_id=None, username=None, session_id=None):
    """Store a lightweight audit event without passwords or other secrets."""
    try:
        user_id = user_id if user_id is not None else session.get("user_id")
        username = username if username is not None else session.get("username")
        session_id = (
            session_id if session_id is not None else session.get("activity_session_id")
        )
        conn = get_db()
        conn.execute(
            """INSERT INTO activity_logs
               (user_id, username, session_id, action, details)
               VALUES (?, ?, ?, ?, ?)""",
            (
                user_id,
                username or "Anonymous",
                session_id,
                action,
                (details or "")[:1000],
            ),
        )
        conn.commit()
        conn.close()
    except sqlite3.Error:
        # Logging must not prevent a normal user action from completing.
        try:
            conn.close()
        except Exception:
            pass


def valid_coordinate_pair(latitude, longitude):
    try:
        lat, lng = float(latitude), float(longitude)
    except (TypeError, ValueError):
        return False
    return -90 <= lat <= 90 and -180 <= lng <= 180


def valid_username(username):
    return bool(re.fullmatch(r"[A-Za-z0-9_.-]{3,30}", username or ""))


def password_matches(stored_password, supplied_password):
    """Verify both Werkzeug hashes and legacy plain-text entries during migration."""
    if stored_password and (
        stored_password.startswith("pbkdf2:") or stored_password.startswith("scrypt:")
    ):
        try:
            return check_password_hash(stored_password, supplied_password)
        except (ValueError, TypeError):
            return False
    return stored_password == supplied_password


# =========================================================
# INITIALIZE DATABASE
# =========================================================


def init_db():

    conn = get_db()

    cursor = conn.cursor()

    # -----------------------------------------------------
    # USERS
    # -----------------------------------------------------

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'user'
        )
    """)

    user_columns = {
        row["name"] for row in cursor.execute("PRAGMA table_info(users)").fetchall()
    }
    if "email" not in user_columns:
        cursor.execute("ALTER TABLE users ADD COLUMN email TEXT")
        for account in cursor.execute(
            "SELECT id, username FROM users WHERE email IS NULL OR email='' "
        ).fetchall():
            candidate = f"{account['username']}@bustracking.local"
            suffix = 1
            while cursor.execute(
                "SELECT 1 FROM users WHERE email=?", (candidate,)
            ).fetchone():
                candidate = f"{account['username']}{suffix}@bustracking.local"
                suffix += 1
            cursor.execute(
                "UPDATE users SET email=? WHERE id=?", (candidate, account["id"])
            )
    if "role" not in user_columns:
        cursor.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'")
    if "session_version" not in user_columns:
        cursor.execute(
            "ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0"
        )

    # Short-lived, one-time email verification codes for the Forgot Password flow.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS password_reset_codes (
            user_id INTEGER PRIMARY KEY,
            code_hash TEXT NOT NULL,
            expires_at REAL NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    # -----------------------------------------------------
    # BUSES
    # -----------------------------------------------------

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS buses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bus_number TEXT UNIQUE NOT NULL,
            start_location TEXT NOT NULL,
            destination TEXT NOT NULL,
            bus_type TEXT DEFAULT 'Pallevelugu',
            status TEXT DEFAULT 'Running'
        )
    """)

    # -----------------------------------------------------
    # OLD DATABASE MIGRATION
    # -----------------------------------------------------

    columns = cursor.execute("PRAGMA table_info(buses)").fetchall()

    column_names = [column["name"] for column in columns]

    if "bus_type" not in column_names:

        cursor.execute("""
            ALTER TABLE buses
            ADD COLUMN bus_type TEXT DEFAULT 'Pallevelugu'
        """)

    if "status" not in column_names:

        cursor.execute("""
            ALTER TABLE buses
            ADD COLUMN status TEXT DEFAULT 'Running'
        """)

    # -----------------------------------------------------
    # STOPS
    # -----------------------------------------------------

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS stops (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bus_id INTEGER NOT NULL,
            stop_name TEXT NOT NULL,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            stop_order INTEGER NOT NULL,
            FOREIGN KEY(bus_id) REFERENCES buses(id)
        )
    """)

    # -----------------------------------------------------
    # CROWD
    # -----------------------------------------------------

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS crowd (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bus_id INTEGER UNIQUE NOT NULL,
            passenger_count INTEGER DEFAULT 20,
            crowd_level TEXT DEFAULT 'Medium',
            FOREIGN KEY(bus_id) REFERENCES buses(id)
        )
    """)

    # -----------------------------------------------------
    # CUSTOMER REPORTS
    # -----------------------------------------------------

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            bus_id INTEGER,
            report_type TEXT NOT NULL,
            description TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'Pending',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(user_id) REFERENCES users(id),
            FOREIGN KEY(bus_id) REFERENCES buses(id)
        )
    """)

    # -----------------------------------------------------
    # ADMIN NOTIFICATIONS
    # -----------------------------------------------------

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # -----------------------------------------------------
    # USER ACTIVITY / AUDIT LOGS
    # -----------------------------------------------------
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS activity_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            username TEXT NOT NULL,
            session_id TEXT,
            action TEXT NOT NULL,
            details TEXT DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE SET NULL
        )
    """)

    # -----------------------------------------------------
    # MIGRATE LEGACY ADMINS INTO THE SINGLE USERS TABLE
    # -----------------------------------------------------
    legacy_admins = []
    if cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admins'"
    ).fetchone():
        legacy_admins = cursor.execute(
            "SELECT username, password FROM admins ORDER BY id"
        ).fetchall()
    for legacy in legacy_admins:
        username = (legacy["username"] or "").strip()
        if not username:
            continue
        exists = cursor.execute(
            "SELECT id FROM users WHERE username = ? COLLATE NOCASE", (username,)
        ).fetchone()
        if exists:
            # The users table is authoritative when both tables already contain an account.
            cursor.execute(
                "UPDATE users SET role='admin' WHERE username=?", (username,)
            )
            continue
        raw_password = legacy["password"] or ""
        if not (
            raw_password.startswith("pbkdf2:") or raw_password.startswith("scrypt:")
        ):
            raw_password = generate_password_hash(raw_password)
        email = f"{username}@bustracking.local"
        suffix = 1
        while cursor.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            email = f"{username}{suffix}@bustracking.local"
            suffix += 1
        cursor.execute(
            "INSERT INTO users (username,email,password,role) VALUES (?,?,?,'admin')",
            (username, email, raw_password),
        )

    # Never create a publicly guessable default administrator account.
    # Create the first administrator explicitly with: flask --app app create-admin

    # The legacy table is no longer needed after migration; all access uses users.role.
    cursor.execute("DROP TABLE IF EXISTS admins")

    # Enforce case-insensitive uniqueness when the existing data permits it.
    for statement in (
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_users_username_nocase ON users(username COLLATE NOCASE)",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_users_email_nocase ON users(email COLLATE NOCASE)",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_buses_bus_number_nocase ON buses(bus_number COLLATE NOCASE)",
    ):
        try:
            cursor.execute(statement)
        except sqlite3.IntegrityError:
            # Do not make the application unbootable if legacy data already contains duplicates;
            # route-level validation still rejects new duplicates and the legacy records need review.
            app.logger.warning(
                "Could not create uniqueness index due to existing duplicate records: %s",
                statement,
            )

    conn.commit()
    conn.close()


# =========================================================
# ROLE-BASED LOGIN DECORATORS
# =========================================================


def login_required(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        user_id = session.get("user_id")
        auth_version = session.get("auth_version")
        if not user_id or auth_version is None:
            session.clear()
            return redirect(url_for("login"))

        conn = get_db()
        account = conn.execute(
            "SELECT session_version FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        conn.close()
        if not account or int(account["session_version"] or 0) != int(auth_version):
            session.clear()
            flash("Your session is no longer valid. Please log in again.", "error")
            return redirect(url_for("login"))
        return function(*args, **kwargs)

    return wrapper


def admin_required(function):
    """Require an active admin role and a non-revoked session version."""

    @wraps(function)
    def wrapper(*args, **kwargs):
        user_id = session.get("user_id")
        auth_version = session.get("auth_version")
        if not user_id or auth_version is None:
            session.clear()
            return redirect(url_for("login"))

        conn = get_db()
        account = conn.execute(
            "SELECT id, username, role, session_version FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        conn.close()

        if not account or int(account["session_version"] or 0) != int(auth_version):
            session.clear()
            flash("Your session is no longer valid. Please log in again.", "error")
            return redirect(url_for("login"))

        session["username"] = account["username"]
        session["role"] = account["role"]
        if account["role"] != "admin":
            session.clear()
            flash(
                "Administrator access is no longer available for this account.", "error"
            )
            return redirect(url_for("login"))
        return function(*args, **kwargs)

    return wrapper


# =========================================================
# SINGLE LOGIN
# =========================================================

# =========================================================
# LOGIN
# =========================================================


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    mode = "login"
    client_key = _client_login_key()
    lockout_remaining = _login_lockout_remaining(client_key)
    if lockout_remaining:
        error = "Too many failed login attempts. Login is temporarily locked."

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        lockout_remaining = _login_lockout_remaining(client_key)

        if lockout_remaining:
            error = (
                "Too many failed login attempts. Please wait for the timer to finish."
            )
        else:
            conn = get_db()
            user = conn.execute(
                "SELECT * FROM users WHERE username = ? COLLATE NOCASE",
                (username,),
            ).fetchone()
            conn.close()

            password_ok = bool(user and password_matches(user["password"], password))
            if password_ok:
                _LOGIN_ATTEMPTS.pop(client_key, None)
                session.clear()
                session["user_id"] = user["id"]
                session["username"] = user["username"]
                session["role"] = user["role"]
                session["auth_version"] = int(user["session_version"] or 0)
                session["activity_session_id"] = secrets.token_urlsafe(18)
                session["login_epoch"] = time.time()
                log_activity(
                    "login",
                    "Successful login",
                    user_id=user["id"],
                    username=user["username"],
                    session_id=session["activity_session_id"],
                )
                if user["role"] == "admin":
                    return redirect(url_for("admin_dashboard"))
                return redirect(url_for("user_dashboard"))

            state = _LOGIN_ATTEMPTS.setdefault(
                client_key, {"failed_attempts": 0, "locked_until": 0}
            )
            state["failed_attempts"] = int(state.get("failed_attempts", 0)) + 1
            if state["failed_attempts"] >= LOGIN_MAX_FAILED_ATTEMPTS:
                state["locked_until"] = time.time() + LOGIN_LOCKOUT_SECONDS
                state["failed_attempts"] = 0
                lockout_remaining = LOGIN_LOCKOUT_SECONDS
                error = "Too many failed login attempts. Login is temporarily locked."
            else:
                error = "Invalid username or password."

    return render_template(
        "auth.html",
        error=error,
        mode=mode,
        lockout_remaining=lockout_remaining,
    )


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    mode = "forgot"
    error = None
    reset_message = None
    username = ""
    email = ""

    if request.method == "POST":
        stage = request.form.get("stage", "request")
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip().lower()

        if stage == "request":
            if not username or not email:
                error = "Enter both your username and registered email address."
            elif not _smtp_is_configured():
                error = "Password reset email is not configured. Set SMTP_HOST and SMTP_FROM (plus SMTP login details, if required) in .env."
            else:
                conn = get_db()
                user = conn.execute(
                    "SELECT id, username, email FROM users WHERE username = ? COLLATE NOCASE AND email = ? COLLATE NOCASE",
                    (username, email),
                ).fetchone()
                if not user:
                    conn.close()
                    error = "We could not verify those account details. Check the username and registered email."
                else:
                    code = f"{secrets.randbelow(1000000):06d}"
                    conn.execute(
                        """INSERT INTO password_reset_codes (user_id, code_hash, expires_at, attempts, created_at)
                           VALUES (?, ?, ?, 0, ?)
                           ON CONFLICT(user_id) DO UPDATE SET code_hash=excluded.code_hash,
                               expires_at=excluded.expires_at, attempts=0, created_at=excluded.created_at""",
                        (
                            user["id"],
                            generate_password_hash(code),
                            time.time() + 600,
                            time.time(),
                        ),
                    )
                    conn.commit()
                    conn.close()
                    sent, send_error = _send_password_reset_code(
                        user["email"], user["username"], code
                    )
                    if sent:
                        mode = "reset"
                        reset_message = "A verification code was sent to your registered email address. It expires in 10 minutes."
                    else:
                        conn = get_db()
                        conn.execute(
                            "DELETE FROM password_reset_codes WHERE user_id = ?",
                            (user["id"],),
                        )
                        conn.commit()
                        conn.close()
                        error = (
                            "Email service is not configured. Add valid SMTP settings in .env to use Forgot Password."
                            if send_error == "not_configured"
                            else "Unable to send the verification email. Check the SMTP settings and try again."
                        )
        elif stage == "verify":
            code = request.form.get("verification_code", "").strip()
            new_password = request.form.get("new_password", "")
            confirm_password = request.form.get("confirm_password", "")
            mode = "reset"

            if not username or not email:
                error = "Restart the password reset process and request a new verification code."
            elif not code:
                error = "Enter the verification code sent to your email."
            elif not new_password or not confirm_password:
                error = "Enter and confirm your new password."
            elif len(new_password) < 8:
                error = "Password must be at least 8 characters long."
            elif new_password != confirm_password:
                error = "Passwords do not match."
            else:
                conn = get_db()
                user = conn.execute(
                    "SELECT id FROM users WHERE username = ? COLLATE NOCASE AND email = ? COLLATE NOCASE",
                    (username, email),
                ).fetchone()
                reset = (
                    conn.execute(
                        "SELECT code_hash, expires_at, attempts FROM password_reset_codes WHERE user_id = ?",
                        (user["id"],),
                    ).fetchone()
                    if user
                    else None
                )

                if not user or not reset:
                    error = (
                        "Verification code is invalid or expired. Request a new code."
                    )
                elif float(reset["expires_at"]) <= time.time():
                    conn.execute(
                        "DELETE FROM password_reset_codes WHERE user_id = ?",
                        (user["id"],),
                    )
                    conn.commit()
                    error = "Verification code expired. Request a new code."
                elif int(reset["attempts"]) >= 5:
                    conn.execute(
                        "DELETE FROM password_reset_codes WHERE user_id = ?",
                        (user["id"],),
                    )
                    conn.commit()
                    error = (
                        "Too many incorrect verification attempts. Request a new code."
                    )
                elif not check_password_hash(reset["code_hash"], code):
                    attempts = int(reset["attempts"]) + 1
                    if attempts >= 5:
                        conn.execute(
                            "DELETE FROM password_reset_codes WHERE user_id = ?",
                            (user["id"],),
                        )
                        error = "Too many incorrect verification attempts. Request a new code."
                    else:
                        conn.execute(
                            "UPDATE password_reset_codes SET attempts = ? WHERE user_id = ?",
                            (attempts, user["id"]),
                        )
                        error = "Incorrect verification code. Try again."
                    conn.commit()
                else:
                    conn.execute(
                        "UPDATE users SET password = ?, session_version = session_version + 1 WHERE id = ?",
                        (generate_password_hash(new_password), user["id"]),
                    )
                    conn.execute(
                        "DELETE FROM password_reset_codes WHERE user_id = ?",
                        (user["id"],),
                    )
                    conn.commit()
                    conn.close()
                    flash(
                        "Password reset successfully. You can now log in with your new password.",
                        "success",
                    )
                    return redirect(url_for("login"))
                conn.close()
        else:
            error = "Invalid password reset request. Start again."

    return render_template(
        "auth.html",
        error=error,
        mode=mode,
        reset_message=reset_message,
        reset_username=username,
        reset_email=email,
    )


# =========================================================
# REGISTER
# =========================================================


@app.route("/register", methods=["GET", "POST"])
def register():

    error = None
    mode = "register"

    if request.method == "POST":

        username = request.form.get("username", "").strip()

        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        confirm_password = request.form.get("confirm_password", "")

        # CHECK REQUIRED FIELDS AND USERNAME FORMAT
        if not username or not password:
            error = "Please fill all required fields."
        elif not valid_username(username):
            error = "Username must be 3–30 characters using letters, numbers, dot, underscore or hyphen."
        elif not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            error = "Please enter a valid email address."
        elif len(password) < 8:
            error = "Password must be at least 8 characters long."

        # CHECK PASSWORD

        elif password != confirm_password:

            error = "Passwords do not match."

        else:

            conn = get_db()

            try:

                if username_exists(conn, username):
                    raise sqlite3.IntegrityError("username already exists")
                if email_exists(conn, email):
                    raise ValueError("email already exists")

                conn.execute(
                    """
                    INSERT INTO users (username, email, password, role)
                    VALUES (?, ?, ?, 'user')
                """,
                    (username, email, generate_password_hash(password)),
                )

                conn.commit()
                conn.close()

                # Show success only after the database commit succeeded.
                flash("Account created successfully. Please log in.", "success")
                return redirect(url_for("login"))

            except sqlite3.IntegrityError:
                conn.close()
                error = "Username already exists."
            except ValueError as exc:
                conn.rollback()
                conn.close()
                error = (
                    "Email address is already registered."
                    if "email" in str(exc)
                    else "Invalid registration details."
                )

            except Exception:

                conn.rollback()
                conn.close()

                error = "Unable to create account."

    return render_template("auth.html", error=error, mode=mode)


# =========================================================
# LOGOUT
# =========================================================


@app.route("/logout")
def logout():
    if session.get("user_id"):
        elapsed = max(0, int(time.time() - session.get("login_epoch", time.time())))
        duration = (
            f"{elapsed // 3600:02d}:{(elapsed % 3600) // 60:02d}:{elapsed % 60:02d}"
        )
        log_activity("logout", f"User logged out; session duration {duration}")
    session.clear()
    return redirect(url_for("login"))


# =========================================================
# OLD ADMIN LOGIN REDIRECT
# =========================================================


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():

    return redirect(url_for("login"))


# =========================================================
# HOME PAGE
# =========================================================


@app.route("/")
def index():

    # Main URL ALWAYS opens the Login page.
    return redirect(url_for("login"))


# =========================================================
# CHANGE USERNAME
# =========================================================


@app.route("/change_username", methods=["POST"])
@login_required
def change_username():

    new_username = request.form.get("new_username", "").strip()

    if not valid_username(new_username):
        flash(
            "Username must be 3–30 characters using letters, numbers, dot, underscore or hyphen.",
            "error",
        )
        return redirect(url_for("user_dashboard"))

    conn = get_db()

    if username_exists(conn, new_username, exclude_user_id=session.get("user_id")):
        conn.close()
        flash("That username is already in use.", "error")
        return redirect(url_for("user_dashboard"))

    conn.execute(
        """
        UPDATE users
        SET username = ?
        WHERE id = ?
    """,
        (new_username, session.get("user_id")),
    )

    conn.commit()
    conn.close()

    old_username = session.get("username")
    session["username"] = new_username
    flash("Username updated successfully.", "success")
    log_activity(
        "username_change", f"Changed username from {old_username} to {new_username}"
    )
    return redirect(url_for("user_dashboard"))


@app.route("/update_profile", methods=["POST"])
@login_required
def update_profile():
    """Update a user's username and/or email from the existing profile editor."""
    new_username = request.form.get("new_username", "").strip()
    new_email = request.form.get("new_email", "").strip().lower()
    user_id = session.get("user_id")

    if not new_username and not new_email:
        flash("Enter a new username or email address to update.", "error")
        return redirect(url_for("user_dashboard"))
    if new_username and not valid_username(new_username):
        flash(
            "Username must be 3–30 characters using letters, numbers, dot, underscore or hyphen.",
            "error",
        )
        return redirect(url_for("user_dashboard"))
    if new_email and not valid_email(new_email):
        flash("Please enter a valid email address.", "error")
        return redirect(url_for("user_dashboard"))

    conn = get_db()
    try:
        current = conn.execute(
            "SELECT username, email FROM users WHERE id=?", (user_id,)
        ).fetchone()
        if not current:
            session.clear()
            flash("Account not found. Please log in again.", "error")
            return redirect(url_for("login"))
        username = new_username or current["username"]
        email = new_email or current["email"]
        if username_exists(conn, username, exclude_user_id=user_id):
            flash("That username is already in use.", "error")
            return redirect(url_for("user_dashboard"))
        if email_exists(conn, email, exclude_user_id=user_id):
            flash("That email address is already in use.", "error")
            return redirect(url_for("user_dashboard"))
        conn.execute(
            "UPDATE users SET username=?, email=? WHERE id=?",
            (username, email, user_id),
        )
        conn.commit()
        session["username"] = username
        flash("Profile updated successfully.", "success")
        log_activity("profile_change", "Updated username and/or email")
    except sqlite3.IntegrityError:
        conn.rollback()
        flash("That username or email address is already in use.", "error")
    finally:
        conn.close()
    return redirect(url_for("user_dashboard"))


# =========================================================
# CHANGE PASSWORD
# =========================================================


@app.route("/change_password", methods=["POST"])
@login_required
def change_password():

    current_password = request.form.get("current_password", "")
    new_password = request.form.get("new_password", "")
    confirm_password = request.form.get("confirm_password", "")

    if not current_password or not new_password:
        flash("Please complete all password fields.", "error")
        return redirect(url_for("user_dashboard"))
    if len(new_password) < 8:
        flash("New password must be at least 8 characters long.", "error")
        return redirect(url_for("user_dashboard"))
    if new_password != confirm_password:
        flash("New passwords do not match.", "error")
        return redirect(url_for("user_dashboard"))

    conn = get_db()

    user = conn.execute(
        """
        SELECT password, session_version
        FROM users
        WHERE id = ?
    """,
        (session.get("user_id"),),
    ).fetchone()

    if not user:
        conn.close()
        return redirect(url_for("login"))

    password_ok = password_matches(user["password"], current_password)

    if not password_ok:
        conn.close()
        flash("Current password is incorrect.", "error")
        return redirect(url_for("user_dashboard"))

    conn.execute(
        """
        UPDATE users
        SET password = ?, session_version = session_version + 1
        WHERE id = ?
    """,
        (generate_password_hash(new_password), session.get("user_id")),
    )
    updated_version = conn.execute(
        "SELECT session_version FROM users WHERE id=?", (session.get("user_id"),)
    ).fetchone()[0]
    conn.commit()
    conn.close()
    # Keep the current browser logged in, while every other old session is revoked.
    session["auth_version"] = int(updated_version)
    flash(
        "Password updated successfully. Other active sessions have been signed out.",
        "success",
    )
    log_activity("password_change", "User changed account password")
    return redirect(url_for("user_dashboard"))


# =========================================================
# ADMIN PROFILE
# =========================================================
@app.route("/admin/profile")
@admin_required
def admin_profile():

    # Use the existing Admin Dashboard template.
    # A separate admin_profile.html file is not required.
    return admin_dashboard()


@app.route("/admin/change_username", methods=["POST"])
@admin_required
def admin_change_username():

    new_username = request.form.get("new_username", "").strip()

    if not valid_username(new_username):
        flash(
            "Username must be 3–30 characters using letters, numbers, dot, underscore or hyphen.",
            "error",
        )
        return redirect(url_for("admin_profile"))

    conn = get_db()

    try:
        if username_exists(conn, new_username, exclude_user_id=session.get("user_id")):
            conn.close()
            flash("That username is already in use.", "error")
            return redirect(url_for("admin_profile"))

        old_username = session.get("username")

        conn.execute(
            """
            UPDATE users
            SET username = ?
            WHERE id = ?
              AND role = 'admin'
        """,
            (new_username, session.get("user_id")),
        )

        conn.commit()
        session["username"] = new_username
        flash("Username updated successfully.", "success")
        log_activity(
            "username_change", f"Changed username from {old_username} to {new_username}"
        )

    except sqlite3.IntegrityError:
        conn.rollback()
        flash("That username is already in use.", "error")
    finally:
        conn.close()

    return redirect(url_for("admin_profile"))


@app.route("/admin/update_profile", methods=["POST"])
@admin_required
def admin_update_profile():
    """Update the signed-in admin's username and/or email address."""
    new_username = request.form.get("new_username", "").strip()
    new_email = request.form.get("new_email", "").strip().lower()
    admin_id = session.get("user_id")

    if not new_username and not new_email:
        flash("Enter a new username or email address to update.", "error")
        return redirect(url_for("admin_profile"))
    if new_username and not valid_username(new_username):
        flash(
            "Username must be 3–30 characters using letters, numbers, dot, underscore or hyphen.",
            "error",
        )
        return redirect(url_for("admin_profile"))
    if new_email and not valid_email(new_email):
        flash("Please enter a valid email address.", "error")
        return redirect(url_for("admin_profile"))

    conn = get_db()
    try:
        current = conn.execute(
            "SELECT username, email FROM users WHERE id=? AND role='admin'", (admin_id,)
        ).fetchone()
        if not current:
            session.clear()
            flash("Administrator account not found. Please log in again.", "error")
            return redirect(url_for("login"))
        username = new_username or current["username"]
        email = new_email or current["email"]
        if username_exists(conn, username, exclude_user_id=admin_id):
            flash("That username is already in use.", "error")
            return redirect(url_for("admin_profile"))
        if email_exists(conn, email, exclude_user_id=admin_id):
            flash("That email address is already in use.", "error")
            return redirect(url_for("admin_profile"))
        conn.execute(
            "UPDATE users SET username=?, email=? WHERE id=? AND role='admin'",
            (username, email, admin_id),
        )
        conn.commit()
        session["username"] = username
        flash("Admin profile updated successfully.", "success")
        log_activity("profile_change", "Admin updated username and/or email")
    except sqlite3.IntegrityError:
        conn.rollback()
        flash("That username or email address is already in use.", "error")
    finally:
        conn.close()
    return redirect(url_for("admin_profile"))


@app.route("/admin/change_password", methods=["POST"])
@admin_required
def admin_change_password():

    current_password = request.form.get("current_password", "")
    new_password = request.form.get("new_password", "")
    confirm_password = request.form.get("confirm_password", "")

    if not current_password or not new_password:
        flash("Please complete all password fields.", "error")
        return redirect(url_for("admin_profile"))
    if len(new_password) < 8:
        flash("New password must be at least 8 characters long.", "error")
        return redirect(url_for("admin_profile"))
    if new_password != confirm_password:
        flash("New passwords do not match.", "error")
        return redirect(url_for("admin_profile"))

    conn = get_db()

    admin = conn.execute(
        """
        SELECT username, password, session_version
        FROM users
        WHERE id = ?
          AND role = 'admin'
    """,
        (session.get("user_id"),),
    ).fetchone()

    if not admin:
        conn.close()
        return redirect(url_for("login"))

    password_ok = password_matches(admin["password"], current_password)

    if not password_ok:
        conn.close()
        flash("Current password is incorrect.", "error")
        return redirect(url_for("admin_profile"))

    new_password_hash = generate_password_hash(new_password)

    try:
        conn.execute(
            """
            UPDATE users
            SET password = ?, session_version = session_version + 1
            WHERE id = ?
              AND role = 'admin'
        """,
            (new_password_hash, session.get("user_id")),
        )

        conn.commit()
        updated_version = conn.execute(
            "SELECT session_version FROM users WHERE id=?", (session.get("user_id"),)
        ).fetchone()[0]

    except Exception:
        conn.rollback()
        app.logger.exception("Failed to update admin password")
        flash("Unable to update password. Please try again.", "error")
    else:
        session["auth_version"] = int(updated_version)
        flash(
            "Admin password updated successfully. Other active sessions have been signed out.",
            "success",
        )
        log_activity("password_change", "Admin changed account password")
    finally:
        conn.close()

    return redirect(url_for("admin_profile"))


# =========================================================
# SUBMIT CUSTOMER REPORT
# =========================================================


@app.route("/submit_report", methods=["POST"])
@login_required
def submit_report():

    report_type = request.form.get("report_type", "").strip()

    description = request.form.get("description", "").strip()

    bus_number = request.form.get("bus_number", "").strip()

    if not report_type or not description or not bus_number or len(description) > 2000:
        flash(
            "Please provide a report type, bus number and description (maximum 2000 characters).",
            "error",
        )
        return redirect(url_for("user_dashboard"))

    conn = get_db()

    bus = conn.execute(
        """
        SELECT id
        FROM buses
        WHERE bus_number = ? COLLATE NOCASE
    """,
        (bus_number,),
    ).fetchone()

    if not bus:
        conn.close()
        flash(
            "That bus number does not exist. Please enter a valid bus number.", "error"
        )
        return redirect(url_for("user_dashboard"))
    bus_id = bus["id"]

    conn.execute(
        """
        INSERT INTO reports
        (user_id, bus_id, report_type, description, status)
        VALUES (?, ?, ?, ?, ?)
    """,
        (session.get("user_id"), bus_id, report_type, description, "Pending"),
    )

    conn.commit()
    conn.close()
    log_activity(
        "report_submit", f"Submitted report type {report_type} for bus {bus_number}"
    )
    flash("Your report was submitted successfully.", "success")
    return redirect(url_for("user_dashboard"))


# =========================================================
# USER DASHBOARD
# =========================================================


@app.route("/user/dashboard")
@login_required
def user_dashboard():
    log_activity("page_view", "Opened user dashboard")
    conn = get_db()
    account = conn.execute(
        "SELECT id, username, email, role FROM users WHERE id=?",
        (session.get("user_id"),),
    ).fetchone()
    conn.close()
    if not account:
        session.clear()
        return redirect(url_for("login"))
    return render_template("index.html", user_account=account)


# =========================================================
# FIND BUS
# =========================================================


@app.route("/find_bus", methods=["GET", "POST"])
def find_bus():

    if request.method == "POST":

        start = request.form.get("starting_location", "").strip().lower()

        destination = request.form.get("destination", "").strip().lower()

    else:

        start = request.args.get("from", "").strip().lower()

        destination = request.args.get("to", "").strip().lower()

    if not start or not destination or start == destination:

        if request.method == "GET":

            return (
                jsonify(
                    {
                        "found": False,
                        "message": "Please enter two different locations for the journey.",
                    }
                ),
                400,
            )

        return redirect(url_for("user_dashboard"))

    conn = get_db()
    buses = conn.execute("SELECT * FROM buses ORDER BY id").fetchall()
    matched = None
    for bus in buses:
        stops = conn.execute(
            "SELECT stop_name FROM stops WHERE bus_id=? ORDER BY stop_order",
            (bus["id"],),
        ).fetchall()
        # Build the ordered journey from start, saved intermediate stops, destination.
        journey = (
            [bus["start_location"]]
            + [row["stop_name"] for row in stops]
            + [bus["destination"]]
        )
        normalized = []
        for place in journey:
            name = (place or "").strip().casefold()
            if name and (not normalized or normalized[-1] != name):
                normalized.append(name)
        try:
            start_index = normalized.index(start)
            destination_index = normalized.index(destination, start_index + 1)
        except ValueError:
            continue
        if start_index < destination_index:
            matched = bus
            break

    conn.close()
    log_activity(
        "bus_search",
        f"From: {start}; To: {destination}; Result: {matched['bus_number'] if matched else 'no bus found'}",
    )
    if matched:
        bus_id = matched["id"]
        if request.method == "POST":
            return redirect(url_for("tracking", bus_id=bus_id))
        return jsonify(
            {
                "found": True,
                "bus_id": bus_id,
                "bus_number": matched["bus_number"],
                "bus_type": matched["bus_type"],
                "start_location": matched["start_location"],
                "destination": matched["destination"],
                "tracking_url": url_for("tracking", bus_id=bus_id),
            }
        )

    if request.method == "POST":

        return redirect(url_for("user_dashboard"))

    return jsonify({"found": False, "message": "No bus found for this route."})


# =========================================================
# TRACKING PAGE
# =========================================================
@app.route("/tracking/<int:bus_id>")
def tracking(bus_id):

    conn = get_db()

    bus = conn.execute(
        """
        SELECT *
        FROM buses
        WHERE id = ?
    """,
        (bus_id,),
    ).fetchone()

    stops = conn.execute(
        """
        SELECT *
        FROM stops
        WHERE bus_id = ?
        ORDER BY stop_order
    """,
        (bus_id,),
    ).fetchall()

    crowd = conn.execute(
        """
        SELECT *
        FROM crowd
        WHERE bus_id = ?
    """,
        (bus_id,),
    ).fetchone()

    conn.close()

    if not bus:
        return "Bus not found", 404

    log_activity("tracking_view", f"Viewed tracking for bus {bus['bus_number']}")

    # ---------------------------------------------------------
    # ADMIN BACK PAGE
    # ---------------------------------------------------------
    if session.get("role") == "admin":

        from_page = request.args.get("from", "buses").strip().lower()

        admin_back_pages = {
            "dashboard": "admin_dashboard",
            "buses": "admin_buses",
            "routes": "admin_routes",
            "stops": "admin_stops",
            "users": "admin_users",
            "reports": "admin_reports",
            "analytics": "admin_analytics",
            "notifications": "admin_notifications",
        }

        back_endpoint = admin_back_pages.get(from_page, "admin_buses")

        back_url = url_for(back_endpoint)

    else:

        # Normal user → User Dashboard
        back_url = url_for("user_dashboard")

    return render_template(
        "tracking.html", bus=bus, stops=stops, crowd=crowd, back_url=back_url
    )


# =========================================================
# ALL BUSES API
# =========================================================


@app.route("/api/buses")
def get_buses():

    conn = get_db()

    buses = conn.execute("""
        SELECT *
        FROM buses
        ORDER BY bus_number
    """).fetchall()

    result = []

    for bus in buses:

        result.append(
            {
                "id": bus["id"],
                "bus_number": bus["bus_number"],
                "bus_type": bus["bus_type"],
                "start_location": bus["start_location"],
                "destination": bus["destination"],
                "status": bus["status"],
                "stops": [
                    row["stop_name"]
                    for row in conn.execute(
                        "SELECT stop_name FROM stops WHERE bus_id=? ORDER BY stop_order",
                        (bus["id"],),
                    ).fetchall()
                ],
            }
        )

    conn.close()

    return jsonify(result)


# =========================================================
# SINGLE BUS API
# =========================================================


@app.route("/api/bus/<int:bus_id>")
def get_bus(bus_id):

    conn = get_db()

    bus = conn.execute(
        """
        SELECT *
        FROM buses
        WHERE id = ?
    """,
        (bus_id,),
    ).fetchone()

    if not bus:

        conn.close()

        return jsonify({"error": "Bus not found"}), 404

    stops = conn.execute(
        """
        SELECT *
        FROM stops
        WHERE bus_id = ?
        ORDER BY stop_order
    """,
        (bus_id,),
    ).fetchall()

    crowd = conn.execute(
        """
        SELECT *
        FROM crowd
        WHERE bus_id = ?
    """,
        (bus_id,),
    ).fetchone()

    conn.close()

    return jsonify(
        {
            "id": bus["id"],
            "bus_number": bus["bus_number"],
            "bus_type": bus["bus_type"],
            "start_location": bus["start_location"],
            "destination": bus["destination"],
            "status": bus["status"],
            "stops": [
                {
                    "id": stop["id"],
                    "name": stop["stop_name"],
                    "latitude": stop["latitude"],
                    "longitude": stop["longitude"],
                    "order": stop["stop_order"],
                }
                for stop in stops
            ],
            "crowd": {
                "passenger_count": crowd["passenger_count"] if crowd else 20,
                "level": crowd["crowd_level"] if crowd else "Medium",
            },
        }
    )


@app.route("/admin/logout")
def admin_logout():
    if session.get("user_id"):
        elapsed = max(0, int(time.time() - session.get("login_epoch", time.time())))
        duration = (
            f"{elapsed // 3600:02d}:{(elapsed % 3600) // 60:02d}:{elapsed % 60:02d}"
        )
        log_activity("logout", f"Admin logged out; session duration {duration}")
    session.clear()
    return redirect(url_for("login"))


# =========================================================
# ADMIN BUSES PAGE
# =========================================================


@app.route("/admin/buses")
@admin_required
def admin_buses():
    # Keep Buses as a separate URL/page while using the existing
    # Admin Dashboard template. This avoids requiring a new
    # admin_buses.html file.
    return admin_dashboard()


# =========================================================
# ADMIN DASHBOARD
# =========================================================


@app.route("/admin/dashboard")
@admin_required
def admin_dashboard(edit_bus=None, edit_stops=None):
    log_activity("page_view", f"Opened admin page {request.path}")
    conn = get_db()

    buses = conn.execute("""
        SELECT *
        FROM buses
        ORDER BY id DESC
    """).fetchall()

    total_buses = conn.execute("SELECT COUNT(*) FROM buses").fetchone()[0]

    total_routes = conn.execute("SELECT COUNT(*) FROM buses").fetchone()[0]

    total_stops = conn.execute("SELECT COUNT(*) FROM stops").fetchone()[0]

    total_users = conn.execute("""
        SELECT COUNT(*)
        FROM users
        WHERE role = 'user'
    """).fetchone()[0]

    live_buses = conn.execute("""
        SELECT
            b.id,
            b.bus_number,
            b.start_location,
            b.destination,
            b.status,
            c.passenger_count,
            c.crowd_level
        FROM buses b
        LEFT JOIN crowd c
            ON b.id = c.bus_id
        ORDER BY b.id DESC
    """).fetchall()

    users = conn.execute("""
        SELECT id, username, email, role
        FROM users
        ORDER BY id DESC
    """).fetchall()

    routes = conn.execute("""
        SELECT
            b.id,
            b.bus_number,
            b.start_location,
            b.destination,
            b.bus_type,
            b.status
        FROM buses b
        ORDER BY b.id DESC
    """).fetchall()

    stops = conn.execute("""
        SELECT
            s.id,
            s.bus_id,
            s.stop_name,
            s.latitude,
            s.longitude,
            s.stop_order,
            b.bus_number,
            b.start_location,
            b.destination
        FROM stops s
        LEFT JOIN buses b
            ON s.bus_id = b.id
        ORDER BY s.bus_id, s.stop_order
    """).fetchall()

    report_status = request.args.get("status", "").strip()
    if report_status not in {"Pending", "Resolved"}:
        report_status = ""
    reports_query = """
        SELECT r.id, r.report_type, r.description, r.status, r.created_at,
               u.username, b.bus_number
        FROM reports r
        LEFT JOIN users u ON r.user_id = u.id
        LEFT JOIN buses b ON r.bus_id = b.id
    """
    if request.path == url_for("admin_reports") and report_status:
        reports = conn.execute(
            reports_query + " WHERE r.status=? ORDER BY r.id DESC", (report_status,)
        ).fetchall()
    else:
        reports = conn.execute(reports_query + " ORDER BY r.id DESC").fetchall()

    activity_filters = []
    activity_params = []
    activity_username = request.args.get("username", "").strip()[:100]
    activity_action = request.args.get("action", "").strip()[:50]
    activity_date = request.args.get("date", "").strip()[:10]
    if activity_username:
        activity_filters.append("username LIKE ?")
        activity_params.append(f"%{activity_username}%")
    if activity_action:
        activity_filters.append("action = ?")
        activity_params.append(activity_action)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", activity_date):
        activity_filters.append("date(created_at) = ?")
        activity_params.append(activity_date)
    if request.path == url_for("admin_activity_logs"):
        activity_sql = "SELECT id, user_id, username, session_id, action, details, created_at FROM activity_logs"
        if activity_filters:
            activity_sql += " WHERE " + " AND ".join(activity_filters)
        activity_sql += " ORDER BY id DESC LIMIT 500"
        activity_logs = conn.execute(activity_sql, activity_params).fetchall()
    else:
        activity_logs = []

    notifications = conn.execute("""
        SELECT *
        FROM notifications
        ORDER BY id DESC
        LIMIT 50
    """).fetchall()

    total_reports = conn.execute("SELECT COUNT(*) FROM reports").fetchone()[0]

    resolved_reports = conn.execute("""
        SELECT COUNT(*)
        FROM reports
        WHERE status = 'Resolved'
    """).fetchone()[0]

    pending_reports = conn.execute("""
        SELECT COUNT(*)
        FROM reports
        WHERE status = 'Pending'
    """).fetchone()[0]

    admin = conn.execute(
        """
        SELECT id, username, email
        FROM users
        WHERE id = ?
          AND role = 'admin'
    """,
        (session.get("user_id"),),
    ).fetchone()

    conn.close()

    return render_template(
        "admin_dashboard.html",
        buses=buses,
        live_buses=live_buses,
        users=users,
        routes=routes,
        stops=stops,
        reports=reports,
        notifications=notifications,
        admin=admin,
        total_buses=total_buses,
        total_routes=total_routes,
        total_stops=total_stops,
        total_users=total_users,
        total_reports=total_reports,
        resolved_reports=resolved_reports,
        pending_reports=pending_reports,
        edit_bus=edit_bus,
        edit_stops=edit_stops or [],
        activity_logs=activity_logs,
        report_status=report_status,
    )


# =========================================================
# RESOLVE CUSTOMER REPORT
# =========================================================


@app.route("/admin/resolve_report/<int:report_id>", methods=["POST"])
@admin_required
def resolve_report(report_id):

    conn = get_db()

    cursor = conn.execute(
        "UPDATE reports SET status='Resolved' WHERE id=?", (report_id,)
    )
    conn.commit()
    conn.close()
    if cursor.rowcount:
        flash("Report marked as resolved.", "success")
        log_activity("report_resolve", f"Resolved report {report_id}")
    else:
        flash("Report was not found.", "error")
    return redirect(url_for("admin_reports"))


# =========================================================
# ADMIN MODULE PAGES
# =========================================================


@app.route("/admin/routes")
@admin_required
def admin_routes():
    # Separate URL/page, same existing Admin Dashboard template.
    return admin_dashboard()


@app.route("/admin/stops")
@admin_required
def admin_stops():
    # Separate URL/page, same existing Admin Dashboard template.
    return admin_dashboard()


@app.route("/admin/users")
@admin_required
def admin_users():
    # Separate URL/page, same existing Admin Dashboard template.
    return admin_dashboard()


@app.route("/admin/reports")
@admin_required
def admin_reports():
    # Separate URL/page, same existing Admin Dashboard template.
    return admin_dashboard()


@app.route("/admin/analytics")
@admin_required
def admin_analytics():
    # Separate URL/page, same existing Admin Dashboard template.
    return admin_dashboard()


@app.route("/admin/notifications")
@admin_required
def admin_notifications():
    # Separate URL/page, same existing Admin Dashboard template.
    return admin_dashboard()


@app.route("/admin/activity-logs")
@admin_required
def admin_activity_logs():
    return admin_dashboard()


@app.route("/admin/update_user_role/<int:user_id>", methods=["POST"])
@admin_required
def update_user_role(user_id):
    requested_role = request.form.get("role", "").strip().lower()
    if requested_role not in {"admin", "user"}:
        flash("Invalid role selected.", "error")
        return redirect(url_for("admin_users"))
    if user_id == session.get("user_id") and requested_role != "admin":
        flash("You cannot remove your own admin role.", "error")
        return redirect(url_for("admin_users"))

    conn = get_db()
    account = conn.execute(
        "SELECT id, username, role FROM users WHERE id=?", (user_id,)
    ).fetchone()
    if not account:
        conn.close()
        flash("User account was not found.", "error")
        return redirect(url_for("admin_users"))
    if account["role"] == "admin" and requested_role == "user":
        admin_count = conn.execute(
            "SELECT COUNT(*) FROM users WHERE role='admin'"
        ).fetchone()[0]
        if admin_count <= 1:
            conn.close()
            flash("The last admin account cannot be changed to a user.", "error")
            return redirect(url_for("admin_users"))
    if requested_role != account["role"]:
        conn.execute(
            "UPDATE users SET role=?, session_version=session_version+1 WHERE id=?",
            (requested_role, user_id),
        )
    conn.commit()
    conn.close()
    log_activity(
        "role_change",
        f"Changed {account['username']} role from {account['role']} to {requested_role}",
    )
    flash(f"Role for {account['username']} updated to {requested_role}.", "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/delete_user/<int:user_id>", methods=["POST"])
@admin_required
def delete_user(user_id):
    """Delete a user and that user's reports, preserving audit history."""
    if user_id == session.get("user_id"):
        flash("You cannot delete the account you are currently using.", "error")
        return redirect(url_for("admin_users"))

    conn = get_db()
    try:
        account = conn.execute(
            "SELECT id, username, role FROM users WHERE id=?", (user_id,)
        ).fetchone()
        if not account:
            flash("User account was not found.", "error")
            return redirect(url_for("admin_users"))
        if account["role"] == "admin":
            admin_count = conn.execute(
                "SELECT COUNT(*) FROM users WHERE role='admin'"
            ).fetchone()[0]
            if admin_count <= 1:
                flash("The last administrator account cannot be deleted.", "error")
                return redirect(url_for("admin_users"))

        # User-owned reports are removed; activity logs are retained as audit history
        # and their user_id becomes NULL through the existing foreign-key action.
        conn.execute("DELETE FROM reports WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM users WHERE id=?", (user_id,))
        conn.commit()
        log_activity(
            "user_delete", f"Deleted user account {account['username']} (id {user_id})"
        )
        flash(f"User {account['username']} and their reports were deleted.", "success")
    except sqlite3.Error:
        conn.rollback()
        app.logger.exception("Failed to delete user account")
        flash("Unable to delete user. No changes were saved.", "error")
    finally:
        conn.close()
    return redirect(url_for("admin_users"))


# =========================================================
# ADD BUS
# =========================================================


@app.route("/admin/add_bus", methods=["GET", "POST"])
@admin_required
def add_bus():

    if request.method == "GET":
        return admin_dashboard()
    bus_number = request.form.get("bus_number", "").strip()

    bus_type = request.form.get("bus_type", "Pallevelugu").strip()

    start_location = request.form.get("start_location", "").strip()

    destination = request.form.get("destination", "").strip()

    stops_json = request.form.get("stops", "[]")

    try:
        stops = json.loads(stops_json)
    except (json.JSONDecodeError, TypeError):
        stops = None

    # -----------------------------------------------------
    # VALIDATION
    # -----------------------------------------------------

    if not bus_number or not re.fullmatch(r"[A-Za-z0-9-]{2,20}", bus_number):
        flash("Enter a valid bus number (2–20 letters, numbers or hyphens).", "error")
        return redirect(url_for("add_bus"))
    if (
        not start_location
        or not destination
        or start_location.casefold() == destination.casefold()
    ):
        flash("Start location and destination must be valid and different.", "error")
        return redirect(url_for("add_bus"))
    if not isinstance(stops, list) or not stops:
        flash(
            "Add at least one complete bus stop with a name and coordinates.", "error"
        )
        return redirect(url_for("add_bus"))
    for stop in stops:
        if not isinstance(stop, dict):
            flash("One or more stop entries are invalid.", "error")
            return redirect(url_for("add_bus"))
        lat, lng = stop.get("latitude"), stop.get("longitude")
        if not valid_stop_name(stop.get("name")) or not valid_coordinate_pair(lat, lng):
            flash(
                "Every added stop must have a valid name, latitude (-90 to 90), and longitude (-180 to 180).",
                "error",
            )
            return redirect(url_for("add_bus"))

    conn = get_db()

    try:
        if conn.execute(
            "SELECT 1 FROM buses WHERE bus_number = ? COLLATE NOCASE", (bus_number,)
        ).fetchone():
            flash("A bus with this number already exists (case-insensitive).", "error")
            return redirect(url_for("add_bus"))

        cursor = conn.cursor()

        # -------------------------------------------------
        # ADD BUS
        # -------------------------------------------------

        cursor.execute(
            """
            INSERT INTO buses
            (
                bus_number,
                start_location,
                destination,
                bus_type,
                status
            )
            VALUES (?, ?, ?, ?, ?)
        """,
            (bus_number, start_location, destination, bus_type, "Running"),
        )

        bus_id = cursor.lastrowid

        # -------------------------------------------------
        # ADD STOPS
        # -------------------------------------------------

        for index, stop in enumerate(stops, start=1):

            stop_name = str(stop.get("name", "")).strip()

            latitude = stop.get("latitude")

            longitude = stop.get("longitude")

            cursor.execute(
                """
                INSERT INTO stops
                (
                    bus_id,
                    stop_name,
                    latitude,
                    longitude,
                    stop_order
                )
                VALUES (?, ?, ?, ?, ?)
            """,
                (bus_id, stop_name, float(latitude), float(longitude), index),
            )

        # -------------------------------------------------
        # INITIAL CROWD
        # -------------------------------------------------

        cursor.execute(
            """
            INSERT INTO crowd
            (
                bus_id,
                passenger_count,
                crowd_level
            )
            VALUES (?, ?, ?)
        """,
            (bus_id, 20, "Medium"),
        )

        cursor.execute(
            """
            INSERT INTO notifications (title, message)
            VALUES (?, ?)
        """,
            ("New Bus Added", f"Bus {bus_number} was added to the system."),
        )

        conn.commit()

    except sqlite3.IntegrityError:
        conn.rollback()
        flash(
            "A bus with this number already exists (case-insensitive) or database constraints were violated.",
            "error",
        )
    except (ValueError, TypeError):
        conn.rollback()
        flash(
            "Invalid stop coordinates. Use latitude -90 to 90 and longitude -180 to 180.",
            "error",
        )
    except Exception:
        conn.rollback()
        app.logger.exception("Failed to add bus")
        flash("Unable to add bus. Please verify the details and try again.", "error")
    else:
        flash(f"Bus {bus_number} added successfully.", "success")
        log_activity("bus_add", f"Added bus {bus_number}")
    finally:

        conn.close()

    return redirect(url_for("admin_dashboard"))


# =========================================================
# EDIT BUS
# =========================================================


@app.route("/admin/edit_bus/<int:bus_id>", methods=["GET", "POST"])
@admin_required
def edit_bus(bus_id):

    conn = get_db()

    bus = conn.execute(
        """
        SELECT *
        FROM buses
        WHERE id = ?
    """,
        (bus_id,),
    ).fetchone()

    if not bus:
        conn.close()
        return "Bus not found", 404

    # -----------------------------------------------------
    # POST UPDATE
    # -----------------------------------------------------

    if request.method == "POST":

        bus_number = request.form.get("bus_number", "").strip()

        bus_type = request.form.get("bus_type", "Pallevelugu").strip()

        start_location = request.form.get("start_location", "").strip()

        destination = request.form.get("destination", "").strip()

        stops_json = request.form.get("stops", "[]")

        try:
            stops = json.loads(stops_json)
        except (json.JSONDecodeError, TypeError):
            stops = None

        if not bus_number or not re.fullmatch(r"[A-Za-z0-9-]{2,20}", bus_number):
            conn.close()
            flash(
                "Enter a valid bus number (2–20 letters, numbers or hyphens).", "error"
            )
            return redirect(url_for("edit_bus", bus_id=bus_id))
        if (
            not start_location
            or not destination
            or start_location.casefold() == destination.casefold()
        ):
            conn.close()
            flash(
                "Start location and destination must be valid and different.", "error"
            )
            return redirect(url_for("edit_bus", bus_id=bus_id))
        if (
            not isinstance(stops, list)
            or not stops
            or any(not isinstance(item, dict) for item in stops)
        ):
            conn.close()
            flash(
                "Add at least one complete bus stop with a name and coordinates.",
                "error",
            )
            return redirect(url_for("edit_bus", bus_id=bus_id))
        for stop in stops:
            lat, lng = stop.get("latitude"), stop.get("longitude")
            if not valid_stop_name(stop.get("name")) or not valid_coordinate_pair(
                lat, lng
            ):
                conn.close()
                flash(
                    "Every stop must have a valid name, latitude (-90 to 90), and longitude (-180 to 180).",
                    "error",
                )
                return redirect(url_for("edit_bus", bus_id=bus_id))

        try:
            if conn.execute(
                "SELECT 1 FROM buses WHERE bus_number = ? COLLATE NOCASE AND id != ?",
                (bus_number, bus_id),
            ).fetchone():
                flash(
                    "A bus with this number already exists (case-insensitive).", "error"
                )
                return redirect(url_for("edit_bus", bus_id=bus_id))
            cursor = conn.cursor()

            # -------------------------------------------------
            # UPDATE BUS
            # -------------------------------------------------

            cursor.execute(
                """
                UPDATE buses
                SET
                    bus_number = ?,
                    start_location = ?,
                    destination = ?,
                    bus_type = ?
                WHERE id = ?
            """,
                (bus_number, start_location, destination, bus_type, bus_id),
            )

            # -------------------------------------------------
            # REMOVE OLD STOPS
            # -------------------------------------------------

            cursor.execute(
                """
                DELETE FROM stops
                WHERE bus_id = ?
            """,
                (bus_id,),
            )

            # -------------------------------------------------
            # ADD UPDATED STOPS
            # -------------------------------------------------

            for index, stop in enumerate(stops, start=1):

                stop_name = str(stop.get("name", "")).strip()

                latitude = stop.get("latitude")
                longitude = stop.get("longitude")

                cursor.execute(
                    """
                    INSERT INTO stops
                    (
                        bus_id,
                        stop_name,
                        latitude,
                        longitude,
                        stop_order
                    )
                    VALUES (?, ?, ?, ?, ?)
                """,
                    (bus_id, stop_name, float(latitude), float(longitude), index),
                )

            conn.commit()
            flash(f"Bus {bus_number} updated successfully.", "success")
            log_activity("bus_edit", f"Updated bus {bus_number}")
        except sqlite3.IntegrityError:
            conn.rollback()
            flash(
                "Unable to update bus: the bus number may already exist (case-insensitive).",
                "error",
            )
        except (ValueError, TypeError):
            conn.rollback()
            flash(
                "Invalid stop coordinates. Please enter valid latitude and longitude.",
                "error",
            )
        except Exception:
            conn.rollback()
            app.logger.exception("Failed to edit bus")
            flash("Unable to update bus. Please try again.", "error")
        finally:
            conn.close()

        return redirect(url_for("edit_bus", bus_id=bus_id))

    # -----------------------------------------------------
    # EDIT PAGE
    # -----------------------------------------------------

    stops = conn.execute(
        """
        SELECT * FROM stops WHERE bus_id = ? ORDER BY stop_order
    """,
        (bus_id,),
    ).fetchall()
    conn.close()
    # Reuse the shared dashboard context instead of repeating all dashboard queries.
    return admin_dashboard(edit_bus=bus, edit_stops=stops)


# =========================================================
# DELETE STOP
# =========================================================


@app.route("/admin/delete_stop/<int:stop_id>", methods=["POST"])
@admin_required
def delete_stop(stop_id):

    conn = get_db()

    try:
        cursor = conn.execute("DELETE FROM stops WHERE id = ?", (stop_id,))
        conn.commit()
        flash(
            "Stop deleted successfully." if cursor.rowcount else "Stop was not found.",
            "success" if cursor.rowcount else "error",
        )
    except sqlite3.Error:
        conn.rollback()
        app.logger.exception("Failed to delete stop")
        flash("Unable to delete stop.", "error")
    finally:
        conn.close()
    log_activity("stop_delete", f"Deleted stop id {stop_id}")
    return redirect(url_for("admin_stops"))


# =========================================================
# DELETE BUS
# =========================================================


@app.route("/admin/delete_bus/<int:bus_id>", methods=["POST"])
@admin_required
def delete_bus(bus_id):
    conn = get_db()
    try:
        bus = conn.execute(
            "SELECT bus_number FROM buses WHERE id=?", (bus_id,)
        ).fetchone()
        if not bus:
            flash("Bus was not found.", "error")
            return redirect(url_for("admin_buses"))
        # Remove dependent records first because foreign-key protection is enabled.
        conn.execute("DELETE FROM stops WHERE bus_id=?", (bus_id,))
        conn.execute("DELETE FROM crowd WHERE bus_id=?", (bus_id,))
        conn.execute("UPDATE reports SET bus_id=NULL WHERE bus_id=?", (bus_id,))
        conn.execute("DELETE FROM buses WHERE id=?", (bus_id,))
        conn.commit()
        flash(f"Bus {bus['bus_number']} deleted successfully.", "success")
        log_activity("bus_delete", f"Deleted bus {bus['bus_number']}")
    except sqlite3.Error:
        conn.rollback()
        app.logger.exception("Failed to delete bus")
        flash("Unable to delete bus. It may be referenced by other records.", "error")
    finally:
        conn.close()
    return redirect(url_for("admin_buses"))


# =========================================================
# START APPLICATION
# =========================================================


@app.cli.command("create-admin")
def create_admin_command():
    """Interactively create an administrator with a unique, hashed password."""
    import getpass
    import click

    username = click.prompt("Admin username").strip()
    email = click.prompt("Admin email").strip().lower()
    if not valid_username(username):
        raise click.ClickException(
            "Username must be 3–30 characters: letters, numbers, underscore, dot or hyphen."
        )
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise click.ClickException("Enter a valid email address.")
    password = getpass.getpass("Admin password (minimum 12 characters): ")
    confirmation = getpass.getpass("Confirm admin password: ")
    if len(password) < 12:
        raise click.ClickException("Password must be at least 12 characters long.")
    if password != confirmation:
        raise click.ClickException("Passwords do not match.")

    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO users (username, email, password, role) VALUES (?, ?, ?, 'admin')",
            (username, email, generate_password_hash(password)),
        )
        conn.commit()
    except sqlite3.IntegrityError as exc:
        raise click.ClickException(
            "That username or email is already registered."
        ) from exc
    finally:
        conn.close()
    click.echo(f"Administrator account '{username}' created successfully.")


init_db()
if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG", "false").lower() == "true")
