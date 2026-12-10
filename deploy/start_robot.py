"""Start the deployed robot, installing its systemd unit only if needed."""

import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import time


ROOT = Path("/opt/sptaskrobot")
SERVICE = "sptaskrobot.service"
UNIT_PATH = Path("/etc/systemd/system") / SERVICE
SYSTEMCTL = "/usr/bin/systemctl"
PYTHON = ROOT / ".venv/bin/python"
BOT = ROOT / "bot.py"
TAKEOVER_REQUIRED = 10  # Forwarded by control_robot.ps1 to the Windows panel.


class TakeoverRequired(RuntimeError):
    """An old bot was found and must not be stopped without consent."""

# Only this constant script runs under sudo. Create the unit atomically without
# replacing any existing file/link. Neither repo code nor the venv runs as root.
CREATE_UNIT = r"""
set -eu
umask 022
unit=/etc/systemd/system/sptaskrobot.service
tmp=$(/usr/bin/mktemp /etc/systemd/system/.sptaskrobot.XXXXXXXX)
trap '/usr/bin/rm -f -- "$tmp"' EXIT
/usr/bin/tee "$tmp" >/dev/null
/usr/bin/chmod 0644 "$tmp"
/usr/bin/ln -T -- "$tmp" "$unit"
"""


def unit_text(user):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", user) or user == "root":
        raise ValueError("Use a non-root SSH account to set up the robot service.")
    return f"""[Unit]
Description=Feishu RAG Robot
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=60
StartLimitBurst=3

[Service]
Type=exec
User={user}
WorkingDirectory={ROOT.as_posix()}
ExecStart={PYTHON.as_posix()} -u {BOT.as_posix()}
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=multi-user.target
"""


def say(message):
    print(message, file=sys.stderr, flush=True)


def service_state():
    result = subprocess.run(
        [SYSTEMCTL, "show", "--no-pager", "--property=LoadState,ActiveState,SubState,WorkingDirectory", SERVICE],
        capture_output=True, text=True,
    )
    props = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if result.returncode != 0 and props.get("LoadState") != "not-found":
        raise RuntimeError(result.stderr.strip() or "Unable to read systemd service state.")
    if "LoadState" not in props:
        raise RuntimeError("Ubuntu did not report a systemd service state.")
    return props


def install_unit(user):
    text = unit_text(user)
    if not os.path.lexists(UNIT_PATH):
        say("首次启动：正在注册 Ubuntu 服务（不会设置开机自启）。")
        subprocess.run(["sudo", "-n", "/bin/sh", "-c", CREATE_UNIT], input=text, text=True, check=True)
    # A prior attempt may have put the file in place before daemon-reload failed.
    subprocess.run(["sudo", "-n", SYSTEMCTL, "daemon-reload"], check=True)


def matches_bot(proc):
    args = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
    if not re.fullmatch(rb"python(?:[0-9.]+)?", args[0].rsplit(b"/", 1)[-1]):
        return False
    flags = iter(args[1:])
    for arg in flags:
        if arg == b"--":
            arg = next(flags, b"")
        elif re.fullmatch(rb"-[bBdEiIOPqRsSuvx]+", arg):
            continue
        elif arg in {b"-W", b"-X"}:
            next(flags, None)
            continue
        elif arg.startswith((b"-W", b"-X")):
            continue
        break
    else:
        return False
    script = Path(os.fsdecode(arg))
    if script.name != "bot.py":
        return False
    if not script.is_absolute():
        script = (proc / "cwd").readlink() / script
    return script.resolve() == BOT.resolve()


def manual_bots(proc_root=Path("/proc")):
    found = []
    for proc in proc_root.iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if matches_bot(proc):
                found.append(proc)
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError as exc:
            # Some unrelated processes are hidden. A relative bot.py whose
            # working directory was denied cannot safely be ruled out.
            if exc.filename and Path(exc.filename).name == "cwd":
                raise RuntimeError(f"无法判断 PID {proc.name} 是否是当前机器人。") from exc
    return found


