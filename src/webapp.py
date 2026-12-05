# Web app module
# Owns: Flask server exposing live video streaming, student enrollment (camera/photo),
# session-based attendance recognition, roster management, and CSV export.

from __future__ import annotations

import argparse
import getpass
import os
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
import cv2
import numpy as np
from flask import Flask, Response, jsonify, render_template, request, send_file
from dotenv import dotenv_values, set_key

import database
import dss
import enrollment
import export
import main
import recognition

app = Flask(__name__)

# Reject uploads bigger than 16 MB
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
MAX_PHOTO_SIDE = 1600
LOCAL_CAMERA_ID = "local"
LOCAL_CAMERA_NAME = "Local webcam"

# A Take Attendance session records for this long, then the server closes it on its own.
SESSION_DURATION_SECONDS = 10 * 60

# Live sessions only mark a student present after matching them in this many recognition passes,
# each no more than CONFIRM_WINDOW_PASSES passes after the previous match — one stray wrong match
# can't mark anybody. The window counts passes, not seconds, because a pass gets longer the more
# faces are in view: a time limit would stop a full classroom from ever being confirmed.
CONFIRMATIONS_REQUIRED = 2
CONFIRM_WINDOW_PASSES = 3


@dataclass(frozen=True)
class ActiveSession:
    """The attendance session currently being recorded, with its course roster loaded once up
    front so the live stream never has to re-read students from the database per frame.
    """

    session_id: int
    course_id: int
    course_code: str
    course_name: str
    started_at: str
    ends_at: datetime
    roster: list[tuple[int, str, bytes]]  # one row per student
    encodings: list[tuple[int, str, bytes]]  # one row per reference photo, for matching


