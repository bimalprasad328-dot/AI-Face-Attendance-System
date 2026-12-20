# AI Face Attendance System Backend Processor (SQLite + Auth edition)
import json
import os
import re
import shutil
import sys
import time
import threading
import subprocess
from datetime import datetime

import cv2
import numpy as np
import pandas as pd
from dotenv import load_dotenv
from flask import Flask, request, jsonify, session, send_from_directory
from flask_cors import CORS
import face_recognition
from groq import Groq
from werkzeug.security import generate_password_hash

from auth import auth_bp, login_required, role_required, get_db, DB_PATH, ALLOWED_ROLES, ensure_auth_schema

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
DATASET_DIR = os.path.join(BASE_DIR, "dataset")
CAPTURE_LOG_PATH = os.path.join(BASE_DIR, "capture_log.txt")
ENCODINGS_CACHE_PATH = os.path.join(DATASET_DIR, ".encodings_cache.json")

# Load .env FIRST so every os.environ lookup below can see it
load_dotenv(os.path.join(BASE_DIR, ".env"))

app = Flask(__name__)

# Secret key comes from .env (SECRET_KEY=...). No hardcoded fallback.
app.secret_key = os.environ.get("SECRET_KEY")
if not app.secret_key:
    raise ValueError("SECRET_KEY not found. Add SECRET_KEY=your_key to your .env file")

# supports_credentials=True is required so the session cookie survives
# cross-origin requests from the frontend (credentials: 'include')
CORS(app, supports_credentials=True)

app.register_blueprint(auth_bp)

# Initialize Groq Client
GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
if not GROQ_API_KEY:
    raise ValueError("GROQ_API_KEY not found. Add GROQ_API_KEY=your_key to your .env file")
GROQ_MODEL = os.environ.get("GROQ_MODEL", "qwen/qwen3.8-27b")
groq_client = Groq(api_key=GROQ_API_KEY)

if not os.path.exists(DB_PATH):
    raise RuntimeError(
        f"{DB_PATH} not found. Run migrate_to_sqlite.py first to create the database."
    )

ensure_auth_schema()

faces_lock = threading.Lock()
known_face_encodings = []
known_face_reg_nos = []
known_face_names = []
# Maps student key (reg_no or name) -> number of encoded face samples
student_sample_counts = {}

capture_lock = threading.Lock()
capture_state = {
    "running": False,
    "reg_no": None,
    "name": None,
    "mode": None,
    "last_status": "idle",
    "last_message": "",
    "updated_at": None,
}

ai_cache_lock = threading.Lock()
ai_insight_cache = {}
AI_CACHE_TTL_SECONDS = 60


def sanitize_folder_name(value):
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", (value or "").strip()).strip("._")
    return cleaned or "student"


