"""取指定 user 的 Qwen 身份（UMID/WUA/SSAID），验证 per-user 独立性。"""
import json
import sys
import time

import frida

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PID = int(sys.argv[1]) if len(sys.argv) > 1 else 0
TAG = sys.argv[2] if len(sys.argv) > 2 else "user"

dev = frida.get_device_manager().add_remote_device("127.0.0.1:27042")
procs = [p for p in dev.enumerate_processes() if p.name == "Qwen Studio"]
print("procs", [(p.pid, p.name) for p in procs], flush=True)
if not procs:
    raise SystemExit("no app")

target = None
if PID:
    target = next((p for p in procs if p.pid == PID), None)
if target is None:
    target = procs[0]
print("attach", target.pid, flush=True)

session = dev.attach(target.pid)
sc = session.create_script(r"""
Java.perform(function(){
  var AT=Java.use('android.app.ActivityThread');
  var ctx=AT.currentApplication().getApplicationContext();
  var out={};
  try{ out.umid=Java.use('com.umeng.commonsdk.UMConfigure').getUMIDString(ctx); }catch(e){ out.umid="ERR:"+e; }
  try{ out.wua=Java.use('obf.TI0').$new(ctx).a(); }catch(e){ out.wua="ERR:"+e; }
  try{
    var SS=Java.use('android.provider.Settings$Secure');
    out.ssaid=String(SS.getString(ctx.getContentResolver(),'android_id'));
  }catch(e){ out.ssaid="ERR"; }
  try{ out.ua=Java.use('ai.qwenlm.chat.android.clean.utils.d').a(); }catch(e){ out.ua=""; }
  send(out);
});
""")
res = []
sc.on("message", lambda m, d: res.append(m.get("payload")))
sc.load()
time.sleep(9)
if not res:
    raise SystemExit("no payload")
p = res[-1]
print(f"\n=== {TAG} (pid {target.pid}) ===")
print("SSAID:", p.get("ssaid"))
print("UMID :", p.get("umid"))
print("WUA  :", str(p.get("wua"))[:50], "len", len(str(p.get("wua"))))
print("UA   :", str(p.get("ua"))[:100])
json.dump(p, open(rf"E:\ZProject\register\CrackSum\sgrev\id_{TAG}.json", "w",
                  encoding="utf-8"), ensure_ascii=False, indent=2)
