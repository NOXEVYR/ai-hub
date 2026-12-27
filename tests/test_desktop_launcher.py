"""Desktop startup receipts use synthetic children and an isolated install."""
import importlib.machinery
import importlib.util
import json
import socket
from aihub import config
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


loader = importlib.machinery.SourceFileLoader(
    "desktop_receipt_launcher", str(Path(__file__).resolve().parents[1] / "launcher.pyw"))
spec = importlib.util.spec_from_loader(loader.name, loader)
launcher = importlib.util.module_from_spec(spec)
loader.exec_module(launcher)


class DesktopStartupReceiptTests(unittest.TestCase):
    def test_health_only_reuses_the_current_installation(self):
        own = {"app": "ai-hub", "control_protocol": "ai-hub-local-control-v1",
               "service_instance_id": "fixture-instance", "install_root": str(self.root)}
        control = {"schema": own["control_protocol"], "port": 12345, "token": "a" * 43,
                   "instance_id": own["service_instance_id"], "install_root": str(self.root)}
        self.path.parent.mkdir(parents=True)
        path = self.path.with_name("server-control.json")
        with mock.patch.object(launcher.http.client, "HTTPConnection") as connect:
            for wrong in (None, {**control, "port": 12346}, {**control, "token": ""},
                          {**control, "install_root": str(self.root / "other")}):
                if wrong is not None:
                    path.write_text(json.dumps(wrong), encoding="utf-8")
                self.assertIsNone(launcher.health(12345))
            connect.assert_not_called()
            path.write_text(json.dumps(control), encoding="utf-8")
            cases = [(own, 200, True), ({**own, "install_root": str(self.root / "other")}, 200, False),
                     ({**own, "service_instance_id": "other"}, 200, False), ({"app": "ai-hub"}, 200, False),
                     (own, 302, False), (own, 404, False), ([], 200, False), ("x" * 65537, 200, False)]
            for data, status, accepted in cases:
                response = connect.return_value.getresponse.return_value.__enter__.return_value
                response.status = status
                response.read.return_value = json.dumps(data).encode()
                self.assertEqual(launcher.health(12345) is not None, accepted)
                connect.return_value.request.assert_called_with("GET", "/api/health")
            response.read.assert_called_with(65537)

    def test_first_start_uses_and_persists_os_port_and_reuses_it(self):
        with mock.patch.object(launcher, "ensure_running", side_effect=lambda port, **kw: {"status": "started", "port": port}) as run, \
                mock.patch.object(launcher.webbrowser, "open") as browser, mock.patch("builtins.print"):
            self.assertEqual(launcher.main(["--no-dialog"]), 0)
            port = json.loads(Path(config.CONFIG_PATH).read_text(encoding="utf-8"))["server"]["port"]
            self.assertTrue(1024 <= port <= 65535)
            self.assertEqual(config.startup_port(), port)
            run.assert_called_once_with(port, startup_state={})
            browser.assert_called_once_with(f"http://127.0.0.1:{port}/#/overview", new=0)

    def test_os_assigned_agentroom_port_is_skipped_even_when_free(self):
        with mock.patch.object(config.socket, "socket") as sockets:
            probe = sockets.return_value.__enter__.return_value
            probe.getsockname.side_effect = [("127.0.0.1", 8765), ("127.0.0.1", 44123)]
            self.assertEqual(config._new_local_port(), 44123)
            self.assertEqual(probe.bind.call_args_list, [mock.call(("127.0.0.1", 0))] * 2)
            probe.connect.assert_not_called()

    def test_missing_port_retains_unknown_settings_and_explicit_values_win(self):
        config.save_config({"extension": [1], "server": {"keep": True}})
        port = config.startup_port()
        self.assertEqual(json.loads(Path(config.CONFIG_PATH).read_bytes()),
                         {"extension": [1], "server": {"keep": True, "port": port}})
        for value in (True, None, "8765", -1, 0, 65536):
            config.save_config({"server": {"port": value}})
            before = Path(config.CONFIG_PATH).read_bytes()
            with self.assertRaises(ValueError):
                config.startup_port()
            self.assertEqual(before, Path(config.CONFIG_PATH).read_bytes())
        with mock.patch.object(launcher, "ensure_running", return_value={"status": "reused"}) as run, mock.patch("builtins.print"):
            self.assertEqual(launcher.main(["--no-dialog", "--no-browser", "--port", "12345"]), 0)
            run.assert_called_once_with(12345, startup_state={})

    def test_foreign_listener_is_never_contacted_or_reconfigured(self):
        with socket.socket() as other, mock.patch.object(launcher, "acquire_mutex", return_value=(mock.Mock(), 9, True)), \
                mock.patch.object(launcher.subprocess, "Popen") as spawn:
            other.bind(("127.0.0.1", 0))
            other.listen()
            port = other.getsockname()[1]
            config.save_config({"server": {"port": port}, "other": "keep"})
            before = Path(config.CONFIG_PATH).read_bytes()
            self.assertEqual(launcher.main(["--no-dialog", "--no-browser", "--desktop-result-id", self.request_id]), 1)
            self.assertEqual(Path(config.CONFIG_PATH).read_bytes(), before)
            receipt = json.loads(self.path.read_text(encoding="utf-8"))
            self.assertEqual(receipt["port_conflict"], port)
            self.assertFalse(receipt["child_alive"])
            self.assertNotIn("child_pid", receipt)
            spawn.assert_not_called()
            other.settimeout(0.15)
            with self.assertRaises(socket.timeout):
                other.accept()

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="aihub-startup-receipt-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.data = self.root / "data"
        patch = mock.patch.multiple(config, DATA_DIR=str(self.data), CONFIG_PATH=str(self.data / "config.json"),
                                    REPORTS_DIR=str(self.data / "reports"))
        patch.start()
        self.addCleanup(patch.stop)
        self.request_id = "a" * 32
        self.path = self.data / "desktop" / f"startup-{self.request_id}.json"
        for name, value in (("ROOT", self.root), ("DATA", self.data)):
            patch = mock.patch.object(launcher, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_no_child_failure_is_proven_absent(self):
        launcher.write_desktop_result(self.request_id, "failed", {})
        record = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertFalse(record["child_alive"])
        self.assertEqual(record["install_root"], str(self.root.resolve()))
        self.assertEqual(record["request_id"], self.request_id)
        self.assertNotIn("token", record)

    def test_live_late_child_is_not_reported_absent(self):
        child = mock.Mock()
        child.poll.return_value = None
        launcher.write_desktop_result(self.request_id, "failed", {"process": child})
        self.assertTrue(json.loads(self.path.read_text())["child_alive"])

    def test_exited_child_is_reported_absent(self):
        child = mock.Mock()
        child.poll.return_value = 1
        launcher.write_desktop_result(self.request_id, "failed", {"process": child})
        self.assertFalse(json.loads(self.path.read_text())["child_alive"])

    @unittest.skipUnless(os.name == "nt", "Windows process creation-time receipt")
    def test_real_child_receipt_contains_windows_process_identity(self):
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1)"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              creationflags=subprocess.CREATE_NO_WINDOW) as child:
            launcher.write_desktop_result(self.request_id, "failed", {"process": child})
            record = json.loads(self.path.read_text())
            self.assertTrue(record["child_alive"])
            self.assertEqual(record["child_pid"], child.pid)
            self.assertGreater(int(record["child_start_filetime"]), 0)
            self.assertEqual(child.wait(timeout=10), 0)

    def test_existing_file_is_never_overwritten(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("preserve-user-file")
        with self.assertRaises(FileExistsError):
            launcher.write_desktop_result(self.request_id, "failed", {})
        self.assertEqual(self.path.read_text(), "preserve-user-file")

    def test_arbitrary_paths_are_rejected(self):
        for value in ("../outside", "/tmp/result", "A" * 32, "a" * 31, "a" * 33):
            with self.subTest(value=value), self.assertRaises(ValueError):
                launcher.write_desktop_result(value, "failed", {})

    def test_failure_without_child_writes_receipt(self):
        with mock.patch.object(launcher, "ensure_running", side_effect=RuntimeError("fixture failure")):
            result = launcher.main(["--no-dialog", "--no-browser", "--desktop-result-id", self.request_id])
        self.assertEqual(result, 1)
        self.assertFalse(json.loads(self.path.read_text())["child_alive"])

    def test_timeout_receipt_preserves_live_child(self):
        child = mock.Mock()
        child.poll.return_value = None

        def late_start(port, startup_state):
            startup_state["process"] = child
            raise RuntimeError("fixture startup timeout")

        with mock.patch.object(launcher, "ensure_running", side_effect=late_start):
            self.assertEqual(launcher.main(["--no-dialog", "--no-browser", "--desktop-result-id", self.request_id]), 1)
        self.assertTrue(json.loads(self.path.read_text())["child_alive"])
        child.kill.assert_not_called()
        child.terminate.assert_not_called()

    def test_receipt_failure_does_not_change_launch_result(self):
        with mock.patch.object(launcher, "ensure_running", return_value={"status": "reused", "port": 8765}), \
                mock.patch.object(launcher, "write_desktop_result", side_effect=OSError("fixture read-only")), \
                mock.patch("builtins.print"):
            self.assertEqual(launcher.main(["--no-dialog", "--no-browser", "--desktop-result-id", self.request_id]), 0)

    def test_browser_entry_does_not_write_desktop_receipt(self):
        with mock.patch.object(launcher, "ensure_running", return_value={"status": "reused", "port": 8765}), \
                mock.patch.object(launcher, "write_desktop_result") as receipt, \
                mock.patch.object(launcher.webbrowser, "open") as browser, mock.patch("builtins.print"):
            self.assertEqual(launcher.main(["--no-dialog"]), 0)
        receipt.assert_not_called()
        browser.assert_called_once()


if __name__ == "__main__":
    unittest.main()
