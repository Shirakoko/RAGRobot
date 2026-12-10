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
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText


DEPLOY = Path(__file__).resolve().parent
ROOT = DEPLOY.parent
LOCAL_PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
SERVER_FILE = ROOT / "local_state" / "knowledge_upload_server.txt"
SERVER_PATTERN = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9.-]*")
CONTROL = {"start", "stop", "status"}
LABELS = {
    "start": "启动远端机器人",
    "stop": "停止远端机器人",
    "status": "刷新远端状态",
    "code": "上传机器人代码",
    "build": "构建本地知识库",
    "publish": "发布知识库到云端",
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
        command += [str(DEPLOY / "control_robot.ps1"), "-Action", action, "-StateFile", str(state_file)]
        if action == "start":
            command.append("-TakeOver")
    elif action == "code":
        command.append(str(DEPLOY / "upload_python.ps1"))
    elif action == "publish":
        command += [str(DEPLOY / "upload_knowledge.ps1"), "-NoSaveServer"]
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
    if action not in CONTROL | {"code", "publish"}:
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
        self.last_build = None
        self.buttons = {}
        self.server = tk.StringVar()
        self.password_mode = tk.BooleanVar()
        self.status = tk.StringVar(value="未查询")
        self.build_status = tk.StringVar(value="本次未构建")
        self.activity = tk.StringVar(value="就绪")

        root.title("飞书 RAG 机器人管理")
        root.geometry("900x580")
        root.minsize(680, 440)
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

        operations = ttk.LabelFrame(page, text="机器人与代码", padding=10)
        operations.pack(fill="x", pady=(10, 0))
        for action in ("status", "start", "stop", "code"):
            self.add_button(operations, action)

        knowledge = ttk.LabelFrame(page, text="知识库", padding=10)
        knowledge.pack(fill="x", pady=(10, 0))
        for action in ("build", "publish"):
            self.add_button(knowledge, action)
        ttk.Label(knowledge, textvariable=self.build_status).pack(side="left", padx=(8, 0))

        ttk.Label(page, textvariable=self.activity).pack(anchor="w", pady=(10, 4))
        self.log = ScrolledText(page, wrap="word", height=10, state="disabled")
        self.log.pack(fill="both", expand=True)

        try:
            self.server.set(SERVER_FILE.read_text(encoding="utf-8-sig").strip())
        except FileNotFoundError:
            self.append_log("未保存 SSH 目标，可在上方填写。\n")
        except (OSError, UnicodeError):
            self.append_log("无法读取已保存的 SSH 目标，请在上方填写。\n")
        self.server.trace_add("write", lambda *_: self.status.set("未查询"))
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

    def set_busy(self, busy):
        self.busy = busy
        state = "disabled" if busy else "normal"
        for action, button in self.buttons.items():
            button.configure(state="disabled" if action == "publish" and self.last_build == "failed" else state)
        self.server_entry.configure(state=state)
        self.password_check.configure(state=state)

    def confirm(self, action, target):
        warnings = {
            "start": f"启动 {target} 上的机器人？\n"
                     "如果是首次启动，面板会自动配置服务，不设置开机自启。\n"
                     "如果有当前账号手动运行的旧机器人，会尝试安全接管。请先等当前白名单操作回执发完。",
            "stop": f"停止 {target} 上的机器人？请先等当前白名单操作回执发完。",
            "code": f"将当前工作区的 Python 代码上传到 {target}？\n"
                    "请先停止远端机器人。上传不会自动重启。",
            "build": "构建本机知识库？请先停止本机运行的机器人。此操作不会上传到云端。",
            "publish": f"将当前本机知识库发布到 {target}？\n"
                       "远端切换会短暂停服；发布成功后会启动机器人，即使它现在处于停止状态。",
        }
        prompt = warnings.get(action)
        if action == "publish" and self.last_build == "skipped":
            prompt += "\n本次构建有来源跳过，新索引不保留这些来源的旧内容。请先核对日志。"
        return not prompt or messagebox.askokcancel(LABELS[action], prompt, parent=self.root)

    def start_job(self, action):
        if self.busy or (action == "publish" and self.last_build == "failed"):
            return
        if action in {"build", "code", "publish"} and not LOCAL_PYTHON.is_file():
            messagebox.showerror(
                "本机环境未初始化", "请先运行「tools → 初始化环境.bat」安装项目依赖。", parent=self.root,
            )
            return
        try:
            target = normalize_target(self.server.get()) if action != "build" else ""
        except ValueError as exc:
            messagebox.showerror("SSH 目标无效", str(exc), parent=self.root)
            return
        if not self.confirm(action, target):
            return

        use_terminal = action != "build" and self.password_mode.get()
        self.set_busy(True)
        self.activity.set(f"正在{LABELS[action]}…")
        if action in CONTROL or action == "publish":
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
        if action in CONTROL:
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
        elif action == "build":
            if result.code == 0:
                self.last_build = "ok"
                self.build_status.set("本地已构建 · 未上传")
            elif result.code == 2:
                self.last_build = "skipped"
                summary = "本地已构建，有来源跳过 · 未上传"
                self.build_status.set(summary)
            else:
                self.last_build = "failed"
                self.build_status.set("构建失败 · 暂停发布，直至重新构建成功")
        if use_terminal:
            summary += " · 详细输出见独立终端"
        self.activity.set(f"{LABELS[action]}：{summary}")
        self.append_log(self.activity.get() + "\n")
        self.set_busy(False)

    def close(self):
        if self.busy:
            messagebox.showinfo("操作未完成", "请等待当前操作结束再关闭窗口。", parent=self.root)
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
