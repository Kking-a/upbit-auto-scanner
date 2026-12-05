"""Windows login launcher for the PC research collector and notifier.
No elevated privileges, orders, remote control, or credential export.
Install only after the two manually launched programs have been stopped.
"""
import argparse
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import time

BASE=Path(__file__).resolve().parent
ROOT=Path(os.environ.get("LOCALAPPDATA",str(Path.home())))/"UpbitResearch"
TASKS={"collector":["pc_live_pilot.py","--seconds","0"],
       "notifier":["pc_live_notify.py"],
       "sync":["pc_live_sync.py","--loop"]}
NAME="UpbitResearch"
def startup():
    return Path(os.environ["APPDATA"])/"Microsoft"/"Windows"/"Start Menu"/"Programs"/"Startup"/(NAME+".lnk")

def install():
    exe=Path(sys.executable).with_name("pythonw.exe")
    if not exe.is_file():
        raise RuntimeError("pythonw.exe not found")
    if not all((BASE/v[0]).is_file() for v in TASKS.values()):
        raise RuntimeError("Research programs missing")
    import keyring
    for key in ("telegram_bot_token","telegram_chat_id"):
        if not (keyring.get_password(NAME,key) or "").strip():
            raise RuntimeError("Telegram credentials missing")
    # Create a normal per-user Startup shortcut. No administrator rights.
    env=dict(os.environ,UPBIT_LINK=str(startup()),UPBIT_TARGET=str(exe),
             UPBIT_ARGS='"'+str(Path(__file__).resolve())+'" --run',UPBIT_DIR=str(BASE))
    ps="$ErrorActionPreference='Stop'; $w=New-Object -ComObject WScript.Shell; $s=$w.CreateShortcut($env:UPBIT_LINK); $s.TargetPath=$env:UPBIT_TARGET; $s.Arguments=$env:UPBIT_ARGS; $s.WorkingDirectory=$env:UPBIT_DIR; $s.Save()"
    subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command",ps],env=env,check=True)
    if not startup().is_file():
        raise RuntimeError("Startup shortcut not found")
    print("Startup installed OK")

def supervise():
    kernel=ctypes.WinDLL("kernel32",use_last_error=True)
    kernel.CreateMutexW.argtypes=[ctypes.c_void_p,wintypes.BOOL,wintypes.LPCWSTR]
    kernel.CreateMutexW.restype=wintypes.HANDLE
    kernel.CloseHandle.argtypes=[wintypes.HANDLE]
    handle=kernel.CreateMutexW(None,False,"Local\\UpbitResearchSupervisorV1")
    err=ctypes.get_last_error()
    if not handle:
        return
    if err==183:
        kernel.CloseHandle(handle)
        return
    ROOT.mkdir(parents=True,exist_ok=True)
    children={}
    retry={}
    exe=Path(sys.executable).with_name("python.exe")
    # Children are hidden; their existing compressed research files retain the data.
    try:
        while not (ROOT/"stop.request").exists():
            now=time.time()
            for name,args in TASKS.items():
                p=children.get(name)
                if p is not None and p.poll() is None:
                    continue
                if now<retry.get(name,0):
                    continue
                retry[name]=now+30
                try:
                    children[name]=subprocess.Popen([str(exe),*args],cwd=BASE,
                        stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                        creationflags=subprocess.CREATE_NO_WINDOW)
                except OSError:
                    continue
            status=" ".join(name+"="+("running" if name in children and children[name].poll() is None else "retry") for name in TASKS)
            (ROOT/"supervisor-status.txt").write_text(time.strftime("%Y-%m-%d %H:%M:%S")+" "+status,encoding="utf-8")
            time.sleep(5)
    finally:
        for p in children.values():
            if p.poll() is None:
                p.terminate()
        for p in children.values():
            try: p.wait(timeout=10)
            except subprocess.TimeoutExpired: p.kill()
        (ROOT/"stop.request").unlink(missing_ok=True)
        (ROOT/"supervisor-status.txt").write_text("stopped",encoding="utf-8")
        kernel.CloseHandle(handle)

def main():
    p=argparse.ArgumentParser()
    g=p.add_mutually_exclusive_group(required=True)
    for cmd in ("install","start","run","status","stop","uninstall"):
        g.add_argument("--"+cmd,action="store_true")
    a=p.parse_args()
    if os.name!="nt":
        raise SystemExit("Windows only")
    if a.install:
        install()
    elif a.start:
        if (ROOT/"stop.request").exists():
            raise SystemExit("Stop still in progress")
        subprocess.Popen([str(Path(sys.executable).with_name("pythonw.exe")),str(Path(__file__).resolve()),"--run"],cwd=BASE,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        print("Launch requested; use --status to verify")
    elif a.run:
        supervise()
    elif a.status:
        f=ROOT/"supervisor-status.txt"
        print(f.read_text(encoding="utf-8") if f.exists() else "Not started")
        sf=ROOT/"sync-status.txt"
        print("Last sync (UTC): "+(sf.read_text(encoding="utf-8") if sf.exists() else "Not confirmed"))
    elif a.stop:
        ROOT.mkdir(parents=True,exist_ok=True)
        (ROOT/"stop.request").touch()
        print("Stop requested")
    elif a.uninstall:
        startup().unlink(missing_ok=True)
        print("Startup shortcut removed; running processes unchanged")

if __name__=="__main__":
    main()
