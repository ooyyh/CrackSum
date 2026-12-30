#!/usr/bin/env python3
"""SSAID 农场：改 ssaid.xml -> 重启 framework -> 取 WUA -> 推送到服务端。

用法: python _ssaid_farm.py <count> [--no-push]
"""
import json
import random
import subprocess
import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ADB = "127.0.0.1:16384"
SSAID_XML = "/data/system/users/0/settings_ssaid.xml"
LOCAL = r"E:\ZProject\register\CrackSum\ssaid_farm.xml"
PKG = "ai.qwenlm.chat.android"
REAL_QWEN_SSAID = None
# Koyeb 网关
SERVER = "https://helpful-fly-ooyyh-b6b026fa.cloud.mistral.run/admin/identities"

COUNT = int(sys.argv[1]) if len(sys.argv) > 1 else 3


def adb(*args, timeout=240, binary=False):
    r = subprocess.run(["adb", "-s", ADB, *args], capture_output=True,
                       text=not binary, errors="replace", timeout=timeout)
    return r.stdout if binary else (r.stdout or "").strip()


def pull_ssaid():
    subprocess.run(["adb", "-s", ADB, "pull", SSAID_XML, LOCAL],
                   capture_output=True, timeout=60)
    return open(LOCAL, "rb").read()


def push_ssaid(data):
    open(LOCAL, "wb").write(data)
    subprocess.run(["adb", "-s", ADB, "push", LOCAL, "/data/local/tmp/s.xml"],
                   capture_output=True, timeout=60)
    adb("shell", f"cp /data/local/tmp/s.xml {SSAID_XML} && "
                 f"chown system:system {SSAID_XML} && chmod 600 {SSAID_XML}")


def wait_boot(limit=180):
    end = time.time() + limit
    while time.time() < end:
        try:
            if adb("shell", "getprop sys.boot_completed", timeout=15) == "1":
                return True
        except Exception:
            pass
        time.sleep(3)
    return False


def round_once(idx):
    global REAL_QWEN_SSAID
    import re
    t0 = time.time()
    data = pull_ssaid()
    if REAL_QWEN_SSAID is None:
        i = data.find(b"ai.qwenlm.chat.android")
        seg = data[max(0, i - 40):i] if i >= 0 else b""
        found = re.findall(rb"[0-9a-f]{16}", seg)
        REAL_QWEN_SSAID = found[-1] if found else None
        print(f"  [{idx}] current ssaid = {REAL_QWEN_SSAID}", flush=True)
    if not REAL_QWEN_SSAID or REAL_QWEN_SSAID not in data:
        print(f"  [{idx}] WARN: qwen ssaid not found in xml", flush=True)
        return None
    new = "".join(random.choice("0123456789abcdef") for _ in range(16)).encode()
    patched = data.replace(REAL_QWEN_SSAID, new)
    REAL_QWEN_SSAID = new
    push_ssaid(patched)
    t_patch = time.time() - t0

    # 重启 framework（比整机 reboot 快）
    adb("shell", "kill -9 $(pidof system_server) 2>/dev/null || true", timeout=30)
    time.sleep(8)
    t_kill = time.time() - t0

    ok = False
    for _ in range(30):
        try:
            if adb("shell", "getprop sys.boot_completed", timeout=10) == "1":
                ok = True
                break
        except Exception:
            pass
        time.sleep(3)
    t_boot = time.time() - t0
    if not ok:
        print(f"  [{idx}] framework did not come back", flush=True)
        return None

    adb("root")
    adb("shell", f"am force-stop {PKG}")
    adb("shell", f"pm clear {PKG}")
    adb("shell", f"pm disable {PKG}/com.pairip.licensecheck.LicenseActivity")
    adb("shell", f"/data/local/tmp/frida-server -D >/data/local/tmp/frida.log 2>&1 &")
    time.sleep(3)
    subprocess.run(["adb", "-s", ADB, "forward", "tcp:27042", "tcp:27042"],
                   capture_output=True)
    adb("shell", f"am start -n {PKG}/.MainActivity")
    time.sleep(14)
    t_app = time.time() - t0

    import frida
    try:
        dev = frida.get_device_manager().add_remote_device("127.0.0.1:27042")
        procs = [p for p in dev.enumerate_processes() if p.name == "Qwen Studio"]
        if not procs:
            print(f"  [{idx}] app not running", flush=True)
            return None
        session = dev.attach(procs[0].pid)
        sc = session.create_script(r"""
Java.perform(function(){
  var AT=Java.use('android.app.ActivityThread');
  var ctx=AT.currentApplication().getApplicationContext();
  var out={};
  out.umid=Java.use('com.umeng.commonsdk.UMConfigure').getUMIDString(ctx);
  out.wua=Java.use('obf.TI0').$new(ctx).a();
  out.ua=Java.use('ai.qwenlm.chat.android.clean.utils.d').a();
  try{ out.ssaid=String(Java.use('android.provider.Settings$Secure').getString(ctx.getContentResolver(),'android_id')); }catch(e){}
  send(out);
});
""")
        res = []
        sc.on("message", lambda m, d: res.append(m.get("payload")))
        sc.load()
        time.sleep(8)
        if not res:
            print(f"  [{idx}] no payload", flush=True)
            return None
        p = res[-1]
    except Exception as e:
        print(f"  [{idx}] frida err {e}", flush=True)
        return None
    t_wua = time.time() - t0

    print(f"  [{idx}] ssaid={p.get('ssaid')} umid={p['umid'][:14]}... "
          f"wua={len(p['wua'])} patch={t_patch:.0f}s boot={t_boot:.0f}s "
          f"app={t_app:.0f}s wua={t_wua:.0f}s total={time.time()-t0:.0f}s", flush=True)
    return p


def push(p):
    import urllib.request
    body = json.dumps([{"umid": p["umid"], "wua": p["wua"], "ua": p["ua"]}],
                      ensure_ascii=False).encode()
    req = urllib.request.Request(SERVER, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        return {"error": str(e)}


print(f"== farm: {COUNT} rounds ==", flush=True)
done = 0
t_start = time.time()
for i in range(1, COUNT + 1):
    p = round_once(i)
    if p:
        r = push(p)
        print(f"      push: {r}", flush=True)
        done += 1
elapsed = time.time() - t_start
print(f"\n== done {done}/{COUNT} in {elapsed:.0f}s, "
      f"{elapsed/max(1,done):.0f}s/identity ==", flush=True)
print(f"== extrapolate: 700 identities ≈ {700*elapsed/max(1,done)/3600:.1f} hours ==", flush=True)
