import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import database
import dss
import main
import webapp


def response(body, status=200, headers=None):
    return SimpleNamespace(json=lambda: body, status_code=status, headers=headers or {})


class TestDSSClient(unittest.TestCase):
    def test_normalizes_explicit_certificate_pin(self):
        settings = {
            "BASE_URL": "https://dss.example.invalid",
            "USERNAME": "test-viewer",
            "DSS_CERT_SHA256": ":".join(["AB"] * 32),
        }
        client = dss.DSSClient.from_settings(settings, "test-password")
        with client._http() as http:
            adapter = http.get_adapter(client.base_url)
            self.assertEqual(adapter.poolmanager.connection_pool_kw["assert_fingerprint"], "ab" * 32)
            self.assertFalse(http.trust_env)
        settings["DSS_CERT_SHA256"] = "invalid"
        with self.assertRaises(dss.DSSError):
            dss.DSSClient.from_settings(settings, "test-password")

    def test_opens_only_a_listed_channel_and_keeps_token_in_capture_url(self):
        client = dss.DSSClient(
            "https://dss.example.invalid", "test-viewer", "test-password",
            media_address="media.example.invalid:9100", address_index=1,
        )
        http = Mock()
        http.post.side_effect = [
            response({"realm": "test", "randomKey": "challenge"}, status=401),
            response({}, headers={"X-Subject-Token": "api-token"}),
            response({"code": 1000, "data": {"devices": [{"units": [{
                "unitType": 1, "channels": [{"channelCode": "room-a", "channelName": "Room A"}],
            }]}]}}),
            response({"code": 1000, "data": {
                "url": "rtsp://first.invalid/live|rtsp://second.invalid/main?profile=1",
                "token": "video-token?&",
            }}),
        ]
        session = Mock()
        session.return_value.__enter__ = Mock(return_value=http)
        session.return_value.__exit__ = Mock(return_value=False)
        with patch.object(dss.requests, "Session", session), patch.object(dss.cv2, "VideoCapture") as capture:
            camera, name = client.open_camera("room-a")

        self.assertEqual(name, "Room A")
        self.assertIs(camera, capture.return_value)
        url, backend, options = capture.call_args.args
        self.assertEqual(url, "rtsp://media.example.invalid:9100/main?profile=1&token=video-token%3F%26")
        self.assertEqual(backend, dss.cv2.CAP_FFMPEG)
        self.assertIn(dss.cv2.CAP_PROP_READ_TIMEOUT_MSEC, options)
        request = http.post.call_args
        self.assertTrue(request.args[0].endswith(dss.START_VIDEO))
        self.assertEqual(request.kwargs["headers"], {"X-Subject-Token": "api-token"})
        self.assertEqual(request.kwargs["json"]["data"]["channelId"], "room-a")
        self.assertTrue(request.kwargs["verify"])

    def test_unknown_channel_never_requests_a_stream(self):
        client = dss.DSSClient("https://dss.example.invalid", "test-viewer", "test-password")
        with (
            patch.object(dss.DSSClient, "_login", return_value="api-token"),
            patch.object(dss.DSSClient, "_channels", return_value={"room-a": "Room A"}),
            patch.object(dss.DSSClient, "_stream_url") as stream,
        ):
            with self.assertRaises(dss.DSSChannelUnavailable):
                client.open_camera("different-room")
        stream.assert_not_called()


