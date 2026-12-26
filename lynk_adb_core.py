# -*- coding: utf-8 -*-
"""lynk-adb-tool 核心层：adb 封装、设备列表解析、APK 元数据解析与工具路径查找。"""
import concurrent.futures
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import zipfile

REMOTE_APK = "/data/local/tmp/upload.apk"

LABEL_WORKERS = 4
PKG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")
ACTIVITY_RE = re.compile(r"^\.?[A-Za-z_][A-Za-z0-9_$]*(\.[A-Za-z0-9_$]+)*$")


def is_valid_package(pkg: str) -> bool:
    return bool(PKG_RE.fullmatch(pkg or ""))


def is_valid_component(component: str) -> bool:
    pkg, sep, activity = (component or "").partition("/")
    return bool(sep) and is_valid_package(pkg) and bool(ACTIVITY_RE.fullmatch(activity))


def parse_apk_metadata(aapt2_path: str, apk_path: str):
    """调用 aapt2 解析包名与启动入口，返回 (pkg, component)。

    入口名仍按 Android 组件格式二次校验，防止异常 manifest 把 shell 元字符带进
    `am start -n`。入口不合规时只丢弃入口，包名仍可用于覆盖安装判断。
    """
    p = subprocess.run(
        [aapt2_path, "dump", "badging", apk_path],
        capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    out = p.stdout or ""
    if p.returncode != 0:
        return "", ""
    m = re.search(r"package: name='([^']+)'", out)
    if not m:
        return "", ""
    pkg = m.group(1).strip()
    if not is_valid_package(pkg):
        raise ValueError(f"包名不合法：{pkg!r}")
    a = re.search(r"launchable-activity: name='([^']+)'", out)
    component = ""
    if a:
        candidate = f"{pkg}/{a.group(1).strip()}"
        if is_valid_component(candidate):
            component = candidate
    return pkg, component


def split_command_line(cmd: str):
    """按 Windows 命令行规则拆分 adb 子命令，保留本地路径里的反斜杠。"""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        shell32.CommandLineToArgvW.argtypes = [
            wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)
        ]
        shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
        kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
        kernel32.LocalFree.restype = wintypes.HLOCAL
        argc = ctypes.c_int(0)
        argv = shell32.CommandLineToArgvW(cmd, ctypes.byref(argc))
        if not argv:
            raise ValueError(
                f"命令解析失败：Win32 error {ctypes.get_last_error()}"
            )
        try:
            return [argv[i] for i in range(argc.value)]
        finally:
            kernel32.LocalFree(ctypes.cast(argv, wintypes.HLOCAL))
    return shlex.split(cmd)


