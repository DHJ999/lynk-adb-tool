# -*- coding: utf-8 -*-
"""lynk-adb-tool 核心逻辑与任务生命周期测试（标准库 unittest）。"""
import io
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import lynk_adb_tool as m


class HelpersTest(unittest.TestCase):
    def test_parse_devices_filters_noise(self):
        out = (
            "List of devices attached\n"
            "* daemon not running; starting now at tcp:5037\n"
            "* daemon started successfully\n"
            "CAR123\tdevice\n"
            "OFF1\toffline\n"
            "WEIRD\tbogus-state\n"
        )
        self.assertEqual(
            m.parse_devices(out),
            [("CAR123", "device"), ("OFF1", "offline")],
        )

    def test_link_error_detection(self):
        self.assertTrue(m.AdbClient._is_link_error("error: closed"))
        self.assertTrue(m.AdbClient._is_link_error("error: device 'X' not found"))
        self.assertFalse(m.AdbClient._is_link_error("Success"))

    def test_shield_install(self):
        self.assertEqual(
            m.AdbClient._shield_install("pm install /tmp/a.apk"),
            "pm ins''tall /tmp/a.apk",
        )
        self.assertEqual(
            m.AdbClient._shield_install("getprop ro.product.model"),
            "getprop ro.product.model",
        )

    def test_package_and_component_validation(self):
        self.assertTrue(m.is_valid_package("com.duan.lynkmanager"))
        self.assertFalse(m.is_valid_package("x; rm -rf /"))
        self.assertFalse(m.is_valid_package("nodots"))
        self.assertTrue(m.is_valid_component("com.foo/.MainActivity"))
        self.assertTrue(m.is_valid_component("com.foo/com.foo$Inner"))
        self.assertFalse(m.is_valid_component("com.foo/x;id"))
        self.assertFalse(m.is_valid_component("com.foo"))

    @unittest.skipUnless(sys.platform == "win32", "Windows 命令行解析")
    def test_split_command_line_preserves_windows_paths(self):
        args = m.split_command_line(r"push C:\Users\me\app.apk /sdcard/")
        self.assertEqual(args, ["push", r"C:\Users\me\app.apk", "/sdcard/"])
        args = m.split_command_line(r'push "C:\Users\me\my app.apk" /sdcard/')
        self.assertEqual(
            args, ["push", r"C:\Users\me\my app.apk", "/sdcard/"]
        )

    def test_parse_apk_metadata_validates(self):
        stdout = (
            "package: name='com.example.app' versionCode='1'\n"
            "launchable-activity: name='com.example.app.MainActivity'\n"
        )
        p = types.SimpleNamespace(returncode=0, stdout=stdout)
        with mock.patch.object(m.subprocess, "run", return_value=p):
            pkg, comp = m.parse_apk_metadata("aapt2", "x.apk")
        self.assertEqual(pkg, "com.example.app")
        self.assertEqual(comp, "com.example.app/com.example.app.MainActivity")

        bad_comp = types.SimpleNamespace(
            returncode=0,
            stdout=(
                "package: name='com.example.app'\n"
                "launchable-activity: name='x; id'\n"
            ),
        )
        with mock.patch.object(m.subprocess, "run", return_value=bad_comp):
            pkg, comp = m.parse_apk_metadata("aapt2", "x.apk")
        self.assertEqual(pkg, "com.example.app")
        self.assertEqual(comp, "")

        bad_pkg = types.SimpleNamespace(
            returncode=0, stdout="package: name='x; id'\n"
        )
        with mock.patch.object(m.subprocess, "run", return_value=bad_pkg):
            with self.assertRaises(ValueError):
                m.parse_apk_metadata("aapt2", "x.apk")


class AdbClientTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.logs = []
        self.client = m.AdbClient(
            "adb", self.logs.append,
            cache_file=os.path.join(self.tmp.name, "label_cache.json"),
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_device_info_failure_is_empty(self):
        self.client.run_retry = lambda *a, **k: (-1, "车机未连接")
        self.assertEqual(self.client.device_info(), "")
        self.client.run_retry = lambda *a, **k: (0, "CS11\n11\n")
        self.assertEqual(self.client.device_info(), "CS11 · Android 11")

    def test_global_commands_do_not_use_serial(self):
        self.client.serial = "CAR"
        calls = []
        self.client._run_global = lambda args, timeout=60: (
            calls.append(args) or (0, "List of devices attached\nCAR\tdevice\n")
        )
        self.client._run = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("list_devices 不应带 -s")
        )
        self.assertEqual(self.client.list_devices(), [("CAR", "device")])
        self.assertEqual(calls, [["devices"]])

    def test_wait_devices_waits_for_target_serial(self):
        responses = [
            (0, "List of devices attached\nPHONE\tdevice\nCAR\toffline\n"),
            (0, "List of devices attached\nPHONE\tdevice\nCAR\tdevice\n"),
        ]
        calls = []

        def fake_run_global(args, timeout=60):
            calls.append(args)
            return responses.pop(0)

        self.client._run_global = fake_run_global
        with mock.patch.object(m.time, "sleep", return_value=None):
            states = self.client._wait_devices(seconds=1, serial="CAR")
        self.assertEqual(len(calls), 2)
        self.assertEqual(states["CAR"], "device")

    def test_health_unauthorized_does_not_restart_server(self):
        self.client.serial = "CAR"
        self.client.list_devices = lambda: [("CAR", "unauthorized")]
        self.client._restart_server = lambda: (_ for _ in ()).throw(
            AssertionError("未授权不应 kill-server")
        )
        ok, msg = self.client._health()
        self.assertFalse(ok)
        self.assertIn("未授权", msg)

    def test_link_health_unreadable_dmesg_is_minus_one(self):
        self.client.run_retry = lambda *a, **k: (
            0, "100.0 50.0\n123456789\nNA\nNA\n"
        )
        health = self.client.link_health()
        self.assertEqual(health["disconnects"], -1)
        self.assertEqual(health["configured"], -1)
        self.client.run_retry = lambda *a, **k: (
            0, "100.0 50.0\n123456789\n0\n3\n"
        )
        health = self.client.link_health()
        self.assertEqual(health["disconnects"], 0)
        self.assertEqual(health["configured"], 3)

    def test_usb_binding_checks_both_persist_props(self):
        self.client.run_retry = lambda *a, **k: (
            0, "adb\nmtp,adb\nadb\nadb\n"
        )
        info = self.client.usb_binding()
        self.assertTrue(info["risky"])
        self.client.run_retry = lambda *a, **k: (
            0, "adb\nadb\nadb\nadb\n"
        )
        info = self.client.usb_binding()
        self.assertFalse(info["risky"])

    def test_remote_size_fallback(self):
        outputs = [(0, ""), (0, "12345\n")]

        def fake_run_retry(*a, **k):
            return outputs.pop(0)

        self.client.run_retry = fake_run_retry
        self.assertEqual(self.client._remote_size("/tmp/x"), 12345)
        self.client.run_retry = lambda *a, **k: (0, "not-a-number")
        self.assertIsNone(self.client._remote_size("/tmp/x"))

    def test_exec_out_file_writes_stdout(self):
        dest = os.path.join(self.tmp.name, "manifest.bin")
        seen = []

        def fake_run(cmd, stdout=None, stderr=None, timeout=None, **kwargs):
            seen.append(cmd)
            stdout.write(b"\x03\x00\x08manifest")
            return types.SimpleNamespace(returncode=0)

        with mock.patch.object(m.subprocess, "run", side_effect=fake_run):
            ok = self.client._exec_out_file(
                ["unzip", "-p", "/data/app/x/base.apk", "AndroidManifest.xml"],
                dest,
            )
        self.assertTrue(ok)
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"\x03\x00\x08manifest")
        self.assertEqual(seen[0][:2], ["adb", "exec-out"])

        # 空输出按失败处理并清掉本地文件
        def fake_empty(cmd, stdout=None, stderr=None, timeout=None, **kwargs):
            return types.SimpleNamespace(returncode=0)

        with mock.patch.object(m.subprocess, "run", side_effect=fake_empty):
            self.assertFalse(self.client._exec_out_file(["true"], dest))
        self.assertFalse(os.path.exists(dest))

    def test_package_label_prefers_exec_out(self):
        self.client.aapt2 = "aapt2"
        calls = []

        def fake_exec_out(args, local, timeout=60):
            calls.append(args)
            with open(local, "wb") as f:
                f.write(b"data")
            return True

        self.client._exec_out_file = fake_exec_out
        self.client._aapt_label = lambda mini: "快路径应用"
        self.client.run_retry = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("快路径成功后不应再走 shell")
        )
        label = self.client.package_label("com.example.app", "/fake/base.apk")
        self.assertEqual(label, "快路径应用")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0:2], ["unzip", "-p"])

    def test_package_label_falls_back_to_shell_extract(self):
        self.client.aapt2 = "aapt2"
        self.client._exec_out_file = lambda *a, **k: False
        self.client._aapt_label = lambda apk: "回退应用"
        shell_calls, cleanup_calls = [], []

        def fake_run_retry(args, timeout=0, retries=0):
            shell_calls.append(args)
            return 0, ""

        def fake_pull_quiet(remote, local):
            with open(local, "wb") as f:
                f.write(b"data")
            return True

        def fake_run(args, timeout=0):
            cleanup_calls.append(args)
            return 0, ""

        self.client.run_retry = fake_run_retry
        self.client._pull_quiet = fake_pull_quiet
        self.client._run = fake_run
        label = self.client.package_label("com.example.app", "/data/app/base.apk")
        self.assertEqual(label, "回退应用")
        self.assertIn("unzip -p", " ".join(shell_calls[0]))
        self.assertTrue(any("rm -f" in " ".join(args) for args in cleanup_calls))

    def test_adb_cmd_windows_path_and_global_behavior(self):
        self.client.serial = "CAR"
        self.client.model = "CS11"
        spawned = []
        self.client._spawn = lambda cmd, timeout: (
            spawned.append(cmd) or (0, "ok")
        )
        self.client.adb_cmd(r"push C:\Users\me\app.apk /sdcard/")
        self.assertEqual(
            spawned[-1],
            ["adb", "-s", "CAR", "push", r"C:\Users\me\app.apk", "/sdcard/"],
        )
        self.client.adb_cmd('shell echo "a b"')
        self.assertEqual(
            spawned[-1], ["adb", "-s", "CAR", "shell", 'echo "a b"']
        )
        self.client.adb_cmd("devices")
        self.assertEqual(spawned[-1], ["adb", "devices"])
        code, out = self.client.adb_cmd("shell")
        self.assertNotEqual(code, 0)

    def test_pull_apk_two_phase_success_and_cleanup(self):
        self.client.serial = "CAR"
        self.client.apk_paths = lambda pkg: [
            f"/data/app/{pkg}/base.apk",
            f"/data/app/{pkg}/split_config.arm64_v8a.apk",
        ]
        pulled = []

        def fake_run_retry(args, timeout=0, retries=0):
            self.assertEqual(args[0], "pull")
            with open(args[2], "wb") as f:
                f.write(b"apk-data")
            pulled.append(args[1])
            return 0, ""

        self.client.run_retry = fake_run_retry
        ok, saved = self.client.pull_apk("com.example.app", self.tmp.name)
        self.assertTrue(ok)
        self.assertEqual(len(saved), 2)
        self.assertTrue(all(os.path.isfile(p) for p in saved))
        self.assertFalse(any(p.endswith(".part") for p in os.listdir(self.tmp.name)))

        # 第二个包失败时，第一阶段已经拉回的临时文件也要清掉
        for p in saved:
            os.remove(p)
        calls = {"n": 0}

        def flaky_run_retry(args, timeout=0, retries=0):
            calls["n"] += 1
            if calls["n"] == 1:
                with open(args[2], "wb") as f:
                    f.write(b"apk-data")
                return 0, ""
            return -1, "pull failed"

        self.client.run_retry = flaky_run_retry
        ok, msg = self.client.pull_apk("com.example.app", self.tmp.name)
        self.assertFalse(ok)
        self.assertIn("拉取", msg)
        self.assertFalse(any(p.endswith(".part") for p in os.listdir(self.tmp.name)))
        self.assertEqual(
            [p for p in os.listdir(self.tmp.name) if p.endswith(".apk")], []
        )

    def test_push_start_failure_logs_reason(self):
        apk = os.path.join(self.tmp.name, "a.apk")
        with open(apk, "wb") as f:
            f.write(b"x")
        self.client._run = lambda *a, **k: (0, "")
        with mock.patch.object(
            m.subprocess, "Popen", side_effect=FileNotFoundError("no adb")
        ):
            self.assertFalse(self.client.push(apk))
        self.assertTrue(any("启动 adb 失败" in x for x in self.logs))

    def test_push_timeout_reports_timeout(self):
        apk = os.path.join(self.tmp.name, "a.apk")
        with open(apk, "wb") as f:
            f.write(b"x")
        self.client._run = lambda *a, **k: (0, "")

        class FakeProc:
            def __init__(self):
                self.stdout = io.StringIO("[ 42%] uploading\n")
                self.returncode = None

            def wait(self, timeout=None):
                if self.returncode is None:
                    raise subprocess.TimeoutExpired("adb", timeout)
                return self.returncode

            def kill(self):
                self.returncode = -9

        with mock.patch.object(m.subprocess, "Popen", return_value=FakeProc()):
            self.assertFalse(self.client.push(apk))
        self.assertTrue(any("传输超时" in x for x in self.logs))

    def test_push_size_verification_fails_closed(self):
        apk = os.path.join(self.tmp.name, "a.apk")
        with open(apk, "wb") as f:
            f.write(b"x")
        self.client._run = lambda *a, **k: (0, "")
        self.client._remote_size = lambda remote: None

        class FakeProc:
            stdout = io.StringIO("Success\n")
            returncode = 0

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        with mock.patch.object(m.subprocess, "Popen", return_value=FakeProc()):
            self.assertFalse(self.client.push(apk))
        self.assertTrue(any("上传校验失败" in x for x in self.logs))

    def test_launch_validates_component(self):
        self.client.run_retry = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("非法入口不应执行")
        )
        self.assertFalse(self.client.launch("com.foo/x; id"))
        self.assertTrue(any("启动入口不合法" in x for x in self.logs))

    def test_label_cache_atomic_and_validated(self):
        cache_path = os.path.join(self.tmp.name, "label_cache.json")
        c = m.AdbClient("adb", self.logs.append, cache_file=cache_path)
        c._cache_set("com.a.b", "示例应用")
        c.save_label_cache()
        self.assertTrue(os.path.isfile(cache_path))
        self.assertFalse(
            any(name.endswith(".tmp") for name in os.listdir(self.tmp.name))
        )
        c2 = m.AdbClient("adb", self.logs.append, cache_file=cache_path)
        self.assertEqual(c2._cache_get("com.a.b"), "示例应用")
        with open(cache_path, "w", encoding="utf-8") as f:
            f.write("[]")
        c3 = m.AdbClient("adb", self.logs.append, cache_file=cache_path)
        self.assertEqual(c3.label_cache, {})

    def test_probe_lynk_state_parses_marker(self):
        fake_app = types.SimpleNamespace(
            client=types.SimpleNamespace(
                serial="CAR",
                shell_cmd=lambda cmd, timeout=20: (
                    0,
                    "REQUEST_INSTALL_PACKAGES: allow\n"
                    + m.LYNK_PROBE_MARK
                    + "\nandroid.permission.WRITE_SECURE_SETTINGS: granted=true\n",
                ),
            )
        )
        fake = types.SimpleNamespace(app=fake_app)
        ok, detail = m.ShellWindow._probe_lynk_state(fake)
        self.assertTrue(ok, detail)

        fake_app.client.shell_cmd = lambda cmd, timeout=20: (
            1,
            "REQUEST_INSTALL_PACKAGES: deny\n"
            + m.LYNK_PROBE_MARK
            + "\n",
        )
        ok, detail = m.ShellWindow._probe_lynk_state(fake)
        self.assertFalse(ok)
        self.assertIn("WRITE_SECURE_SETTINGS", detail)

        fake_app.client.shell_cmd = lambda cmd, timeout=20: (-1, "车机未连接")
        ok, detail = m.ShellWindow._probe_lynk_state(fake)
        self.assertFalse(ok)
        self.assertIn("读取失败", detail)


