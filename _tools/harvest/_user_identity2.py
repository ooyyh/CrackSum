"""启动指定 user 的 Qwen，立刻取身份。"""
import subprocess
import sys
import time

import frida

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ADB = "127.0.0.1:16384"
UID = sys.argv[1] if len(sys.argv) > 1 else "10"


def adb(*args, timeout=120):
    r = subprocess.run(["adb", "-s", ADB, *args], capture_output=True, text=True,
                       errors="replace", timeout=timeout)
    return (r.stdout or "").strip()


print(f"== user {UID} ==", flush=True)
adb("shell", f"am start-user {UID}")
time.sleep(3)
adb("shell", f"pm install-existing --user {UID} ai.qwenlm.chat.android")
adb("shell", f"pm disable --user {UID} ai.qwenlm.chat.android/com.pairip.licensecheck.LicenseActivity")
adb("shell", f"am start --user {UID} -n ai.qwenlm.chat.android/.MainActivity")
time.sleep(10)
ps = adb("shell", "ps -A | grep qwen")
print("ps:", ps, flush=True)

dev = frida.get_device_manager().add_remote_device("127.0.0.1:27042")
procs = [p for p in dev.enumerate_processes() if p.name == "Qwen Studio"]
print("procs", [(p.pid, p.name) for p in procs], flush=True)
if not procs:
    raise SystemExit("no app")

# 选 uid 对应的进程（ps 里 u10_a61）
target = procs[-1]
session = dev.attach(target.pid)
sc = session.create_script(r"""
Java.perform(function(){
  var AT=Java.use('android.app.ActivityThread');
  var ctx=AT.currentApplication().getApplicationContext();
  var out={};
  try{ out.pkg = ctx.getPackageName(); }catch(e){}
  try{ out.ssaid=String(Java.use('android.provider.Settings$Secure').getString(ctx.getContentResolver(),'android_id')); }catch(e){ out.ssaid="ERR"; }
  try{ out.umid=Java.use('com.umeng.commonsdk.UMConfigure').getUMIDString(ctx); }catch(e){ out.umid="ERR:"+e; }
  try{ out.wua=Java.use('obf.TI0').$new(ctx).a(); }catch(e){ out.wua="ERR:"+e; }
  try{ out.ua=Java.use('ai.qwenlm.chat.android.clean.utils.d').a(); }catch(e){}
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
print(f"\n=== user {UID} ===")
print("pkg  :", p.get("pkg"))
print("SSAID:", p.get("ssaid"))
print("UMID :", p.get("umid"))
print("WUA  :", str(p.get("wua"))[:52], "len", len(str(p.get("wua"))))
