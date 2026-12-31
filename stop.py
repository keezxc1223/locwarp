"""
LocWarp 一鍵停止
"""

import os
import subprocess

ROOT = os.path.dirname(os.path.abspath(__file__))


def listening_pids(port):
    """PIDs listening on exactly this port."""
    out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True).stdout
    pids = set()
    for line in out.splitlines():
        parts = line.split()
        # The state column is translated on some systems; a listening socket
        # always has port 0 on the remote side.
        if len(parts) >= 5 and parts[1].endswith(f":{port}") and parts[2].endswith(":0") and parts[-1].isdigit():
            pids.add(int(parts[-1]))
    pids.discard(0)
    return pids


def is_ours(pid, port):
    """Whether this process was started from this LocWarp folder."""
    cmd = f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={pid}'; $p.ExecutablePath; $p.CommandLine; " \
          f"(Get-CimInstance Win32_Process -Filter \"ProcessId=$($p.ParentProcessId)\").CommandLine"
    out = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True,
                         errors="replace").stdout.lower()
    return ROOT.lower() in out or (port == 8777 and ("main.py" in out or "locwarp-backend" in out))


def kill_port(port):
    """結束佔用指定 port 的 LocWarp 進程,其他程式不動"""
    if os.name != "nt":
        return
    for pid in listening_pids(port):
        if is_ours(pid, port):
            subprocess.run(["taskkill", "/pid", str(pid), "/t", "/f"], capture_output=True)
        else:
            print(f"  [!] Port {port} 正被其他程式使用 (PID {pid}),請先關閉它")


def main():
    print("  正在停止 LocWarp...")
    for port in [8777, 5173]:
        kill_port(port)
    print("  LocWarp 已停止。")


if __name__ == "__main__":
    main()
    input("  按 Enter 離開...")