def _load_encoding_cache():
    if not os.path.exists(ENCODINGS_CACHE_PATH):
        return {}
    try:
        with open(ENCODINGS_CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_encoding_cache(cache):
    try:
        os.makedirs(DATASET_DIR, exist_ok=True)
        tmp_path = ENCODINGS_CACHE_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(cache, f)
        os.replace(tmp_path, ENCODINGS_CACHE_PATH)
    except Exception:
        pass


def _encode_student_folder(folder_path, cache):
    encodings = []
    dirty = False
    if not os.path.isdir(folder_path):
        return encodings, dirty

    for img_name in sorted(os.listdir(folder_path)):
        if not img_name.lower().endswith((".jpg", ".jpeg", ".png")):
            continue
        full_path = os.path.join(folder_path, img_name)
        rel_key = os.path.relpath(full_path, DATASET_DIR).replace("\\", "/")
        try:
            stat = os.stat(full_path)
            cached = cache.get(rel_key)
            if (
                isinstance(cached, dict)
                and cached.get("mtime_ns") == stat.st_mtime_ns
                and cached.get("size") == stat.st_size
            ):
                vec = cached.get("encoding")
                if vec is not None:
                    encodings.append(np.array(vec, dtype=np.float64))
                continue

            image = face_recognition.load_image_file(full_path)
            found = face_recognition.face_encodings(image)
            vec = found[0].tolist() if found else None
            cache[rel_key] = {
                "mtime_ns": stat.st_mtime_ns,
                "size": stat.st_size,
                "encoding": vec,
            }
            dirty = True
            if found:
                encodings.append(found[0])
        except Exception:
            continue

    return encodings, dirty


def _fetch_student_lookup():
    conn = get_db()
    rows = conn.execute("SELECT reg_no, name FROM students").fetchall()
    conn.close()
    by_reg = {}
    by_name = {}
    for row in rows:
        reg_no = row["reg_no"]
        name = row["name"]
        by_reg[reg_no] = (reg_no, name)
        by_reg[sanitize_folder_name(reg_no)] = (reg_no, name)
        # Keep first seen if names collide; new captures always use reg_no folder
        by_name.setdefault(name, (reg_no, name))
        by_name.setdefault(sanitize_folder_name(name), (reg_no, name))
    return by_reg, by_name


def load_known_faces():
    encodings, reg_nos, names = [], [], []
    counts = {}
    if not os.path.exists(DATASET_DIR):
        return encodings, reg_nos, names, counts

    by_reg, by_name = _fetch_student_lookup()
    cache = _load_encoding_cache()
    cache_dirty = False

    # Prune deleted dataset files from cache
    valid_prefixes = set()

    for folder_name in sorted(os.listdir(DATASET_DIR)):
        student_folder = os.path.join(DATASET_DIR, folder_name)
        if not os.path.isdir(student_folder):
            continue
        valid_prefixes.add(folder_name + "/")

        if folder_name in by_reg:
            reg_no, display_name = by_reg[folder_name]
        elif folder_name in by_name:
            reg_no, display_name = by_name[folder_name]
        else:
            reg_no, display_name = None, folder_name

        folder_encodings, dirty = _encode_student_folder(student_folder, cache)
        cache_dirty = cache_dirty or dirty
        key = reg_no or display_name
        counts[key] = counts.get(key, 0) + len(folder_encodings)
        for enc in folder_encodings:
            encodings.append(enc)
            reg_nos.append(reg_no)
            names.append(display_name)

    stale_keys = [k for k in cache if not any(k.startswith(p) for p in valid_prefixes)]
    if stale_keys:
        for k in stale_keys:
            cache.pop(k, None)
        cache_dirty = True

    if cache_dirty:
        _save_encoding_cache(cache)

    return encodings, reg_nos, names, counts


def reload_student_faces(reg_no, name):
    """Incrementally reload encodings for a single student after enroll/recapture."""
    global known_face_encodings, known_face_reg_nos, known_face_names, student_sample_counts

    candidate_folders = []
    for candidate in (sanitize_folder_name(reg_no), reg_no, sanitize_folder_name(name), name):
        if candidate and candidate not in candidate_folders:
            candidate_folders.append(candidate)

    cache = _load_encoding_cache()
    cache_dirty = False
    new_encodings = []

    for folder in candidate_folders:
        # Remove old cache entries under this folder before re-encoding if folder was refreshed
        folder_path = os.path.join(DATASET_DIR, folder)
        if os.path.isdir(folder_path):
            folder_encodings, dirty = _encode_student_folder(folder_path, cache)
            cache_dirty = cache_dirty or dirty
            new_encodings.extend(folder_encodings)

    if cache_dirty:
        _save_encoding_cache(cache)

    with faces_lock:
        kept_enc, kept_reg, kept_names = [], [], []
        for enc, r_no, s_name in zip(known_face_encodings, known_face_reg_nos, known_face_names):
            same_student = (r_no == reg_no) if r_no is not None else (s_name == name)
            if not same_student:
                kept_enc.append(enc)
                kept_reg.append(r_no)
                kept_names.append(s_name)

        for enc in new_encodings:
            kept_enc.append(enc)
            kept_reg.append(reg_no)
            kept_names.append(name)

        known_face_encodings = kept_enc
        known_face_reg_nos = kept_reg
        known_face_names = kept_names
        student_sample_counts[reg_no or name] = len(new_encodings)

    return len(new_encodings)


def _remove_student_faces(reg_no, name):
    """Remove a deleted student's encodings from memory and disk cache."""
    global known_face_encodings, known_face_reg_nos, known_face_names, student_sample_counts
    with faces_lock:
        kept_enc, kept_reg, kept_names = [], [], []
        for enc, r_no, s_name in zip(known_face_encodings, known_face_reg_nos, known_face_names):
            same_student = (r_no == reg_no) if r_no is not None else (s_name == name)
            if not same_student:
                kept_enc.append(enc)
                kept_reg.append(r_no)
                kept_names.append(s_name)
        known_face_encodings = kept_enc
        known_face_reg_nos = kept_reg
        known_face_names = kept_names
        student_sample_counts.pop(reg_no, None)
        student_sample_counts.pop(name, None)

    cache = _load_encoding_cache()
    reg_prefix = sanitize_folder_name(reg_no) + "/"
    removed = [k for k in cache if k.startswith(reg_prefix)]
    if removed:
        for k in removed:
            cache.pop(k, None)
        _save_encoding_cache(cache)


known_face_encodings, known_face_reg_nos, known_face_names, student_sample_counts = load_known_faces()


def _mark_student_attendance(conn, reg_no, name, status, today_str):
    """Idempotently set a student's attendance status for today_str.
    Returns True if a new row was inserted, False if already in that state."""
    opposite = "Absent" if status == "Present" else "Present"

    if reg_no:
        already_same = conn.execute(
            """SELECT 1 FROM attendance
               WHERE (reg_no = ? OR (reg_no IS NULL AND name = ?))
                 AND status = ? AND timestamp LIKE ?""",
            (reg_no, name, status, f"{today_str}%"),
        ).fetchone()
        conn.execute(
            """DELETE FROM attendance
               WHERE (reg_no = ? OR (reg_no IS NULL AND name = ?))
                 AND status = ? AND timestamp LIKE ?""",
            (reg_no, name, opposite, f"{today_str}%"),
        )
    else:
        already_same = conn.execute(
            """SELECT 1 FROM attendance
               WHERE name = ? AND status = ? AND timestamp LIKE ?""",
            (name, status, f"{today_str}%"),
        ).fetchone()
        conn.execute(
            """DELETE FROM attendance
               WHERE name = ? AND status = ? AND timestamp LIKE ?""",
            (name, opposite, f"{today_str}%"),
        )

    if already_same:
        return False

    conn.execute(
        """INSERT INTO attendance (reg_no, name, timestamp, status)
           VALUES (?, ?, ?, ?)""",
        (reg_no, name, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), status),
    )
    return True


