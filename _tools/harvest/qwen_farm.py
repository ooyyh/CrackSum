"""Qwen 身份农场：多用户 x SSAID 轮换，采到的身份直接推进网关。

用法: python farm.py <count> [--gateway URL] [--create]
  --create  先用 pm create-user 造新用户
"""
import json
import subprocess
import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import frida
import requests

ADB = "127.0.0.1:16384"
PKG = "ai.qwenlm.chat.android"
GATEWAY = "https://helpful-fly-ooyyh-b6b026fa.cloud.mistral.run"
ADMIN_KEY = ""
OUT = r"E:\ZProject\register\CrackSum\sgrev\qwen_idents.jsonl"

HOOK = r"""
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
"""


def adb(*args, timeout=180):
    r = subprocess.run(["adb", "-s", ADB, *args], capture_output=True, text=True,
                       errors="replace", timeout=timeout)
    return (r.stdout or "").strip()


def users():
    out = adb("shell", "pm list users")
    ids = []
    for line in out.splitlines():
        if "UserInfo{" in line:
            try:
                ids.append(line.split("{")[1].split(":")[0])
            except Exception:
                pass
    return ids


def restart_frida() -> None:
    adb("root")
    adb("shell", "killall frida-server 2>/dev/null; pkill -f frida-server 2>/dev/null; true")
    time.sleep(2)
    adb("shell", "nohup /data/local/tmp/frida-server >/data/local/tmp/frida.log 2>&1 &")
    time.sleep(5)
    adb("forward", "tcp:27042", "tcp:27042")


def harvest(uid: str) -> dict | None:
    for attempt in range(2):
        try:
            return _harvest_once(uid)
        except Exception as e:  # noqa: BLE001
            print(f"  [{uid}] attempt {attempt + 1} failed: {type(e).__name__} {str(e)[:80]}", flush=True)
            restart_frida()
    return None


def _harvest_once(uid: str) -> dict | None:
    adb("shell", f"am start-user {uid}")
    time.sleep(2)
    adb("shell", f"pm install-existing --user {uid} {PKG}")
    adb("shell", f"pm disable --user {uid} {PKG}/com.pairip.licensecheck.LicenseActivity")
    adb("shell", f"am start --user {uid} -n {PKG}/.MainActivity")
    time.sleep(9)

    dev = frida.get_device_manager().add_remote_device("127.0.0.1:27042")
    procs = [p for p in dev.enumerate_processes() if p.name == "Qwen Studio"]
    if not procs:
        print(f"  [{uid}] no process", flush=True)
        return None
    session = dev.attach(procs[-1].pid)
    sc = session.create_script(HOOK)
    res = []
    sc.on("message", lambda m, d: res.append(m.get("payload")))
    sc.load()
    time.sleep(9)
    try:
        session.detach()
    except Exception:
        pass
    if not res:
        print(f"  [{uid}] no payload", flush=True)
        return None
    p = res[-1]
    if not str(p.get("umid", "")).startswith("ai") or len(str(p.get("wua", ""))) < 100:
        print(f"  [{uid}] bad identity umid={p.get('umid')} wua_len={len(str(p.get('wua')))}", flush=True)
        return None
    p["user"] = uid
    return p


def push(idents: list[dict]) -> str:
    h = {"Content-Type": "application/json"}
    if ADMIN_KEY:
        h["Authorization"] = f"Bearer {ADMIN_KEY}"
    try:
        r = requests.post(GATEWAY + "/admin/identities", headers=h, json=idents, timeout=40)
        return f"{r.status_code} {r.text[:120]}"
    except Exception as e:
        return f"ERR {type(e).__name__} {str(e)[:80]}"


def main():
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    create = "--create" in sys.argv

    uids = users()
    print("users:", uids, flush=True)

    if create and len(uids) < count:
        for i in range(len(uids), count):
            name = f"qwen{i}"
            out = adb("shell", f"pm create-user {name}")
            print("create-user:", out, flush=True)
            time.sleep(3)
        uids = users()
        print("users now:", uids, flush=True)

    got = []
    for uid in uids[:count]:
        print(f"harvest user {uid} ...", flush=True)
        p = harvest(uid)
        if not p:
            continue
        print(f"  [{uid}] umid={p['umid']} wua={len(str(p['wua']))}B", flush=True)
        got.append(p)
        with open(OUT, "a", encoding="utf-8") as f:
            f.write(json.dumps(p, ensure_ascii=False) + "\n")

    if got:
        print("push ->", push(got), flush=True)
    else:
        print("nothing harvested", flush=True)


if __name__ == "__main__":
    main()