class CameraManager:
    """Share frames from the selected camera between the preview and recognizer.

    One reader thread pulls frames off the camera and keeps only the newest. The browser stream
    and the recognizer each take that newest frame, so neither waits for the other, any number of
    browser tabs see the same video, and recognition keeps going even if every tab is closed.

    Without a session the stream is a plain preview (useful for aiming the camera). While a session
    is active, a recognizer thread matches faces against that session's course roster, and marks a
    student present once they have been matched in CONFIRMATIONS_REQUIRED passes (see _recognize_loop).
    """

    def __init__(self):
        self._cap = None
        self._lock = threading.Lock()
        self._camera_id: str | None = None
        self._camera_name: str | None = None
        self._camera_error: str | None = None
        self._reader: threading.Thread | None = None
        self._recognizer: threading.Thread | None = None
        self._latest_frame: np.ndarray | None = None
        self._frame_seq = 0  # increases with every frame read, so consumers can skip repeats
        self._session: ActiveSession | None = None
        self._last_detections: list[tuple[str, tuple[int, int, int, int]]] = []
        self._resolution: tuple[int, int] | None = None

    def start(self, camera_id, open_capture) -> bool:
        # Public start/stop calls are serialized by session_lock.
        with self._lock:
            if self._cap is not None and self._camera_id == camera_id:
                return True
        self.stop()
        cap, name = open_capture()
        frame = None
        try:
            if cap.isOpened():
                ok, image = cap.read()
                if ok and image is not None and image.size:
                    frame = image
        except cv2.error:
            pass
        finally:
            if frame is None:
                cap.release()
        if frame is None:
            return False

        with self._lock:
            height, width = frame.shape[:2]
            self._resolution = (width, height)
            self._cap = cap
            self._camera_id, self._camera_name = camera_id, name
            self._camera_error = None
            self._latest_frame = frame
            self._frame_seq += 1
            self._reader = threading.Thread(target=self._read_loop, args=(cap,), daemon=True)
            self._reader.start()
            return True

    def stop(self) -> None:
        with self._lock:
            self._session = None  # tells the recognizer thread to finish
            self._last_detections = []
            reader, recognizer = self._reader, self._recognizer
            self._reader = self._recognizer = self._cap = None
            self._camera_id = self._camera_name = self._camera_error = None
            self._resolution = None
            self._latest_frame = None

        # The reader releases its own capture after its last read, even if the join times out.
        for thread in (reader, recognizer):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=dss.READ_TIMEOUT_MS / 1000 + 1 if thread is reader else 5)

    def is_running(self) -> bool:
        with self._lock:
            return self._cap is not None

    def status(self) -> dict:
        with self._lock:
            resolution = self._resolution
            return {
                "running": self._cap is not None,
                "camera_id": self._camera_id,
                "camera_name": self._camera_name,
                "resolution": f"{resolution[0]}x{resolution[1]}" if resolution else None,
                "error": self._camera_error,
            }

    def begin_session(self, session: ActiveSession) -> None:
        with self._lock:
            self._session = session
            self._last_detections = []
            self._recognizer = threading.Thread(target=self._recognize_loop, args=(session,), daemon=True)
            self._recognizer.start()

    def get_session(self) -> ActiveSession | None:
        with self._lock:
            return self._session

    def capture_single_frame(self, camera_id: str | None = None) -> np.ndarray | None:
        with self._lock:
            if self._latest_frame is not None and (camera_id is None or camera_id == self._camera_id):
                return self._latest_frame.copy()
        return None

    def get_jpeg_frame(self, after_seq: int) -> tuple[int, bytes | None]:
        """Return (seq, jpeg) for the newest frame with the current boxes drawn on it, or
        (after_seq, None) if no frame newer than `after_seq` has arrived yet.
        """
        with self._lock:
            if self._latest_frame is None or self._frame_seq == after_seq:
                return after_seq, None
            seq = self._frame_seq
            display_frame = self._latest_frame.copy()
            detections = list(self._last_detections) if self._session is not None else []

        main.draw_detections(display_frame, detections)
        ok, jpeg = cv2.imencode(".jpg", display_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
        return seq, (jpeg.tobytes() if ok else None)

    def _read_loop(self, cap) -> None:
        try:
            while True:
                with self._lock:
                    if self._cap is not cap:
                        return
                ok, frame = cap.read()
                if not ok or frame is None or not frame.size:
                    return
                with self._lock:
                    if self._cap is not cap:
                        return
                    self._latest_frame = frame
                    self._frame_seq += 1
        except cv2.error:
            pass
        finally:
            cap.release()
            with self._lock:
                if self._cap is cap:
                    self._cap = self._latest_frame = None
                    self._resolution = None
                    self._last_detections = []
                    self._camera_error = "The camera stopped sending video."

    def _recognize_loop(self, session: ActiveSession) -> None:
        """Recognize faces on the newest frame, over and over, until this session ends.

        A single pass can occasionally put the wrong name on a face (bad angle, motion blur), so
        nobody is marked present from one pass alone: the same student must be matched again within
        CONFIRM_WINDOW_PASSES passes. Until then their box is labelled "Name?". The saved confidence
        is the best (lowest) distance seen for them.
        """
        matched_count: dict[int, int] = {}
        last_matched_pass: dict[int, int] = {}
        best_distance: dict[int, float] = {}
        confirmed: set[int] = set()
        done_seq = -1
        pass_number = 0
        detector = recognition.LiveFaceDetector()

        while True:
            with self._lock:
                if self._session is not session:
                    return
                frame, seq = self._latest_frame, self._frame_seq
            if frame is None or seq == done_seq:
                time.sleep(0.05)
                continue
            done_seq = seq

            detections = main.recognize_frame(frame, session.encodings, pool=get_encoder_pool(), detector=detector)
            pass_number += 1
            labelled = []
            for d in detections:
                if d.student_id is None:
                    labelled.append((d.label, d.location))
                    continue
                sid = d.student_id
                best_distance[sid] = min(d.distance, best_distance.get(sid, d.distance))
                # Count each student at most once per pass: two faces given the same name in one
                # frame must not confirm them on their own.
                if last_matched_pass.get(sid) != pass_number:
                    recent = pass_number - last_matched_pass.get(sid, -10**9) <= CONFIRM_WINDOW_PASSES
                    matched_count[sid] = matched_count.get(sid, 0) + 1 if recent else 1
                    last_matched_pass[sid] = pass_number

                if sid not in confirmed and matched_count[sid] >= CONFIRMATIONS_REQUIRED:
                    database.log_session_attendance(session.session_id, sid, best_distance[sid])
                    confirmed.add(sid)
                labelled.append((d.label if sid in confirmed else f"{d.label}?", d.location))

            with self._lock:
                if self._session is session:
                    self._last_detections = labelled


camera_manager = CameraManager()

# Worker processes that encode faces in parallel (see recognition.create_encoder_pool). Started
# with the server so their models are loaded before the first session; created on first use
# otherwise (e.g. in tests).
_encoder_pool = None
_encoder_pool_lock = threading.Lock()


def get_encoder_pool():
    global _encoder_pool
    with _encoder_pool_lock:
        if _encoder_pool is None:
            _encoder_pool = recognition.create_encoder_pool()
        return _encoder_pool

# Held while a session is being started or stopped, so two clicks can't open two sessions at once.
session_lock = threading.Lock()
# Fires _end_session() when the running session's time is up; cancelled if the teacher ends early.
_session_timer: threading.Timer | None = None


def _end_session(expected_session_id: int | None = None) -> ActiveSession | None:
    """Close the running session and turn the camera off. Returns the session that was ended, or
    None if nothing was running.

    The auto-stop timer passes `expected_session_id`, so a timer left over from an earlier session
    can never end a newer one.
    """
    global _session_timer
    with session_lock:
        session = camera_manager.get_session()
        if session is None or (expected_session_id is not None and session.session_id != expected_session_id):
            return None
        if _session_timer is not None:
            _session_timer.cancel()
            _session_timer = None
        database.close_session(session.session_id)
        camera_manager.stop()
        return session


def _find_course(course_id: int) -> tuple[int, str, str] | None:
    return next((c for c in database.get_all_courses() if c[0] == course_id), None)


def _no_session_error():
    return jsonify({"error": "No attendance session is running. Choose a course and click Take Attendance first."}), 409


def _open_local_camera():
    cap = recognition.open_webcam()
    if cap.isOpened():
        # Request MJPG and a larger frame on USB webcams. Network streams set their own format.
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, main.CAPTURE_WIDTH)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, main.CAPTURE_HEIGHT)
    return cap, LOCAL_CAMERA_NAME