def stop_manual(proc):
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        raise RuntimeError("该 Ubuntu 版本不支持安全接管手动进程，未停止任何进程。")
    try:
        handle = os.pidfd_open(int(proc.name))
    except ProcessLookupError:
        return
    try:
        if not matches_bot(proc):
            return
        cgroup = (proc / "cgroup").read_text(encoding="utf-8")
        services = re.findall(r"/([^/\s]+\.service)(?=/|\s|$)", cgroup)
        if proc.stat().st_uid != os.geteuid() or any(not re.fullmatch(r"user@\d+\.service", name) for name in services):
            raise RuntimeError(f"旧机器人 PID {proc.name} 不属于当前账号的手动实例，未停止它。")
        say(f"检测到手动运行的旧机器人 PID {proc.name}，正在停止并接管。")
        signal.pidfd_send_signal(handle, signal.SIGTERM)
        poll = select.poll()
        poll.register(handle, select.POLLIN)
        if not poll.poll(15000):
            raise RuntimeError("旧机器人没有在 15 秒内退出，没有强制结束，也没有启动第二个实例。")
    except (FileNotFoundError, ProcessLookupError):
        return
    finally:
        os.close(handle)


def use_service(take_over):
    import fcntl
    import pwd

    if os.geteuid() == 0:
        raise RuntimeError("请用普通 SSH 部署账号（如 ubuntu）连接，机器人不会以 root 身份运行。")
    if not PYTHON.is_file() or not os.access(PYTHON, os.X_OK) or not BOT.is_file():
        raise RuntimeError(f"Ubuntu 部署不完整：请检查 {PYTHON} 和 {BOT} 是否存在。")
    # Share the existing upload lock; do not launch in the middle of a swap.
    with (ROOT / ".knowledge-sync.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("正在应用代码或知识库更新，请等上传结束再启动。") from exc
        start_locked(pwd.getpwuid(os.geteuid()).pw_name, take_over)


def start_locked(user, take_over):
    state = service_state()
    if state["LoadState"] == "not-found":
        install_unit(user)
        state = service_state()
    if state["LoadState"] != "loaded" or state.get("WorkingDirectory") != str(ROOT):
        raise RuntimeError(f"{SERVICE} 无法使用或指向其他目录；未覆盖已有服务。")
    if state.get("ActiveState") == "active" and state.get("SubState") == "running":
        return
    if state.get("ActiveState") not in {"inactive", "failed"}:
        raise RuntimeError("服务正在切换状态或重试，请先刷新状态再试。")

    manual = manual_bots()
    if manual:
        if len(manual) != 1:
            raise RuntimeError("检测到多个手动运行的机器人，没有停止任何实例。")
        if not take_over:
            raise TakeoverRequired("检测到手动运行的旧机器人，未停止它。可在面板点「停止旧实例并接管」。")
        # Check permission to start and the current index before interrupting
        # the manual instance; keep the deployment's Python unprivileged.
        subprocess.run(["sudo", "-n", "-l", SYSTEMCTL, "start", SERVICE], stdout=subprocess.DEVNULL, check=True)
        subprocess.run([str(PYTHON), "-B", "check_knowledge.py"], cwd=ROOT, stdout=sys.stderr, check=True)
        stop_manual(manual[0])
        if manual_bots():
            raise RuntimeError("仍有手动机器人运行（可能被其他程序重启），没有启动第二个实例。")

    say("正在启动机器人并检查服务状态。")
    subprocess.run(["sudo", "-n", SYSTEMCTL, "start", SERVICE], stdout=sys.stderr, check=True)
    # Catch fast crash/restart loops. Service state is not a Feishu health check.
    for _ in range(8):
        time.sleep(1)
        state = service_state()
        if state.get("ActiveState") != "active" or state.get("SubState") != "running":
            raise RuntimeError("机器人启动后退出或正在重试。请查看下方服务日志。")


def main():
    rc = 0
    try:
        use_service(sys.argv[1:] == ["takeover"])
    except TakeoverRequired as exc:
        rc = TAKEOVER_REQUIRED
        say(str(exc))
    except subprocess.CalledProcessError as exc:
        rc = 1
        if exc.cmd[0] == "sudo":
            say("无法配置或启动服务。若上方提示 sudo 需要密码或权限，请管理员授权当前 Ubuntu 登录账号。")
        else:
            say("知识库检查未通过，没有接管旧机器人。")
    except (OSError, RuntimeError, ValueError) as exc:
        rc = 1
        say(str(exc))
    try:
        state = service_state()
        for key in ("LoadState", "ActiveState", "SubState"):
            if key in state:
                print(f"{key}={state[key]}")
        if rc == 1 and state.get("LoadState") == "loaded" and state.get("ActiveState") in {"failed", "activating"}:
            subprocess.run(
                ["sudo", "-n", "/usr/bin/journalctl", "-u", SERVICE, "-n", "20", "--no-pager"],
                stdout=sys.stderr, check=False,
            )
    except (OSError, RuntimeError) as exc:
        say(str(exc))
        rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
