import json
import subprocess
import sys
import time

import frida

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ADB = "127.0.0.1:16384"
PREV_UMID = "aie5dd8bd2659acf2da68e47fcb0bdc66f"


def adb(*args, timeout=180):
    r = subprocess.run(["adb", "-s", ADB, *args], capture_output=True, text=True,
                       errors="replace", timeout=timeout)
    return r.stdout.strip()


print("model:", adb("shell", "getprop ro.product.model"))
print("device:", adb("shell", "getprop ro.product.device"))
print("fp:", adb("shell", "getprop ro.build.fingerprint")[:80])

adb("root")
time.sleep(5)
adb("shell", "am force-stop ai.qwenlm.chat.android")
adb("shell", "pm clear ai.qwenlm.chat.android")
adb("shell", "pm disable ai.qwenlm.chat.android/com.pairip.licensecheck.LicenseActivity")
adb("shell", "/data/local/tmp/frida-server -D >/data/local/tmp/frida.log 2>&1 &")
time.sleep(5)
subprocess.run(["adb", "-s", ADB, "forward", "tcp:27042", "tcp:27042"], capture_output=True)
adb("shell", "am start -n ai.qwenlm.chat.android/.MainActivity")
time.sleep(18)
print("ps:", adb("shell", "ps -A | grep qwen"), flush=True)

dev = frida.get_device_manager().add_remote_device("127.0.0.1:27042")
procs = [p for p in dev.enumerate_processes() if p.name == "Qwen Studio"]
print("procs", [(p.pid, p.name) for p in procs], flush=True)
if not procs:
    raise SystemExit("no app")

session = dev.attach(procs[0].pid)
sc = session.create_script(r"""
Java.perform(function(){
  var AT=Java.use('android.app.ActivityThread');
  var ctx=AT.currentApplication().getApplicationContext();
  var out={};
  try{ out.umid=Java.use('com.umeng.commonsdk.UMConfigure').getUMIDString(ctx); }catch(e){ out.umid="ERR:"+e; }
  try{ out.wua=Java.use('obf.TI0').$new(ctx).a(); }catch(e){ out.wua="ERR:"+e; }
  try{ out.ua=Java.use('ai.qwenlm.chat.android.clean.utils.d').a(); }catch(e){ out.ua="ERR:"+e; }
  send(out);
});
""")
res = []
sc.on("message", lambda m, d: res.append(m.get("payload")))
sc.load()
time.sleep(10)
if not res:
    raise SystemExit("no payload")
p = res[-1]
print("\nUMID:", p["umid"], flush=True)
print("WUA :", str(p["wua"])[:60], "len", len(str(p["wua"])), flush=True)
print("UA  :", str(p["ua"])[:110], flush=True)

if p["umid"] == PREV_UMID:
    print("\nRESULT: SAME  (UMID 没变 -> 机型/vdid 不是决定性信号)")
else:
    print("\nRESULT: CHANGED  (UMID 变了 -> 动态换机成立！)")

json.dump({"umid": p["umid"], "wua": p["wua"], "ua": p["ua"], "ts": int(time.time())},
          open(r"E:\ZProject\register\CrackSum\qwen-studio-proxy\last_device.json", "w",
               encoding="utf-8"), ensure_ascii=False, indent=2)