def _start_camera(camera_id):
    if not isinstance(camera_id, str):
        return jsonify({"error": "Choose a camera from the list."}), 400
    client = app.config.get("DSS_CLIENT")
    if camera_id == LOCAL_CAMERA_ID:
        open_capture = _open_local_camera
    elif camera_id.startswith("dss:") and client is not None:
        def open_capture():
            return client.open_camera(camera_id.removeprefix("dss:"))
    else:
        return jsonify({"error": "Choose an available camera from the list."}), 400

    try:
        if camera_manager.start(camera_id, open_capture):
            return None
    except dss.DSSChannelUnavailable as error:
        return jsonify({"error": str(error)}), 404
    except dss.DSSError as error:
        return jsonify({"error": str(error)}), 503
    except cv2.error:
        pass
    return jsonify({"error": "Could not read video from the selected camera. Check its connection and try again."}), 503


def _read_uploaded_photo():
    """Decode an uploaded image file into a BGR numpy array, resized if needed."""
    file = request.files.get("photo")
    if file is None:
        return None

    data = np.frombuffer(file.read(), dtype=np.uint8)
    image = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if image is None:
        return None

    height, width = image.shape[:2]
    longest_side = max(height, width)
    if longest_side > MAX_PHOTO_SIDE:
        scale = MAX_PHOTO_SIDE / longest_side
        image = cv2.resize(image, (0, 0), fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    return image


@app.route("/")
def dashboard():
    return render_template("dashboard.html", dss_enabled=app.config.get("DSS_CLIENT") is not None)


# ------------------------------------------------------------------ Live Stream
def _gen_frames():
    """Yield MJPEG video frames for the in-browser live stream."""
    last_seq = -1
    while True:
        if not camera_manager.is_running():
            placeholder = np.zeros((360, 640, 3), dtype=np.uint8)
            cv2.putText(
                placeholder,
                "Camera inactive",
                (50, 185),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.7,
                (180, 180, 180),
                2,
            )
            _, jpeg = cv2.imencode(".jpg", placeholder)
            yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpeg.tobytes() + b"\r\n")
            time.sleep(0.3)
            continue

        last_seq, frame_bytes = camera_manager.get_jpeg_frame(last_seq)
        if frame_bytes is None:
            time.sleep(0.01)  # no new frame from the camera yet
            continue

        yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + frame_bytes + b"\r\n")