class TestDSSStartup(unittest.TestCase):
    settings = {"BASE_URL": "https://dss.example.invalid", "USERNAME": "test-viewer"}

    def test_certificate_prompt_saves_only_after_confirmed_pin_passes(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            path.write_text("EXISTING_SETTING=keep-me\n")
            with (
                patch.object(dss.DSSClient, "check_https", side_effect=[dss.DSSCertificateError(), None]),
                patch.object(dss.DSSClient, "presented_certificate_sha256", return_value="ab" * 32),
                patch("builtins.input", return_value="s"),
                patch("builtins.print"),
                patch.object(webapp.getpass, "getpass", return_value="test-password"),
            ):
                client = webapp._configure_dss(self.settings, path, interactive=True)
            self.assertEqual(client.cert_sha256, "ab" * 32)
            self.assertEqual(client.password, "test-password")
            self.assertEqual(webapp.dotenv_values(path), {
                "EXISTING_SETTING": "keep-me", "DSS_CERT_SHA256": "ab" * 32,
            })

    def test_certificate_rejected_before_requesting_password(self):
        with (
            patch.object(dss.DSSClient, "check_https", side_effect=dss.DSSCertificateError()),
            patch.object(dss.DSSClient, "presented_certificate_sha256", return_value="ab" * 32),
            patch("builtins.input", return_value=""),
            patch("builtins.print"),
            patch.object(webapp.getpass, "getpass") as password_prompt,
        ):
            with self.assertRaises(dss.DSSError):
                webapp._configure_dss(self.settings, Path("unused.env"), interactive=True)
        password_prompt.assert_not_called()


class Camera:
    def __init__(self):
        self.frame = np.zeros((48, 64, 3), dtype=np.uint8)
        self.disconnected = False
        self.released = False

    def isOpened(self):
        return True

    def read(self):
        time.sleep(0.01)
        return (False, None) if self.disconnected else (True, self.frame.copy())

    def release(self):
        self.released = True


class TestDSSAttendance(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(database, "DB_PATH", Path(folder) / "attendance.db"))
        self.manager = webapp.CameraManager()
        self.enterContext(patch.object(webapp, "camera_manager", self.manager))
        self.addCleanup(self.manager.stop)
        self.addCleanup(webapp._end_session)
        self.dss_client = Mock()
        self.camera = Camera()
        self.dss_client.list_channels.return_value = {"room-a": "Room A"}
        self.dss_client.open_camera.return_value = self.camera, "Room A"
        self.enterContext(patch.dict(webapp.app.config, {"DSS_CLIENT": self.dss_client, "TESTING": True}))
        self.enterContext(patch.object(webapp, "get_encoder_pool", return_value=None))
        self.client = self.enterContext(webapp.app.test_client())
        database.init_db()
        self.course_id = database.create_course("TEST1", "Test course")
        self.student_id = database.save_student("Demo Student", b"encoding")
        database.add_student_to_course(self.course_id, self.student_id)
        detections = [main.Recognition(self.student_id, "Demo Student", (0, 32, 24, 0), 0.25)]
        self.enterContext(patch.object(main, "recognize_frame", return_value=detections))

    def start_session(self):
        return self.client.post("/api/sessions/start", json={
            "course_id": self.course_id, "camera_id": "dss:room-a",
        })

    def test_preview_can_be_reused_for_attendance(self):
        cameras = self.client.get("/api/cameras").get_json()
        self.assertEqual(cameras[1], {"id": "dss:room-a", "name": "Room A"})
        preview = self.client.post("/api/camera/start", json={"camera_id": "dss:room-a"})
        self.assertEqual(preview.get_json()["camera_id"], "dss:room-a")
        with self.client.get("/video_feed", buffered=False) as video:
            self.assertIn(b"Content-Type: image/jpeg", next(iter(video.response)))

        started = self.start_session()
        self.assertEqual(started.status_code, 200)
        self.assertEqual(started.get_json()["camera"]["camera_id"], "dss:room-a")
        session_id = started.get_json()["session_id"]
        self.dss_client.open_camera.assert_called_once_with("room-a")
        for _ in range(80):
            if database.get_session_attendance(session_id):
                break
            time.sleep(0.025)
        self.assertEqual(len(database.get_session_attendance(session_id)), 1)
        for _ in range(2):
            self.assertEqual(self.client.post("/api/attendance/capture").status_code, 200)
        self.assertEqual(self.client.post("/api/sessions/stop").status_code, 200)
        self.assertTrue(self.camera.released)
        self.assertEqual(len(database.get_session_attendance(session_id)), 1)

    def test_no_open_session_without_a_frame(self):
        self.camera.disconnected = True
        self.assertEqual(self.start_session().status_code, 503)
        self.assertEqual(database.get_sessions(), [])
        self.assertTrue(self.camera.released)

    def test_disconnected_stream_does_not_fall_back_to_webcam(self):
        self.assertEqual(self.start_session().status_code, 200)
        self.camera.disconnected = True
        for _ in range(80):
            if not self.manager.is_running():
                break
            time.sleep(0.025)
        with patch.object(webapp.recognition, "capture_frame_from_webcam") as webcam:
            self.assertEqual(self.client.post("/api/attendance/capture").status_code, 503)
            webcam.assert_not_called()
        self.assertFalse(self.client.get("/api/camera/status").get_json()["running"])
        self.assertTrue(self.client.get("/api/sessions/current").get_json()["active"])
        self.assertEqual(self.client.post("/api/sessions/stop").status_code, 200)