def synchronize_absentees():
    """Scans ALL student records against today's logs and inserts Absent rows
    for anyone missing. Runs globally regardless of who's logged in -
    role-based filtering only happens when DATA IS READ, not when it's written."""
    conn = get_db()
    today_str = datetime.now().strftime("%Y-%m-%d")

    students = conn.execute("SELECT name, reg_no FROM students").fetchall()
    if not students:
        conn.close()
        return

    today_logs = conn.execute(
        "SELECT reg_no, name, status FROM attendance WHERE timestamp LIKE ?",
        (f"{today_str}%",),
    ).fetchall()

    present_keys = {
        (row["reg_no"] or row["name"]) for row in today_logs if row["status"] == "Present"
    }
    absent_keys = {
        (row["reg_no"] or row["name"]) for row in today_logs if row["status"] == "Absent"
    }

    for student in students:
        name = student["name"]
        reg_no = student["reg_no"]
        key = reg_no or name

        if key in present_keys:
            if reg_no:
                conn.execute(
                    """DELETE FROM attendance
                       WHERE (reg_no = ? OR (reg_no IS NULL AND name = ?))
                         AND status = 'Absent' AND timestamp LIKE ?""",
                    (reg_no, name, f"{today_str}%"),
                )
            else:
                conn.execute(
                    """DELETE FROM attendance
                       WHERE name = ? AND status = 'Absent' AND timestamp LIKE ?""",
                    (name, f"{today_str}%"),
                )
        elif key not in absent_keys:
            conn.execute(
                """INSERT INTO attendance (reg_no, name, timestamp, status)
                   VALUES (?, ?, ?, ?)""",
                (reg_no, name, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "Absent"),
            )

    conn.commit()
    conn.close()


def _clear_ai_cache():
    with ai_cache_lock:
        ai_insight_cache.clear()


def _fallback_insight(total_enrolled, present_count, absent_count):
    if total_enrolled == 0:
        return "Waiting for enrollment data indexes to generate automated insights..."
    if present_count == total_enrolled:
        return f"All {total_enrolled} enrolled student(s) are present today with zero absences."
    return (
        f"{present_count} of {total_enrolled} enrolled student(s) marked present today "
        f"({absent_count} absent)."
    )


def generate_ai_insight(s_df, a_df, scope_key):
    """Feeds the active student/attendance tables to Groq with short-TTL caching."""
    if s_df.empty:
        return "Waiting for enrollment data indexes to generate automated insights..."

    today_str = datetime.now().strftime("%Y-%m-%d")
    today_logs = (
        a_df[a_df["Timestamp"].astype(str).str.startswith(today_str)]
        if not a_df.empty
        else a_df
    )
    total_enrolled = int(s_df["RegNo"].nunique()) if "RegNo" in s_df else int(s_df["Name"].nunique())
    present_count = (
        int(today_logs[today_logs["Status"] == "Present"]["Name"].nunique())
        if not today_logs.empty
        else 0
    )
    absent_count = (
        int(today_logs[today_logs["Status"] == "Absent"]["Name"].nunique())
        if not today_logs.empty
        else 0
    )

    cache_key = (scope_key, today_str, total_enrolled, present_count, absent_count)
    now_ts = time.time()
    with ai_cache_lock:
        cached = ai_insight_cache.get(cache_key)
        if cached and (now_ts - cached[0]) < AI_CACHE_TTL_SECONDS:
            return cached[1]

    prompt_context = f"""
    Analyze the following classroom attendance summary:
    Master Student Registry:
    {s_df.to_string(index=False)}

    Today's Recorded Log Statuses ({today_str}):
    {today_logs.to_string(index=False)}

    Task: Write a single, brief sentence summarizing today's attendance metrics or trends (e.g., who is missing, overall attendance rate, or if everyone arrived safely). Keep it concise, natural, and under 25 words.
    """
    try:
        completion = groq_client.chat.completions.create(
            model=GROQ_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": "You are an automated background analytics engine. Output only your one-sentence summary.",
                },
                {"role": "user", "content": prompt_context},
            ],
            max_tokens=120,
            temperature=0.3,
        )
        insight = (completion.choices[0].message.content or "").strip()
        if not insight:
            insight = _fallback_insight(total_enrolled, present_count, absent_count)
    except Exception:
        insight = _fallback_insight(total_enrolled, present_count, absent_count)

    with ai_cache_lock:
        ai_insight_cache[cache_key] = (now_ts, insight)
    return insight


def _scope_query(base_students_sql, base_attendance_sql):
    """Returns (students_sql, students_params, attendance_sql, attendance_params)
    scoped to the logged-in user's role:
      - admin: sees everything
      - teacher: sees only their assigned students/records
      - student: sees only their own student row and attendance records
    """
    role = session.get("role")
    if role == "admin":
        return base_students_sql, (), base_attendance_sql, ()
    if role == "student":
        cid = session.get("college_id") or session.get("username")
        return (
            base_students_sql + " WHERE s.reg_no = ?",
            (cid,),
            base_attendance_sql + " WHERE reg_no = ?",
            (cid,),
        )
    return (
        base_students_sql + " WHERE s.teacher_id = ?",
        (session["user_id"],),
        base_attendance_sql
        + """
            WHERE reg_no IN (SELECT reg_no FROM students WHERE teacher_id = ?)
        """,
        (session["user_id"],),
    )