def app_dir() -> str:
    """源码运行时是 .py 所在目录；PyInstaller 打包后是 exe 所在目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


APP_DIR = app_dir()


def enable_dpi_awareness():
    """声明 DPI 感知：高缩放屏上字体由系统按矢量渲染，不再被拉伸发糊。
    必须在创建 tk.Tk() 之前调用。用 system-aware（1），tkinter 对
    per-monitor 的 WM_DPICHANGED 支持不好，跨屏拖动会乱。"""
    if os.name != "nt":
        return
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def asset_path(*parts) -> str:
    """资源文件路径：源码运行时在 APP_DIR，PyInstaller 打包后在 _MEIPASS。"""
    for base in (APP_DIR, getattr(sys, "_MEIPASS", APP_DIR)):
        p = os.path.join(base, *parts)
        if os.path.isfile(p):
            return p
    return ""


def window_icon():
    """窗口图标路径：源码运行在 assets/，打包后在 _internal/assets/。"""
    return asset_path("assets", "icon.ico")


def apply_window_icon(window):
    """给窗口挂自定义图标；找不到图标文件时静默跳过（保留默认）。"""
    p = window_icon()
    if p:
        try:
            window.iconbitmap(p)
        except Exception:
            pass


ADB_CANDIDATES = [
    os.path.join(APP_DIR, "tools", "adb", "adb.exe"),
    os.path.join(APP_DIR, "tools", "platform-tools", "adb.exe"),
    os.path.expandvars(r"%ANDROID_HOME%\platform-tools\adb.exe"),
    os.path.expandvars(r"%ANDROID_SDK_ROOT%\platform-tools\adb.exe"),
    os.path.expandvars(r"%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe"),
]


def find_adb() -> str:
    env = os.environ.get("LYNK_ADB", "").strip()
    if env and os.path.isfile(env):
        return env
    for p in ADB_CANDIDATES:
        if p and os.path.isfile(p):
            return p
    # PATH 兜底
    for d in os.environ.get("PATH", "").split(os.pathsep):
        for name in ("adb.exe", "adb"):
            cand = os.path.join(d, name)
            if os.path.isfile(cand):
                return cand
    return "adb"


def find_aapt2() -> str:
    """从 SDK build-tools 里找最新的 aapt2，用来解析包名。
    查找顺序：环境变量 LYNK_AAPT2 → 程序自带 tools\\aapt2 → 各 SDK 的 build-tools 最新版。"""
    env = os.environ.get("LYNK_AAPT2", "").strip()
    if env and os.path.isfile(env):
        return env

    local = os.path.join(APP_DIR, "tools", "aapt2", "aapt2.exe")
    if os.path.isfile(local):
        return local

    sdk_roots = [
        os.path.expandvars(r"%ANDROID_HOME%"),
        os.path.expandvars(r"%ANDROID_SDK_ROOT%"),
        os.path.expandvars(r"%LOCALAPPDATA%\Android\Sdk"),
    ]
    # 顺带按「adb 所在目录的父级 / 同级」推测，覆盖 SDK 被改名或放在非标准盘的情况
    adb = find_adb()
    if os.path.isfile(adb):
        adb_dir = os.path.dirname(adb)
        sdk_roots.append(os.path.dirname(adb_dir))           # <sdk>/platform-tools
        sdk_roots.append(os.path.join(os.path.dirname(adb_dir), "sdk"))

    best, best_ver = "", (-1, -1, -1)
    for root in sdk_roots:
        if not root:
            continue
        bt = os.path.join(root, "build-tools")
        if not os.path.isdir(bt):
            continue
        for ver in os.listdir(bt):
            exe = os.path.join(bt, ver, "aapt2.exe")
            if not os.path.isfile(exe):
                continue
            try:
                key = tuple(int(x) for x in ver.split(".")[:3])
            except Exception:
                continue  # 跳过 36.0.0-rc1 之类
            key = key + (0,) * (3 - len(key))
            if key > best_ver:
                best, best_ver = exe, key
    return best


# adb devices 行尾可能出现的合法状态词；用来挡掉 daemon 提示行等噪声
DEVICE_STATES = {
    "device", "offline", "unauthorized", "authorizing", "connecting",
    "bootloader", "recovery", "rescue", "sideload", "host", "no", "unknown",
}


def parse_devices(out: str):
    """解析 `adb devices` 输出 → [(serial, state), ...]。

    adb 启动守护进程时会往输出里掺 `* daemon not running...` / `* daemon started
    successfully`，另外还有 `List of devices attached` 表头。这些行不能当成设备，
    否则会冒出 serial 为 "*" 的幽灵设备，导致误弹设备选择框。
    """
    rows = []
    for line in out.splitlines():
        line = line.strip()
        if not line or line.startswith("*") or line.startswith("List of devices"):
            continue
        if "daemon" in line:
            continue
        parts = line.split()
        if len(parts) < 2 or parts[1] not in DEVICE_STATES:
            continue
        rows.append((parts[0], parts[1]))
    return rows


class AdbClient:
    """带自动重连的 adb 封装。所有方法阻塞，必须放后台线程跑。"""

    def __init__(self, adb_path: str, log, aapt2: str = "", cache_file: str = None):
        self.adb = adb_path
        self.log = log
        self.aapt2 = aapt2
        self.serial = None
        self.model = ""          # 当前目标设备型号（卸载确认时展示，防打错设备）
        self.label_cache = {}    # {包名: 应用名}，落盘到 label_cache.json，重开秒出
        self.cache_file = cache_file or os.path.join(APP_DIR, "label_cache.json")
        self._cache_lock = threading.Lock()
        self._health_lock = threading.Lock()
        self._load_label_cache()

    def _load_label_cache(self):
        try:
            if os.path.isfile(self.cache_file):
                with open(self.cache_file, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self.label_cache = {
                        k: v for k, v in data.items()
                        if isinstance(k, str) and isinstance(v, str) and v
                    }
        except Exception:
            self.label_cache = {}

    def _cache_get(self, pkg: str):
        with self._cache_lock:
            return self.label_cache.get(pkg)

    def _cache_set(self, pkg: str, label: str):
        with self._cache_lock:
            self.label_cache[pkg] = label

    def save_label_cache(self):
        with self._cache_lock:
            data = dict(self.label_cache)
        tmp = ""
        try:
            parent = os.path.dirname(self.cache_file) or "."
            os.makedirs(parent, exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                prefix=".label_cache_", suffix=".tmp", dir=parent
            )
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, self.cache_file)
            tmp = ""
        except Exception:
            pass
        finally:
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def invalidate_label(self, pkg: str):
        with self._cache_lock:
            removed = self.label_cache.pop(pkg, None) is not None
        if removed:
            self.save_label_cache()
        return removed

    # ---------- 低层 ----------
    @staticmethod
    def _spawn(cmd, timeout):
        try:
            p = subprocess.run(
                cmd, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except subprocess.TimeoutExpired:
            return -1, "命令超时"
        except FileNotFoundError:
            return -1, f"找不到 adb：{cmd[0]}"
        except Exception as e:
            return -1, str(e)

    def _run(self, args, timeout=60):
        cmd = [self.adb] + args
        if self.serial:
            cmd[1:1] = ["-s", self.serial]
        return self._spawn(cmd, timeout)

    def _run_global(self, args, timeout=60):
        """执行不需要 -s 的 adb 全局命令（devices / kill-server / start-server）。"""
        return self._spawn([self.adb] + args, timeout)

    @staticmethod
    def _is_link_error(out: str) -> bool:
        """只匹配 adb 链路层的完整错误短语，避免把正常输出误判成断链。"""
        out = out.strip()
        phrases = (
            "error: closed",          # 传输被关闭（车机 adbd 常见）
            "error: device",          # error: device offline / device not found
            "device offline",
            "offline device",
            "no devices",             # no devices/emulators found
            "no emulators found",
            "cannot connect",
        )
        return any(p in out for p in phrases)

    def _restart_server(self):
        self._run_global(["kill-server"], timeout=15)
        time.sleep(1)
        self._run_global(["start-server"], timeout=20)

    def _wait_devices(self, seconds=24, serial=None):
        """轮询设备列表直到目标设备上线或超时。返回 {serial: state}。"""
        deadline = time.monotonic() + seconds
        states = {}
        while time.monotonic() < deadline:
            code, out = self._run_global(["devices"], timeout=15)
            states = dict(parse_devices(out))
            if serial:
                if states.get(serial) in ("device", "unauthorized"):
                    return states
            elif "device" in states.values():
                return states
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(2, remaining))
        return states

    def _health(self):
        """恢复 adb 链路。先温和处理（不动 adb server，避免殃及其他 adb 工作流），
        目标掉线或服务器无设备时才 kill-server。返回 (ok, 信息)。"""
        # 标签读取是并发跑的，多个请求同时遇到断链时只允许一个线程做恢复，
        # 其余线程等它结束后重新查设备状态，避免并发 kill-server。
        with self._health_lock:
            return self._health_locked()

    def _health_locked(self):
        states = dict(self.list_devices())

        # 1) 目标设备仍在线：温和重置该传输通道即可
        if self.serial and states.get(self.serial) == "device":
            self._run(["reconnect"], timeout=10)
            time.sleep(1)
            return True, f"{self.serial} 在线（已温和重连）"

        # 1.5) 目标未授权/正在连接：重启 server 不会改善，反而打断其他设备
        target_state = states.get(self.serial) if self.serial else None
        if target_state == "unauthorized":
            return False, "设备未授权：看车机屏幕点「允许 USB 调试」，勾选「一律允许」"
        if target_state in ("authorizing", "connecting"):
            return False, "设备正在完成 USB 调试授权，请稍候再点「重新检测」"

        # 2) 没有指定目标且有任何在线设备：直接可用（由上层选择流程决定目标）
        if "device" in states.values() and not self.serial:
            return True, "、".join(f"{s}({st})" for s, st in states.items())

        # 3) 目标 offline：重启 server 并等待恢复
        if self.serial and states.get(self.serial) == "offline":
            self._restart_server()
            states = self._wait_devices(serial=self.serial)
            if states.get(self.serial) == "device":
                return True, f"{self.serial} 已恢复"
            if states.get(self.serial) == "unauthorized":
                return False, "设备未授权：看车机屏幕点「允许 USB 调试」，勾选「一律允许」"
            return False, "设备 offline：拔插 USB 或重启车机再试"

        # 4) 没有任何在线设备：server 可能卡死，重启后等待
        self._restart_server()
        states = (
            self._wait_devices(serial=self.serial)
            if self.serial else self._wait_devices()
        )
        if self.serial:
            if states.get(self.serial) == "device":
                return True, f"{self.serial} 已恢复"
        elif "device" in states.values():
            return True, "、".join(f"{s}({st})" for s, st in states.items())
        if "unauthorized" in states.values():
            return False, "设备未授权：看车机屏幕点「允许 USB 调试」，勾选「一律允许」"
        if "offline" in states.values():
            return False, "设备 offline：拔插 USB 或重启 adb（本工具已重试过），换一个车机 USB 口"
        return False, "未检测到设备（检查 USB 线与开发者选项里的 USB 调试）"

    # ---------- 对外 ----------
    def list_devices(self):
        """[(serial, state), ...]"""
        code, out = self._run_global(["devices"], timeout=15)
        return parse_devices(out)

    def query_model(self, serial: str):
        """查询指定设备的型号。返回 (型号, 是否领克车机)。"""
        code, out = self._spawn(
            [self.adb, "-s", serial, "shell",
             "getprop ro.product.model; getprop ro.product.manufacturer"],
            timeout=20,
        )
        lines = [l.strip() for l in out.splitlines() if l.strip()]
        model = lines[0] if lines else ""
        manu = lines[1].lower() if len(lines) > 1 else ""
        is_lynk = bool(re.search(r"CS\d+", model)) or "geely" in manu or "ecarx" in manu
        return model or "未知型号", is_lynk

    def run_retry(self, args, timeout=120, retries=3):
        """执行 adb 命令；链路错误时自动重连重试。"""
        last = ""
        for i in range(retries):
            code, out = self._run(args, timeout=timeout)
            if not self._is_link_error(out):
                return code, out
            last = out.strip().splitlines()[-1] if out.strip() else "未知链路错误"
            if i < retries - 1:
                self.log(f"⚠ 链路中断（{last}），第 {i + 1} 次自动重连…")
                ok, _ = self._health()
                if not ok:
                    return -1, "车机未连接"
        return -1, last

    def device_info(self):
        code, out = self.run_retry(
            ["shell", "getprop ro.product.model; getprop ro.build.version.release"],
            timeout=30, retries=2,
        )
        if code != 0 or self._is_link_error(out):
            return ""
        lines = [l.strip() for l in out.splitlines() if l.strip()]
        if len(lines) >= 2:
            return f"{lines[0]} · Android {lines[1]}"
        if len(lines) == 1 and not lines[0].lower().startswith(("error", "failure")):
            return lines[0]
        return ""

    def _pm_paths(self, flag: str):
        """pm list packages -f：一次拿全部包的 APK 路径，省掉每包一次 pm path。"""
        _, out = self.run_retry(
            ["shell", "pm", "list", "packages", "-f", flag],
            timeout=60, retries=2,
        )
        paths = {}
        for line in out.splitlines():
            if not line.startswith("package:"):
                continue
            body = line.split(":", 1)[1].strip()
            if "=" in body:
                apk, pkg = body.rsplit("=", 1)
                paths[pkg.strip()] = apk.strip()
        return paths

    def list_apps(self, include_system=False, progress=None, cancel_event=None):
        """返回 [(应用名, 包名, 用户/系统), ...]。

        每个包要 2-3 次 adb 往返才能取到应用名，串行跑 100 个应用要几分钟；
        用少量并发取 label，兼顾速度与单条 USB 链路的稳定性。结果按包名排序。
        """
        user_paths = self._pm_paths("-3")
        system_paths = self._pm_paths("-s") if include_system else {}
        packages = sorted(set(user_paths) | set(system_paths))
        total = len(packages)
        labels = {}
        done = 0
        lock = threading.Lock()

        def work(pkg: str) -> str:
            nonlocal done
            label = ""
            canceled = cancel_event is not None and cancel_event.is_set()
            if not canceled:
                label = self._cache_get(pkg)
                if label is None:
                    label = self.package_label(pkg, user_paths.get(pkg)
                                               or system_paths.get(pkg))
                    if label:
                        self._cache_set(pkg, label)
            with lock:
                done += 1
                if progress and not (cancel_event is not None
                                     and cancel_event.is_set()):
                    progress(done, total, pkg)
            return label

        with concurrent.futures.ThreadPoolExecutor(max_workers=LABEL_WORKERS) as pool:
            futures = {pool.submit(work, pkg): pkg for pkg in packages}
            for fut in concurrent.futures.as_completed(futures):
                pkg = futures[fut]
                try:
                    labels[pkg] = fut.result()
                except Exception:
                    labels[pkg] = ""

        self.save_label_cache()
        rows = []
        for pkg in packages:
            kind = "系统" if pkg in system_paths else "用户"
            rows.append((labels.get(pkg) or "—", pkg, kind))
        return rows

    def package_label(self, pkg: str, apk_path: str = None) -> str:
        """用 AndroidManifest + resources.arsc 生成 mini APK，取应用名。"""
        if not self.aapt2:
            return ""

        apk = apk_path or ""
        if not apk:
            _, out = self.run_retry(
                ["shell", "pm", "path", pkg], timeout=30, retries=1
            )
            for line in out.splitlines():
                if line.startswith("package:") and line.rstrip().endswith("base.apk"):
                    apk = line.split(":", 1)[1].strip()
                    break
            if not apk:
                for line in out.splitlines():
                    if line.startswith("package:"):
                        apk = line.split(":", 1)[1].strip()
                        break
        if not apk:
            return ""

        with tempfile.TemporaryDirectory(prefix="lynk_label_") as td:
            local_manifest = os.path.join(td, "AndroidManifest.xml")
            local_res = os.path.join(td, "resources.arsc")
            mini = os.path.join(td, "mini.apk")

            def make_mini_label():
                try:
                    if os.path.isfile(mini):
                        os.remove(mini)
                    with zipfile.ZipFile(mini, "w", zipfile.ZIP_DEFLATED) as z:
                        z.write(local_manifest, "AndroidManifest.xml")
                        z.write(local_res, "resources.arsc")
                    return self._aapt_label(mini)
                except Exception:
                    return ""

            # 优先用 exec-out 直接把两份资源流到本地，省掉设备端落盘与清理
            if (self._exec_out_file(
                    ["unzip", "-p", apk, "AndroidManifest.xml"], local_manifest)
                    and self._exec_out_file(
                        ["unzip", "-p", apk, "resources.arsc"], local_res)):
                label = make_mini_label()
                if label:
                    return label

            # 兼容不支持 exec-out 或中途失败的设备：退回 shell 落盘 + pull
            # 设备端临时文件名必须唯一：取标签是并发跑的，避免各线程互踩
            safe_pkg = re.sub(r"[^0-9A-Za-z._-]", "_", pkg)[:40]
            tag = f"{safe_pkg}_{threading.get_ident()}"
            remote_manifest = f"/data/local/tmp/lynk_{tag}_m.xml"
            remote_res = f"/data/local/tmp/lynk_{tag}_r.arsc"
            extract = (
                f"unzip -p '{apk}' AndroidManifest.xml > '{remote_manifest}' 2>/dev/null; "
                f"unzip -p '{apk}' resources.arsc > '{remote_res}' 2>/dev/null"
            )
            self.run_retry(["shell", extract], timeout=60, retries=1)
            try:
                if self._pull_quiet(remote_manifest, local_manifest) and \
                        self._pull_quiet(remote_res, local_res):
                    label = make_mini_label()
                    if label:
                        return label

                # 少数设备没有 unzip：退回拉完整 base.apk
                full = os.path.join(td, "base.apk")
                if self._pull_quiet(apk, full):
                    return self._aapt_label(full)
                return ""
            finally:
                self._run(
                    ["shell", f"rm -f '{remote_manifest}' '{remote_res}'"],
                    timeout=10,
                )

    def _exec_out_file(self, args, local: str, timeout=60) -> bool:
        """用 adb exec-out 把二进制输出直接写到本地文件（不经过设备端临时文件）。"""
        cmd = [self.adb]
        if self.serial:
            cmd += ["-s", self.serial]
        cmd += ["exec-out"] + list(args)
        try:
            with open(local, "wb") as f:
                p = subprocess.run(
                    cmd, stdout=f, stderr=subprocess.PIPE, timeout=timeout,
                    creationflags=(
                        subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                    ),
                )
            if p.returncode == 0 and os.path.isfile(local) and os.path.getsize(local) > 0:
                return True
        except Exception:
            pass
        try:
            if os.path.isfile(local):
                os.remove(local)
        except OSError:
            pass
        return False

    def _pull_quiet(self, remote: str, local: str) -> bool:
        code, _ = self.run_retry(
            ["pull", remote, local], timeout=180, retries=1
        )
        return code == 0 and os.path.isfile(local) and os.path.getsize(local) > 0

    def _aapt_label(self, apk: str) -> str:
        try:
            p = subprocess.run(
                [self.aapt2, "dump", "badging", apk],
                capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except Exception:
            return ""
        default = ""
        for line in (p.stdout or "").splitlines():
            if line.startswith("application-label-zh-CN:"):
                return line.split(":", 1)[1].strip().strip("'")
            if line.startswith("application-label-zh:"):
                default = line.split(":", 1)[1].strip().strip("'")
            elif line.startswith("application-label:") and not default:
                default = line.split(":", 1)[1].strip().strip("'")
        return default

    def push(self, local_apk, progress=None):
        """上传 APK。progress 回调传 0~100 整数百分比（解析 adb push 自带的
        `[ 45%]` 输出），失败时清理设备端残留的半截文件。

        这里刻意不再用 `adb shell stat` 轮询设备端大小：progress 回调传的是
        真实的传输百分比，且不会在本就不稳的 USB 链路上再开一条并发通道。
        """
        size = os.path.getsize(local_apk)
        self.log(f"上传 {os.path.basename(local_apk)}（{size / 1048576:.1f} MB）→ {REMOTE_APK}")

        cmd = [self.adb]
        if self.serial:
            cmd[1:1] = ["-s", self.serial]
        cmd += ["push", local_apk, REMOTE_APK]

        last_err = ""
        for attempt in range(3):
            try:
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace",
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            except Exception as e:
                last_err = f"启动 adb 失败：{e}"
                break
            chunks = []
            last_pct = [-1]
            timed_out = False

            def pump():
                """边读边解析进度，同时把管道排空（否则输出多了会卡住 adb）。"""
                tail = ""
                while True:
                    chunk = proc.stdout.read(256) if proc.stdout else ""
                    if not chunk:
                        break
                    chunks.append(chunk)
                    tail = (tail + chunk)[-200:]
                    hit = None
                    for m in re.finditer(r"\[\s*(\d{1,3})%\]", tail):
                        hit = int(m.group(1))
                    if hit is not None and hit != last_pct[0]:
                        last_pct[0] = hit
                        if progress:
                            progress(min(99, hit))

            reader = threading.Thread(target=pump, daemon=True)
            reader.start()
            try:
                proc.wait(timeout=600)
            except subprocess.TimeoutExpired:
                timed_out = True
                proc.kill()
                try:
                    proc.wait(timeout=10)
                except Exception:
                    pass
            finally:
                reader.join(timeout=5)

            if proc.returncode == 0:
                # 设备端核对大小，防止半截文件被当成装好了
                remote_size = self._remote_size(REMOTE_APK)
                if remote_size == size:
                    if progress:
                        progress(100)
                    self.log("✓ 上传完成（设备端大小校验通过）")
                    return True
                detail = (
                    "读取不到设备端文件大小"
                    if remote_size is None
                    else f"设备端 {remote_size} 字节 / 本地 {size} 字节"
                )
                self.log(f"✗ 上传校验失败：{detail}")
                self.cleanup_remote(REMOTE_APK)
                if attempt < 2:
                    self.log(f"⚠ 第 {attempt + 1} 次上传校验未通过，重新上传…")
                    continue
                return False

            if timed_out:
                last_err = "传输超时（600 秒）"
                break
            last_err = "".join(chunks).strip()
            last_err = last_err.splitlines()[-1] if last_err else f"exit={proc.returncode}"
            if not self._is_link_error(last_err) or attempt == 2:
                break
            self.log(f"⚠ 链路中断（{last_err}），第 {attempt + 1} 次自动重连…")
            ok, _ = self._health()
            if not ok:
                break

        self.log(f"✗ 上传失败：{last_err}")
        self.cleanup_remote(REMOTE_APK)   # 清掉半截残留
        return False

    def _remote_size(self, remote: str):
        """读取设备端文件大小；stat/wc 都失败时返回 None，由调用方按校验失败处理。"""
        for cmd in (f"stat -c %s {remote}", f"wc -c < {remote}"):
            code, out = self.run_retry(
                ["shell", cmd], timeout=30, retries=2
            )
            for line in (out or "").splitlines():
                text = line.strip()
                if text.isdigit():
                    return int(text)
        return None

    @staticmethod
    def _fail_reason(text: str) -> str:
        m = re.search(r"Failure\s*\[([^\]]+)\]", text)
        if m:
            return m.group(1)
        return text.splitlines()[-1] if text else "未知原因"

    def _pm_install(self):
        """关键：命令字符串里不能出现连续的 install，用 ins''tall 绕过 adbd 过滤。"""
        _, out = self.run_retry(
            ["shell", "pm ins''tall -r " + REMOTE_APK], timeout=300, retries=3
        )
        return out.strip()

    def install(self, pkg=""):
        self.log("开始安装（已启用 install 过滤绕过）…")
        text = self._pm_install()
        if "Success" in text:
            self.log("✓ 安装成功")
            return True, ""
        reason = self._fail_reason(text)

        # 重签名包必然踩这个：签名与已装版本不同，必须先卸旧版。
        # 自动重试一次，避免在车边手动来回点。
        if pkg and "UPDATE_INCOMPATIBLE" in reason:
            self.log("⚠ 签名与已装版本不同（重签名包的正常现象），先卸载旧版再装…")
            if self.uninstall(pkg, quiet=True):
                text = self._pm_install()
                if "Success" in text:
                    self.log(f"✓ 卸载旧版后安装成功（{pkg}）")
                    return True, ""
                self.log(f"✗ 旧版已卸载，但安装仍失败：{self._fail_reason(text)}")
                self.log("⚠ 当前车机上已没有该应用，需要时用 rollback 装回官方原包")
                return False, self._fail_reason(text)

        self.log(f"✗ 安装失败：{reason}")
        return False, reason

    def uninstall(self, pkg, quiet=False):
        # 包名要拼进 shell 命令，先做白名单校验：aapt2 解析出的字符串若不合法，
        # 像 "x; rm -rf /" 这种会被带到设备端执行。
        if not is_valid_package(pkg or ""):
            self.log(f"✗ 包名不合法，已拒绝执行：{pkg!r}")
            return False
        if not quiet:
            self.log(f"卸载 {pkg} …")
        code, out = self.run_retry(
            ["shell", "pm unin''stall '" + pkg + "'"], timeout=120, retries=2
        )
        ok = "Success" in out or "not installed" in out.lower()
        if ok:
            if not quiet:
                self.log(f"✓ 已卸载 {pkg}")
        else:
            self.log(f"✗ 卸载失败：{out.strip().splitlines()[-1] if out.strip() else '无输出'}")
        return ok

    def logcat(self, lines=1500):
        """抓最近若干行日志（先落设备文件再拉，避免 USB 大输出断链）。"""
        self.log(f"抓取日志（最近 {lines} 行）…")
        remote = f"/data/local/tmp/lc_{time.time_ns()}.txt"
        cmd = f"logcat -d -t {lines} > {remote}"
        code, out = self.run_retry(["shell", cmd], timeout=120, retries=2)
        if code != 0:
            reason = out.strip().splitlines()[-1] if out.strip() else "无输出"
            self.log(f"✗ 抓取日志失败：{reason}")
            self.cleanup_remote(remote)
            return ""
        _, out = self.run_retry(
            ["shell", f"wc -l {remote}"], timeout=30, retries=2
        )
        self.log(f"设备端日志行数：{out.strip()}")
        return remote

    def cleanup_remote(self, path):
        """拉取完成后清掉设备端临时文件，避免 /data/local/tmp 堆垃圾。"""
        self._run(["shell", f"rm -f '{path}'"], timeout=15)

    def pull(self, remote, local, timeout=300):
        self.log(f"拉取 {remote} → {local}")
        parent = os.path.dirname(local)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = local + ".part"
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except OSError:
            pass
        code, out = self.run_retry(["pull", remote, tmp], timeout=timeout, retries=3)
        if code == 0 and os.path.isfile(tmp):
            try:
                os.replace(tmp, local)
            except OSError as e:
                self.log(f"✗ 保存失败：{e}")
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                return False
            self.log(f"✓ 已保存：{local}（{os.path.getsize(local) / 1024:.0f} KB）")
            return True
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except OSError:
            pass
        self.log(f"✗ 拉取失败：{out.strip().splitlines()[-1] if out.strip() else '无输出'}")
        return False

    # ---------- 导出 APK ----------
    def apk_paths(self, pkg: str):
        """查包的 APK 路径列表。split APK 会返回多个（base + config.xx）。"""
        _, out = self.run_retry(
            ["shell", "pm", "path", pkg], timeout=30, retries=2
        )
        paths = []
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("package:"):
                p = line.split(":", 1)[1].strip()
                if p:
                    paths.append(p)
        return paths

    def pull_apk(self, pkg: str, dest_dir: str, progress=None):
        """导出包的 APK 到电脑目录。返回 (成功与否, 保存路径列表 或 错误信息)。

        split APK（base.apk + config.arm64_v8a.apk 等）会全部拉回，
        命名为 {包名}_{文件原名}，放进 dest_dir。
        """
        if not self.serial:
            return False, "尚未选择设备，请先点「重新检测」"
        # 包名合法性校验（与 uninstall 同一套规则），防止拼接命令被注入
        if not is_valid_package(pkg or ""):
            return False, f"包名不合法：{pkg!r}"

        paths = self.apk_paths(pkg)
        if not paths:
            return False, "查不到 APK 路径（包可能已卸载，或 pm path 无返回）"

        os.makedirs(dest_dir, exist_ok=True)
        pending = []
        used_names = set()
        total = len(paths)
        for i, remote in enumerate(paths, 1):
            raw_name = remote.replace("\\", "/").rstrip("/").split("/")[-1]
            if (not raw_name or raw_name in (".", "..")
                    or not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", raw_name)):
                raw_name = f"split_{i}.apk"
            name = raw_name
            if name in used_names:
                stem, ext = os.path.splitext(raw_name)
                name = f"{stem}_{i}{ext}"
            used_names.add(name)
            local = os.path.join(dest_dir, f"{pkg}_{name}")
            tmp = local + ".part"
            if progress:
                progress(i, total, name)
            # 大 APK 拉取超时放宽到 600s；断链由 run_retry 自动重连重试
            try:
                if os.path.isfile(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            code, out = self.run_retry(["pull", remote, tmp], timeout=600, retries=3)
            if code == 0 and os.path.isfile(tmp) and os.path.getsize(tmp) > 0:
                pending.append((tmp, local))
                continue
            reason = out.strip().splitlines()[-1] if out.strip() else "无输出"
            for part, _ in pending:
                try:
                    if os.path.isfile(part):
                        os.remove(part)
                except OSError:
                    pass
            try:
                if os.path.isfile(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            return False, f"拉取 {name} 失败：{reason}"

        saved = []
        try:
            for tmp, local in pending:
                os.replace(tmp, local)
                saved.append(local)
                size_kb = os.path.getsize(local) / 1024
                self.log(f"✓ 已导出：{local}（{size_kb:.0f} KB）")
        except OSError as e:
            return False, f"保存导出文件失败：{e}"
        finally:
            for tmp, _ in pending:
                try:
                    if os.path.isfile(tmp):
                        os.remove(tmp)
                except OSError:
                    pass

        if progress:
            progress(total, total, "完成")
        return True, saved

    def launch(self, component):
        if not is_valid_component(component):
            self.log(f"✗ 启动入口不合法：{component!r}")
            return False
        self.log(f"启动 {component} …")
        code, out = self.run_retry(
            ["shell", "am start -W -n " + shlex.quote(component)],
            timeout=60, retries=2,
        )
        ok = (
            code == 0
            and "Status: ok" in out
            or (code == 0 and "Warning:" in out
                and "Error" not in out and "Exception" not in out)
        )
        ok = bool(ok)
        if ok:
            self.log("✓ 已启动")
        else:
            self.log(f"✗ 启动失败：{out.strip().splitlines()[-1] if out.strip() else '无输出'}")
        return ok

    # ---------- 自定义命令终端 ----------
    @staticmethod
    def _shield_install(cmd: str) -> str:
        """车机 adbd 会掐掉含 "install" 子串的 shell 命令（返回 error: closed）。
        终端里用户手打的 pm install 同样会踩，这里统一替换成 ins''tall。"""
        return re.sub(r"install", "ins''tall", cmd)

    def shell_cmd(self, cmd: str, timeout=120):
        """在车机内执行一条 shell 命令。返回 (code, 输出)。"""
        cmd = cmd.strip()
        if not cmd:
            return -1, "命令为空"
        if not self.serial:
            return -1, "尚未选择设备，请先点「重新检测」"
        safe = self._shield_install(cmd)
        return self.run_retry(["shell", safe], timeout=timeout, retries=2)

    def adb_cmd(self, cmd: str, timeout=120):
        """执行 adb 自身的子命令（reconnect / version / forward …，面向设备时自动带 -s）。"""
        cmd = cmd.strip()
        if not cmd:
            return -1, "命令为空"
        if cmd[:4].lower() == "adb ":
            cmd = cmd[4:].strip()
        try:
            args = split_command_line(cmd)
        except ValueError as e:
            return -1, f"命令解析失败：{e}"
        if not args:
            return -1, "命令为空"
        # adb shell 后面的部分要原样交给设备端，避免先拆散再拼回去丢引号
        if args[0].lower() == "shell":
            parts = cmd.split(None, 1)
            rest = parts[1].strip() if len(parts) > 1 else ""
            if not rest:
                return -1, "命令为空"
            return self.shell_cmd(rest, timeout=timeout)
        if args[0] == "-s":
            if len(args) < 3:
                return -1, "-s 缺少序列号或子命令"
            given = args[1]
            if self.serial and given != self.serial:
                return -1, f"当前目标设备是 {self.serial}，请去掉命令里的 -s {given}"
            args = args[2:]
        # 只有面向设备的子命令才需要 -s；kill-server/start-server/devices 等带了会报错
        global_cmds = {"kill-server", "start-server", "devices", "version",
                       "help", "connect", "disconnect", "pair", "mdns", "keygen"}
        if not self.serial or args[0].lower() in global_cmds:
            return self._spawn([self.adb] + args, timeout)
        return self.run_retry(args, timeout=timeout, retries=2)

    # ---------- USB 链路稳定性 ----------
    # 这台车机的 USB gadget 功能集默认是 "carplay_carlife,adb"。车上的 CarPlay/CarLife
    # 探测服务会周期性重配 gadget（dmesg 里 USB_STATE=DISCONNECTED→CONNECTED→CONFIGURED
    # 反复刷屏，carplay_cnt 递增），每次重配都会拆掉 adbd 的 FunctionFS 通道
    # （adbd 日志 "UsbFfsConnection being destroyed"），adb 会话立刻断开。
    # 典型现象：Windows 里 USB 硬件一直在，只有 adb 掉线。
    # 把持久配置钉死成 "adb" 后不再被重配，链路稳定。
    # 这台车（CS11 / DesaySV 平台）本身没有 CarPlay 功能，钉死没有副作用。
    CARPLAY_CONFIG = "carplay_carlife,adb"
    ADB_ONLY_CONFIG = "adb"

    def usb_binding(self):
        """读 USB 配置，判断是否存在被周期性重配导致 adb 掉线的风险。"""
        code, out = self.run_retry(
            ["shell", "getprop persist.vendor.usb.config; "
                       "getprop persist.sys.usb.config; "
                       "getprop sys.usb.config; getprop sys.usb.state"],
            timeout=30, retries=2,
        )
        lines = [l.strip() for l in (out or "").splitlines()]
        while len(lines) < 4:
            lines.append("")
        info = {
            "persist_vendor": lines[0],
            "persist_sys": lines[1],
            "sys_config": lines[2],
            "sys_state": lines[3],
            "risky": False,
            "reason": "",
        }
        persisted = f"{info['persist_vendor']} {info['persist_sys']}".lower()
        if "carplay" in persisted or "carlife" in persisted:
            info["risky"] = True
            info["reason"] = ("USB 功能集含 carplay_carlife：车载探测服务会周期性重配 USB，"
                              "每次重配都会拆掉 adbd 通道 → adb 掉线（USB 硬件仍在）")
        elif (info["persist_vendor"] != self.ADB_ONLY_CONFIG
              or info["persist_sys"] != self.ADB_ONLY_CONFIG):
            info["risky"] = True
            info["reason"] = (
                "USB 持久配置不是纯 adb（"
                f"vendor={info['persist_vendor'] or '空'}, "
                f"sys={info['persist_sys'] or '空'}），可能被其他服务改写"
            )
        return info

    def fix_usb_binding(self):
        """把 USB 持久配置钉死为纯 adb，消除周期性重配导致的掉线。"""
        self.log("正在修复 USB 链路配置（钉死为 adb）…")
        self.run_retry(["shell", f"setprop persist.vendor.usb.config {self.ADB_ONLY_CONFIG}"],
                       timeout=30, retries=2)
        self.run_retry(["shell", f"setprop persist.sys.usb.config {self.ADB_ONLY_CONFIG}"],
                       timeout=30, retries=2)
        time.sleep(1)
        info = self.usb_binding()
        ok = (info["persist_vendor"] == self.ADB_ONLY_CONFIG
              and info["persist_sys"] == self.ADB_ONLY_CONFIG)
        if ok:
            self.log("✓ USB 配置已钉死为 adb，链路重配已消除，adb 不再周期性掉线")
        else:
            self.log(f"✗ 配置未生效：persist.vendor.usb.config={info['persist_vendor'] or '空'}")
        return ok, info

    def restore_usb_binding(self):
        """还原车机出厂 USB 配置 carplay_carlife,adb（排查其他问题时用）。"""
        self.log("正在还原车机出厂 USB 配置（carplay_carlife,adb）…")
        self.run_retry(["shell", f"setprop persist.vendor.usb.config {self.CARPLAY_CONFIG}"],
                       timeout=30, retries=2)
        self.run_retry(["shell", f"setprop persist.sys.usb.config {self.CARPLAY_CONFIG}"],
                       timeout=30, retries=2)
        time.sleep(1)
        info = self.usb_binding()
        ok = (self.CARPLAY_CONFIG in info["persist_vendor"]
              and self.CARPLAY_CONFIG in info["persist_sys"])
        if ok:
            self.log("✓ 已还原出厂配置；adb 可能重新开始周期性掉线")
        else:
            self.log(f"✗ 还原未生效：persist.vendor.usb.config={info['persist_vendor'] or '空'}")
        return ok, info

    def link_health(self):
        """采集掉线证据：系统运行时长、adbd 启动点、内核里 USB 重配次数。"""
        code, out = self.run_retry(
            ["shell",
             "cat /proc/uptime; getprop ro.boottime.adbd; "
             "if dmesg >/dev/null 2>&1; then "
             "dmesg | grep -c 'USB_STATE=DISCONNECTED' || true; "
             "dmesg | grep -c 'USB_STATE=CONFIGURED' || true; "
             "else echo NA; echo NA; fi"],
            timeout=40, retries=2,
        )
        lines = [l.strip() for l in (out or "").splitlines()]
        while len(lines) < 4:
            lines.append("")
        try:
            uptime = float(lines[0].split()[0])
        except Exception:
            uptime = 0.0
        try:
            adbd_boot = int(float(lines[1])) / 1e9      # ro.boottime.adbd 是纳秒
        except Exception:
            adbd_boot = 0.0
        try:
            disconnects = int(lines[2])
        except Exception:
            disconnects = -1
        try:
            configured = int(lines[3])
        except Exception:
            configured = -1
        return {
            "uptime": uptime,
            "adbd_boot": adbd_boot,
            "disconnects": disconnects,   # -1 = dmesg 读不到（普通 shell 受限）
            "configured": configured,
        }

    def screenshot(self):
        """截图并拉回本地 logs/，返回本地路径。"""
        if not self.serial:
            self.log("✗ 尚未选择设备，请先点「重新检测」")
            return ""
        remote = f"/data/local/tmp/shot_{time.time_ns()}.png"
        self.log("正在截图…")
        code, out = self.run_retry(
            ["shell", f"screencap -p {remote}"], timeout=60, retries=2
        )
        if code != 0:
            reason = out.strip().splitlines()[-1] if out.strip() else "无输出"
            self.log(f"✗ 截图失败：{reason}")
            self.cleanup_remote(remote)
            return ""
        ts = time.strftime("%Y%m%d_%H%M%S") + f"_{time.time_ns() // 1_000_000 % 1000:03d}"
        local = os.path.join(APP_DIR, "logs", f"car_shot_{ts}.png")
        try:
            if self.pull(remote, local):
                return local
            return ""
        finally:
            self.cleanup_remote(remote)
