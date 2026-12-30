"""批量从多个 Android user 取 Qwen 身份。"""
import json
import re
import subprocess
import sys
import time

import frida
import requests

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ADB = "127.0.0.1:16384"
PKG = "ai.qwenlm.chat.android"
PAIRIP = f"{PKG}/com.pairip.licensecheck.LicenseActivity"
USERS = [int(x) for x in (sys.argv[1].split(",") if len(sys.argv) > 1 else ["11", "12", "13"])]

IDENT = r"""
Java.perform(function(){
  var AT=Java.use('android.app.ActivityThread');
  var ctx=AT.currentApplication().getApplicationContext();
  var out={};
  try{ out.ssaid=String(Java.use('android.provider.Settings$Secure').getString(ctx.getContentResolver(),'android_id')); }catch(e){ out.ssaid="ERR"; }
  try{ out.umid=Java.use('com.umeng.commonsdk.UMConfigure').getUMIDString(ctx); }catch(e){ out.umid="ERR:"+e; }
  try{ out.wua=Java.use('obf.TI0').$new(ctx).a(); }catch(e){ out.wua="ERR:"+e; }
  try{ out.ua=Java.use('ai.qwenlm.chat.android.clean.utils.d').a(); }catch(e){}
  send(out);
});
"""


def adb(*args, timeout=180):
    r = subprocess.run(["adb", "-s", ADB, *args], capture_output=True, text=True,
                       errors="replace", timeout=timeout)
    return (r.stdout or "").strip()


def ps_map():
    """uid -> pid for qwen processes"""
    out = adb("shell", "ps -A -o PID,USER,NAME | grep qwen")
    m = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            pid, user, name = parts[0], parts[1], parts[2]
            if name == PKG or name.startswith(PKG):
                m.setdefault(user, []).append(int(pid))
    return m


print("== prepare users ==", flush=True)
for u in USERS:
    adb("shell", f"am start-user {u}", timeout=60)
print("  started users", USERS, flush=True)

for u in USERS:
    adb("shell", f"pm install-existing --user {u} {PKG}", timeout=60)
    adb("shell", f"pm disable --user {u} {PAIRIP}", timeout=60)
print("  installed + pairip disabled", flush=True)

print("== launch ==", flush=True)
for u in USERS:
    adb("shell", f"am start --user {u} -n {PKG}/.MainActivity", timeout=60)
time.sleep(16)
m = ps_map()
print("  ps map:", m, flush=True)

dev = frida.get_device_manager().add_remote_device("127.0.0.1:27042")
procs = [p for p in dev.enumerate_processes() if p.name == "Qwen Studio"]
print("  frida procs:", [p.pid for p in procs], flush=True)

results = []
for u in USERS:
    uid_name = f"u{u}_a61"
    pids = m.get(uid_name, [])
    if not pids:
        print(f"[user {u}] no process", flush=True)
        continue
    pid = pids[0]
    try:
        session = dev.attach(pid)
        sc = session.create_script(IDENT)
        res = []
        sc.on("message", lambda msg, d: res.append(msg.get("payload")))
        sc.load()
        time.sleep(8)
        if not res:
            print(f"[user {u}] no payload", flush=True)
            continue
        p = res[-1]
        p["user"] = u
        results.append(p)
        print(f"[user {u}] ssaid={p.get('ssaid')} umid={p.get('umid')} "
              f"wua={len(str(p.get('wua')))}", flush=True)
        session.detach()
    except Exception as e:
        print(f"[user {u}] err {e}", flush=True)

print(f"\n== got {len(results)} identities ==", flush=True)
json.dump(results, open(r"E:\ZProject\register\CrackSum\sgrev\multi_users.json", "w",
                        encoding="utf-8"), ensure_ascii=False, indent=2)

if results:
    r = requests.post("http://38.14.255.248/qwen/admin/identities",
                      json=[{"umid": x["umid"], "wua": x["wua"], "ua": x.get("ua", "")}
                            for x in results], timeout=30)
    print("push:", r.text[:200], flush=True)