# ---------- Frontend static serving ----------

@app.route("/", methods=["GET"])
def serve_root():
    return send_from_directory(FRONTEND_DIR, "index.html")


@app.route("/index.html", methods=["GET"])
def serve_index():
    return send_from_directory(FRONTEND_DIR, "index.html")


@app.route("/login.html", methods=["GET"])
def serve_login():
    return send_from_directory(FRONTEND_DIR, "login.html")


@app.route("/<path:filename>", methods=["GET"])
def serve_frontend_asset(filename):
    if filename.startswith("api/") or filename not in ("styles.css", "app.js"):
        return jsonify({"error": "Not found"}), 404
    return send_from_directory(FRONTEND_DIR, filename)


# ---------- API routes ----------

@app.route("/api/stats", methods=["GET"])
@login_required
def get_stats():
    synchronize_absentees()
    conn = get_db()

    s_sql, s_params, a_sql, a_params = _scope_query(
        """SELECT s.*,
                  u.username AS teacher_username,
                  u_stu.id AS student_user_id,
                  u_stu.otp_enabled AS student_otp_enabled,
                  u_stu.email AS student_email
           FROM students s
           LEFT JOIN users u ON s.teacher_id = u.id
           LEFT JOIN users u_stu
             ON LOWER(COALESCE(u_stu.college_id, '')) = LOWER(s.reg_no)
            AND u_stu.role = 'student'""",
        "SELECT * FROM attendance",
    )
    s_df = pd.read_sql_query(s_sql, conn, params=s_params)
    a_df = pd.read_sql_query(a_sql, conn, params=a_params)
    conn.close()

    # Rename to match the frontend's expected field names
    s_df = s_df.rename(
        columns={
            "name": "Name",
            "reg_no": "RegNo",
            "gender": "Gender",
            "age": "Age",
            "class_name": "ClassSection",
            "teacher_id": "TeacherId",
            "teacher_username": "TeacherUsername",
            "student_user_id": "StudentUserId",
            "student_otp_enabled": "StudentOtpEnabled",
            "student_email": "StudentEmail",
        }
    )
    a_df = a_df.rename(
        columns={"name": "Name", "reg_no": "RegNo", "timestamp": "Timestamp", "status": "Status"}
    )

    today_str = datetime.now().strftime("%Y-%m-%d")
    today_logs = (
        a_df[a_df["Timestamp"].astype(str).str.startswith(today_str)]
        if not a_df.empty
        else a_df
    )

    today_status_by_key = {}
    if not today_logs.empty:
        present_df = today_logs[today_logs["Status"] == "Present"]
        absent_df = today_logs[today_logs["Status"] == "Absent"]
        present_count = (
            present_df["RegNo"].fillna(present_df["Name"]).nunique()
            if not present_df.empty
            else 0
        )
        absent_count = (
            absent_df["RegNo"].fillna(absent_df["Name"]).nunique()
            if not absent_df.empty
            else 0
        )
        for _, row in today_logs.iterrows():
            key = row["RegNo"] if pd.notna(row["RegNo"]) and row["RegNo"] else row["Name"]
            today_status_by_key[key] = row["Status"]
    else:
        present_count = 0
        absent_count = 0

    total_enrolled = int(s_df["RegNo"].nunique()) if not s_df.empty else 0
    attendance_rate = round((present_count / total_enrolled) * 100, 1) if total_enrolled > 0 else 0.0

    scope_key = (session.get("role"), session.get("user_id"))
    ai_insight = generate_ai_insight(s_df, a_df, scope_key)

    students_records = s_df.where(pd.notna(s_df), None).to_dict(orient="records")
    with faces_lock:
        for student in students_records:
            key = student.get("RegNo") or student.get("Name")
            student["SampleCount"] = int(student_sample_counts.get(key, 0))
            student["TodayStatus"] = today_status_by_key.get(key, "Absent")
            has_login = student.get("StudentUserId") is not None
            student["HasLogin"] = has_login
            student["OtpEnabled"] = bool(student.get("StudentOtpEnabled")) if has_login else False
            student["StudentUserId"] = int(student["StudentUserId"]) if has_login else None

    with capture_lock:
        capture_snapshot = dict(capture_state)

    return jsonify({
        "total_enrolled": total_enrolled,
        "present_today": int(present_count),
        "absent_today": int(absent_count),
        "attendance_rate": attendance_rate,
        "today_logs": today_logs.where(pd.notna(today_logs), None).to_dict(orient="records"),
        "students_list": students_records,
        "ai_insight": ai_insight,
        "capture_status": capture_snapshot,
    })


