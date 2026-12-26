# -*- coding: utf-8 -*-
"""
领克车机 ADB 工具
=================
连接领克 CS11（geely_fx11 / Android 11）车机，上传 APK 并安装。

针对这台车机的三个已知坑做了专门处理：
1. adbd 会拒绝任何包含 "install" 子串的 shell 命令 → 用 ins''tall 引号拼接绕过
2. USB 链路不稳（自制线），经常 error: closed / offline → 自动重连重试
3. Git Bash 路径转换 → 本程序直接调 adb，不经过 shell，无此问题

依赖：Python 3.10+ / tkinter（uv python 自带）
"""
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk
# 同时保留原 lynk_adb_tool 模块的公开名字，兼容既有调用与测试
from lynk_adb_core import (
    ACTIVITY_RE,
    ADB_CANDIDATES,
    APP_DIR,
    AdbClient,
    DEVICE_STATES,
    LABEL_WORKERS,
    PKG_RE,
    REMOTE_APK,
    app_dir,
    apply_window_icon,
    asset_path,
    enable_dpi_awareness,
    find_aapt2,
    find_adb,
    is_valid_component,
    is_valid_package,
    parse_apk_metadata,
    parse_devices,
    split_command_line,
    window_icon,
)

APP_TITLE = "领克车机 ADB 工具"
FEEDBACK_EMAIL = "hjd2002@yeah.net"

# 命令终端的预设命令：(按钮名, 模式, 命令)
#   shell = 车机内执行（adb shell xxx）；adb = 本机 adb 子命令；shot = 走特殊流程（截图并拉回本地）
ADB_PRESETS = [
    ("设备信息", "shell", "getprop ro.product.model; getprop ro.build.version.release; "
                          "getprop ro.build.display.id"),
    ("分辨率/密度", "shell", "wm size; wm density"),
    ("电池状态", "shell", "dumpsys battery"),
    ("存储空间", "shell", "df -h /data /sdcard"),
    ("前台应用", "shell", "dumpsys activity activities | grep -E 'mResumedActivity|mFocusedApp'"),
    ("CPU 占用", "shell", "top -n 1 -b -o %CPU,ARGS | head -15"),
    ("内存占用", "shell", "dumpsys meminfo | head -25"),
    ("网络地址", "shell", "ip addr show | grep -E 'inet |state'"),
    ("第三方应用数", "shell", "pm list packages -3 | wc -l"),
    ("最近崩溃", "shell", "logcat -d -b crash -t 80"),
    ("亮屏/息屏", "shell", "input keyevent 26"),
    ("返回桌面", "shell", "input keyevent 3"),
    ("截图到本地", "shot", ""),
    ("重连 adb", "adb", "reconnect"),
    ("adb 版本", "adb", "version"),
]

# ---- Lynk 管家一键授权 ----
# 这台车机的原厂设置里没有「安装未知应用」页面，Lynk 管家要能装 APK
# 必须靠这两条命令授一次（重启不丢，卸载才需重做）：
#   1) appops REQUEST_INSTALL_PACKAGES allow   —— 允许发起安装
#   2) pm grant WRITE_SECURE_SETTINGS          —— 允许自动开启无障碍服务
# 两条都是幂等的，重复执行没有副作用。
LYNK_PKG = "com.duan.lynkmanager"
LYNK_GRANT_CMD = (
    f"appops set {LYNK_PKG} REQUEST_INSTALL_PACKAGES allow"
    f" && pm grant {LYNK_PKG} android.permission.WRITE_SECURE_SETTINGS"
)
# 授权结果自检：一次 shell 往返读回两条权限，用固定分隔符切开再分别判断
LYNK_PROBE_MARK = "__LYNK_SPLIT__"
LYNK_VERIFY_CMD = (
    f"appops get {LYNK_PKG} REQUEST_INSTALL_PACKAGES; "
    f"echo {LYNK_PROBE_MARK}; "
    f"dumpsys package {LYNK_PKG} | grep 'WRITE_SECURE_SETTINGS: granted'"
)

# 主题：跟随 Windows 显示模式（注册表 AppsUseLightTheme，0=深色）
def detect_dark_mode() -> bool:
    k = None
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
        light, _ = winreg.QueryValueEx(k, "AppsUseLightTheme")
        return light == 0
    except Exception:
        return True   # 读不到默认深色
    finally:
        if k is not None:
            try:
                import winreg
                winreg.CloseKey(k)
            except Exception:
                pass

THEMES = {
    "dark": dict(BG="#16181D", PANEL="#1F232B", PANEL2="#262B34", FG="#E8EDF2",
                 FG_DIM="#8A97A5", ACCENT="#01AAFF", ACCENT_FG="#0B0F12",
                 RED="#FF5A5A", AMBER="#FFB020", BORDER="#0B0D10",
                 HOVER="#333B46", HOVER_ACCENT="#4FC3FF"),
    "light": dict(BG="#F2F4F7", PANEL="#FFFFFF", PANEL2="#E9EDF2", FG="#1B1F24",
                  FG_DIM="#5A6470", ACCENT="#01AAFF", ACCENT_FG="#0B0F12",
                  RED="#D94848", AMBER="#A96E00", BORDER="#D8DDE3",
                  HOVER="#DCE2E9", HOVER_ACCENT="#0090D8"),
}
IS_DARK = detect_dark_mode()
_T = THEMES["dark" if IS_DARK else "light"]
BG, PANEL, PANEL2 = _T["BG"], _T["PANEL"], _T["PANEL2"]
FG, FG_DIM = _T["FG"], _T["FG_DIM"]
ACCENT, ACCENT_FG = _T["ACCENT"], _T["ACCENT_FG"]
RED, AMBER, BORDER = _T["RED"], _T["AMBER"], _T["BORDER"]
HOVER, HOVER_ACCENT = _T["HOVER"], _T["HOVER_ACCENT"]


def set_theme_globals(is_dark: bool):
    """运行时切换主题：重赋值全局配色（各窗口重建后生效）。"""
    global BG, PANEL, PANEL2, FG, FG_DIM, ACCENT, ACCENT_FG, RED, AMBER, BORDER, HOVER, HOVER_ACCENT
    _T = THEMES["dark" if is_dark else "light"]
    BG, PANEL, PANEL2 = _T["BG"], _T["PANEL"], _T["PANEL2"]
    FG, FG_DIM = _T["FG"], _T["FG_DIM"]
    ACCENT, ACCENT_FG = _T["ACCENT"], _T["ACCENT_FG"]
    RED, AMBER, BORDER = _T["RED"], _T["AMBER"], _T["BORDER"]
    HOVER, HOVER_ACCENT = _T["HOVER"], _T["HOVER_ACCENT"]


THEME_COLOR_OPTIONS = (
    "background", "foreground", "activebackground", "activeforeground",
    "selectbackground", "selectforeground", "highlightbackground",
    "highlightcolor", "insertbackground", "selectcolor", "troughcolor",
    "bordercolor", "lightcolor", "darkcolor", "disabledbackground",
    "disabledforeground",
)


def recolor_widget_tree(widget, mapping):
    """把已打开窗口的旧主题颜色映射成新主题颜色，保留窗口内容与状态。"""
    if not mapping:
        return
    for attr in ("_bg", "_fg", "_hbg"):
        old = getattr(widget, attr, None)
        if isinstance(old, str) and old.lower() in mapping:
            setattr(widget, attr, mapping[old.lower()])
    for opt in THEME_COLOR_OPTIONS:
        try:
            old = widget.cget(opt)
        except Exception:
            continue
        if isinstance(old, str) and old.lower() in mapping:
            try:
                widget.configure(**{opt: mapping[old.lower()]})
            except tk.TclError:
                pass
    try:
        children = widget.winfo_children()
    except tk.TclError:
        return
    for child in children:
        recolor_widget_tree(child, mapping)


def make_button(parent, text, command, accent=False, danger=False):
    """深色扁平按钮；accent=主题绿主按钮，danger=红色危险操作。
    配合 set_enabled() 做优雅禁用（保留原配色信息在 _bg/_fg）。"""
    if accent:
        bg, fg, hbg = ACCENT, ACCENT_FG, HOVER_ACCENT
    elif danger:
        bg, fg, hbg = RED, "#FFFFFF", hexshade(RED, 0.85 if IS_DARK else 1.12)
    else:
        bg, fg, hbg = PANEL2, FG, HOVER
    b = tk.Button(parent, text=text, command=command, bg=bg, fg=fg,
                  activebackground=hbg, activeforeground=fg, relief="flat", bd=0,
                  padx=14, pady=6, highlightthickness=0, cursor="hand2",
                  font=("Microsoft YaHei UI", 10, "bold") if accent else ("Microsoft YaHei UI", 10))
    b._bg, b._fg, b._hbg = bg, fg, hbg
    b._enabled = True
    # 禁用态不参与 hover，否则鼠标划过再移开会把按钮刷回正常配色，看着像没禁用
    b.bind("<Enter>", lambda _e: b._enabled and b.configure(bg=b._hbg))
    b.bind("<Leave>", lambda _e: b._enabled and b.configure(bg=b._bg))
    return b


def set_enabled(b, enabled: bool):
    """禁用时降为暗色，恢复时回到按钮自己的配色。"""
    b._enabled = enabled
    if enabled:
        b.configure(state="normal", bg=b._bg, fg=b._fg)
    else:
        b.configure(state="disabled", bg=PANEL2, fg=FG_DIM)


def hexshade(color: str, factor: float) -> str:
    """颜色明暗调整：factor>1 变亮，<1 变暗。"""
    c = color.lstrip("#")
    r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    f = lambda v: max(0, min(255, int(v * factor)))
    return f"#{f(r):02X}{f(g):02X}{f(b):02X}"


def flat_panel(parent) -> tk.Frame:
    """扁平面板：纯色底 + 1px 细边。"""
    return tk.Frame(parent, bg=PANEL, highlightthickness=1,
                    highlightbackground=BORDER, highlightcolor=BORDER)