def pump_until(root, predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        root.update()
        if predicate():
            return True
        time.sleep(0.01)
    root.update()
    return predicate()


class TkTaskTest(unittest.TestCase):
    def setUp(self):
        try:
            self.root = m.tk.Tk()
        except m.tk.TclError as e:
            self.skipTest(f"当前环境无法创建 Tk 窗口：{e}")
        self.root.withdraw()
        self.app = m.App(self.root, auto_boot=False)
        self.root.update()

    def tearDown(self):
        self.app.shutdown()

    def test_run_task_releases_busy_before_callback(self):
        gate = threading.Event()
        results = []

        def work():
            gate.wait(2)
            return "done"

        self.app.run_task(
            work, on_done=lambda res: results.append((self.app.busy, res))
        )
        self.assertTrue(self.app.busy)
        gate.set()
        self.assertTrue(pump_until(self.root, lambda: bool(results)))
        self.assertEqual(results, [(False, "done")])
        self.assertFalse(self.app.busy)

    def test_apk_parse_result_ignores_stale_selection(self):
        self.app._apk_parse_seq = 2
        self.app._apk_parsed_path = "b.apk"
        self.app._apk_parse_loading = True
        self.app.pkg_name = ""
        self.app._on_apk_parsed(1, "a.apk", "com.old", "", "")
        self.assertEqual(self.app.pkg_name, "")
        self.assertTrue(self.app._apk_parse_loading)
        self.app._on_apk_parsed(2, "b.apk", "com.new", "com.new/.Main", "")
        self.assertEqual(self.app.pkg_name, "com.new")
        self.assertFalse(self.app._apk_parse_loading)

    def test_detect_failed_clears_stale_connection(self):
        self.app.client.serial = "OLD"
        self.app.client.model = "OldModel"
        self.app.launch_component = "com.example.app/.MainActivity"
        self.app._sync_controls()
        self.assertEqual(str(self.app.btn_launch.cget("state")), "normal")
        self.app._detect_failed("boom")
        self.assertIsNone(self.app.client.serial)
        self.assertEqual(self.app.client.model, "")
        self.assertEqual(str(self.app.btn_launch.cget("state")), "disabled")
        self.assertEqual(self.app.lbl_dev.cget("text"), "—")

    def test_launch_requires_serial_even_with_component(self):
        self.app.launch_component = "com.example.app/.MainActivity"
        self.app.client.serial = None
        self.app._sync_controls()
        self.assertEqual(str(self.app.btn_launch.cget("state")), "disabled")
        self.app.client.serial = "CAR"
        self.app._sync_controls()
        self.assertEqual(str(self.app.btn_launch.cget("state")), "normal")

    def test_applist_close_during_load_keeps_busy_until_worker_ends(self):
        gate = threading.Event()
        seen = {}

        class FakeClient:
            serial = "CAR"
            model = "CS11"

            def list_apps(self, **kwargs):
                seen["cancel"] = kwargs.get("cancel_event")
                gate.wait(3)
                return []

        self.app.client = FakeClient()
        with mock.patch.object(m.AppListWindow, "refresh", lambda self: None):
            win = m.AppListWindow(self.app)
        win.app.client = self.app.client
        win.refresh = types.MethodType(m.AppListWindow.refresh, win)
        # 重新绑定后调用真实 refresh：需要恢复被 patch 的类方法
        m.AppListWindow.refresh(win)
        self.assertTrue(self.app.busy)
        win._close()
        self.assertTrue(seen["cancel"].is_set())
        self.assertTrue(self.app.busy)     # 关窗不得提前释放
        gate.set()
        self.assertTrue(pump_until(self.root, lambda: not self.app.busy))

    def test_applist_close_during_uninstall_keeps_busy_until_worker_ends(self):
        gate = threading.Event()

        class FakeClient:
            serial = "CAR"
            model = "CS11"

            def uninstall(self, pkg):
                gate.wait(3)
                return True

            def invalidate_label(self, pkg):
                pass

        self.app.client = FakeClient()
        with mock.patch.object(m.AppListWindow, "refresh", lambda self: None):
            win = m.AppListWindow(self.app)
        win.pkg_var.set("com.example.app")
        with mock.patch.object(m.messagebox, "askyesno", return_value=True):
            win.uninstall()
        self.assertTrue(self.app.busy)
        win._close()
        self.assertTrue(self.app.busy)     # 关窗后任务结束前保持互斥
        gate.set()
        self.assertTrue(pump_until(self.root, lambda: not self.app.busy))

    def test_shell_close_during_command_keeps_busy_until_worker_ends(self):
        gate = threading.Event()

        class FakeClient:
            serial = "CAR"
            model = "CS11"

            def shell_cmd(self, cmd, timeout=120):
                gate.wait(3)
                return 0, "ok"

        self.app.client = FakeClient()
        self.app.busy = False
        with mock.patch.object(
            m.ShellWindow, "refresh_lynk_state", lambda self: None
        ):
            win = m.ShellWindow(self.app)
        win.cmd_var.set("getprop ro.product.model")
        win.on_run()
        self.assertTrue(self.app.busy)
        win._close()
        self.assertTrue(self.app.busy)
        gate.set()
        self.assertTrue(pump_until(self.root, lambda: not self.app.busy))

    def test_link_diag_close_during_fix_keeps_busy_until_worker_ends(self):
        gate = threading.Event()

        class FakeClient:
            serial = "CAR"
            model = "CS11"

            def fix_usb_binding(self):
                gate.wait(3)
                return True, {"persist_vendor": "adb", "persist_sys": "adb",
                              "risky": False, "reason": ""}

        self.app.client = FakeClient()
        with mock.patch.object(
            m.LinkDiagWindow, "refresh", lambda self: None
        ):
            win = m.LinkDiagWindow(self.app)
        win._run_fix()
        self.assertTrue(self.app.busy)
        win._close()
        self.assertTrue(self.app.busy)
        gate.set()
        self.assertTrue(pump_until(self.root, lambda: not self.app.busy))

    def test_lynk_grant_runs_in_background_and_holds_busy(self):
        gate = threading.Event()
        calls = []

        class FakeClient:
            serial = "CAR"
            model = "CS11"

            def shell_cmd(self, cmd, timeout=120):
                calls.append(cmd)
                gate.wait(3)
                if m.LYNK_PROBE_MARK in cmd:
                    return (
                        0,
                        "REQUEST_INSTALL_PACKAGES: allow\n"
                        + m.LYNK_PROBE_MARK
                        + "\nandroid.permission.WRITE_SECURE_SETTINGS: granted=true\n",
                    )
                return 0, ""

        self.app.client = FakeClient()
        with mock.patch.object(
            m.ShellWindow, "refresh_lynk_state", lambda self: None
        ):
            win = m.ShellWindow(self.app)
        started = time.time()
        win.on_lynk_grant()
        self.assertLess(time.time() - started, 0.5)
        self.assertTrue(self.app.busy)
        gate.set()
        self.assertTrue(pump_until(self.root, lambda: not self.app.busy))
        # 授权命令与回读校验都在后台线程里完成
        self.assertEqual(len(calls), 2)
        self.assertIn(m.LYNK_GRANT_CMD, calls[0])
        self.assertIn(m.LYNK_PROBE_MARK, calls[1])
        win._close()

    def test_theme_rebuild_keeps_toplevel_geometry_and_log_history(self):
        self.app.log("alpha-log")
        self.root.deiconify()
        self.root.update()
        self.root.geometry("920x700+120+90")
        self.root.update()
        before_geometry = self.root.geometry()
        top = m.tk.Toplevel(self.root)
        top.withdraw()
        old_bg, old_fg = m.BG, m.FG
        child = m.tk.Frame(top, bg=old_bg)
        lbl = m.tk.Label(child, text="x", bg=old_bg, fg=old_fg)
        old_dark = m.IS_DARK
        try:
            with mock.patch.object(m, "detect_dark_mode", return_value=not old_dark):
                self.app._on_focus_check_theme()
            new_theme = m.THEMES["dark" if not old_dark else "light"]
            self.assertTrue(top.winfo_exists())
            self.assertEqual(self.app.root.geometry(), before_geometry)
            self.assertEqual(len(self.app._log_history), 1)
            text = self.app.logbox.get("1.0", "end")
            self.assertEqual(text.count("alpha-log"), 1)
            self.assertEqual(child.cget("bg").lower(), new_theme["BG"].lower())
            self.assertEqual(lbl.cget("fg").lower(), new_theme["FG"].lower())
        finally:
            m.set_theme_globals(old_dark)
            m.IS_DARK = old_dark
            top.destroy()


if __name__ == "__main__":
    unittest.main()