@app.route("/api/attendance/records", methods=["GET"])
@login_required
def get_attendance_records():
    date = (request.args.get("date") or datetime.now().strftime("%Y-%m-%d")).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return jsonify({"error": "date must be in YYYY-MM-DD format"}), 400

    conn = get_db()
    role = session.get("role")
    if role == "admin":
        rows = conn.execute(
            """SELECT a.timestamp, a.reg_no, a.name, a.status, s.class_name
               FROM attendance a
               LEFT JOIN students s ON a.reg_no = s.reg_no
               WHERE a.timestamp LIKE ?
               ORDER BY a.timestamp DESC""",
            (f"{date}%",),
        ).fetchall()
    elif role == "student":
        cid = session.get("college_id") or session.get("username")
        rows = conn.execute(
            """SELECT a.timestamp, a.reg_no, a.name, a.status, s.class_name
               FROM attendance a
               LEFT JOIN students s ON a.reg_no = s.reg_no
               WHERE a.timestamp LIKE ? AND a.reg_no = ?
               ORDER BY a.timestamp DESC""",
            (f"{date}%", cid),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT a.timestamp, a.reg_no, a.name, a.status, s.class_name
               FROM attendance a
               JOIN students s ON a.reg_no = s.reg_no
               WHERE a.timestamp LIKE ? AND s.teacher_id = ?
               ORDER BY a.timestamp DESC""",
            (f"{date}%", session["user_id"]),
        ).fetchall()
    conn.close()

    records = [
        {
            "Timestamp": r["timestamp"],
            "RegNo": r["reg_no"],
            "Name": r["name"],
            "Status": r["status"],
            "ClassSection": r["class_name"],
        }
        for r in rows
    ]
    return jsonify({"date": date, "records": records})


@app.route("/api/attendance/mark", methods=["POST"])
@role_required("admin", "teacher")
def mark_attendance_manual():
    data = request.get_json(silent=True) or {}
    reg_no = (data.get("regNo") or "").strip()
    status = (data.get("status") or "").strip().capitalize()

    if not reg_no or status not in ("Present", "Absent"):
        return jsonify({"error": "Valid regNo and status ('Present' or 'Absent') are required."}), 400

    conn = get_db()
    student = conn.execute(
        "SELECT name, reg_no, teacher_id FROM students WHERE reg_no = ?",
        (reg_no,),
    ).fetchone()
    if not student:
        conn.close()
        return jsonify({"error": f"Student {reg_no} not found."}), 404

    if session.get("role") == "teacher" and student["teacher_id"] != session.get("user_id"):
        conn.close()
        return jsonify({"error": "Not authorized to update attendance for this student."}), 403

    today_str = datetime.now().strftime("%Y-%m-%d")
    _mark_student_attendance(conn, student["reg_no"], student["name"], status, today_str)
    conn.commit()
    conn.close()
    _clear_ai_cache()

    return jsonify({
        "status": "Success",
        "regNo": student["reg_no"],
        "name": student["name"],
        "markedStatus": status,
    })


@app.route("/api/attendance/all", methods=["GET"])
@role_required("admin")
def get_all_attendance():
    """Admin-only full history dump. Most downloads should go through
    /api/attendance/download (in auth.py) instead, which is role-filtered."""
    conn = get_db()
    a_df = pd.read_sql_query("SELECT * FROM attendance", conn)
    conn.close()
    a_df = a_df.rename(columns={"name": "Name", "timestamp": "Timestamp", "status": "Status"})
    return jsonify(a_df.to_dict(orient="records"))


@app.route("/api/recognize", methods=["POST"])
@role_required("admin", "teacher")
def recognize_face():
    if "image" not in request.files:
        return jsonify({"error": "No image found"}), 400

    raw_bytes = request.files["image"].read()
    if not raw_bytes:
        return jsonify({"error": "Empty image upload"}), 400

    npimg = np.frombuffer(raw_bytes, np.uint8)
    frame = cv2.imdecode(npimg, cv2.IMREAD_COLOR)
    if frame is None:
        return jsonify({"error": "Invalid image data"}), 400

    frame_height, frame_width = frame.shape[:2]
    rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    face_locations = face_recognition.face_locations(rgb_frame)
    face_encodings = face_recognition.face_encodings(rgb_frame, face_locations)

    with faces_lock:
        encodings_snapshot = list(known_face_encodings)
        reg_nos_snapshot = list(known_face_reg_nos)
        names_snapshot = list(known_face_names)

    conn = get_db()
    today_str = datetime.now().strftime("%Y-%m-%d")
    recognized_names = []
    detections = []

    for location, face_encoding in zip(face_locations, face_encodings):
        top, right, bottom, left = [int(v) for v in location]
        matched_name = None
        matched_reg_no = None
        confidence = None
        newly_marked = False

        if encodings_snapshot:
            face_distances = face_recognition.face_distance(encodings_snapshot, face_encoding)
            if len(face_distances) > 0:
                best_idx = int(np.argmin(face_distances))
                best_dist = float(face_distances[best_idx])
                if best_dist <= 0.45:
                    matched_name = names_snapshot[best_idx]
                    matched_reg_no = reg_nos_snapshot[best_idx]
                    confidence = max(0, min(100, round((1.0 - best_dist) * 100)))

                    if matched_reg_no is None:
                        student_row = conn.execute(
                            "SELECT reg_no FROM students WHERE name = ? LIMIT 1",
                            (matched_name,),
                        ).fetchone()
                        matched_reg_no = student_row["reg_no"] if student_row else None

                    recognized_names.append(matched_name)
                    newly_marked = _mark_student_attendance(
                        conn, matched_reg_no, matched_name, "Present", today_str
                    )
                    if newly_marked:
                        conn.commit()

        detections.append({
            "name": matched_name,
            "reg_no": matched_reg_no,
            "confidence": confidence,
            "newly_marked": newly_marked,
            "box": [top, right, bottom, left],
        })

    conn.close()
    synchronize_absentees()
    return jsonify({
        "status": "processed",
        "frame_width": frame_width,
        "frame_height": frame_height,
        "faces_detected": len(face_encodings),
        "recognized": recognized_names,
        "detections": detections,
    })


def _cleanup_legacy_name_folder(name, reg_no):
    """Remove stale legacy dataset/<name> images if no other student shares that name."""
    name_folder = sanitize_folder_name(name)
    reg_folder = sanitize_folder_name(reg_no)
    if name_folder == reg_folder:
        return
    legacy_dir = os.path.join(DATASET_DIR, name_folder)
    if not os.path.isdir(legacy_dir):
        return

    conn = get_db()
    other_count = conn.execute(
        "SELECT COUNT(*) FROM students WHERE name = ? AND reg_no != ?",
        (name, reg_no),
    ).fetchone()[0]
    conn.close()
    if other_count > 0:
        return

    for fname in os.listdir(legacy_dir):
        if fname.lower().endswith((".jpg", ".jpeg", ".png")):
            try:
                os.remove(os.path.join(legacy_dir, fname))
            except OSError:
                pass
    try:
        if not os.listdir(legacy_dir):
            os.rmdir(legacy_dir)
    except OSError:
        pass


def run_capture_and_reload(name, reg_no, mode):
    try:
        if mode == "recapture":
            _cleanup_legacy_name_folder(name, reg_no)

        cmd = [
            sys.executable,
            os.path.join(BASE_DIR, "data_collection.py"),
            "--name",
            name,
            "--reg-no",
            reg_no,
        ]
        if mode == "recapture":
            cmd.append("--recapture")

        with open(CAPTURE_LOG_PATH, "w", encoding="utf-8") as log_file:
            process = subprocess.Popen(
                cmd,
                cwd=BASE_DIR,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
            return_code = process.wait()

        encoded_count = reload_student_faces(reg_no, name)
        with capture_lock:
            capture_state["running"] = False
            capture_state["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if return_code == 0 and encoded_count > 0:
                capture_state["last_status"] = "completed"
                capture_state["last_message"] = (
                    f"{'Recapture' if mode == 'recapture' else 'Capture'} finished for {name}: "
                    f"{encoded_count} usable face sample(s) loaded."
                )
            elif return_code == 0:
                capture_state["last_status"] = "failed"
                capture_state["last_message"] = (
                    f"Capture finished for {name}, but 0 usable face encodings were detected. Try Recapture."
                )
            else:
                capture_state["last_status"] = "failed"
                capture_state["last_message"] = (
                    f"Camera capture failed for {name}. Check camera availability and capture_log.txt."
                )
        print(capture_state["last_message"])
    except Exception as exc:
        with capture_lock:
            capture_state["running"] = False
            capture_state["last_status"] = "failed"
            capture_state["last_message"] = f"Capture error for {name}: {exc}"
            capture_state["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def start_capture_job(name, reg_no, mode):
    with capture_lock:
        if capture_state["running"]:
            return False, (
                f"Camera capture is already running for {capture_state['name']}. "
                "Finish or close that window first."
            )
        capture_state["running"] = True
        capture_state["reg_no"] = reg_no
        capture_state["name"] = name
        capture_state["mode"] = mode
        capture_state["last_status"] = "running"
        capture_state["last_message"] = f"Capturing face samples for {name}..."
        capture_state["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    thread = threading.Thread(
        target=run_capture_and_reload,
        args=(name, reg_no, mode),
        daemon=True,
    )
    thread.start()
    return True, None


@app.route("/api/capture/status", methods=["GET"])
@login_required
def get_capture_status():
    with capture_lock:
        return jsonify(dict(capture_state))


@app.route("/api/enroll", methods=["POST"])
@role_required("admin", "teacher")
def enroll_student():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    reg_no = (data.get("regNo") or "").strip()
    gender = (data.get("gender") or "").strip()
    class_name = (data.get("classSection") or "").strip()

    try:
        age = int(data.get("age"))
    except (TypeError, ValueError):
        age = 0

    if not name or not reg_no or age <= 0:
        return jsonify({"error": "Valid name, registration number, and age are required."}), 400

    with capture_lock:
        if capture_state["running"]:
            return jsonify({
                "error": (
                    f"Camera capture is already running for {capture_state['name']}. "
                    "Finish or close that window before enrolling another student."
                )
            }), 409

    conn = get_db()
    if session.get("role") == "teacher":
        teacher_id = session["user_id"]
    else:
        raw_teacher_id = data.get("teacherId")
        if raw_teacher_id in (None, "", "none"):
            teacher_id = None
        else:
            try:
                teacher_id = int(raw_teacher_id)
            except (TypeError, ValueError):
                conn.close()
                return jsonify({"error": "Invalid teacher selection."}), 400
            teacher_row = conn.execute(
                "SELECT id FROM users WHERE id = ?", (teacher_id,)
            ).fetchone()
            if not teacher_row:
                conn.close()
                return jsonify({"error": "Selected teacher account not found."}), 404

    existing = conn.execute("SELECT 1 FROM students WHERE reg_no = ?", (reg_no,)).fetchone()
    if existing:
        conn.close()
        return jsonify({"error": f"RegNo {reg_no} already exists."}), 400

    create_login = bool(data.get("createStudentLogin"))
    student_password = data.get("studentPassword") or ""
    student_email = (data.get("studentEmail") or "").strip() or None
    otp_enabled = 1 if data.get("otpEnabled", True) else 0

    if create_login:
        ensure_auth_schema(conn)
        if len(student_password) < 4:
            conn.close()
            return jsonify({"error": "Student portal password must be at least 4 characters."}), 400
        user_clash = conn.execute(
            "SELECT 1 FROM users WHERE username = ? OR LOWER(COALESCE(college_id, '')) = LOWER(?)",
            (reg_no, reg_no),
        ).fetchone()
        if user_clash:
            conn.close()
            return jsonify({"error": f"A login account for College ID '{reg_no}' already exists."}), 400

    conn.execute(
        """INSERT INTO students (name, reg_no, gender, age, class_name, teacher_id)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (name, reg_no, gender, age, class_name, teacher_id),
    )
    if create_login:
        conn.execute(
            """INSERT INTO users (username, password_hash, role, full_name, college_id, email, otp_enabled)
               VALUES (?, ?, 'student', ?, ?, ?, ?)""",
            (reg_no, generate_password_hash(student_password), name, reg_no, student_email, otp_enabled),
        )
    conn.commit()
    conn.close()
    _clear_ai_cache()

    started, err = start_capture_job(name, reg_no, mode="enroll")
    if not started:
        return jsonify({
            "status": "Partial",
            "message": f"{name} was saved, but camera capture could not start: {err} Use Recapture to capture photos.",
        }), 202

    return jsonify({
        "status": "Success",
        "message": f"Enrolled {name} ({reg_no}). Launching camera capture window...",
    })


