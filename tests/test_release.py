from __future__ import annotations

import io
import re
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import app
import windows_app
from camsend_version import VERSION


class CamSendReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.original_transfer_dir = app.TRANSFER_DIR
        app.TRANSFER_DIR = Path(self.temp_directory.name) / "transfers"
        app.TRANSFER_DIR.mkdir()
        app.new_session()
        self.token = app.session_token
        self.client = app.app.test_client()

    def tearDown(self) -> None:
        app.TRANSFER_DIR = self.original_transfer_dir
        app.new_session()
        self.temp_directory.cleanup()

    def connect(self, address: str = "192.168.10.20", client=None):
        # Each test client has its own cookie jar, i.e. it acts as a separate browser.
        return (client or self.client).get(
            f"/connect/{self.token}",
            environ_overrides={"REMOTE_ADDR": address},
        )

    def test_release_version_and_request_limit(self) -> None:
        self.assertEqual(VERSION, "1.1.3")
        self.assertEqual(app.MAX_FILE_BYTES, 2 * 1024 * 1024 * 1024)
        self.assertEqual(app.app.config["MAX_CONTENT_LENGTH"], app.MAX_FILE_BYTES)

    def test_unused_token_expires_but_paired_session_remains(self) -> None:
        created = app.session_created
        with patch("app.time.time", return_value=created + app.SESSION_TTL_SECONDS + 1):
            self.assertFalse(app.session_is_valid(self.token))
            self.assertEqual(self.connect().status_code, 403)

        app.new_session()
        self.token = app.session_token
        self.assertEqual(self.connect().status_code, 200)
        created = app.session_created
        with patch("app.time.time", return_value=created + app.SESSION_TTL_SECONDS + 1):
            self.assertTrue(app.session_is_valid(self.token))

    def test_new_session_invalidates_previous_token(self) -> None:
        previous = self.token
        app.new_session()
        self.assertNotEqual(previous, app.session_token)
        self.assertEqual(self.client.get(f"/connect/{previous}").status_code, 403)

    def test_only_one_active_browser_address_is_allowed(self) -> None:
        self.assertEqual(self.connect("192.168.10.20").status_code, 200)
        second = self.connect("192.168.10.21", client=app.app.test_client())
        self.assertEqual(second.status_code, 409)

    def test_paired_session_cannot_be_taken_over_by_another_device(self) -> None:
        self.assertEqual(self.connect("192.168.10.20").status_code, 200)
        intruder = app.app.test_client()
        environ = {"REMOTE_ADDR": "192.168.10.66"}
        # Knowing the token is not enough for any session endpoint.
        self.assertEqual(intruder.post(f"/api/heartbeat/{self.token}", environ_overrides=environ).status_code, 403)
        self.assertEqual(intruder.get(f"/api/session/{self.token}", environ_overrides=environ).status_code, 403)
        self.assertEqual(intruder.post(f"/api/switch/{self.token}", environ_overrides=environ).status_code, 403)
        upload = intruder.post(
            f"/upload-file/{self.token}", data=b"x", headers={"X-Filename": "x.txt"}, environ_overrides=environ
        )
        self.assertEqual(upload.status_code, 403)
        self.assertFalse((app.TRANSFER_DIR / "x.txt").exists())
        self.assertEqual(intruder.post(f"/api/end/{self.token}", environ_overrides=environ).status_code, 403)
        self.assertFalse(app.session_state["ended"])
        # Not even after the paired phone has been silent past the heartbeat timeout.
        with patch("app.time.time", return_value=app.session_state["last_seen"] + app.HEARTBEAT_TIMEOUT_SECONDS + 1):
            self.assertEqual(self.connect("192.168.10.66", client=intruder).status_code, 409)
        self.assertEqual(app.session_state["device_ip"], "192.168.10.20")
        self.assertEqual(self.client.post(f"/api/heartbeat/{self.token}").status_code, 200)

    def test_second_browser_on_same_address_replaces_the_first(self) -> None:
        self.assertEqual(self.connect("192.168.10.20").status_code, 200)
        other_browser = app.app.test_client()
        self.assertEqual(self.connect("192.168.10.20", client=other_browser).status_code, 200)
        self.assertEqual(other_browser.post(f"/api/heartbeat/{self.token}").status_code, 200)
        self.assertEqual(self.client.post(f"/api/heartbeat/{self.token}").status_code, 403)

    def test_garbage_token_is_rejected_without_server_error(self) -> None:
        self.assertEqual(self.client.get("/connect/%C3%A4").status_code, 403)
        self.assertEqual(self.client.post("/api/heartbeat/%C3%A4").status_code, 403)

    def test_qr_code_and_desktop_page_are_local_only(self) -> None:
        lan = {"REMOTE_ADDR": "192.168.10.66"}
        self.assertEqual(self.client.get("/", environ_overrides=lan).status_code, 404)
        self.assertEqual(self.client.get("/qr.png", environ_overrides=lan).status_code, 404)
        self.assertEqual(self.client.get("/", environ_overrides={"REMOTE_ADDR": "127.0.0.1"}).status_code, 200)
        with patch("app.local_ip", return_value="192.168.10.5"):
            local_qr = self.client.get("/qr.png", environ_overrides={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(local_qr.status_code, 200)
        self.assertEqual(local_qr.mimetype, "image/png")

    def test_phone_page_renders_in_both_directions(self) -> None:
        for mode in ("receive", "send"):
            app.session_state["mode"] = mode
            response = self.connect()
            self.assertEqual(response.status_code, 200, mode)
            self.assertIn(b'id="end-session"', response.data)
        app.session_state["mode"] = "receive"
        self.assertIn(b'type="file"', self.connect().data)

    def test_end_blocks_further_transfers(self) -> None:
        self.assertEqual(self.connect().status_code, 200)
        self.assertEqual(self.client.post(f"/api/end/{self.token}").status_code, 200)
        response = self.client.post(
            f"/upload-file/{self.token}",
            data=b"blocked",
            headers={"X-Filename": "blocked.txt"},
        )
        self.assertEqual(response.status_code, 410)

    def test_session_api_exposes_only_browser_fields(self) -> None:
        self.assertEqual(self.connect().status_code, 200)
        response = self.client.get(f"/api/session/{self.token}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            set(response.json),
            {"connected", "mode", "ended", "language", "offered_files", "history", "transfer"},
        )
        self.assertFalse({"receive_dir", "device_ip", "device", "device_key", "paired"} & set(response.json))

    def test_upload_stream_sanitizes_and_deduplicates_names(self) -> None:
        self.assertEqual(self.connect().status_code, 200)
        first = self.client.post(
            f"/upload-file/{self.token}",
            data=b"first",
            headers={"X-Filename": "my photo?.jpg"},
        )
        second = self.client.post(
            f"/upload-file/{self.token}",
            data=b"second",
            headers={"X-Filename": "my photo?.jpg"},
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json["name"], "my_photo.jpg")
        self.assertEqual(second.json["name"], "my_photo-1.jpg")
        self.assertEqual((app.TRANSFER_DIR / "my_photo.jpg").read_bytes(), b"first")
        self.assertEqual((app.TRANSFER_DIR / "my_photo-1.jpg").read_bytes(), b"second")

        international = self.client.post(
            f"/upload-file/{self.token}",
            data=b"unicode",
            headers={"X-Filename": "Привет мир.pdf"},
        )
        self.assertEqual(international.status_code, 200)
        self.assertEqual(international.json["name"], "Привет_мир.pdf")
        self.assertEqual((app.TRANSFER_DIR / "Привет_мир.pdf").read_bytes(), b"unicode")

    def test_interrupted_upload_removes_partial_file_and_history(self) -> None:
        self.assertEqual(self.connect().status_code, 200)
        with self.client.application.test_request_context(
            f"/upload-file/{self.token}",
            method="POST",
            headers={
                "X-Filename": "partial video.mp4",
                "Content-Length": "20",
                "Cookie": f"{app.DEVICE_COOKIE}={app.session_state['device_key']}",
            },
            input_stream=io.BytesIO(b"partial content"),
        ):
            with patch.object(app.request.stream, "read", side_effect=[b"partial", OSError("disconnected")]):
                with self.assertRaises(OSError):
                    app.upload_file(self.token)

        self.assertFalse((app.TRANSFER_DIR / "partial_video.mp4").exists())
        self.assertEqual(app.session_state["history"], [])
        self.assertFalse(app.session_state["transfer"]["active"])

    def test_download_stream_requires_session_and_completes_history(self) -> None:
        self.assertEqual(self.connect().status_code, 200)
        content = b"local transfer" * 1024
        path = app.TRANSFER_DIR / "sample.pdf"
        path.write_bytes(content)
        app.session_state["offered_files"] = [path.name]

        invalid = self.client.get(f"/download-file/not-the-token/{path.name}")
        self.assertEqual(invalid.status_code, 403)
        response = self.client.get(f"/download-file/{self.token}/{path.name}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, content)
        response.close()
        self.assertNotIn(path.name, app.session_state["offered_files"])
        self.assertEqual(app.session_state["history"][-1]["status"], "done")

    def test_offered_files_download_under_their_original_names(self) -> None:
        self.assertEqual(self.connect().status_code, 200)
        names = ["Bericht März 2026.pdf", "a%20b.txt", "double__underscore.txt", "100 % sicher.txt"]
        for name in names:
            (app.TRANSFER_DIR / name).write_bytes(name.encode("utf-8"))
        (app.TRANSFER_DIR / "not offered.txt").write_bytes(b"secret")
        app.session_state["offered_files"] = list(names)
        app.session_state["mode"] = "send"

        page = self.connect().data.decode("utf-8")
        for name in names:
            href = re.search(r'data-name="%s" href="([^"]+)"' % re.escape(name.replace("&", "&amp;")), page)
            self.assertIsNotNone(href, name)
            response = self.client.get(href.group(1).replace("&amp;", "&"))
            self.assertEqual(response.status_code, 200, name)
            self.assertEqual(response.data, name.encode("utf-8"))
            response.close()

        for path in ["not%20offered.txt", "../app.py", "..%5capp.py", "C:not%20offered.txt"]:
            self.assertEqual(self.client.get(f"/download-file/{self.token}/{path}").status_code, 404, path)

    def test_cancelled_download_remains_available_for_retry(self) -> None:
        self.assertEqual(self.connect().status_code, 200)
        path = app.TRANSFER_DIR / "large-video.mp4"
        path.write_bytes(b"a" * (2 * 1024 * 1024 + 1))
        app.session_state["offered_files"] = [path.name]

        response = self.client.get(f"/download-file/{self.token}/{path.name}", buffered=False)
        next(response.response)
        response.close()

        self.assertIn(path.name, app.session_state["offered_files"])
        self.assertEqual(app.session_state["history"][-1]["status"], "waiting")
        self.assertEqual(app.session_state["history"][-1]["done"], 0)

    def test_local_address_detection_never_falls_back_to_loopback(self) -> None:
        address_info = (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("192.168.50.4", 0))
        route_socket = MagicMock()
        route_socket.connect.side_effect = OSError("no default route")
        with patch("app.socket.getaddrinfo", return_value=[address_info]), patch(
            "app.socket.socket", return_value=route_socket
        ):
            self.assertEqual(app.local_ip(), "192.168.50.4")

        route_socket = MagicMock()
        route_socket.connect.side_effect = OSError("no route")
        with patch("app.socket.getaddrinfo", side_effect=socket.gaierror()), patch(
            "app.socket.socket", return_value=route_socket
        ):
            with self.assertRaises(RuntimeError):
                app.local_ip()

    def test_brand_asset_and_route_are_available(self) -> None:
        self.assertTrue(app.BRAND_PATH.is_file())
        response = self.client.get("/brand/logo.png")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "image/png")
        response.close()

    def test_all_interface_translation_keys_exist(self) -> None:
        mobile_keys: set[str] = set()
        for path in app.RESOURCE_DIR.joinpath("templates").glob("*.html"):
            mobile_keys.update(
                re.findall(r"\{\{\s*t\.([A-Za-z_][A-Za-z0-9_]*)", path.read_text(encoding="utf-8"))
            )
        for language, texts in app.MOBILE_TEXT.items():
            self.assertFalse(mobile_keys - texts.keys(), (language, mobile_keys - texts.keys()))

        windows_source = Path(windows_app.__file__).read_text(encoding="utf-8")
        windows_keys = set(re.findall(r"self\.tr\([\"']([^\"']+)", windows_source))
        for language, texts in windows_app.WORDS.items():
            self.assertFalse(windows_keys - texts.keys(), (language, windows_keys - texts.keys()))

    def test_cancelled_windows_actions_preserve_state(self) -> None:
        window = windows_app.CamSendWindow.__new__(windows_app.CamSendWindow)
        window.language = "de"
        window.show_progress = Mock()
        window.send = Mock(return_value=False)
        app.session_state["mode"] = "send"
        app.session_state["transfer"] = {
            "active": False,
            "name": "completed.zip",
            "done": 10,
            "total": 10,
            "direction": "send",
        }
        previous_transfer = dict(app.session_state["transfer"])
        self.assertFalse(window.new_transfer())
        self.assertEqual(app.session_state["transfer"], previous_transfer)

        window.receive = Mock(return_value=False)
        window.current_mode = "send"
        self.assertFalse(window.switch_direction())
        self.assertEqual(app.session_state["mode"], "send")
        self.assertEqual(app.session_state["transfer"], previous_transfer)

    # --- 1.1.0: text & link sharing -------------------------------------------------

    def test_texts_flow_in_both_directions(self) -> None:
        self.assertEqual(self.connect().status_code, 200)
        sent = self.client.post(f"/api/texts/{self.token}", json={"text": "Hallo\r\nhttps://camsend.app"})
        self.assertEqual(sent.status_code, 200)
        self.assertEqual(sent.json["message"]["text"], "Hallo\nhttps://camsend.app")
        self.assertEqual(sent.json["message"]["from"], "phone")

        with app.session_lock:
            app.add_message("pc", "Vom PC")
        listed = self.client.get(f"/api/texts/{self.token}")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual([item["from"] for item in listed.json["messages"]], ["phone", "pc"])
        self.assertEqual(set(listed.json["messages"][0]), {"id", "from", "text", "time"})

    def test_texts_reject_empty_too_long_and_foreign_devices(self) -> None:
        self.assertEqual(self.connect().status_code, 200)
        url = f"/api/texts/{self.token}"
        self.assertEqual(self.client.post(url, json={"text": "   "}).json["error"], "text_empty")
        too_long = self.client.post(url, json={"text": "x" * (app.MAX_TEXT_CHARS + 1)})
        self.assertEqual((too_long.status_code, too_long.json["error"]), (400, "text_too_long"))
        self.assertEqual(self.client.post(url, json={"text": 5}).status_code, 400)
        self.assertEqual(self.client.post(url, data="x" * (app.MAX_JSON_BYTES + 1),
                                          content_type="application/json").status_code, 413)

        stranger = app.app.test_client()
        self.assertEqual(stranger.get(url).status_code, 403)
        self.assertEqual(stranger.post(url, json={"text": "hi"}).status_code, 403)
        self.assertEqual(app.session_state["messages"], [])

        self.assertEqual(self.client.post(f"/api/end/{self.token}").status_code, 200)
        self.assertEqual(self.client.post(url, json={"text": "late"}).status_code, 410)

    def test_text_history_is_bounded_and_reset_with_session(self) -> None:
        with app.session_lock:
            for number in range(app.MAX_TEXT_MESSAGES + 5):
                app.add_message("pc", str(number))
            self.assertEqual(len(app.session_state["messages"]), app.MAX_TEXT_MESSAGES)
            self.assertEqual(app.session_state["messages"][0]["text"], "5")
        app.new_session()
        self.assertEqual(app.session_state["messages"], [])

    def test_phone_pages_include_text_card_without_breaking_upload_form(self) -> None:
        waiting = self.connect()
        self.assertIn(b'id="text-form"', waiting.data)
        app.session_state["mode"] = "receive"
        page = self.connect().data.decode("utf-8")
        self.assertIn('class="upload-form"', page)
        self.assertIn("form.upload-form", page)
        self.assertIn('id="text-form"', page)

    def test_only_http_links_are_opened_on_windows(self) -> None:
        self.assertEqual(windows_app.first_url("siehe https://camsend.app/x, danke"), "https://camsend.app/x")
        self.assertIsNone(windows_app.first_url("javascript:alert(1) file:///C:/Windows"))
        self.assertIsNone(windows_app.first_url("kein Link"))

    # --- 1.1.0: Explorer hand-off ---------------------------------------------------

    def test_local_offer_requires_loopback_and_instance_key(self) -> None:
        source = Path(self.temp_directory.name) / "bild.jpg"
        source.write_bytes(b"jpg")
        key_path = Path(self.temp_directory.name) / "instance.key"
        loopback = {"REMOTE_ADDR": "127.0.0.1"}
        with patch.object(app, "INSTANCE_KEY_PATH", key_path):
            self.assertEqual(self.client.post("/local/offer", json={"paths": [str(source)]},
                                              environ_overrides=loopback).status_code, 404)
            app.enable_local_handoff()
            try:
                key = key_path.read_text(encoding="utf-8").split()[1]
                body = {"paths": [str(source), str(source.with_name("fehlt.jpg")), 7]}
                self.assertEqual(self.client.post("/local/offer", json=body, headers={"X-CamSend-Key": key},
                                                  environ_overrides={"REMOTE_ADDR": "192.168.1.5"}).status_code, 404)
                self.assertEqual(self.client.post("/local/offer", json=body, headers={"X-CamSend-Key": "falsch"},
                                                  environ_overrides=loopback).status_code, 403)
                accepted = self.client.post("/local/offer", json=body, headers={"X-CamSend-Key": key},
                                            environ_overrides=loopback)
                self.assertEqual(accepted.json, {"ok": True, "accepted": 1})
                self.assertEqual(app.local_offer_queue.get_nowait(), [str(source)])
            finally:
                app.disable_local_handoff()
            self.assertFalse(key_path.exists())

    def test_hand_off_without_running_instance_starts_normally(self) -> None:
        with patch.object(app, "INSTANCE_KEY_PATH", Path(self.temp_directory.name) / "missing.key"):
            self.assertFalse(windows_app.hand_off_to_running_instance(["C:/x.txt"]))

    def test_shell_command_passes_one_file_to_send(self) -> None:
        import shell_integration
        self.assertEqual(shell_integration.command_for(r"C:\Apps\CamSend\CamSend.exe"),
                         r'"C:\Apps\CamSend\CamSend.exe" --send "%1"')

    def test_long_window_headings_are_shrunk_to_fit(self) -> None:
        import tkinter
        try:
            root = tkinter.Tk()
        except tkinter.TclError:
            self.skipTest("no display available for Tk")
        try:
            from tkinter import font as tkfont
            for words in windows_app.WORDS.values():
                for key in ("connect", "connected", "receiving", "sending", "ended", "start"):
                    family, size, weight = windows_app.CamSendWindow._heading_font(words[key])
                    width = tkfont.Font(family=family, size=size, weight=weight).measure(words[key])
                    self.assertTrue(width <= windows_app.HEADING_MAX_WIDTH or size == 16, (words[key], size, width))
            self.assertEqual(windows_app.CamSendWindow._heading_font("Kurz")[1], 24)
        finally:
            root.destroy()

    # --- 1.1.2: stale phone pages after closing the PC app / creating a new QR code ---

    def test_stale_phone_page_gets_403_and_ended_session_gets_410(self) -> None:
        # _connection_watch.html relies on exactly these answers.
        self.assertEqual(self.connect().status_code, 200)
        old = self.token
        app.new_session()
        self.assertEqual(self.client.post(f"/api/heartbeat/{old}").status_code, 403)

        self.token = app.session_token
        self.assertEqual(self.connect().status_code, 200)
        self.assertEqual(self.client.post(f"/api/heartbeat/{self.token}").status_code, 200)
        app.session_state["ended"] = True
        self.assertEqual(self.client.post(f"/api/heartbeat/{self.token}").status_code, 410)

    def test_phone_pages_load_connection_watch_before_their_scripts(self) -> None:
        waiting = self.connect().data.decode("utf-8")
        app.session_state["mode"] = "receive"
        phone = self.connect().data.decode("utf-8")
        for page in (waiting, phone):
            self.assertIn('id="connection-banner"', page)
            self.assertLess(page.index("window.camsendConnection"), page.index('id="text-form"'))
            self.assertIn(app.MOBILE_TEXT["de"]["conn_invalid_title"], page)
        self.assertIn("camsendConnection.report(0)", phone)
        self.assertIn("camsendConnection.report(status)", waiting)

    def _closable_window(self):
        window = windows_app.CamSendWindow.__new__(windows_app.CamSendWindow)
        window.root = Mock()
        window.server = Mock()
        return window

    def test_closing_with_paired_phone_ends_session_before_server_stops(self) -> None:
        self.assertEqual(self.connect().status_code, 200)
        window = self._closable_window()
        with patch.object(app, "disable_local_handoff"):
            window.close()
        self.assertTrue(app.session_state["ended"])
        window.root.withdraw.assert_called_once()
        window.server.shutdown.assert_not_called()
        window.root.after.assert_called_once_with(windows_app.CLOSE_GRACE_MS, window._shutdown)
        # Meanwhile the phone's heartbeat learns that the session ended.
        self.assertEqual(self.client.post(f"/api/heartbeat/{self.token}").status_code, 410)
        window._shutdown()
        window.server.shutdown.assert_called_once()
        window.root.destroy.assert_called_once()

    def _text_window_stub(self, view):
        window = windows_app.CamSendWindow.__new__(windows_app.CamSendWindow)
        window.language = "de"
        window.root = Mock()
        window.view = view
        window.unread_texts = 0
        window.text_buttons = []
        window.seen_message_ids = set()
        window.render_texts = Mock()
        window.show_texts = Mock()
        return window

    def test_text_from_phone_only_marks_unread_instead_of_opening(self) -> None:
        window = self._text_window_stub("progress")
        with app.session_lock:
            app.add_message("phone", "https://camsend.app")
            app.add_message("pc", "eigene Nachricht")
        window.check_texts([dict(item) for item in app.session_state["messages"]])
        window.show_texts.assert_not_called()
        self.assertEqual(window.view, "progress")
        self.assertEqual(window.unread_texts, 1)
        window.root.title.assert_called_with(f"CamSend {VERSION} – 1 neu")
        self.assertEqual(window.text_button_label(compact=True), "Text & Links (1)")
        # Seen once, a message is not counted again on the next poll.
        window.check_texts([dict(item) for item in app.session_state["messages"]])
        self.assertEqual(window.unread_texts, 1)

    # --- 1.1.2: device name -------------------------------------------------------

    def test_device_label_from_user_agent(self) -> None:
        cases = {
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1": "iPhone · Safari",
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/131.0 Mobile/15E148 Safari/604.1": "iPhone · Chrome",
            "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36": "Android · Chrome",
            "Mozilla/5.0 (Linux; Android 14; SM-S911B) AppleWebKit/537.36 (KHTML, like Gecko) SamsungBrowser/26.0 Chrome/122.0 Mobile Safari/537.36": "Android · Samsung Internet",
            "Mozilla/5.0 (Android 14; Mobile; rv:132.0) Gecko/132.0 Firefox/132.0": "Android · Firefox",
            "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36 EdgA/131.0": "Android · Edge",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15": "Mac · Safari",
            "": "",
        }
        for user_agent, label in cases.items():
            self.assertEqual(app.describe_device(user_agent), label, user_agent)

    def test_phone_reports_cleaned_name_and_ipad_correction(self) -> None:
        ipad_ua = {"HTTP_USER_AGENT": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15"}
        self.assertEqual(self.client.get(f"/connect/{self.token}", environ_overrides={"REMOTE_ADDR": "192.168.10.20", **ipad_ua}).status_code, 200)
        url = f"/api/device/{self.token}"
        reply = self.client.post(url, json={"name": "  Peymans\n iPad​ " + "x" * 80, "touch_mac": True})
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.json["label"], "iPad · Safari")
        self.assertTrue(reply.json["name"].startswith("Peymans iPad"))
        self.assertEqual(len(reply.json["name"]), app.MAX_DEVICE_NAME_CHARS)
        self.assertNotIn("\n", app.session_state["device_name"])
        # touch_mac only corrects a "Mac" label; it cannot rename other devices.
        self.assertEqual(self.client.post(url, json={"name": 5}).json["name"], "")
        self.assertEqual(app.app.test_client().post(url, json={"name": "fremd"}).status_code, 403)
        # The PC API for the phone page does not expose the device fields.
        self.assertNotIn("device_name", self.client.get(f"/api/session/{self.token}").json)

    def test_new_browser_does_not_inherit_previous_name(self) -> None:
        self.assertEqual(self.connect().status_code, 200)
        self.client.post(f"/api/device/{self.token}", json={"name": "Altes Handy"})
        other_browser = app.app.test_client()
        self.assertEqual(self.connect(client=other_browser).status_code, 200)
        self.assertEqual(app.session_state["device_name"], "")

    def test_windows_shows_name_and_label(self) -> None:
        window = self._text_window_stub("connected")
        app.session_state["device_label"] = "iPhone · Safari"
        self.assertEqual(window.device_text(), "Gerät: iPhone · Safari")
        app.session_state["device_name"] = "Peymans iPhone"
        self.assertEqual(window.device_text(), "Gerät: Peymans iPhone (iPhone · Safari)")
        app.session_state["device_label"] = ""
        app.session_state["device_name"] = ""
        self.assertEqual(window.device_text(), "Gerät: Smartphone")

    def test_text_from_phone_is_rendered_when_text_view_is_open(self) -> None:
        window = self._text_window_stub("texts")
        with app.session_lock:
            app.add_message("phone", "hallo")
        window.check_texts([dict(item) for item in app.session_state["messages"]])
        window.render_texts.assert_called_once()
        self.assertEqual(window.unread_texts, 0)

    def test_back_from_text_view_restores_previous_view(self) -> None:
        window = self._text_window_stub("texts")
        window.show_progress = Mock()
        window.show_connected = Mock()
        app.session_state["mode"] = "receive"
        window.view_before_texts = "progress"
        window.last_progress = ("receive", "Speicherort: C:\\Bilder")
        window.leave_texts()
        window.show_progress.assert_called_once_with("Empfangen vom Smartphone", "Speicherort: C:\\Bilder")
        # Direction changed on the phone meanwhile: the old subtext no longer fits.
        window.show_progress.reset_mock()
        app.session_state["mode"] = "send"
        window.leave_texts()
        window.show_progress.assert_called_once_with("Senden an Smartphone", "")
        window.view_before_texts = "connected"
        window.leave_texts()
        window.show_connected.assert_called_once()

    def test_closing_without_phone_stops_immediately(self) -> None:
        window = self._closable_window()
        with patch.object(app, "disable_local_handoff"):
            window.close()
        window.root.after.assert_not_called()
        window.server.shutdown.assert_called_once()
        window.root.destroy.assert_called_once()

    # --- 1.1.3: update notice -----------------------------------------------------

    def _github_reply(self, payload):
        response = MagicMock()
        response.read.return_value = payload if isinstance(payload, bytes) else __import__("json").dumps(payload).encode()
        response.__enter__.return_value = response
        return response

    def test_update_check_reports_only_newer_stable_releases(self) -> None:
        import update_check
        page = "https://github.com/Peyman0117/CamSend/releases/tag/v1.2.0"
        with patch("update_check.urllib.request.urlopen", return_value=self._github_reply({"tag_name": "v1.2.0", "html_url": page})):
            self.assertEqual(update_check.fetch_newer_release("1.1.3"), ("1.2.0", page))
            self.assertIsNone(update_check.fetch_newer_release("1.2.0"))
            self.assertIsNone(update_check.fetch_newer_release("1.10.0"))  # numeric, not text comparison

    def test_update_check_ignores_bad_answers_and_offline(self) -> None:
        import update_check
        bad = [
            {"tag_name": "v9.9.9", "html_url": "https://evil.example/download.exe"},
            {"tag_name": "latest", "html_url": "https://github.com/Peyman0117/CamSend/releases/tag/latest"},
            ["not", "a", "dict"],
            b"<html>rate limited</html>",
        ]
        for payload in bad:
            with patch("update_check.urllib.request.urlopen", return_value=self._github_reply(payload)):
                self.assertIsNone(update_check.fetch_newer_release("1.1.3"), payload)
        with patch("update_check.urllib.request.urlopen", side_effect=OSError("offline")):
            self.assertIsNone(update_check.fetch_newer_release("1.1.3"))
        self.assertEqual(update_check.parse_version("v1.2.10"), (1, 2, 10))
        self.assertIsNone(update_check.parse_version("1.2"))

    def test_update_setting_defaults_on_and_persists(self) -> None:
        with patch.object(app, "DATA_DIR", Path(self.temp_directory.name)):
            self.assertEqual(windows_app.load_settings(), {"update_check": True})
            windows_app.save_settings({"update_check": False})
            self.assertEqual(windows_app.load_settings(), {"update_check": False})
            windows_app.settings_path().write_text("{kaputt", encoding="utf-8")
            self.assertEqual(windows_app.load_settings(), {"update_check": True})


if __name__ == "__main__":
    unittest.main()