@app.route("/video_feed")
def video_feed():
    return Response(
        _gen_frames(), mimetype="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-store"},
    )


@app.route("/api/cameras")
def api_cameras():
    cameras = [{"id": LOCAL_CAMERA_ID, "name": LOCAL_CAMERA_NAME}]
    client = app.config.get("DSS_CLIENT")
    if client is not None:
        try:
            cameras.extend(
                {"id": f"dss:{channel_id}", "name": name}
                for channel_id, name in client.list_channels().items()
            )
        except dss.DSSError as error:
            return jsonify({"error": str(error)}), 503
    return jsonify(cameras)


@app.route("/api/camera/start", methods=["POST"])
def api_camera_start():
    """Start a preview stream (no recognition) so the teacher can check the camera angle."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Choose a camera from the list."}), 400
    with session_lock:
        if camera_manager.get_session() is not None:
            return jsonify({"error": "End the attendance session before changing cameras."}), 409
        error = _start_camera(data.get("camera_id", LOCAL_CAMERA_ID))
        if error is not None:
            return error
        return jsonify(camera_manager.status())


@app.route("/api/camera/stop", methods=["POST"])
def api_camera_stop():
    with session_lock:
        if camera_manager.get_session() is not None:
            return jsonify({"error": "An attendance session is running. Click End Session instead."}), 409
        camera_manager.stop()
        return jsonify(camera_manager.status())


@app.route("/api/camera/status")
def api_camera_status():
    return jsonify(camera_manager.status())


# ------------------------------------------------------------------ Courses
@app.route("/api/courses")
def api_courses():
    return jsonify([
        {
            "course_id": course_id,
            "code": code,
            "name": name,
            "student_count": len(database.get_course_students(course_id)),
        }
        for course_id, code, name in database.get_all_courses()
    ])


@app.route("/api/courses", methods=["POST"])
def api_create_course():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip()
    name = (data.get("name") or "").strip()
    if not code or not name:
        return jsonify({"error": "Please enter both a course code and a course name."}), 400
    try:
        course_id = database.create_course(code, name)
    except sqlite3.IntegrityError:
        return jsonify({"error": f"A course with code '{code}' already exists."}), 409
    return jsonify({"course_id": course_id, "code": code, "name": name})


@app.route("/api/courses/<int:course_id>/students")
def api_course_students(course_id: int):
    if _find_course(course_id) is None:
        return jsonify({"error": "Course not found."}), 404
    students = database.get_course_students(course_id)
    return jsonify([{"student_id": sid, "name": name} for sid, name, _ in students])


@app.route("/api/courses/<int:course_id>/students/<int:student_id>", methods=["POST"])
def api_add_course_student(course_id: int, student_id: int):
    try:
        added = database.add_student_to_course(course_id, student_id)
    except sqlite3.IntegrityError:
        return jsonify({"error": "Course or student not found."}), 404
    return jsonify({"success": added})


@app.route("/api/courses/<int:course_id>/students/<int:student_id>", methods=["DELETE"])
def api_remove_course_student(course_id: int, student_id: int):
    return jsonify({"success": database.remove_student_from_course(course_id, student_id)})


# ------------------------------------------------------------------ Sessions
@app.route("/api/sessions")
def api_sessions():
    """Session names that appear in the attendance log, for the history filter."""
    return jsonify({"sessions": database.get_all_sessions()})


@app.route("/api/sessions/start", methods=["POST"])
def api_session_start():
    """Take Attendance: open a new session for a course and start recognizing its students.
    The session closes by itself after SESSION_DURATION_SECONDS.
    """
    global _session_timer
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Please choose a course and camera."}), 400
    try:
        course_id = int(data.get("course_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "Please choose a course."}), 400

    with session_lock:
        if camera_manager.get_session() is not None:
            return jsonify({"error": "A session is already running. End it before starting another."}), 409

        course = _find_course(course_id)
        if course is None:
            return jsonify({"error": "Course not found."}), 404
        roster = database.get_course_students(course_id)
        if not roster:
            return jsonify({"error": f"No students are assigned to {course[1]} yet. Add them in the Courses tab."}), 400

        encodings = database.get_course_face_encodings(course_id)
        # Require an actual frame from the selected camera before recording a session.
        error = _start_camera(data.get("camera_id", LOCAL_CAMERA_ID))
        if error is not None:
            return error

        try:
            session_id = database.create_session(course_id)
        except Exception:
            camera_manager.stop()
            raise
        started_at = database.get_session(session_id)[3]
        ends_at = datetime.fromisoformat(started_at) + timedelta(seconds=SESSION_DURATION_SECONDS)
        camera_manager.begin_session(
            ActiveSession(
                session_id, course_id, course[1], course[2], started_at, ends_at, roster,
                encodings,
            )
        )

        # The timer runs on the server, so the session still ends on time if the browser is closed.
        _session_timer = threading.Timer(SESSION_DURATION_SECONDS, _end_session, args=(session_id,))
        _session_timer.daemon = True
        _session_timer.start()

    return _current_session_json()


@app.route("/api/sessions/stop", methods=["POST"])
def api_session_stop():
    """End Session: the teacher stops the running session before its time is up."""
    session = _end_session()
    if session is None:
        return _no_session_error()

    present = database.get_session_attendance(session.session_id)
    return jsonify({"session_id": session.session_id, "present_count": len(present), "roster_size": len(session.roster)})


@app.route("/api/sessions/current")
def api_session_current():
    return _current_session_json()


@app.route("/api/sessions/history")
def api_session_history():
    """All course sessions, newest first, optionally for one course (?course_id=)."""
    course_id = request.args.get("course_id", type=int)
    return jsonify([
        {
            "session_id": sid,
            "course_code": code,
            "course_name": name,
            "started_at": started_at,
            "ended_at": ended_at,
            "status": status,
            "present_count": present,
            "expected_count": expected,
        }
        for sid, code, name, started_at, ended_at, status, present, expected in database.get_sessions(course_id)
    ])


@app.route("/api/sessions/<int:session_id>/results")
def api_session_results(session_id: int):
    """Present / absent list for one session."""
    session = database.get_session(session_id)
    if session is None:
        return jsonify({"error": "Session not found."}), 404
    _, course_id, _, started_at, ended_at, status = session
    course = _find_course(course_id)
    results = database.get_session_results(session_id)
    present_count = sum(1 for r in results if r[2])
    return jsonify({
        "session_id": session_id,
        "course_code": course[1],
        "course_name": course[2],
        "started_at": started_at,
        "ended_at": ended_at,
        "status": status,
        "present_count": present_count,
        "absent_count": len(results) - present_count,
        "students": [
            {"student_id": sid, "name": name, "present": present, "timestamp": ts,
             "confidence": conf, "source": source}
            for sid, name, present, ts, conf, source in results
        ],
    })


@app.route("/api/sessions/<int:session_id>/export.csv")
def api_session_export(session_id: int):
    """Download one session's present / absent list as CSV."""
    session = database.get_session(session_id)
    if session is None:
        return jsonify({"error": "Session not found."}), 404
    course = _find_course(session[1])
    date = session[3][:10]
    path = export.export_session_csv(session_id)
    download_name = f"attendance_{course[1]}_{date}_session{session_id}.csv".replace(" ", "_")
    return send_file(path, as_attachment=True, download_name=download_name)