@app.route("/api/students/<reg_no>/recapture", methods=["POST"])
@role_required("admin", "teacher")
def recapture_student(reg_no):
    reg_no = (reg_no or "").strip()
    if not reg_no:
        return jsonify({"error": "Registration number is required."}), 400

    conn = get_db()
    student = conn.execute(
        "SELECT name, reg_no, teacher_id FROM students WHERE reg_no = ?",
        (reg_no,),
    ).fetchone()
    conn.close()

    if not student:
        return jsonify({"error": f"Student {reg_no} not found."}), 404

    if session.get("role") == "teacher" and student["teacher_id"] != session.get("user_id"):
        return jsonify({"error": "Not authorized to recapture for this student."}), 403

    started, err = start_capture_job(student["name"], student["reg_no"], mode="recapture")
    if not started:
        return jsonify({"error": err}), 409

    return jsonify({
        "status": "Success",
        "message": f"Launching face recapture window for {student['name']} ({student['reg_no']})...",
    })


@app.route("/api/students/<reg_no>", methods=["PATCH"])
@role_required("admin")
def update_student(reg_no):
    reg_no = (reg_no or "").strip()
    data = request.get_json(silent=True) or {}

    conn = get_db()
    student = conn.execute(
        "SELECT * FROM students WHERE reg_no = ?", (reg_no,)
    ).fetchone()
    if not student:
        conn.close()
        return jsonify({"error": f"Student {reg_no} not found."}), 404

    updates = {}
    if "teacherId" in data:
        raw_teacher_id = data.get("teacherId")
        if raw_teacher_id in (None, "", "none"):
            updates["teacher_id"] = None
        else:
            try:
                t_id = int(raw_teacher_id)
            except (TypeError, ValueError):
                conn.close()
                return jsonify({"error": "Invalid teacher ID."}), 400
            if not conn.execute("SELECT 1 FROM users WHERE id = ?", (t_id,)).fetchone():
                conn.close()
                return jsonify({"error": "Teacher account not found."}), 404
            updates["teacher_id"] = t_id

    if "classSection" in data:
        updates["class_name"] = (data.get("classSection") or "").strip()

    if not updates:
        conn.close()
        return jsonify({"error": "No valid fields to update."}), 400

    set_clause = ", ".join(f"{col} = ?" for col in updates)
    conn.execute(
        f"UPDATE students SET {set_clause} WHERE reg_no = ?",
        list(updates.values()) + [reg_no],
    )
    conn.commit()
    conn.close()
    _clear_ai_cache()
    return jsonify({"status": "Success", "message": f"Updated student {reg_no}."})


