"""Windows GUI for the existing local build and Ubuntu deployment commands."""

import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
from dataclasses import dataclass
from pathlib import Path
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText


DEPLOY = Path(__file__).resolve().parent
ROOT = DEPLOY.parent
LOCAL_PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
SERVER_FILE = ROOT / "local_state" / "knowledge_upload_server.txt"
SERVER_PATTERN = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9.-]*")
CONTROL = {"start", "stop", "status", "takeover"}
PUBLISH_ACTIONS = {"publish", "publish_diagnostics"}
TAKEOVER_REQUIRED = 10  # Returned by the remote start helper before changing a manual instance.
LABELS = {
    "start": "启动远端机器人",
    "takeover": "停止旧实例并接管",
    "stop": "停止远端机器人",
    "status": "刷新远端状态",
    "code": "上传机器人代码",
    "build": "构建本地知识库",
    "publish": "发布知识库到云端",
    "publish_diagnostics": "发布任务工具链源码",
}
STATES = {
    "active": "运行中",
    "inactive": "已停止",
    "failed": "运行故障",
    "activating": "正在启动",
    "deactivating": "正在停止",
    "reloading": "正在重载",
}


@dataclass(frozen=True)
class JobResult:
    code: int
    state: str | None = None


def normalize_target(value):
    value = value.strip()
    if not SERVER_PATTERN.fullmatch(value):
        raise ValueError("请输入 IP、主机名或 user@host（不含端口或空格）。")
    return value if "@" in value else "ubuntu@" + value


def job_command(action, target, state_file, use_terminal=False):
    if action == "build":
        return [str(LOCAL_PYTHON), "-B", "-u", str(ROOT / "build_knowledge.py")]

    target = normalize_target(target)
    command = ["powershell.exe", "-NoProfile"]
    if not use_terminal:
        command.append("-NonInteractive")
    command += ["-ExecutionPolicy", "Bypass", "-File"]
    if action in CONTROL:
        remote_action = "start" if action == "takeover" else action
        command += [str(DEPLOY / "control_robot.ps1"), "-Action", remote_action, "-StateFile", str(state_file)]
        if action == "takeover":
            command.append("-TakeOver")
    elif action == "code":
        command.append(str(DEPLOY / "upload_python.ps1"))
    elif action == "publish":
        command += [str(DEPLOY / "upload_knowledge.ps1"), "-NoSaveServer"]
    elif action == "publish_diagnostics":
        command.append(str(DEPLOY / "upload_diagnostics.ps1"))
    else:
        raise ValueError("未知的管理操作。")
    command += ["-Server", target]
    if not use_terminal:
        command.append("-BatchMode")
    return command


def read_service_state(state_file):
    try:
        lines = state_file.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return None
    properties = dict(line.split("=", 1) for line in lines if "=" in line)
    if properties.get("LoadState") == "not-found":
        return "not-found"
    active = properties.get("ActiveState", "")
    if properties.get("LoadState") == "loaded" and re.fullmatch(r"[a-z-]+", active):
        return active
    return None


def run_job(action, target, use_terminal, log):
    with tempfile.TemporaryDirectory(prefix="ragrobot-manager-") as folder:
        state_file = Path(folder) / "service-state.txt"
        if use_terminal:
            # pythonw.exe has no console. The sibling python.exe can host OpenSSH's password prompt.
            python = Path(sys.executable).with_name("python.exe")
            command = [str(python), "-B", str(Path(__file__).resolve()), "--terminal", action, target, str(state_file)]
            with subprocess.Popen(command, cwd=ROOT, creationflags=subprocess.CREATE_NEW_CONSOLE) as child:
                log("已打开独立终端。请在那里输入 SSH 密码、查看输出，完成后按回车返回。\n")
                code = child.wait()
        else:
            command = job_command(action, target, state_file)
            env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
            with subprocess.Popen(
                command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW,
            ) as child:
                for line in child.stdout:
                    log(line)
                code = child.wait()
        return JobResult(code, read_service_state(state_file) if action in CONTROL else None)


def terminal_main(action, target, state_file):
    if action not in CONTROL | PUBLISH_ACTIONS | {"code"}:
        return 1
    print(f"{LABELS[action]}：{target}", flush=True)
    try:
        code = subprocess.call(job_command(action, target, state_file, use_terminal=True), cwd=ROOT)
    except (OSError, ValueError) as exc:
        print(f"无法执行：{exc}")
        code = 1
    print(f"\n操作已结束（退出码 {code}）。")
    try:
        input("按回车关闭终端。")
    except (EOFError, KeyboardInterrupt):
        pass
    return code