def _current_session_json():
    session = camera_manager.get_session()
    if session is None:
        return jsonify({"active": False})

    present = database.get_session_attendance(session.session_id)
    return jsonify({
        "active": True,
        "session_id": session.session_id,
        "course_id": session.course_id,
        "course_code": session.course_code,
        "course_name": session.course_name,
        "started_at": session.started_at,
        "ends_at": session.ends_at.isoformat(),
        # Sent as a count rather than only a clock time, so a wrong clock on the teacher's computer
        # doesn't break the countdown.
        "seconds_left": max(0, round((session.ends_at - datetime.now()).total_seconds())),
        "duration_seconds": SESSION_DURATION_SECONDS,
        "roster_size": len(session.roster),
        "camera": camera_manager.status(),
        "present": [{"student_id": sid, "name": name, "timestamp": ts} for sid, name, ts, _ in present],
    })


# ------------------------------------------------------------------ Students
@app.route("/api/students")
def api_students():
    students = database.get_all_students()
    return jsonify([{"student_id": sid, "name": name} for sid, name, _ in students])


@app.route("/api/students/<int:student_id>", methods=["DELETE"])
def api_delete_student(student_id: int):
    deleted = database.delete_student(student_id)
    return jsonify({"success": deleted})


# ------------------------------------------------------------------ Enrollment
@app.route("/api/enroll", methods=["POST"])
def api_enroll():
    """Enroll student from webcam snapshot."""
    data = request.get_json(silent=True) or {}
    name = data.get("name", "").strip()
    if not name:
        return jsonify({"student_id": None, "error": "Please provide a student name."}), 400

    frame = camera_manager.capture_single_frame(LOCAL_CAMERA_ID)
    if frame is None:
        frame = recognition.capture_frame_from_webcam()
    if frame is None:
        return jsonify({"student_id": None, "error": "Could not access the webcam."}), 503

    result = enrollment.enroll_from_frame(name, frame)
    return jsonify(result._asdict())