@app.route("/api/students/<reg_no>", methods=["DELETE"])
@role_required("admin", "teacher")
def delete_student(reg_no):
    reg_no = (reg_no or "").strip()
    if not reg_no:
        return jsonify({"error": "Registration number is required."}), 400

    with capture_lock:
        if capture_state["running"] and capture_state["reg_no"] == reg_no:
            return jsonify({"error": "Cannot delete a student while face capture is running for them."}), 409

    conn = get_db()
    student = conn.execute(
        "SELECT name, reg_no, teacher_id FROM students WHERE reg_no = ?",
        (reg_no,),
    ).fetchone()
    if not student:
        conn.close()
        return jsonify({"error": f"Student {reg_no} not found."}), 404

    if session.get("role") == "teacher" and student["teacher_id"] != session.get("user_id"):
        conn.close()
        return jsonify({"error": "Not authorized to delete this student."}), 403

    name = student["name"]
    student_user = conn.execute(
        "SELECT id FROM users WHERE LOWER(COALESCE(college_id, '')) = LOWER(?) AND role = 'student'",
        (reg_no,),
    ).fetchone()
    if student_user:
        conn.execute("DELETE FROM otp_codes WHERE user_id = ?", (student_user["id"],))
        conn.execute("DELETE FROM users WHERE id = ?", (student_user["id"],))
    conn.execute("DELETE FROM attendance WHERE reg_no = ?", (reg_no,))
    conn.execute("DELETE FROM students WHERE reg_no = ?", (reg_no,))
    conn.commit()
    conn.close()

    reg_dir = os.path.join(DATASET_DIR, sanitize_folder_name(reg_no))
    if os.path.isdir(reg_dir):
        shutil.rmtree(reg_dir, ignore_errors=True)
    _cleanup_legacy_name_folder(name, reg_no)
    _remove_student_faces(reg_no, name)
    _clear_ai_cache()

    return jsonify({"status": "Success", "message": f"Removed student {name} ({reg_no})."})