class App:
    def __init__(self, root: tk.Tk, auto_boot: bool = True):
        self.root = root
        self.logq: queue.Queue = queue.Queue()
        self._log_history = []          # [(时间, 文本)]，供主题重建回放
        self._log_lock = threading.Lock()
        self._ui_queue = queue.Queue()
        self.busy = False
        self._task_seq = 0
        self._active_task = 0
        self.apk_path = tk.StringVar()
        self.adb_path = tk.StringVar(value=find_adb())
        self.pkg_name = ""
        self.launch_component = ""
        self._apk_parsed_path = ""
        self._apk_parse_seq = 0
        self._apk_parse_loading = False
        # 状态栏当前文字/颜色：主题热切换重建界面后靠这两项还原
        self._state_text, self._state_color = "检测中…", AMBER
        self.force_reinstall = tk.BooleanVar(value=True)
        self.aapt2 = find_aapt2()
        self.client = AdbClient(self.adb_path.get(), self.log, self.aapt2)

        self._build_ui()
        self.adb_path.trace_add("write", self._on_adb_path_changed)
        self._after_log_id = self.root.after(120, self._drain_log)
        self._after_ui_id = self.root.after(30, self._drain_ui_calls)
        self._after_boot_id = None
        if auto_boot:
            self._after_boot_id = self.root.after(200, self._boot)
        # 主题热切换：窗口获得焦点时检查系统深浅色，变了就重建界面
        self.root.bind("<FocusIn>", self._on_focus_check_theme)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close_root)

    # ---------- 线程 / 任务 ----------
    def ui_call(self, fn):
        """后台线程向主线程投递 UI 回调；主线程由 _drain_ui_calls 消费。"""
        self._ui_queue.put(fn)

    def _drain_ui_calls(self):
        try:
            while True:
                fn = self._ui_queue.get_nowait()
                try:
                    fn()
                except tk.TclError:
                    pass
                except Exception as e:
                    try:
                        self.log(f"⚠ 界面回调异常：{e}")
                    except Exception:
                        pass
        except queue.Empty:
            pass
        try:
            self._after_ui_id = self.root.after(30, self._drain_ui_calls)
        except tk.TclError:
            pass

    def start_task(self) -> int:
        if self.busy:
            return 0
        self._task_seq += 1
        self._active_task = self._task_seq
        self._set_busy(True)
        return self._active_task

    def finish_task(self, token=None) -> bool:
        if token is not None and token != self._active_task:
            return False
        self._active_task = 0
        self._set_busy(False)
        return True

    def run_task(self, work, on_done=None, on_error=None, on_started=None) -> int:
        """统一后台任务入口。

        busy 只由任务结束回调释放，和窗口是否还活着解耦；回调统一回主线程。
        窗口提前关闭时，deliver 仍会执行并释放 busy，窗口自身的 UI 更新在
        回调里用 _alive() 判断后跳过。
        """
        token = self.start_task()
        if not token:
            err = RuntimeError("已有后台任务进行中")
            if on_error:
                on_error(err)
            else:
                self.log(f"⚠ {err}")
            return 0
        if on_started:
            try:
                on_started(token)
            except Exception as e:
                self.finish_task(token)
                if on_error:
                    on_error(e)
                else:
                    self.log(f"✗ {e}")
                return 0

        def runner():
            try:
                result = work()
                err = None
            except Exception as e:
                result, err = None, e

            def deliver():
                self.finish_task(token)
                if err is not None:
                    if on_error:
                        on_error(err)
                    else:
                        self.log(f"✗ {err}")
                elif on_done:
                    on_done(result)

            self.ui_call(deliver)

        threading.Thread(target=runner, daemon=True).start()
        return token

    def _cancel_scheduled(self):
        for attr in ("_after_log_id", "_after_ui_id", "_after_boot_id"):
            after_id = getattr(self, attr, None)
            if after_id is not None:
                try:
                    self.root.after_cancel(after_id)
                except tk.TclError:
                    pass
                setattr(self, attr, None)

    def shutdown(self):
        win = getattr(self, "_win_apps", None)
        cancel = getattr(win, "_cancel_event", None)
        if cancel is not None:
            cancel.set()
        self._cancel_scheduled()
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def _on_close_root(self):
        if self.busy and not messagebox.askyesno(
            APP_TITLE, "后台任务仍在进行，确定退出？"
        ):
            return
        self.shutdown()

    def _on_adb_path_changed(self, *_args):
        if not hasattr(self, "client"):
            return
        path = self.adb_path.get().strip() or "adb"
        if self.client.adb != path:
            self.client.adb = path
        if hasattr(self, "lbl_adb_footer"):
            try:
                self.lbl_adb_footer.configure(text=f"adb: {path}")
            except tk.TclError:
                pass

    # ---------- UI ----------
    def _build_ui(self, reset_geometry=True):
        r = self.root
        r.title(APP_TITLE)
        r.configure(bg=BG)
        if reset_geometry:
            r.geometry("760x660")
            r.minsize(680, 540)

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TProgressbar", thickness=8, troughcolor=PANEL2,
                        background=ACCENT, bordercolor=PANEL2,
                        lightcolor=ACCENT, darkcolor=ACCENT)

        # 顶部：标题 + 状态（扁平）
        top = tk.Frame(r, bg=BG)
        top.pack(fill="x", padx=16, pady=(14, 6))
        tk.Label(top, text="领克车机 ADB 工具", bg=BG, fg=FG,
                 font=("Microsoft YaHei UI", 16, "bold")).pack(side="left")
        self.lbl_state = tk.Label(top, text=f"● {self._state_text}", bg=BG,
                                  fg=self._state_color,
                                  font=("Microsoft YaHei UI", 10, "bold"))
        self.lbl_state.pack(side="right")

        # 设备面板（内嵌）
        dev = flat_panel(r)
        dev.pack(fill="x", padx=16, pady=(4, 6), ipady=8)
        row = tk.Frame(dev, bg=PANEL)
        row.pack(fill="x", padx=12, pady=(8, 2))
        tk.Label(row, text="设备", bg=PANEL, fg=FG_DIM,
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.lbl_dev = tk.Label(row, text="—", bg=PANEL, fg=FG,
                                font=("Microsoft YaHei UI", 10))
        self.lbl_dev.pack(side="left", padx=10)
        make_button(row, "重新检测", self.on_refresh).pack(side="right")
        self.btn_link = make_button(row, "链路诊断", self.on_link_diag)
        self.btn_link.pack(side="right", padx=(0, 8))

        row2 = tk.Frame(dev, bg=PANEL)
        row2.pack(fill="x", padx=12, pady=(4, 6))
        tk.Label(row2, text="adb", bg=PANEL, fg=FG_DIM,
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.ent_adb = tk.Entry(
            row2, textvariable=self.adb_path, bg=PANEL2, fg=FG,
            insertbackground=FG, relief="flat", disabledbackground=PANEL2,
            disabledforeground=FG_DIM, font=("Consolas", 9),
        )
        self.ent_adb.pack(side="left", fill="x", expand=True, padx=8)
        self.btn_pick_adb = make_button(row2, "浏览", self.on_pick_adb)
        self.btn_pick_adb.pack(side="right")

        # APK 面板（内嵌）
        apk = flat_panel(r)
        apk.pack(fill="x", padx=16, pady=6, ipady=8)
        row3 = tk.Frame(apk, bg=PANEL)
        row3.pack(fill="x", padx=12, pady=(8, 2))
        tk.Label(row3, text="APK", bg=PANEL, fg=FG_DIM,
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.ent_apk = tk.Entry(
            row3, textvariable=self.apk_path, bg=PANEL2, fg=FG,
            insertbackground=FG, relief="flat", disabledbackground=PANEL2,
            disabledforeground=FG_DIM, font=("Consolas", 9),
        )
        self.ent_apk.pack(side="left", fill="x", expand=True, padx=8)
        self.ent_apk.bind("<FocusOut>", self._on_apk_entry_commit)
        self.ent_apk.bind("<Return>", self._on_apk_entry_commit)
        self.btn_pick_apk = make_button(row3, "浏览…", self.on_pick_apk)
        self.btn_pick_apk.pack(side="right")

        row4 = tk.Frame(apk, bg=PANEL)
        row4.pack(fill="x", padx=12, pady=(8, 4))
        self.btn_upload = make_button(row4, "① 上传并安装", self.on_upload_install, accent=True)
        self.btn_upload.pack(side="left")
        self.btn_launch = make_button(row4, "② 启动应用", self.on_launch)
        self.btn_launch.pack(side="left", padx=8)
        self.btn_logcat = make_button(row4, "③ 抓日志", self.on_logcat)
        self.btn_logcat.pack(side="right")
        self.btn_openlog = make_button(row4, "日志目录", self.on_openlog)
        self.btn_openlog.pack(side="right", padx=(0, 8))
        self.btn_apps = make_button(row4, "④ 应用列表", self.on_apps)
        self.btn_apps.pack(side="right", padx=(0, 8))

        # 命令终端单独一行：六个按钮挤在一行时 760 宽的窗口装不下，
        # Tk 会把按钮压窄到字都显示不全（"⑤ 命令终端" 变成 "命令终"）
        row4b = tk.Frame(apk, bg=PANEL)
        row4b.pack(fill="x", padx=12, pady=(0, 2))
        self.btn_shell = make_button(row4b, "⑤ 命令终端", self.on_shell)
        self.btn_shell.pack(side="left")
        tk.Label(row4b, text="手输 adb 命令 / 常用预设命令", bg=PANEL, fg=FG_DIM,
                 font=("Microsoft YaHei UI", 8)).pack(side="left", padx=10)

        row5 = tk.Frame(apk, bg=PANEL)
        row5.pack(fill="x", padx=12, pady=(0, 4))
        self.chk_force = tk.Checkbutton(
            row5, text="签名冲突时自动卸载旧版再装（重签名包常见）",
            variable=self.force_reinstall, bg=PANEL, fg=FG_DIM,
            selectcolor=PANEL2, activebackground=PANEL, activeforeground=FG,
            highlightthickness=0, font=("Microsoft YaHei UI", 9),
            disabledforeground=FG_DIM,
        )
        self.chk_force.pack(side="left")

        self.pb = ttk.Progressbar(apk, mode="indeterminate")
        self.pb.pack(fill="x", padx=12, pady=(2, 6))

        # 底栏：adb 路径 + 反馈 / 赞赏入口。
        # 必须先用 side="bottom" 占位，再放会 expand 的日志区：pack 是按顺序分配空间的，
        # 排在 expand 控件之后的 widget 在窗口不够高时会被压成 0 高度（按钮直接看不见）。
        foot = tk.Frame(r, bg=BG)
        foot.pack(side="bottom", fill="x", padx=16, pady=(0, 8))
        self.lbl_adb_footer = tk.Label(
            foot, text=f"adb: {self.adb_path.get()}", bg=BG, fg=FG_DIM,
            font=("Consolas", 8), anchor="w",
        )
        self.lbl_adb_footer.pack(side="left")
        self.btn_donate = make_button(foot, "赞赏", self.on_donate)
        self.btn_donate.pack(side="right")
        self.btn_feedback = make_button(foot, "反馈", self.on_feedback)
        self.btn_feedback.pack(side="right", padx=(0, 8))

        # 日志（终端屏：更深的底色 + 内嵌边）
        box = flat_panel(r)
        box.pack(fill="both", expand=True, padx=16, pady=(6, 4))
        tk.Label(box, text="日志", bg=PANEL, fg=FG_DIM,
                 font=("Microsoft YaHei UI", 9), anchor="w").pack(fill="x", padx=12, pady=(8, 0))
        self.logbox = scrolledtext.ScrolledText(
            box, bg=PANEL2, fg=FG, insertbackground=FG, relief="flat",
            font=("Consolas", 9), state="disabled", wrap="word", height=10,
        )
        self.logbox.pack(fill="both", expand=True, padx=12, pady=(2, 12))
        for tag, color in (("ok", ACCENT), ("err", RED), ("warn", AMBER)):
            self.logbox.tag_config(tag, foreground=color)
        self._sync_controls()


    # ---------- 日志 ----------
    def log(self, msg: str):
        entry = (time.strftime("%H:%M:%S"), msg)
        with self._log_lock:
            self._log_history.append(entry)
            if len(self._log_history) > 500:
                self._log_history = self._log_history[-500:]
            self.logq.put(entry)

    @staticmethod
    def _log_tag(msg: str) -> str:
        if msg.startswith("✓"):
            return "ok"
        if msg.startswith("✗"):
            return "err"
        if msg.startswith("⚠"):
            return "warn"
        return ""

    def _insert_log_line(self, entry):
        ts, msg = entry
        try:
            self.logbox.configure(state="normal")
            self.logbox.insert("end", f"[{ts}] {msg}\n", self._log_tag(msg))
            self.logbox.see("end")
            self.logbox.configure(state="disabled")
        except tk.TclError:
            pass

    def _render_log_history(self, history):
        try:
            self.logbox.configure(state="normal")
            self.logbox.delete("1.0", "end")
            self.logbox.configure(state="disabled")
        except tk.TclError:
            return
        for entry in history:
            self._insert_log_line(entry)

    def _drain_log(self):
        try:
            while True:
                self._insert_log_line(self.logq.get_nowait())
        except queue.Empty:
            pass
        try:
            self._after_log_id = self.root.after(120, self._drain_log)
        except tk.TclError:
            pass

    def _set_state(self, text, color):
        # 先落盘再画：主题热切换重建界面后要用它还原状态栏（原先只 configure
        # 不保存，重建时会读到不存在的属性而崩溃）
        self._state_text, self._state_color = text, color
        try:
            self.lbl_state.configure(text=f"● {text}", fg=color)
        except tk.TclError:
            pass

    def _set_busy(self, busy: bool):
        self.busy = busy
        self._sync_controls()
        if busy:
            try:
                self.pb.start(12)
            except tk.TclError:
                pass
        else:
            try:
                self.pb.stop()
            except tk.TclError:
                pass

    def _sync_controls(self):
        if not hasattr(self, "btn_upload"):
            return
        busy = self.busy
        parsing = self._apk_parse_loading
        set_enabled(self.btn_upload, (not busy) and (not parsing))
        set_enabled(self.btn_logcat, not busy)
        set_enabled(self.btn_openlog, not busy)
        set_enabled(self.btn_apps, not busy)
        set_enabled(self.btn_shell, not busy)
        set_enabled(self.btn_link, not busy)
        set_enabled(self.btn_pick_adb, not busy)
        set_enabled(self.btn_pick_apk, not busy)
        # 启动按钮需要：当前空闲 + 有解析入口 + 已连接设备
        set_enabled(
            self.btn_launch,
            (not busy) and bool(self.launch_component)
            and bool(getattr(self.client, "serial", None)),
        )
        entry_state = "disabled" if busy else "normal"
        for entry in (self.ent_adb, self.ent_apk):
            try:
                entry.configure(state=entry_state)
            except tk.TclError:
                pass
        try:
            self.chk_force.configure(state=entry_state)
        except tk.TclError:
            pass

    def _clear_connection_state(self):
        self.client.serial = None
        self.client.model = ""
        try:
            self.lbl_dev.configure(text="—")
        except (AttributeError, tk.TclError):
            pass
        self._sync_controls()

    # ---------- 设备选择与连接 ----------
    def _on_focus_check_theme(self, _event=None):
        if self.busy:
            return
        global IS_DARK
        dark = detect_dark_mode()
        if dark == IS_DARK:
            return
        old_theme = THEMES["dark" if IS_DARK else "light"]
        set_theme_globals(dark)
        IS_DARK = dark
        new_theme = THEMES["dark" if dark else "light"]
        mapping = {
            str(old_theme[k]).lower(): new_theme[k]
            for k in old_theme if k in new_theme
        }
        geometry = self.root.geometry()
        for w in list(self.root.winfo_children()):
            if isinstance(w, tk.Toplevel):
                continue
            w.destroy()
        self._build_ui(reset_geometry=False)
        self.root.geometry(geometry)
        apply_window_icon(self.root)
        for w in list(self.root.winfo_children()):
            if not isinstance(w, tk.Toplevel):
                continue
            recolor_widget_tree(w, mapping)
            apply_theme = getattr(w, "apply_theme", None)
            if callable(apply_theme):
                apply_theme()
        with self._log_lock:
            history = list(self._log_history)
            while True:
                try:
                    self.logq.get_nowait()
                except queue.Empty:
                    break
        self._set_busy(self.busy)
        self._render_log_history(history)
        self._set_state(self._state_text, self._state_color)
        self._sync_controls()

    def _select_device(self):
        """设备选择规则：唯一领克车机 → 直连；非车机或多设备 → 弹窗让用户选。

        探测放后台线程：每台设备要跑一次 getprop（宁可等 20s 也不能冻界面），
        只有「弹选择框」这一步必须回主线程做。
        """
        if self.busy:
            return
        self._clear_connection_state()
        self.client.adb = self.adb_path.get().strip() or "adb"
        self._set_state("检测中…", AMBER)
        self.run_task(
            self._detect_worker_inner,
            on_done=self._detect_done,
            on_error=lambda e: self._detect_failed(f"检测失败：{e}"),
        )

    def _detect_worker_inner(self):
        client = self.client
        devices = client.list_devices()
        online = [s for s, st in devices if st == "device"]
        if not online:
            # 没有在线设备：后台修复 adb 链路后再看一次
            ok, info = client._health()
            if ok:
                online = [s for s, st in client.list_devices() if st == "device"]
            if not online:
                raise RuntimeError(info)

        infos = []
        for s in online:
            model, is_lynk = client.query_model(s)
            tag = "领克车机" if is_lynk else (
                "本机模拟器（非USB设备）" if s.startswith("emulator-") else "非领克设备")
            infos.append((s, model, is_lynk, tag))
        return infos

    def _detect_failed(self, info):
        self._clear_connection_state()
        self._set_state("未连接", RED)
        self.log(f"✗ {info}")

    def _detect_done(self, infos):
        lynk = [i for i in infos if i[2]]
        if len(infos) == 1 and lynk:
            self._connect(infos[0][0], infos[0][1])
            return
        if len(infos) == 1:
            self.log("⚠ 检测到的设备不是领克车机（可能是本机模拟器），请确认后选择")
        dlg = DevicePicker(self.root, infos)
        self.root.wait_window(dlg)
        if dlg.chosen:
            self._connect(dlg.chosen, dlg.chosen_model)
        else:
            self._clear_connection_state()
            self._set_state("未选择设备", AMBER)
            self.log("⚠ 未选择设备")

    def _connect(self, serial, model):
        if self.busy:
            return
        self.client.serial = serial
        self.client.model = model
        self.lbl_dev.configure(text=f"{model}  ({serial})")
        self._set_state("连接中…", AMBER)

        def work():
            dinfo = self.client.device_info()   # 又一次 adb 往返，照样放后台
            if not dinfo:
                raise RuntimeError("读取设备信息失败，请检查 USB 连接与授权")
            return dinfo

        def done(dinfo):
            self.lbl_dev.configure(text=f"{dinfo}  ({serial})")
            self._set_state("已连接", ACCENT)
            self.log(f"✓ 已连接：{dinfo}（序列号 {serial}，{model}）")
            self.log(f"adb: {self.adb_path.get()}")
            if self.aapt2:
                self.log(f"aapt2: {self.aapt2}")
            else:
                self.log("⚠ 未找到 aapt2，包名需要手动确认（启动按钮不可用，"
                         "卸载仍可在应用列表里按包名操作）")
            # 连上就查一次 USB 链路配置：车机默认带 carplay_carlife，
            # CarPlay 探测会周期性重配 USB gadget 导致 adb 掉线
            self._auto_check_link()

        def failed(e):
            self.log(f"✗ 连接失败：{e}")
            self._clear_connection_state()
            self._set_state("未连接", RED)

        self.run_task(work, on_done=done, on_error=failed)

    def _auto_check_link(self):
        """连上就检查 USB 配置；发现会被周期性重配就直接自动修好，不打扰用户。"""
        if self.busy or not self.client.serial:
            return

        def work():
            info = self.client.usb_binding()
            if not info["risky"]:
                return info, False, True, None
            # 有隐患：直接自动修复（这台车没有 CarPlay，钉死 adb 无副作用）
            ok, info2 = self.client.fix_usb_binding()
            return info2, True, ok, info

        def done(result):
            info, fixed, ok, before = result
            self._link_report(info, fixed=fixed, ok=ok, before=before)

        self.run_task(
            work,
            on_done=done,
            on_error=lambda e: self.log(f"⚠ USB 链路自动检查失败：{e}"),
        )

    def _link_report(self, info, fixed=False, ok=False, before=None):
        if fixed:
            if ok:
                self.log("✓ USB 链路已自动修复：CarPlay/CarLife 不再抢占 USB，adb 掉线问题消除")
                self.log(f"  persist.vendor.usb.config: {before['persist_vendor'] or '空'} → adb")
            else:
                self.log("⚠ USB 链路自动修复未生效，点「链路诊断」查看详情")
        else:
            self.log("✓ USB 链路配置正常（纯 adb，不会被周期性重配）")

    def on_link_diag(self):
        if self.busy:
            return
        if not self.client.serial:
            messagebox.showwarning(APP_TITLE, "请先连接车机")
            return
        self._open_single("_win_link", LinkDiagWindow)

    def _boot(self):
        self.log("正在检测 adb 与车机…")
        self._select_device()

    def on_refresh(self):
        if self.busy:
            return
        self._set_state("检测中…", AMBER)
        self._select_device()

    def on_pick_adb(self):
        if self.busy:
            return
        p = filedialog.askopenfilename(title="选择 adb.exe",
                                       filetypes=[("adb", "adb.exe"), ("所有文件", "*.*")])
        if p:
            self.adb_path.set(p)
            self.client.adb = p
            self.log(f"adb 路径：{p}")

    def on_pick_apk(self):
        if self.busy:
            return
        p = filedialog.askopenfilename(title="选择 APK", filetypes=[("Android 安装包", "*.apk")])
        if not p:
            return
        self._select_apk_path(p)

    def _on_apk_entry_commit(self, _event=None):
        if self.busy:
            return
        path = self.apk_path.get().strip()
        if path and path != self._apk_parsed_path:
            self._select_apk_path(path)

    def _select_apk_path(self, path: str):
        self.apk_path.set(path)
        self._apk_parse_seq += 1
        seq = self._apk_parse_seq
        self._apk_parsed_path = path
        self._apk_parse_loading = False
        self.pkg_name = ""
        self.launch_component = ""
        self._sync_controls()
        if not os.path.isfile(path):
            self.log(f"⚠ 文件不存在：{path}")
            return
        if self.aapt2:
            self._apk_parse_loading = True
            self._sync_controls()
            threading.Thread(
                target=self._parse_apk, args=(path, seq), daemon=True
            ).start()
        else:
            self.log(f"已选择：{os.path.basename(path)}（无 aapt2，安装后需手动启动）")

    def _parse_apk(self, path, seq):
        pkg, component, err = "", "", ""
        try:
            pkg, component = parse_apk_metadata(self.aapt2, path)
            if not pkg:
                raise ValueError("未从 APK 解析到包名")
        except Exception as e:
            err = str(e)
        self.ui_call(
            lambda: self._on_apk_parsed(seq, path, pkg, component, err)
        )

    def _on_apk_parsed(self, seq, path, pkg, component, err):
        if seq != self._apk_parse_seq or path != self._apk_parsed_path:
            return          # 已被更新的一次选择取代
        self._apk_parse_loading = False
        if err:
            self.pkg_name = ""
            self.launch_component = ""
            self.log(f"⚠ 解析 APK 失败：{err}")
        else:
            self.pkg_name = pkg
            self.launch_component = component
            entry = component.split("/", 1)[1] if component else "无"
            self.log(f"包名：{pkg}｜入口：{entry}")
        self._sync_controls()

    def _update_upload_progress(self, pct):
        try:
            self.pb.configure(value=pct)
        except tk.TclError:
            pass

    def _finish_upload_ui(self):
        try:
            self.pb.configure(mode="indeterminate", value=0)
        except tk.TclError:
            pass

    def on_upload_install(self):
        if self.busy:
            return
        path = self.apk_path.get().strip()
        if not path or not os.path.isfile(path):
            messagebox.showwarning(APP_TITLE, "请先选择一个 APK 文件")
            return
        if self._apk_parse_loading:
            messagebox.showinfo(APP_TITLE, "APK 正在解析，请稍候再点上传")
            return
        if self.aapt2 and self._apk_parsed_path != path:
            self._select_apk_path(path)
            messagebox.showinfo(APP_TITLE, "正在解析 APK，解析完成后再点上传")
            return

        # 从点击这一刻起锁存所有与本次上传相关的状态，后台阶段只使用快照。
        parsed_pkg = self.pkg_name if self._apk_parsed_path == path else ""
        force = self.force_reinstall.get()

        def progress(pct):
            self.ui_call(lambda value=pct: self._update_upload_progress(value))

        def started(_token):
            try:
                self.pb.stop()
                self.pb.configure(mode="determinate", maximum=100, value=0)
            except tk.TclError:
                pass

        def work():
            if not self.client.serial:
                raise RuntimeError("尚未选择设备，请先点「重新检测」")
            if not self.client.push(path, progress=progress):
                return False   # push() 内部已记录失败原因、清理残留
            # 勾选「签名冲突自动卸载」才允许在签名冲突时自动卸旧版
            pkg = parsed_pkg if force else ""
            ok, _ = self.client.install(pkg)
            if ok:
                if parsed_pkg:
                    self.client.invalidate_label(parsed_pkg)
                self.client.cleanup_remote(REMOTE_APK)
                self.log(
                    f"提示：应用已安装{f'（{parsed_pkg}）' if parsed_pkg else ''}"
                )
            return ok

        def done(_ok):
            self._finish_upload_ui()

        def failed(e):
            self.log(f"✗ 上传/安装失败：{e}")
            self._finish_upload_ui()

        self.run_task(work, on_done=done, on_error=failed, on_started=started)

    def on_apps(self):
        if self.busy:
            return
        self._open_single("_win_apps", AppListWindow)

    def on_shell(self):
        if self.busy:
            return
        self._open_single("_win_shell", ShellWindow)

    def on_logcat(self):
        if self.busy:
            return

        def work():
            if not self.client.serial:
                return False, "尚未选择设备，请先点「重新检测」"
            remote = self.client.logcat()
            if not remote:
                return False, "抓取日志失败（详见上方日志）"
            try:
                ts = (time.strftime("%Y%m%d_%H%M%S")
                      + f"_{time.time_ns() // 1_000_000 % 1000:03d}")
                # 保存到程序目录下的 logs/，不依赖任何特定盘符
                local = os.path.join(APP_DIR, "logs", f"car_logcat_{ts}.txt")
                if self.client.pull(remote, local):
                    return True, local
                return False, "日志拉取失败（详见上方日志）"
            finally:
                self.client.cleanup_remote(remote)

        def done(result):
            ok, info = result
            if ok:
                self.log(f"✓ 日志已保存：{info}")
            else:
                self.log(f"✗ {info}")

        self.run_task(
            work, on_done=done,
            on_error=lambda e: self.log(f"✗ 抓取日志失败：{e}"),
        )

    def on_openlog(self):
        path = os.path.join(APP_DIR, "logs")
        os.makedirs(path, exist_ok=True)
        subprocess.Popen(["explorer", path])

    def on_launch(self):
        if self.busy or not self.launch_component:
            return
        if not self.client.serial:
            messagebox.showwarning(APP_TITLE, "请先连接车机")
            return
        component = self.launch_component
        self.run_task(
            lambda: self.client.launch(component),
            on_error=lambda e: self.log(f"✗ 启动异常：{e}"),
        )

    # ---------- 反馈 / 赞赏 ----------
    def _open_single(self, attr, factory):
        """同一窗口只留一个：已开着就提到最前，避免连点堆一堆窗口。"""
        w = getattr(self, attr, None)
        try:
            if w is not None and w.winfo_exists():
                w.deiconify()
                w.lift()
                w.focus_force()
                return
        except tk.TclError:
            pass
        setattr(self, attr, factory(self))

    def on_feedback(self):
        self._open_single("_win_feedback", FeedbackWindow)

    def on_donate(self):
        self._open_single("_win_donate", DonateWindow)


class DevicePicker(tk.Toplevel):
    """多设备/非车机设备时的选择弹窗。"""

    def __init__(self, root: tk.Tk, infos):
        super().__init__(root)
        self.infos = infos          # [(serial, model, is_lynk, tag)]
        self.chosen = ""
        self.chosen_model = ""
        self.title("选择目标设备")
        apply_window_icon(self)
        self.geometry("620x300")
        self.resizable(False, True)
        self.configure(bg=BG)
        self.transient(root)
        self.grab_set()

        tk.Label(self, text="检测到非领克车机或多台设备，请选择要操作的目标（取消则不连接）：",
                 bg=BG, fg=FG, font=("Microsoft YaHei UI", 11)).pack(anchor="w", padx=16, pady=(14, 8))
        self.listbox = tk.Listbox(self, bg=PANEL2, fg=FG, relief="flat",
                                  font=("Consolas", 11), selectbackground="#2E4A56",
                                  selectforeground=FG, highlightthickness=0)
        self.listbox.pack(fill="both", expand=True, padx=16)
        for serial, model, is_lynk, tag in infos:
            self.listbox.insert("end", f"{serial}    {model}    [{tag}]")
        if len(infos) == 1:
            self.listbox.selection_set(0)

        row = tk.Frame(self, bg=BG)
        row.pack(fill="x", padx=16, pady=10)
        make_button(row, "确定", self._ok, accent=True).pack(side="right")
        make_button(row, "取消", self.destroy).pack(side="right", padx=8)
        self.bind("<Return>", lambda _e: self._ok())
        self.bind("<Double-1>", lambda _e: self._ok())

    def _ok(self):
        sel = self.listbox.curselection()
        if sel:
            serial, model, _, _ = self.infos[sel[0]]
            self.chosen, self.chosen_model = serial, model
        self.destroy()


class FeedbackWindow(tk.Toplevel):
    """反馈与联系：显示邮箱，支持一键复制与唤起邮件客户端。"""

    def __init__(self, app: App):
        super().__init__(app.root)
        self.title("反馈与联系")
        apply_window_icon(self)
        self.configure(bg=BG)
        self.geometry("580x400")
        self.resizable(False, False)
        self.transient(app.root)
        self._restore_after = None
        self.bind("<Destroy>", self._on_destroy, add="+")

        box = tk.Frame(self, bg=BG)
        box.pack(fill="both", expand=True, padx=18, pady=(16, 10))

        tk.Label(box, text="反馈与联系", bg=BG, fg=FG,
                 font=("Microsoft YaHei UI", 15, "bold")).pack(anchor="w")
        tk.Label(box, text="用着有问题、想提建议，或者装成功了想说一声，都欢迎发邮件。",
                 bg=BG, fg=FG_DIM, font=("Microsoft YaHei UI", 9),
                 justify="left").pack(anchor="w", pady=(6, 12))

        mail = flat_panel(box)
        mail.pack(fill="x", ipady=10)
        tk.Label(mail, text="邮箱", bg=PANEL, fg=FG_DIM,
                 font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(12, 8))
        self.lbl_mail = tk.Label(mail, text=FEEDBACK_EMAIL, bg=PANEL, fg=ACCENT,
                                 font=("Consolas", 12, "bold"))
        self.lbl_mail.pack(side="left")
        make_button(mail, "复制", self.copy_email).pack(side="right", padx=12)

        tk.Label(box, text="反馈时附上这几项，定位会快很多：", bg=BG, fg=FG,
                 font=("Microsoft YaHei UI", 9, "bold")).pack(anchor="w", pady=(14, 4))
        for line in ("· 设备栏里的型号与序列号（主界面顶部）",
                     "· 点过哪几个按钮、完整报错文字",
                     "· 「日志目录」里对应的 car_logcat_*.txt"):
            tk.Label(box, text=line, bg=BG, fg=FG_DIM,
                     font=("Microsoft YaHei UI", 9)).pack(anchor="w", pady=1)

        row = tk.Frame(self, bg=BG)
        row.pack(fill="x", padx=18, pady=(0, 12))
        make_button(row, "关闭", self.destroy).pack(side="right")
        make_button(row, "用邮件客户端发送", self.open_mail, accent=True).pack(side="right", padx=8)

    def _alive(self) -> bool:
        try:
            return bool(self.winfo_exists())
        except tk.TclError:
            return False

    def copy_email(self):
        self.clipboard_clear()
        self.clipboard_append(FEEDBACK_EMAIL)
        self.lbl_mail.configure(text=f"{FEEDBACK_EMAIL}  已复制")

        def restore():
            self._restore_after = None
            if self._alive():
                self.lbl_mail.configure(text=FEEDBACK_EMAIL)

        if self._restore_after is not None:
            try:
                self.after_cancel(self._restore_after)
            except tk.TclError:
                pass
        self._restore_after = self.after(1600, restore)

    def _on_destroy(self, event):
        if event.widget is self and self._restore_after is not None:
            try:
                self.after_cancel(self._restore_after)
            except tk.TclError:
                pass
            self._restore_after = None

    def open_mail(self):
        from urllib.parse import quote
        url = f"mailto:{FEEDBACK_EMAIL}?subject={quote('领克车机 ADB 工具反馈')}"
        try:
            os.startfile(url)      # Windows：交给系统默认邮件客户端
        except Exception:
            self.clipboard_clear()
            self.clipboard_append(FEEDBACK_EMAIL)
            messagebox.showinfo(
                APP_TITLE,
                "没能唤起邮件客户端，邮箱已复制到剪贴板：\n" + FEEDBACK_EMAIL,
            )


class DonateWindow(tk.Toplevel):
    """赞赏窗口：并排展示微信 / 支付宝收款码。"""

    def __init__(self, app: App):
        super().__init__(app.root)
        self.title("赞赏")
        apply_window_icon(self)
        self.configure(bg=BG)
        self.geometry("800x580")
        self.resizable(False, True)
        self.transient(app.root)
        self._imgs = []      # 必须留引用，否则 PhotoImage 会被回收成空白

        head = tk.Frame(self, bg=BG)
        head.pack(fill="x", padx=18, pady=(14, 6))
        tk.Label(head, text="赞赏", bg=BG, fg=FG,
                 font=("Microsoft YaHei UI", 15, "bold")).pack(side="left")
        tk.Label(head, text="完全自愿，不影响使用和更新", bg=BG, fg=FG_DIM,
                 font=("Microsoft YaHei UI", 9)).pack(side="left", padx=10)

        row = tk.Frame(self, bg=BG)
        row.pack(fill="both", expand=True, padx=18, pady=6)
        for stem, name in (("wechat", "微信"), ("alipay", "支付宝")):
            card = flat_panel(row)
            card.pack(side="left", fill="both", expand=True, padx=(0, 8))
            tk.Label(card, text=name, bg=PANEL, fg=FG,
                     font=("Microsoft YaHei UI", 11, "bold")).pack(pady=(10, 4))
            p = asset_path("assets", "donate", stem + ".png")
            if p:
                img = tk.PhotoImage(file=p)
                self._imgs.append(img)
                tk.Label(card, image=img, bg=PANEL).pack(pady=6)
            else:
                tk.Label(card, text=f"未找到收款码图片\nassets\\donate\\{stem}.png",
                         bg=PANEL, fg=RED, font=("Microsoft YaHei UI", 9),
                         justify="center").pack(pady=60)
            tk.Label(card, text="扫码后转账即可", bg=PANEL, fg=FG_DIM,
                     font=("Microsoft YaHei UI", 9)).pack(pady=(0, 10))

        tk.Label(self, text="如果这个工具帮你少折腾了几次，可以请我喝杯水。",
                 bg=BG, fg=FG_DIM, font=("Microsoft YaHei UI", 9)).pack(pady=(4, 8))
        make_button(self, "关闭", self.destroy).pack(anchor="e", padx=18, pady=(0, 14))


class AppListWindow(tk.Toplevel):
    """已安装应用列表：应用名 + 包名，支持输入包名卸载。"""

    def __init__(self, app: App):
        super().__init__(app.root)
        self.app = app
        self.all_rows = []
        self.loading = False
        self._closed = False
        self._cancel_event = threading.Event()
        self._filter_after = None
        self.pkg_var = tk.StringVar()
        self.search_var = tk.StringVar()
        self.include_system = tk.BooleanVar(value=False)

        self.title("应用列表")
        apply_window_icon(self)
        self.geometry("840x640")
        self.minsize(720, 520)
        self.configure(bg=BG)
        self.transient(app.root)
        self.protocol("WM_DELETE_WINDOW", self._close)

        self._build()
        self.search_var.trace_add("write", self._schedule_filter)
        self._auto_refresh_id = self.after(100, self.refresh)

    def _configure_tree_style(self):
        style = ttk.Style(self)
        style.configure(
            "App.Treeview",
            background=PANEL2,
            fieldbackground=PANEL2,
            foreground=FG,
            rowheight=27,
            font=("Microsoft YaHei UI", 9),
        )
        style.configure(
            "App.Treeview.Heading",
            background=PANEL,
            foreground=FG_DIM,
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        style.map(
            "App.Treeview",
            background=[("selected", "#2E4A56")],
            foreground=[("selected", FG)],
        )

    def apply_theme(self):
        self._configure_tree_style()

    def _build(self):
        self._configure_tree_style()

        top = tk.Frame(self, bg=BG)
        top.pack(fill="x", padx=16, pady=(14, 6))
        tk.Label(
            top, text="应用列表", bg=BG, fg=FG,
            font=("Microsoft YaHei UI", 16, "bold"),
        ).pack(side="left")
        tk.Label(
            top, text="应用名从 APK 资源读取，首次会慢一些", bg=BG, fg=FG_DIM,
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=12)

        tools = tk.Frame(self, bg=PANEL)
        tools.pack(fill="x", padx=16, pady=6, ipady=8)

        tk.Label(
            tools, text="搜索", bg=PANEL, fg=FG_DIM,
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(12, 6))
        tk.Entry(
            tools, textvariable=self.search_var, bg=PANEL2, fg=FG,
            insertbackground=FG, relief="flat", font=("Consolas", 9), width=24,
        ).pack(side="left", fill="x", expand=True)

        self.btn_refresh = make_button(tools, "刷新列表", self.refresh)
        self.btn_refresh.pack(side="left", padx=8)
        self.chk_system = tk.Checkbutton(
            tools, text="包含系统应用（较慢）", variable=self.include_system,
            command=self.refresh, bg=PANEL, fg=FG_DIM, selectcolor=PANEL2,
            activebackground=PANEL, activeforeground=FG,
            highlightthickness=0, font=("Microsoft YaHei UI", 9),
            disabledforeground=FG_DIM,
        )
        self.chk_system.pack(side="left", padx=(0, 12))

        tree_box = tk.Frame(self, bg=PANEL)
        tree_box.pack(fill="both", expand=True, padx=16, pady=6)
        self.tree = ttk.Treeview(
            tree_box,
            columns=("label", "pkg", "kind"),
            show="headings",
            style="App.Treeview",
        )
        self.tree.heading("label", text="应用名")
        self.tree.heading("pkg", text="包名")
        self.tree.heading("kind", text="类型")
        self.tree.column("label", width=240, anchor="w")
        self.tree.column("pkg", width=430, anchor="w")
        self.tree.column("kind", width=70, anchor="center")

        vsb = ttk.Scrollbar(tree_box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True, padx=(0, 0))
        vsb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-1>", self._on_double)

        bottom = tk.Frame(self, bg=PANEL)
        bottom.pack(fill="x", padx=16, pady=(6, 16), ipady=8)

        row = tk.Frame(bottom, bg=PANEL)
        row.pack(fill="x", padx=12, pady=(8, 4))
        tk.Label(
            row, text="包名", bg=PANEL, fg=FG_DIM,
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(0, 6))
        tk.Entry(
            row, textvariable=self.pkg_var, bg=PANEL2, fg=FG,
            insertbackground=FG, relief="flat", font=("Consolas", 9),
        ).pack(side="left", fill="x", expand=True)

        self.btn_uninstall = make_button(
            row, "卸载此包名", self.uninstall, danger=True
        )
        self.btn_uninstall.pack(side="left", padx=8)
        self.btn_export = make_button(row, "导出 APK", self.export_apk)
        self.btn_export.pack(side="left", padx=(0, 8))
        make_button(row, "复制包名", self.copy_pkg).pack(side="left")
        # 必须走 _close：直接 destroy 不会置 _closed，加载中关闭会让进度回调
        # 一直往已销毁的控件上写字（一堆 TclError）
        make_button(row, "关闭", self._close).pack(side="left", padx=8)

        self.status = tk.Label(
            bottom, text="准备读取…", bg=PANEL, fg=FG_DIM,
            font=("Microsoft YaHei UI", 9), anchor="w",
        )
        self.status.pack(fill="x", padx=12, pady=(2, 4))

    def refresh(self):
        if self.loading or self._closed:
            return
        if self.app.busy:
            self.status.configure(text="主窗口有操作进行中，请稍后再试")
            return
        self.loading = True
        self._cancel_event = threading.Event()
        cancel = self._cancel_event
        set_enabled(self.btn_refresh, False)
        try:
            self.chk_system.configure(state="disabled")
        except tk.TclError:
            pass
        self.status.configure(text="正在读取应用列表…")
        for item in self.tree.get_children():
            self.tree.delete(item)

        include = self.include_system.get()
        token = self.app.run_task(
            lambda: self.app.client.list_apps(
                include_system=include,
                progress=self._progress,
                cancel_event=cancel,
            ),
            on_done=lambda rows: self._load_done(rows, None),
            on_error=lambda e: self._load_done(None, e),
        )
        if not token:
            self.loading = False
            set_enabled(self.btn_refresh, True)
            try:
                self.chk_system.configure(state="normal")
            except tk.TclError:
                pass

    def _progress(self, index: int, total: int, pkg: str):
        if self._closed:
            return
        self.app.ui_call(
            lambda: self._show_progress(index, total, pkg)
        )

    def _show_progress(self, index, total, pkg):
        if self._alive() and self.loading:
            self.status.configure(text=f"正在读取 {index}/{total}：{pkg}")

    def _load_done(self, rows, error):
        self.loading = False
        if not self._alive():
            return
        set_enabled(self.btn_refresh, True)
        try:
            self.chk_system.configure(state="normal")
        except tk.TclError:
            pass
        if error is not None:
            self.status.configure(text=f"读取失败：{error}")
            return
        self.all_rows = rows
        self._apply_filter()
        self.status.configure(text=f"共 {len(rows)} 个应用")

    def _schedule_filter(self, *_args):
        if self._closed:
            return
        if self._filter_after is not None:
            try:
                self.after_cancel(self._filter_after)
            except tk.TclError:
                pass
        self._filter_after = self.after(180, self._run_scheduled_filter)

    def _run_scheduled_filter(self):
        self._filter_after = None
        if self._alive():
            self._apply_filter()

    def _apply_filter(self):
        if not self._alive():
            return
        query = self.search_var.get().strip().lower()
        for item in self.tree.get_children():
            self.tree.delete(item)
        shown = 0
        for label, pkg, kind in self.all_rows:
            if query and query not in label.lower() and query not in pkg.lower():
                continue
            self.tree.insert("", "end", values=(label, pkg, kind))
            shown += 1
        if self.all_rows and not self.loading:
            self.status.configure(
                text=f"显示 {shown} / {len(self.all_rows)} 个应用"
            )

    def _selected_pkg(self) -> str:
        selection = self.tree.selection()
        if not selection:
            return ""
        values = self.tree.item(selection[0], "values")
        return values[1] if len(values) > 1 else ""

    def _on_select(self, _event=None):
        pkg = self._selected_pkg()
        if pkg:
            self.pkg_var.set(pkg)

    def _on_double(self, _event=None):
        self._on_select()

    def copy_pkg(self):
        pkg = self.pkg_var.get().strip() or self._selected_pkg()
        if not pkg:
            return
        self.clipboard_clear()
        self.clipboard_append(pkg)
        self.status.configure(text=f"已复制：{pkg}")

    def uninstall(self):
        pkg = self.pkg_var.get().strip() or self._selected_pkg()
        if not pkg:
            messagebox.showwarning(APP_TITLE, "请先选择应用，或输入包名")
            return
        if self.loading or self.app.busy:
            self.status.configure(text="主窗口有操作进行中，请稍后再试")
            return
        target = f"{self.app.client.serial}（{self.app.client.model or '未知型号'}）"
        if not messagebox.askyesno(APP_TITLE, f"确认卸载 {pkg}？\n\n目标设备：{target}"):
            return
        set_enabled(self.btn_uninstall, False)
        set_enabled(self.btn_export, False)
        self.status.configure(text=f"正在卸载 {pkg}…")
        self.app.run_task(
            lambda: self.app.client.uninstall(pkg),
            on_done=lambda ok: self._uninstall_done(pkg, ok),
            on_error=lambda e: self._uninstall_error(pkg, e),
        )

    def _uninstall_done(self, pkg: str, ok: bool):
        if not self._alive():
            return
        set_enabled(self.btn_uninstall, True)
        set_enabled(self.btn_export, True)
        if ok:
            self.app.client.invalidate_label(pkg)
            self.status.configure(text=f"已卸载 {pkg}")
            self.refresh()
        else:
            self.status.configure(text=f"卸载失败：{pkg}（详见主日志）")

    def _uninstall_error(self, pkg: str, err):
        if not self._alive():
            return
        set_enabled(self.btn_uninstall, True)
        set_enabled(self.btn_export, True)
        self.status.configure(text=f"卸载失败：{pkg}（{err}）")
        self.app.log(f"✗ 卸载失败：{pkg}：{err}")

    # ---------- 导出 APK ----------
    def export_apk(self):
        pkg = self.pkg_var.get().strip() or self._selected_pkg()
        if not pkg:
            messagebox.showwarning(APP_TITLE, "请先选择应用，或输入包名")
            return
        if self.loading or self.app.busy:
            self.status.configure(text="有操作进行中，请稍后再试")
            return
        dest = filedialog.askdirectory(title=f"选择导出目录（{pkg}）")
        if not dest:
            return
        set_enabled(self.btn_export, False)
        set_enabled(self.btn_uninstall, False)
        self.status.configure(text=f"正在导出 {pkg} …")
        self.app.run_task(
            lambda: self.app.client.pull_apk(
                pkg, dest, progress=self._export_progress
            ),
            on_done=lambda result: self._export_done(pkg, dest, *result),
            on_error=lambda e: self._export_error(pkg, e),
        )

    def _export_progress(self, i, total, name):
        if self._closed:
            return
        self.app.ui_call(
            lambda: self._show_export_progress(i, total, name)
        )

    def _show_export_progress(self, i, total, name):
        if self._alive():
            self.status.configure(text=f"正在导出 {i}/{total}：{name}")

    def _export_done(self, pkg: str, dest: str, ok: bool, result):
        if not self._alive():
            return
        set_enabled(self.btn_export, True)
        set_enabled(self.btn_uninstall, True)
        if ok:
            files = result  # 保存路径列表
            n = len(files)
            total_mb = sum(os.path.getsize(f) for f in files) / (1024 * 1024)
            self.status.configure(
                text=f"✓ 已导出 {n} 个文件（{total_mb:.1f} MB）→ {dest}"
            )
            self.app.log(f"✓ 导出完成：{pkg} → {dest}（{n} 个文件）")
            if messagebox.askyesno(APP_TITLE, f"导出完成（{n} 个文件）。\n\n打开导出目录？"):
                subprocess.Popen(["explorer", os.path.normpath(dest)])
        else:
            self.status.configure(text=f"导出失败：{result}")
            self.app.log(f"✗ 导出失败：{pkg}：{result}")

    def _export_error(self, pkg: str, err):
        if not self._alive():
            return
        set_enabled(self.btn_export, True)
        set_enabled(self.btn_uninstall, True)
        self.status.configure(text=f"导出失败：{err}")
        self.app.log(f"✗ 导出失败：{pkg}：{err}")

    def _alive(self) -> bool:
        if self._closed:
            return False
        try:
            return bool(self.winfo_exists())
        except tk.TclError:
            return False

    def _close(self):
        self._closed = True
        self._cancel_event.set()
        if self._auto_refresh_id is not None:
            try:
                self.after_cancel(self._auto_refresh_id)
            except tk.TclError:
                pass
            self._auto_refresh_id = None
        if self._filter_after is not None:
            try:
                self.after_cancel(self._filter_after)
            except tk.TclError:
                pass
            self._filter_after = None
        self.destroy()


class LinkDiagWindow(tk.Toplevel):
    """链路诊断：查 USB gadget 配置，一键修复 CarPlay 抢通道导致的 adb 掉线。"""

    def __init__(self, app: App):
        super().__init__(app.root)
        self.app = app
        self._closed = False
        self.running = False

        self.title("链路诊断")
        apply_window_icon(self)
        self.geometry("820x600")
        self.minsize(720, 500)
        self.configure(bg=BG)
        self.transient(app.root)
        self.protocol("WM_DELETE_WINDOW", self._close)

        self._build()
        self.refresh()

    def _build(self):
        top = tk.Frame(self, bg=BG)
        top.pack(fill="x", padx=16, pady=(14, 6))
        tk.Label(top, text="链路诊断", bg=BG, fg=FG,
                 font=("Microsoft YaHei UI", 16, "bold")).pack(side="left")
        self.lbl_state = tk.Label(top, text="检查中…", bg=BG, fg=AMBER,
                                  font=("Microsoft YaHei UI", 9))
        self.lbl_state.pack(side="right")

        # 结论区
        self.verdict = flat_panel(self)
        self.verdict.pack(fill="x", padx=16, pady=4, ipady=6)
        self.lbl_verdict = tk.Label(
            self.verdict, text="正在读取 USB 配置…", bg=PANEL, fg=FG,
            font=("Microsoft YaHei UI", 11, "bold"), anchor="w", justify="left",
            wraplength=740,
        )
        self.lbl_verdict.pack(fill="x", padx=12, pady=(8, 2))
        self.lbl_reason = tk.Label(
            self.verdict, text="", bg=PANEL, fg=FG_DIM,
            font=("Microsoft YaHei UI", 9), anchor="w", justify="left",
            wraplength=740,
        )
        self.lbl_reason.pack(fill="x", padx=12, pady=(0, 8))

        # 明细区
        box = flat_panel(self)
        box.pack(fill="both", expand=True, padx=16, pady=4)
        tk.Label(box, text="明细", bg=PANEL, fg=FG_DIM,
                 font=("Microsoft YaHei UI", 9), anchor="w").pack(
            fill="x", padx=12, pady=(8, 0))
        self.detail = scrolledtext.ScrolledText(
            box, bg=PANEL2, fg=FG, insertbackground=FG, relief="flat",
            font=("Consolas", 9), state="disabled", wrap="word", height=12,
        )
        self.detail.pack(fill="both", expand=True, padx=12, pady=(2, 12))
        for tag, color in (("ok", ACCENT), ("err", RED), ("warn", AMBER), ("dim", FG_DIM)):
            self.detail.tag_config(tag, foreground=color)

        # 按钮区
        foot = tk.Frame(self, bg=BG)
        foot.pack(side="bottom", fill="x", padx=16, pady=(4, 10))
        self.btn_fix = make_button(foot, "一键修复（钉死为 adb）", self.do_fix, accent=True)
        self.btn_fix.pack(side="left")
        self.btn_restore = make_button(foot, "还原出厂配置", self.do_restore)
        self.btn_restore.pack(side="left", padx=8)
        self.btn_refresh = make_button(foot, "重新检查", self.refresh)
        self.btn_refresh.pack(side="left", padx=8)
        make_button(foot, "关闭", self._close).pack(side="right")

        tk.Label(
            self,
            text="原理：车机 USB 功能集默认含 carplay_carlife，车载探测服务会周期性重配 USB gadget，"
                 "每次重配都会拆掉 adbd 通道 → adb 掉线（USB 硬件仍在）。钉死为 adb 后不再被重配。"
                 "本车没有 CarPlay 功能，钉死无副作用；工具在连上设备时会自动执行。",
            bg=BG, fg=FG_DIM, font=("Microsoft YaHei UI", 8),
            wraplength=780, justify="left", anchor="w",
        ).pack(side="bottom", fill="x", padx=16, pady=(0, 4))

    # ---------- 状态 ----------
    def _alive(self) -> bool:
        if self._closed:
            return False
        try:
            return bool(self.winfo_exists())
        except tk.TclError:
            return False

    def _append(self, text: str, tag: str = ""):
        if not self._alive():
            return
        self.detail.configure(state="normal")
        self.detail.insert("end", text if text.endswith("\n") else text + "\n", tag)
        self.detail.see("end")
        self.detail.configure(state="disabled")

    def _clear(self):
        if not self._alive():
            return
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.configure(state="disabled")

    # ---------- 检查 ----------
    def refresh(self):
        if self.running:
            return
        if self._closed:
            return
        if self.app.busy:
            self.lbl_state.configure(text="主窗口有操作进行中")
            return
        self.running = True
        self.lbl_state.configure(text="检查中…", fg=AMBER)
        set_enabled(self.btn_refresh, False)
        set_enabled(self.btn_fix, False)
        set_enabled(self.btn_restore, False)

        def work():
            info = self.app.client.usb_binding()
            health = self.app.client.link_health()
            return info, health

        self.app.run_task(
            work,
            on_done=lambda result: self._done(result[0], result[1]),
            on_error=lambda e: self._done(None, {"error": str(e)}),
        )

    def _done(self, info, health):
        self.running = False
        if not self._alive():
            return
        set_enabled(self.btn_refresh, True)
        set_enabled(self.btn_fix, True)
        set_enabled(self.btn_restore, True)
        self._clear()

        if info is None:
            self.lbl_state.configure(text="检查失败", fg=RED)
            self.lbl_verdict.configure(text="✗ 读取失败", fg=RED)
            self.lbl_reason.configure(text=str(health.get("error", "")))
            return

        if info["risky"]:
            self.lbl_verdict.configure(text="⚠ 存在 adb 掉线隐患", fg=AMBER)
            self.lbl_reason.configure(text=info["reason"])
            self.lbl_state.configure(text="需要修复", fg=AMBER)
        else:
            self.lbl_verdict.configure(text="✓ 链路配置正常", fg=ACCENT)
            self.lbl_reason.configure(text="USB 功能集为纯 adb，不会被 CarPlay 探测重配")
            self.lbl_state.configure(text="正常", fg=ACCENT)

        self._append("—— USB 配置 ——", "dim")
        self._append(f"persist.vendor.usb.config = {info['persist_vendor'] or '(空)'}",
                     "err" if "carplay" in info["persist_vendor"].lower() else "ok")
        self._append(f"persist.sys.usb.config    = {info['persist_sys'] or '(空)'}",
                     "err" if "carplay" in info["persist_sys"].lower() else "ok")
        self._append(f"sys.usb.config            = {info['sys_config'] or '(空)'}")
        self._append(f"sys.usb.state             = {info['sys_state'] or '(空)'}")

        self._append("")
        self._append("—— 运行状态 ——", "dim")
        if health.get("uptime"):
            self._append(f"车机运行时长   = {health['uptime'] / 60:.1f} 分钟")
        if health.get("adbd_boot"):
            self._append(f"adbd 启动于     = 开机后 {health['adbd_boot']:.1f} 秒"
                         "（数值不变说明 adbd 没重启过）")
        if health.get("disconnects") is not None and health["disconnects"] >= 0:
            self._append(f"USB 断开计数   = {health['disconnects']} 次（dmesg）", 
                         "warn" if health["disconnects"] > 3 else "")
            self._append(f"USB 配置完成数 = {health['configured']} 次（dmesg）")
        else:
            self._append("USB 断开计数   = 读不到（普通 shell 无权读 dmesg）", "dim")

    # ---------- 修复 ----------
    def do_fix(self):
        # 本车没有 CarPlay，钉死为 adb 无副作用，不再二次确认
        if self.running or self.app.busy:
            return
        self._run_fix()

    def do_restore(self):
        if self.running or self.app.busy:
            return
        if not messagebox.askyesno(
            APP_TITLE,
            "还原车机出厂 USB 配置（carplay_carlife,adb）？\n\n"
            "还原后 adb 可能重新开始周期性掉线。",
        ):
            return
        self._run_fix(restore=True)

    def _run_fix(self, restore=False):
        if self.running or self.app.busy or self._closed:
            return
        self.running = True
        set_enabled(self.btn_fix, False)
        set_enabled(self.btn_restore, False)
        set_enabled(self.btn_refresh, False)
        self.lbl_state.configure(text="正在恢复…" if restore else "正在修复…")

        def work():
            if restore:
                return self.app.client.restore_usb_binding()
            return self.app.client.fix_usb_binding()

        def done(_result):
            self._fix_done()

        def failed(e):
            self.app.log(f"✗ USB 链路修复失败：{e}")
            self._fix_done()

        self.app.run_task(work, on_done=done, on_error=failed)

    def _fix_done(self):
        self.running = False
        if not self._alive():
            return
        set_enabled(self.btn_fix, True)
        set_enabled(self.btn_restore, True)
        set_enabled(self.btn_refresh, True)
        self.refresh()

    def _close(self):
        self._closed = True
        self.destroy()


class ShellWindow(tk.Toplevel):
    """命令终端：手输 adb 命令 + 一排预设命令，输出只在本窗口内滚动。"""

    def __init__(self, app: App):
        super().__init__(app.root)
        self.app = app
        self.running = False
        self._closed = False
        self.mode_var = tk.StringVar(value="shell")
        self.cmd_var = tk.StringVar()
        self._history = []          # 本次会话输入过的命令，↑/↓ 翻
        self._hist_pos = -1
        self._lynk_probe_after = None

        self.title("ADB 命令终端")
        apply_window_icon(self)
        self.geometry("900x680")
        self.minsize(760, 540)
        self.configure(bg=BG)
        self.transient(app.root)
        self.protocol("WM_DELETE_WINDOW", self._close)

        self._build()
        self._append_info(self._target_text())
        self._append_info("模式 shell = 车机内执行（自动走 adb shell）；模式 adb = 本机 adb 子命令")
        self._append_info("提示：shell 模式里 pm install 会自动改写成 ins''tall，绕过车机 adbd 过滤")

    # ---------- UI ----------
    def _build(self):
        top = tk.Frame(self, bg=BG)
        top.pack(fill="x", padx=16, pady=(14, 6))
        tk.Label(top, text="命令终端", bg=BG, fg=FG,
                 font=("Microsoft YaHei UI", 16, "bold")).pack(side="left")
        self.lbl_target = tk.Label(top, text=self._target_short(), bg=BG, fg=FG_DIM,
                                   font=("Microsoft YaHei UI", 9))
        self.lbl_target.pack(side="right")

        # 预设命令区：按钮自动换行，宽度按窗口宽度算列数
        preset = flat_panel(self)
        preset.pack(fill="x", padx=16, pady=4, ipady=6)
        tk.Label(preset, text="预设命令", bg=PANEL, fg=FG_DIM,
                 font=("Microsoft YaHei UI", 9), anchor="w").pack(
            fill="x", padx=12, pady=(6, 2))
        self.preset_box = tk.Frame(preset, bg=PANEL)
        self.preset_box.pack(fill="x", padx=8, pady=(0, 6))
        self._preset_buttons = []
        self._preset_cols = 0
        self._reflow_presets(5)
        self.bind("<Configure>", self._on_resize)

        # ---- Lynk 管家一键授权（独立一行，不放网格，避免被多列拆散）----
        # 这台车机没有「安装未知应用」设置页，Lynk 管家只能靠 adb 授权。
        # 把两条命令合成一次点击，省去用户手输/粘错。
        lynk_row = tk.Frame(preset, bg=PANEL)
        lynk_row.pack(fill="x", padx=12, pady=(2, 8))
        self.btn_lynk_grant = make_button(
            lynk_row, "⚡ 一键授权 Lynk 管家", self.on_lynk_grant, accent=True)
        self.btn_lynk_grant.pack(side="left")
        self.lbl_lynk_state = tk.Label(
            lynk_row, text="未检测", bg=PANEL, fg=FG_DIM,
            font=("Microsoft YaHei UI", 9), anchor="w")
        self.lbl_lynk_state.pack(side="left", padx=10)
        tk.Label(lynk_row, text=f"{LYNK_PKG}", bg=PANEL, fg=FG_DIM,
                 font=("Consolas", 8)).pack(side="right")
        # 打开终端时先探一次当前状态，让用户知道要不要点
        self._schedule_lynk_probe(300)

        # 输入行
        entry_box = flat_panel(self)
        entry_box.pack(fill="x", padx=16, pady=4, ipady=8)
        row = tk.Frame(entry_box, bg=PANEL)
        row.pack(fill="x", padx=12, pady=(8, 4))
        tk.Label(row, text="模式", bg=PANEL, fg=FG_DIM,
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.cb_mode = ttk.Combobox(row, textvariable=self.mode_var, state="readonly",
                                    values=("shell", "adb"), width=7,
                                    font=("Consolas", 9))
        self.cb_mode.pack(side="left", padx=8)
        self.entry = tk.Entry(row, textvariable=self.cmd_var, bg=PANEL2, fg=FG,
                              insertbackground=FG, relief="flat", font=("Consolas", 10))
        self.entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.entry.bind("<Return>", lambda _e: self.on_run())
        self.entry.bind("<Up>", self._hist_up)
        self.entry.bind("<Down>", self._hist_down)
        self.cb_mode.bind("<<ComboboxSelected>>", lambda _e: self.entry.focus_set())

        self.btn_run = make_button(row, "执行", self.on_run, accent=True)
        self.btn_run.pack(side="left")
        self.btn_clear = make_button(row, "清屏", self.clear)
        self.btn_clear.pack(side="left", padx=8)

        row2 = tk.Frame(entry_box, bg=PANEL)
        row2.pack(fill="x", padx=12, pady=(0, 6))
        tk.Label(row2, text="例：shell 模式  ls -l /sdcard   ｜   adb 模式  forward tcp:8080 tcp:8080",
                 bg=PANEL, fg=FG_DIM, font=("Microsoft YaHei UI", 8), anchor="w").pack(
            side="left")

        # 输出区
        out = flat_panel(self)
        out.pack(fill="both", expand=True, padx=16, pady=(4, 4))
        head = tk.Frame(out, bg=PANEL)
        head.pack(fill="x", padx=12, pady=(8, 0))
        tk.Label(head, text="输出", bg=PANEL, fg=FG_DIM,
                 font=("Microsoft YaHei UI", 9), anchor="w").pack(side="left")
        self.lbl_state = tk.Label(head, text="就绪", bg=PANEL, fg=FG_DIM,
                                  font=("Microsoft YaHei UI", 9))
        self.lbl_state.pack(side="right")
        self.outbox = scrolledtext.ScrolledText(
            out, bg=PANEL2, fg=FG, insertbackground=FG, relief="flat",
            font=("Consolas", 9), state="disabled", wrap="none", height=16,
        )
        self.outbox.pack(fill="both", expand=True, padx=12, pady=(2, 12))
        for tag, color in (("ok", ACCENT), ("err", RED), ("warn", AMBER),
                           ("cmd", HOVER_ACCENT), ("info", FG_DIM)):
            self.outbox.tag_config(tag, foreground=color)

        # 底栏
        foot = tk.Frame(self, bg=BG)
        foot.pack(side="bottom", fill="x", padx=16, pady=(0, 8))
        make_button(foot, "复制输出", self.copy_output).pack(side="right")
        make_button(foot, "关闭", self._close).pack(side="right", padx=(0, 8))
        self.entry.focus_set()

    def _target_short(self) -> str:
        c = self.app.client
        if not c.serial:
            return "未连接设备"
        return f"{c.model or '未知型号'}  ({c.serial})"

    def _target_text(self) -> str:
        return f"目标设备：{self._target_short()}"

    def _reflow_presets(self, cols: int):
        if cols == self._preset_cols:
            return
        self._preset_cols = cols
        for b in self._preset_buttons:
            b.destroy()
        self._preset_buttons = []
        for i, (label, mode, cmd) in enumerate(ADB_PRESETS):
            b = make_button(self.preset_box, label,
                            lambda m=mode, c=cmd: self.on_preset(m, c))
            b.grid(row=i // cols, column=i % cols, padx=3, pady=3, sticky="ew")
            if self.running:
                set_enabled(b, False)
            self._preset_buttons.append(b)
        for c in range(cols):
            self.preset_box.grid_columnconfigure(c, weight=1)

    def _on_resize(self, event):
        if event.widget is not self:
            return
        # 每个按钮大约占 110px，最少 3 列
        self._reflow_presets(max(3, min(7, event.width // 115)))

    # ---------- 输出 ----------
    def _alive(self) -> bool:
        if self._closed:
            return False
        try:
            return bool(self.winfo_exists())
        except tk.TclError:
            return False

    def _append(self, text: str, tag: str = ""):
        if not self._alive():
            return
        self.outbox.configure(state="normal")
        ts = time.strftime("%H:%M:%S")
        if tag == "cmd":
            self.outbox.insert("end", f"\n[{ts}] {text}\n", tag)
        elif tag == "info":
            self.outbox.insert("end", f"[{ts}] {text}\n", tag)
        else:
            self.outbox.insert("end", text if text.endswith("\n") else text + "\n", tag)
        self.outbox.see("end")
        self.outbox.configure(state="disabled")

    def _append_info(self, text: str):
        self._append(text, "info")

    def clear(self):
        if not self._alive():
            return
        self.outbox.configure(state="normal")
        self.outbox.delete("1.0", "end")
        self.outbox.configure(state="disabled")

    def copy_output(self):
        if not self._alive():
            return
        text = self.outbox.get("1.0", "end").strip()
        self.clipboard_clear()
        self.clipboard_append(text)
        self.lbl_state.configure(text=f"已复制 {len(text)} 字符")

    # ---------- 历史 ----------
    def _hist_up(self, _event=None):
        if not self._history:
            return "break"
        self._hist_pos = max(0, self._hist_pos - 1) if self._hist_pos >= 0 else len(self._history) - 1
        self.cmd_var.set(self._history[self._hist_pos])
        self.entry.icursor("end")
        return "break"

    def _hist_down(self, _event=None):
        if not self._history:
            return "break"
        self._hist_pos += 1
        if self._hist_pos >= len(self._history):
            self._hist_pos = -1
            self.cmd_var.set("")
        else:
            self.cmd_var.set(self._history[self._hist_pos])
        self.entry.icursor("end")
        return "break"

    # ---------- 执行 ----------
    def on_preset(self, mode: str, cmd: str):
        if self.running:
            return
        if getattr(self.app, "busy", False):
            self._append("⚠ 主窗口有操作进行中（上传/安装/抓日志），等它结束再执行命令", "warn")
            return
        if mode == "shot":
            self._run_shot()
            return
        if mode:
            self.mode_var.set(mode)
        self.cmd_var.set(cmd)
        self.on_run()

    # ---------- Lynk 管家一键授权 ----------
    def on_lynk_grant(self):
        """执行两条授权命令，跑完自动回读状态确认。"""
        if self.running:
            return
        if getattr(self.app, "busy", False):
            self._append("⚠ 主窗口有操作进行中，等它结束再授权", "warn")
            return
        if not self.app.client.serial:
            self._append("⚠ 没有连接车机，先选设备", "err")
            return

        self.mode_var.set("shell")
        self.cmd_var.set(LYNK_GRANT_CMD)
        self._append(f"[{time.strftime('%H:%M:%S')}] [authorize] {LYNK_GRANT_CMD}", "cmd")
        self._append_info(f"开始授权 {LYNK_PKG} …")

        def work():
            code, out = self.app.client.shell_cmd(LYNK_GRANT_CMD, timeout=60)
            if code != 0:
                return code, out, False, ""
            ok, detail = self._probe_lynk_state()
            return code, out, ok, detail

        self.app.run_task(
            work,
            on_started=lambda _token: self._begin_running_ui("授权中…"),
            on_done=lambda result: self._lynk_grant_done(*result),
            on_error=self._lynk_grant_error,
        )

    def _lynk_grant_done(self, code: int, out: str, ok: bool, detail: str):
        if not self._alive():
            return
        self._end_running_ui()
        self.lbl_target.configure(text=self._target_short())
        text = (out or "").strip()
        if text:
            self._append(text if text.endswith("\n") else text + "\n")

        if code != 0:
            self._append(f"✗ 授权命令返回码 {code}", "err")
            self._append("  可能原因：包名不存在 / 车机未连 / adb 断开", "warn")
            self.lbl_lynk_state.configure(text="授权失败", fg=RED)
            return

        if ok:
            self._append("✓ 授权完成：安装权限 = allow，WRITE_SECURE_SETTINGS = granted", "ok")
            self._append_info("现在可以在 Lynk 管家里点上传记录安装 APK 了（重启不丢，卸载才需重做）")
            self.lbl_lynk_state.configure(text="✓ 已授权", fg=ACCENT)
        else:
            self._append(f"⚠ 命令执行了但状态未到位：{detail}", "warn")
            self.lbl_lynk_state.configure(text="状态异常", fg=AMBER)

    def _lynk_grant_error(self, err):
        if not self._alive():
            return
        self._end_running_ui()
        self._append(f"✗ 授权异常：{err}", "err")
        self.lbl_lynk_state.configure(text="授权失败", fg=RED)

    def _probe_lynk_state(self):
        """回读两项权限（单次 shell 往返）。返回 (是否都通过, 描述)。"""
        client = self.app.client
        if not client.serial:
            return False, "未连接设备"

        code, out = client.shell_cmd(LYNK_VERIFY_CMD, timeout=20)
        text = out or ""
        if LYNK_PROBE_MARK not in text:
            reason = text.strip().splitlines()[-1] if text.strip() else f"返回码 {code}"
            return False, f"读取失败：{reason}"
        op_part, grant_part = text.split(LYNK_PROBE_MARK, 1)
        op_ok = "allow" in op_part
        grant_ok = "granted=true" in grant_part

        if op_ok and grant_ok:
            return True, "ok"
        parts = []
        if not op_ok:
            op_text = op_part.strip()
            last_line = op_text.splitlines()[-1] if op_text else "读取失败"
            parts.append(f"安装权限={last_line}")
        if not grant_ok:
            parts.append("WRITE_SECURE_SETTINGS 未授予")
        return False, "；".join(parts)

    def _cancel_lynk_probe_timer(self):
        if self._lynk_probe_after is not None:
            try:
                self.after_cancel(self._lynk_probe_after)
            except tk.TclError:
                pass
            self._lynk_probe_after = None

    def _schedule_lynk_probe(self, delay_ms):
        if self._closed:
            return
        self._cancel_lynk_probe_timer()
        try:
            self._lynk_probe_after = self.after(
                delay_ms, self._run_scheduled_lynk_probe
            )
        except tk.TclError:
            pass

    def _run_scheduled_lynk_probe(self):
        self._lynk_probe_after = None
        self.refresh_lynk_state()

    def refresh_lynk_state(self):
        """打开终端时探测一次，把当前状态显示在按钮旁边。"""
        if self._closed:
            return
        if not self.app.client.serial:
            self.lbl_lynk_state.configure(text="未连接设备", fg=FG_DIM)
            return
        if self.running or self.app.busy:
            self.lbl_lynk_state.configure(text="主窗口忙，稍后检测", fg=FG_DIM)
            self._schedule_lynk_probe(800)
            return

        self.lbl_lynk_state.configure(text="检测中…", fg=FG_DIM)
        self.app.run_task(
            self._probe_lynk_state,
            on_done=self._lynk_state_done,
            on_error=lambda e: self._lynk_state_done((False, f"读取失败：{e}")),
        )

    def _lynk_state_done(self, result):
        ok, detail = result
        if not self._alive():
            return
        if ok:
            self.lbl_lynk_state.configure(text="✓ 已授权", fg=ACCENT)
        elif detail == "未连接设备":
            self.lbl_lynk_state.configure(text="未连接设备", fg=FG_DIM)
        elif detail.startswith("读取失败"):
            self.lbl_lynk_state.configure(text="状态读取失败，点按钮重试", fg=AMBER)
        else:
            self.lbl_lynk_state.configure(text="未授权，点左侧按钮", fg=AMBER)

    def on_run(self):
        if self.running:
            self.lbl_state.configure(text="上一条命令还在执行，请稍候")
            return
        if getattr(self.app, "busy", False):
            self._append("⚠ 主窗口有操作进行中（上传/安装/抓日志），等它结束再执行命令", "warn")
            return
        cmd = self.cmd_var.get().strip()
        if not cmd:
            return
        mode = self.mode_var.get()
        # 用户在输入框里写了 "adb shell ..." 前缀时自动纠正模式，避免重复拼 shell
        if cmd.startswith("adb "):
            rest = cmd[4:].strip()
            if rest == "shell":
                self.mode_var.set("shell")
                self._append("⚠ 请输入 shell 后面的部分，例如 ls -l /sdcard", "warn")
                self.entry.focus_set()
                return
            if rest.startswith("shell "):
                # 去掉 shell 关键字，剩下才是要交给设备端的命令
                mode, cmd = "shell", rest[len("shell "):].strip()
            else:
                mode, cmd = "adb", rest
            self.mode_var.set(mode)
            self.cmd_var.set(cmd)

        if not self.app.client.serial:
            self._append("✗ 尚未选择设备，请回到主窗口点「重新检测」", "err")
            return

        self._history.append(cmd)
        if len(self._history) > 200:
            self._history = self._history[-200:]
        self._hist_pos = -1
        self._append(f"[{mode}] {cmd}", "cmd")

        def work():
            if mode == "shell":
                return self.app.client.shell_cmd(cmd)
            return self.app.client.adb_cmd(cmd)

        self.app.run_task(
            work,
            on_started=lambda _token: self._begin_running_ui("执行中…"),
            on_done=lambda result: self._done(result[0], result[1]),
            on_error=lambda e: self._done(-1, f"执行异常：{e}"),
        )

    def _run_shot(self):
        if self.running or self.app.busy:
            return
        if not self.app.client.serial:
            self._append("✗ 尚未选择设备，请先点「重新检测」", "err")
            return
        self._append("截图 → 拉回本地 logs/ …", "cmd")

        def work():
            local = self.app.client.screenshot()
            return (0, local) if local else (-1, "截图失败（详见主日志）")

        self.app.run_task(
            work,
            on_started=lambda _token: self._begin_running_ui("截图中…"),
            on_done=lambda result: self._done(
                result[0], result[1], is_shot=True
            ),
            on_error=lambda e: self._done(
                -1, f"执行异常：{e}", is_shot=True
            ),
        )

    def _done(self, code, out, is_shot=False):
        if not self._alive():
            return
        self._end_running_ui()
        self.lbl_target.configure(text=self._target_short())
        if is_shot:
            if code == 0 and out:
                self._append(f"✓ 已保存：{out}", "ok")
            else:
                self._append(f"✗ {out}", "err")
            self.app.log(f"终端截图：{out}")
            return
        body = (out or "").rstrip()
        if body:
            tag = "" if code == 0 else "err"
            self._append(body, tag)
        else:
            self._append("（无输出）", "info")
        if code == 0:
            self.lbl_state.configure(text="完成")
        else:
            self.lbl_state.configure(text=f"退出码 {code}")
            if "车机未连接" in (out or "") or "尚未选择设备" in (out or ""):
                self._append("⚠ 链路可能已断开，回主窗口点「重新检测」", "warn")
        self.entry.focus_set()

    def _begin_running_ui(self, status_text="执行中…"):
        self.running = True
        set_enabled(self.btn_run, False)
        for b in self._preset_buttons:
            set_enabled(b, False)
        set_enabled(self.btn_lynk_grant, False)
        self.lbl_state.configure(text=status_text)

    def _end_running_ui(self):
        self.running = False
        set_enabled(self.btn_run, True)
        for b in self._preset_buttons:
            set_enabled(b, True)
        set_enabled(self.btn_lynk_grant, True)
        self.lbl_state.configure(text="就绪")

    def _close(self):
        self._closed = True
        self._cancel_lynk_probe_timer()
        self.destroy()


def main():
    if "--selftest" in sys.argv:
        adb = find_adb()
        aapt2 = find_aapt2()
        icon = asset_path("assets", "icon.ico")
        donate = asset_path("assets", "donate", "wechat.png")
        print("adb:", adb if os.path.isfile(adb) else "未找到")
        print("aapt2:", aapt2 or "未找到")
        print("icon:", icon or "未找到")
        print("donate:", donate or "未找到")
        ok = (
            os.path.isfile(adb) and bool(aapt2) and bool(icon) and bool(donate)
        )
        if not ok:
            sys.exit(1)
        return
    enable_dpi_awareness()
    root = tk.Tk()
    apply_window_icon(root)
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