@app.route("/api/enroll/photo", methods=["POST"])
def api_enroll_photo():
    """Enroll a student from an uploaded photo."""
    name = request.form.get("name", "").strip()
    if not name:
        return jsonify({"student_id": None, "error": "Please provide a student name."}), 400

    image = _read_uploaded_photo()
    if image is None:
        return jsonify({"student_id": None, "error": "Please choose a valid image file (JPG or PNG)."}), 400

    result = enrollment.enroll_from_frame(name, image, cnn_fallback=True)
    return jsonify(result._asdict())


# ------------------------------------------------------------------ Attendance
@app.route("/api/attendance/capture", methods=["POST"])
def api_attendance_capture():
    """Take a single snapshot, detect & recognize faces, and log attendance for the running session."""
    session = camera_manager.get_session()
    if session is None:
        return _no_session_error()

    frame = camera_manager.capture_single_frame()
    if frame is None:
        return jsonify({"error": "The session camera has no live frame."}), 503

    detections = main.process_frame(
        frame, session.encodings, session_id=session.session_id, pool=get_encoder_pool(),
        detector=recognition.LiveFaceDetector(),
    )
    return jsonify([{"name": name, "box": list(box), "session": session.course_code} for name, box in detections])


@app.route("/api/attendance/photo", methods=["POST"])
def api_attendance_photo():
    """Take attendance for the running session from an uploaded classroom/group photo."""
    session = camera_manager.get_session()
    if session is None:
        return _no_session_error()

    image = _read_uploaded_photo()
    if image is None:
        return jsonify({"error": "Please choose a valid image file (JPG or PNG)."}), 400

    detections = main.process_frame(
        image, session.encodings, cnn_fallback=True, session_id=session.session_id, pool=get_encoder_pool()
    )
    return jsonify([{"name": name, "box": list(box), "session": session.course_code} for name, box in detections])