# ---------- Admin User Management (College Admin / Teacher / Student) ----------

@app.route("/api/users", methods=["GET"])
@role_required("admin")
def list_users():
    conn = get_db()
    ensure_auth_schema(conn)
    rows = conn.execute(
        """SELECT u.id, u.username, u.role, u.full_name, u.college_id, u.email, u.otp_enabled, u.created_at,
                  COUNT(s.id) AS student_count
           FROM users u
           LEFT JOIN students s ON s.teacher_id = u.id
           GROUP BY u.id
           ORDER BY u.id"""
    ).fetchall()
    conn.close()
    return jsonify({
        "users": [
            {
                "id": r["id"],
                "username": r["username"],
                "role": r["role"],
                "full_name": r["full_name"],
                "college_id": r["college_id"],
                "email": r["email"],
                "otp_enabled": bool(r["otp_enabled"]),
                "created_at": r["created_at"],
                "student_count": r["student_count"],
            }
            for r in rows
        ]
    })


@app.route("/api/users", methods=["POST"])
@role_required("admin")
def create_user():
    data = request.get_json(silent=True) or {}
    college_id = (data.get("collegeId") or "").strip()
    username = (data.get("username") or college_id).strip()
    password = data.get("password") or ""
    role = (data.get("role") or "teacher").strip().lower()
    full_name = (data.get("fullName") or "").strip() or username
    email = (data.get("email") or "").strip() or None
    otp_enabled = 1 if data.get("otpEnabled", True) else 0

    if not college_id or not username or len(password) < 4:
        return jsonify({
            "error": "College ID, username, and a password (at least 4 characters) are required."
        }), 400
    if role not in ALLOWED_ROLES:
        return jsonify({"error": "Role must be 'admin', 'teacher', or 'student'."}), 400

    conn = get_db()
    ensure_auth_schema(conn)

    if role == "student":
        enrolled = conn.execute(
            "SELECT name FROM students WHERE reg_no = ?", (college_id,)
        ).fetchone()
        if not enrolled:
            conn.close()
            return jsonify({
                "error": f"Student College ID '{college_id}' is not enrolled. Enroll the student first."
            }), 400
        if not data.get("fullName"):
            full_name = enrolled["name"]

    existing = conn.execute(
        "SELECT 1 FROM users WHERE username = ? OR LOWER(COALESCE(college_id, '')) = LOWER(?)",
        (username, college_id),
    ).fetchone()
    if existing:
        conn.close()
        return jsonify({
            "error": f"Username '{username}' or College ID '{college_id}' already exists."
        }), 400

    cur = conn.execute(
        """INSERT INTO users (username, password_hash, role, full_name, college_id, email, otp_enabled)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (username, generate_password_hash(password), role, full_name, college_id, email, otp_enabled),
    )
    conn.commit()
    new_id = cur.lastrowid
    conn.close()

    return jsonify({
        "status": "Success",
        "user": {
            "id": new_id,
            "username": username,
            "role": role,
            "full_name": full_name,
            "college_id": college_id,
            "email": email,
            "otp_enabled": bool(otp_enabled),
        },
    }), 201


@app.route("/api/users/<int:user_id>", methods=["PATCH"])
@role_required("admin")
def update_user(user_id):
    data = request.get_json(silent=True) or {}
    conn = get_db()
    ensure_auth_schema(conn)
    user = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
    if not user:
        conn.close()
        return jsonify({"error": "User not found."}), 404

    updates = {}
    if "otpEnabled" in data:
        updates["otp_enabled"] = 1 if data.get("otpEnabled") else 0
    if "email" in data:
        updates["email"] = (data.get("email") or "").strip() or None

    if not updates:
        conn.close()
        return jsonify({"error": "No valid fields to update."}), 400

    set_clause = ", ".join(f"{col} = ?" for col in updates)
    conn.execute(f"UPDATE users SET {set_clause} WHERE id = ?", list(updates.values()) + [user_id])
    conn.commit()
    conn.close()
    return jsonify({"status": "Success"})


@app.route("/api/users/<int:user_id>", methods=["DELETE"])
@role_required("admin")
def delete_user(user_id):
    if user_id == session.get("user_id"):
        return jsonify({"error": "You cannot delete your own active account."}), 400

    conn = get_db()
    user = conn.execute("SELECT id, username FROM users WHERE id = ?", (user_id,)).fetchone()
    if not user:
        conn.close()
        return jsonify({"error": "User not found."}), 404

    conn.execute("UPDATE students SET teacher_id = NULL WHERE teacher_id = ?", (user_id,))
    conn.execute("DELETE FROM otp_codes WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    conn.commit()
    conn.close()

    return jsonify({"status": "Success", "message": f"Deleted user '{user['username']}'."})


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