class RobotManager:
    def __init__(self, root, runner=run_job):
        self.root = root
        self.runner = runner
        self.events = queue.Queue()
        self.busy = False
        self.takeover_available = False
        self.last_build = None
        self.buttons = {}
        self.server = tk.StringVar()
        self.password_mode = tk.BooleanVar()
        self.status = tk.StringVar(value="未查询")
        self.build_status = tk.StringVar(value="本次未构建")
        self.activity = tk.StringVar(value="就绪")

        root.title("飞书 RAG 机器人管理")
        root.geometry("900x640")
        root.minsize(680, 500)
        root.protocol("WM_DELETE_WINDOW", self.close)

        page = ttk.Frame(root, padding=16)
        page.pack(fill="both", expand=True)
        connection = ttk.LabelFrame(page, text="远端 Ubuntu", padding=10)
        connection.pack(fill="x")
        connection.columnconfigure(1, weight=1)
        ttk.Label(connection, text="SSH 目标").grid(row=0, column=0, padx=(0, 8), sticky="w")
        self.server_entry = ttk.Entry(connection, textvariable=self.server)
        self.server_entry.grid(row=0, column=1, sticky="ew")
        self.password_check = ttk.Checkbutton(
            connection, text="在独立终端输入 SSH 密码", variable=self.password_mode,
        )
        self.password_check.grid(row=0, column=2, padx=(12, 0), sticky="w")
        ttk.Label(connection, text="机器人状态").grid(row=1, column=0, pady=(8, 0), sticky="w")
        ttk.Label(connection, textvariable=self.status).grid(row=1, column=1, pady=(8, 0), sticky="w")
        self.takeover_button = ttk.Button(
            connection, text=LABELS["takeover"], command=lambda: self.start_job("takeover"),
        )
        self.takeover_button.grid(row=1, column=2, padx=(12, 0), pady=(8, 0), sticky="w")
        self.takeover_button.grid_remove()

        operations = ttk.LabelFrame(page, text="机器人与代码", padding=10)
        operations.pack(fill="x", pady=(10, 0))
        operation_buttons = ttk.Frame(operations)
        operation_buttons.pack(fill="x")
        for action in ("status", "start", "stop", "code"):
            self.add_button(operation_buttons, action)
        ttk.Label(operations, text="停机前请等白名单回执发完；上传代码前请先停机。").pack(anchor="w", pady=(4, 0))

        knowledge = ttk.LabelFrame(page, text="知识库", padding=10)
        knowledge.pack(fill="x", pady=(10, 0))
        knowledge_buttons = ttk.Frame(knowledge)
        knowledge_buttons.pack(fill="x")
        for action in ("build", "publish"):
            self.add_button(knowledge_buttons, action)
        ttk.Label(knowledge_buttons, textvariable=self.build_status).pack(side="left", padx=(8, 0))
        ttk.Label(knowledge, text="本机构建前请先停本机机器人；云端发布会短暂停服，成功后自动启动。").pack(anchor="w", pady=(4, 0))

        diagnostics = ttk.LabelFrame(page, text="任务工具链源码", padding=10)
        diagnostics.pack(fill="x", pady=(10, 0))
        diagnostics_buttons = ttk.Frame(diagnostics)
        diagnostics_buttons.pack(fill="x")
        self.add_button(diagnostics_buttons, "publish_diagnostics")
        ttk.Label(diagnostics, text="扫描本机 TaskEditorDataTools 目录（含未提交和新增文件）。不重启机器人。").pack(anchor="w", pady=(4, 0))

        ttk.Label(page, textvariable=self.activity).pack(anchor="w", pady=(10, 4))
        self.log = ScrolledText(page, wrap="word", height=10, state="disabled")
        self.log.pack(fill="both", expand=True)

        try:
            self.server.set(SERVER_FILE.read_text(encoding="utf-8-sig").strip())
        except FileNotFoundError:
            self.append_log("未保存 SSH 目标，可在上方填写。\n")
        except (OSError, UnicodeError):
            self.append_log("无法读取已保存的 SSH 目标，请在上方填写。\n")
        self.server.trace_add("write", self.on_target_changed)
        self.append_log("先刷新状态确认远端服务。默认使用 SSH 密钥；修改 SSH 目标只影响本次面板。\n")
        self.root.after(60, self.drain_events)

    def add_button(self, parent, action):
        button = ttk.Button(parent, text=LABELS[action], command=lambda: self.start_job(action))
        button.pack(side="left", padx=(0, 8))
        self.buttons[action] = button

    def append_log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text)
        self.log.see("end")
        self.log.configure(state="disabled")

    def show_notice(self, text):
        self.activity.set(text)
        self.append_log(text + "\n")

    def show_takeover(self, visible):
        self.takeover_available = visible
        if visible:
            self.takeover_button.grid()
        else:
            self.takeover_button.grid_remove()

    def on_target_changed(self, *_):
        self.status.set("未查询")
        self.show_takeover(False)

    def set_busy(self, busy):
        self.busy = busy
        state = "disabled" if busy else "normal"
        for action, button in self.buttons.items():
            button.configure(state="disabled" if action == "publish" and self.last_build == "failed" else state)
        self.takeover_button.configure(state=state)
        self.server_entry.configure(state=state)
        self.password_check.configure(state=state)

    def start_job(self, action):
        if self.busy or (action == "publish" and self.last_build == "failed"):
            return
        if action == "takeover" and not self.takeover_available:
            return
        if action in PUBLISH_ACTIONS | {"build", "code"} and not LOCAL_PYTHON.is_file():
            self.show_notice("本机环境未初始化：请先运行「tools → 初始化环境.bat」。")
            return
        try:
            target = normalize_target(self.server.get()) if action != "build" else ""
        except ValueError as exc:
            self.show_notice(f"SSH 目标无效：{exc}")
            self.server_entry.focus_set()
            return

        use_terminal = action != "build" and self.password_mode.get()
        self.set_busy(True)
        self.activity.set(f"正在{LABELS[action]}…")
        if action in CONTROL | PUBLISH_ACTIONS:
            self.show_takeover(False)
            self.status.set("待确认")
        if action == "build":
            self.build_status.set("正在构建…")
        where = f" · {target}" if target else ""
        self.append_log(f"\n—— {LABELS[action]}{where} ——\n")
        threading.Thread(target=self.work, args=(action, target, use_terminal), daemon=True).start()

    def work(self, action, target, use_terminal):
        try:
            result = self.runner(action, target, use_terminal, lambda line: self.events.put(("log", line)))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            self.events.put(("log", f"无法执行：{exc}\n"))
            result = JobResult(-1)
        self.events.put(("done", action, result, use_terminal))

    def drain_events(self):
        # Bound each pass so a chatty process does not starve Tk's event loop.
        for _ in range(100):
            try:
                kind, *args = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self.append_log(*args)
            else:
                self.finish_job(*args)
        self.root.after(60, self.drain_events)

    def finish_job(self, action, result, use_terminal):
        summary = "完成" if result.code == 0 else f"未成功（退出码 {result.code}）"
        needs_takeover = action == "start" and result.code == TAKEOVER_REQUIRED
        if needs_takeover:
            summary = "发现手动运行的旧机器人"
            self.status.set("旧机器人手动运行中 · 尚未接管")
            self.show_takeover(True)
        elif action in CONTROL:
            if result.state == "not-found":
                self.status.set("尚未配置 · 点击「启动远端机器人」自动配置")
            elif result.state:
                self.status.set(f"{STATES.get(result.state, '服务状态')}（{result.state}）")
            else:
                self.status.set("未确认 · 请刷新状态")
        elif action == "publish":
            self.status.set("发布时已启动（active）" if result.code == 0 else "未确认 · 请刷新状态")
            if result.code == 0:
                self.build_status.set("本地知识库已发布到云端")
        elif action == "publish_diagnostics":
            self.status.set("未确认 · 请刷新状态")
        elif action == "build":
            if result.code == 0:
                self.last_build = "ok"
                self.build_status.set("本地已构建 · 未上传")
            elif result.code == 2:
                self.last_build = "skipped"
                summary = "本地已构建，有来源跳过 · 未上传"
                self.build_status.set("有来源跳过 · 不保留旧内容")
                self.append_log("请先核对跳过的来源。发布后，这些来源的旧内容不会保留在云端索引中。\n")
            else:
                self.last_build = "failed"
                self.build_status.set("构建失败 · 暂停发布，直至重新构建成功")
        if use_terminal:
            summary += " · 详细输出见独立终端"
        self.show_notice(f"{LABELS[action]}：{summary}")
        self.set_busy(False)

    def close(self):
        if self.busy:
            self.show_notice("操作未完成，请等待当前任务结束再关闭窗口。")
        else:
            self.root.destroy()


def main():
    if len(sys.argv) == 5 and sys.argv[1] == "--terminal":
        return terminal_main(*sys.argv[2:])
    root = tk.Tk()
    RobotManager(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