@app.route("/api/attendance")
def api_attendance():
    """Attendance log as JSON, optionally filtered by session."""
    session = request.args.get("session")
    if session == "ALL" or not session:
        session = None
    rows = database.get_attendance_log(session_name=session)
    return jsonify([{"student": r[0], "timestamp": r[1], "session": r[2]} for r in rows])


@app.route("/api/attendance/export.csv")
def api_attendance_export():
    """Download attendance log as CSV, optionally filtered by session."""
    session = request.args.get("session")
    if session == "ALL" or not session:
        session = None
    path = export.export_attendance_csv(session_name=session)
    return send_file(path, as_attachment=True, download_name=f"attendance_{session or 'all'}.csv")


def _configure_dss(settings, dotenv_path: Path, interactive: bool) -> dss.DSSClient:
    client = dss.DSSClient.from_settings(settings, settings.get("DSS_PASSWORD") or "")
    if interactive:
        try:
            client.check_https()
        except dss.DSSCertificateError:
            if client.ca_bundle or client.cert_sha256:
                raise
            fingerprint = client.presented_certificate_sha256()
            print(f"DSS presented this SHA-256 certificate fingerprint:\n{fingerprint.upper()}")
            print("Compare it with the fingerprint from your teacher or IT before accepting it.")
            choice = input("Type r to use for this run, s to save in .env, or Enter to cancel: ").strip().lower()
            if choice not in {"r", "s"}:
                raise dss.DSSError("DSS certificate confirmation canceled.")
            client = replace(client, cert_sha256=fingerprint)
            client.check_https()
            if choice == "s":
                try:
                    set_key(dotenv_path, "DSS_CERT_SHA256", fingerprint, quote_mode="never")
                except OSError:
                    print("Could not save the certificate fingerprint. It will be used for this run.")
                else:
                    print("Certificate fingerprint saved in .env.")

    if not client.password and not interactive:
        raise dss.DSSError("Start DSS in a terminal or set DSS_PASSWORD in the server environment.")
    password = client.password or getpass.getpass("DSS password: ")
    if not password:
        raise dss.DSSError("A DSS password is required to enable network cameras.")
    return replace(client, password=password)


def run() -> None:
    parser = argparse.ArgumentParser(description="Run the local attendance dashboard.")
    parser.add_argument("--dss", action="store_true", help="enable DSS cameras and prompt for the password if needed")
    parser.add_argument("--port", type=int, default=5000, help="local dashboard port")
    args = parser.parse_args()
    dotenv_path = Path(__file__).resolve().parent.parent / ".env"
    settings = dotenv_values(dotenv_path, interpolate=False)
    settings.update({key: value for key, value in os.environ.items() if key.startswith("DSS_")})
    password = settings.get("DSS_PASSWORD")
    if args.dss or password:
        try:
            app.config["DSS_CLIENT"] = _configure_dss(settings, dotenv_path, sys.stdin.isatty())
        except (dss.DSSError, EOFError) as error:
            raise SystemExit(str(error) or "The DSS password could not be read.") from None

    database.init_db()
    # The camera stops with the server, so any session still marked open is a leftover.
    database.close_all_open_sessions()
    # Start the face-encoding workers now, so the first session doesn't wait for them to load.
    recognition.warm_up_encoder_pool(get_encoder_pool(), recognition.default_encoder_workers())
    app.run(host="127.0.0.1", port=args.port, debug=False, load_dotenv=False)


if __name__ == "__main__":
    run()
