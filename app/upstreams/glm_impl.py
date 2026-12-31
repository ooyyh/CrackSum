import requests
import json
import os
import time
import uuid
import base64
import urllib.parse
import sys
import hmac
import hashlib
import re
from datetime import datetime

BASE_URL = "https://chat.z.ai"

def scrape_config():

    print("[*] Scraping configuration from Z.AI...")
    salt_key = "key-@@@@)))()((9))-xxxx&&&%%%%%"
    fe_version = "prod-fe-1.0.185"
    
    try:
        r = requests.get(BASE_URL, timeout=10)
        if r.status_code == 200:
            version_match = re.search(r'prod-fe-\d+\.\d+\.\d+', r.text)
            if version_match:
                fe_version = version_match.group(0)
        
        return salt_key, fe_version
        
    except Exception as e:
        print(f"[!] Scraping error: {e}")
        return salt_key, fe_version

def generate_za_signature(prompt, token, user_id, salt_key):
    """
    Generates X-Signature and URL parameters for Z.AI API.
    """
    timestamp = str(int(time.time() * 1000))
    request_id = str(uuid.uuid4())
    
    bucket = int(int(timestamp) / 300000)
    w_key = hmac.new(salt_key.encode(), str(bucket).encode(), hashlib.sha256).hexdigest()
    
    payload_dict = {
        "timestamp": timestamp,
        "requestId": request_id, 
        "user_id": user_id
    }
    sorted_items = sorted(payload_dict.items(), key=lambda x: x[0])
    sorted_payload = ",".join([f"{k},{v}" for k, v in sorted_items])
    
    prompt_b64 = base64.b64encode(prompt.strip().encode()).decode()
    
    data_to_sign = f"{sorted_payload}|{prompt_b64}|{timestamp}"
    signature = hmac.new(w_key.encode(), data_to_sign.encode(), hashlib.sha256).hexdigest()
    
    browser_info = {
        "version": "0.0.1", "platform": "web", "token": token,
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0",
        "language": "en-US", "screen_resolution": "1920x1080",
        "viewport_size": "1920x1080", "timezone": "Europe/Paris", "timezone_offset": "-60"
    }
    params = {**payload_dict, **browser_info}
    url_params = urllib.parse.urlencode(params)
    
    return signature, timestamp, f"{url_params}&signature_timestamp={timestamp}"

class ZChat:
    def __init__(self):
        self.session = requests.Session()
        self.token = ""
        self.user_id = ""
        # 有效的 deviceToken（SG_WEB#... 的 base64）；为空则跳过验证码
        self.device_token = os.environ.get("ZAI_DEVICE_TOKEN", "").strip()
        # 预先算好的 captcha_verify_param（由上层池子注入）
        self.captcha_param = ""
        self.chat_id = str(uuid.uuid4())
        self.messages = []
        self.model = "glm-5.3-flash"
        self.use_web_search = False
        self.use_thinking = True
        self.use_image_gen = False
        self.use_preview_mode = False
        self.user_name = "Guest"
        self.salt_key = None
        self.fe_version = None
        self.headers = {"Origin": BASE_URL, "Referer": f"{BASE_URL}/"}

    def initialize(self):
        self.salt_key, self.fe_version = scrape_config()
        
        print("[*] Initializing Z.AI Session...")
        try:
            r = self.session.post(f"{BASE_URL}/api/v1/auths/guest", headers=self.headers, json={}, timeout=15)

            r = self.session.get(f"{BASE_URL}/api/v1/auths/", headers=self.headers, timeout=15)
            
            if r.status_code == 200:
                data = r.json()
                self.token = data.get("token", "")

                if not self.token:
                    r2 = self.session.post(f"{BASE_URL}/api/v1/auths/guest", headers=self.headers, json={})
                    if r2.status_code == 200:
                        self.token = r2.json().get("token")
                
                if self.token:
                    try:
                        padded = self.token.split(".")[1] + "=="
                        payload = json.loads(base64.b64decode(padded).decode())
                        self.user_id = payload.get("id", "")
                        self.user_name = payload.get("email", "Guest").split("@")[0]
                        print(f"[+] Connected. UserID: {self.user_id[:8]}... (Name: {self.user_name})")
                    except:
                         print("[!] Token decode failed, but connected.")
                else:
                    print("[!] No token in auth response.")
            else:
                print(f"[!] Auth Failed: {r.status_code}")
        except Exception as e:
            print(f"[!] Initialization Error: {e}")

    def _get_context_vars(self):
        now = datetime.now()
        return {
            "{{USER_NAME}}": self.user_name,
            "{{USER_LOCATION}}": "Unknown",
            "{{CURRENT_DATETIME}}": now.strftime("%Y-%m-%d %H:%M:%S"),
            "{{CURRENT_DATE}}": now.strftime("%Y-%m-%d"),
            "{{CURRENT_TIME}}": now.strftime("%H:%M:%S"),
            "{{CURRENT_WEEKDAY}}": now.strftime("%A"),
            "{{CURRENT_TIMEZONE}}": "Europe/Paris",
            "{{USER_LANGUAGE}}": "en-US"
        }

    # ---------------------------------------------------------------- 流式 ----
    @staticmethod
    def _split(buf: str):
        """把 z.ai 的累积文本拆成 (思考, 正文)。"""
        import re as _re
        i = buf.find("</details>")
        if i >= 0:
            think_raw, answer = buf[:i], buf[i + len("</details>"):]
        elif "<details" in buf[:220]:
            think_raw, answer = buf, ""      # 思考块还没闭合
        elif buf.lstrip()[:10].startswith('true">') or buf.lstrip()[:6].startswith('e">'):
            think_raw, answer = buf, ""      # 被截断的思考块尾巴
        else:
            think_raw, answer = "", buf      # 根本没有思考块，全是正文
        m = _re.match(r"^\s*<details[^>]*>", think_raw)
        if m:
            think_raw = think_raw[m.end():]
        return think_raw, answer

    def chat_deltas(self, prompt):
        """真流式：yield (kind, text)，kind = "think" | "answer"。"""
        self.messages.append({"role": "user", "content": prompt, "id": str(uuid.uuid4())})
        sig, ts, suffix = generate_za_signature(prompt, self.token, self.user_id, self.salt_key)
        url = f"{BASE_URL}/api/v2/chat/completions?{suffix}"
        headers = {
            **self.headers,
            "Authorization": f"Bearer {self.token}",
            "X-Signature": sig,
            "X-FE-Version": self.fe_version,
            "Content-Type": "application/json",
        }
        payload = {
            "id": str(uuid.uuid4()),
            "model": self.model,
            "chat_id": self.chat_id,
            "messages": self.messages,
            "signature_prompt": prompt,
            "stream": True,
            "params": {},
            "extra": {},
            "features": {
                "image_generation": self.use_image_gen,
                "web_search": self.use_web_search,
                "auto_web_search": self.use_web_search,
                "preview_mode": self.use_preview_mode,
                "flags": [],
                "enable_thinking": True,
                "reasoning_effort": (getattr(self, "effort_override", "") or
                                     os.environ.get("ZAI_REASONING_EFFORT", "max")),
            },
            "variables": self._get_context_vars(),
            "background_tasks": {"title_generation": True, "tags_generation": True},
            "captcha_verify_param": self.captcha_param,
        }

        buf = ""
        t_emitted = a_emitted = 0
        with self.session.post(url, headers=headers, json=payload, stream=True,
                               timeout=(10, float(os.environ.get("ZAI_READ_TIMEOUT", "120")))) as r:
            if r.status_code != 200:
                raise RuntimeError(f"zai {r.status_code}: {(r.text or '')[:160]}")
            for line in r.iter_lines():
                if not line:
                    continue
                s2 = line.decode("utf-8", "replace")
                if not s2.startswith("data: "):
                    continue
                body = s2[6:].strip()
                if body in ("[DONE]", ""):
                    break
                try:
                    d = json.loads(body)
                except Exception:
                    continue
                inner = d.get("data") if isinstance(d.get("data"), dict) else {}
                if inner.get("error"):
                    raise RuntimeError(json.dumps(inner["error"])[:160])
                if inner.get("edit_content") is not None:
                    idx = int(inner.get("edit_index") or 0)
                    buf = buf[:idx] + str(inner["edit_content"])
                if inner.get("delta_content"):
                    buf += str(inner["delta_content"])

                think, ans = self._split(buf)
                if len(think) > t_emitted:
                    yield "think", think[t_emitted:]
                    t_emitted = len(think)
                if len(ans) > a_emitted:
                    yield "answer", ans[a_emitted:]
                    a_emitted = len(ans)
                if inner.get("phase") == "done":
                    break
        if self.messages:
            self.messages.pop()

    def chat(self, prompt):
        self.messages.append({"role": "user", "content": prompt, "id": str(uuid.uuid4())})

        sig, ts, suffix = generate_za_signature(prompt, self.token, self.user_id, self.salt_key)
        
        url = f"{BASE_URL}/api/v2/chat/completions?{suffix}"
        
        headers = {
            **self.headers,
            "Authorization": f"Bearer {self.token}",
            "X-Signature": sig,
            "X-FE-Version": self.fe_version,
            "Content-Type": "application/json"
        }
        
        payload = {
            "id": str(uuid.uuid4()),
            "model": self.model,
            "chat_id": self.chat_id,
            "messages": self.messages,
            "signature_prompt": prompt,
            "stream": True,
            "params": {},
            "extra": {},
            "features": {
                "image_generation": self.use_image_gen,
                "web_search": self.use_web_search,
                "auto_web_search": self.use_web_search,
                "preview_mode": self.use_preview_mode,
                "flags": [],
                # z.ai 的思考是"先想完才答"：low 能把思考压到很短（实测几乎为 0）
                "enable_thinking": True,
                "reasoning_effort": os.environ.get("ZAI_REASONING_EFFORT", "max"),
            },
            "variables": self._get_context_vars(),
            "background_tasks": {
                "title_generation": True,
                "tags_generation": True
            }
        }

        # 有 deviceToken 就跑一遍纯协议的阿里云滑块（glm_captcha），
        # 拿到 captcha_verify_param；没有就照常发，让上游报 FRONTEND_CAPTCHA_REQUIRED。
        token = self.device_token or ""
        if token:
            try:
                from .glm_captcha import captcha_payload
                param, cap_err = captcha_payload(token)
                if param:
                    payload["captcha_verify_param"] = param
            except Exception:
                pass
        elif self.captcha_param:
            payload["captcha_verify_param"] = self.captcha_param
        else:
            # 没有预取的 param 就现场跑一次 solver（Node + happy-dom，无浏览器）
            try:
                from .glm_captcha import solve_param
                payload["captcha_verify_param"] = solve_param()
            except Exception:
                pass

        full_assistant_content = ""
        
        pass
        try:
            with self.session.post(url, headers=headers, json=payload, stream=True, timeout=60) as r:
                if r.status_code != 200:
                    # upstream error —— 把状态码带出去，方便定位
                    body = (r.text or "")[:200]
                    self.messages.pop()
                    raise RuntimeError(f"zai {r.status_code}: {body}")

                # z.ai 的流是"带索引的补丁"：edit_content 替换 text[edit_index:]，
                # delta_content 追加。thinking 的增量也要算进去，否则索引对不上。
                buf = ""
                last_err = ""
                deadline = time.time() + float(os.environ.get("ZAI_SOFT_DEADLINE", "55"))
                for line in r.iter_lines():
                    if line:
                        decoded = line.decode('utf-8')
                        if decoded.startswith("data: "):
                            data_str = decoded[6:]
                            if data_str == "[DONE]":
                                break
                            try:
                                data_json = json.loads(data_str)
                                inner = data_json.get("data") if isinstance(data_json.get("data"), dict) else {}

                                if inner.get("error") and not last_err:
                                    last_err = json.dumps(inner["error"])[:200]

                                if inner.get("edit_content") is not None:
                                    idx = int(inner.get("edit_index") or 0)
                                    buf = buf[:idx] + str(inner["edit_content"])
                                if inner.get("delta_content"):
                                    buf += str(inner["delta_content"])

                                if "choices" in data_json:
                                    chunk = data_json["choices"][0]["delta"].get("content", "")
                                    buf += chunk or ""

                            except Exception:
                                pass
                    if time.time() > deadline and buf.strip():
                        break
                full_assistant_content = buf

            if not (full_assistant_content or "").strip() and last_err:
                raise RuntimeError(f"zai: {last_err}")

            # 剥掉开头的思考块（<details ...> ... </details>）
            if full_assistant_content:
                import re as _re
                m = _re.match(r"\s*<details[\s\S]*?</details>\s*", full_assistant_content)
                if m:
                    full_assistant_content = full_assistant_content[m.end():]
                elif "<details" in full_assistant_content[:200] and "</details>" not in full_assistant_content:
                    full_assistant_content = ""
                full_assistant_content = full_assistant_content.strip()
            
            if full_assistant_content:
                self.messages.append({"role": "assistant", "content": full_assistant_content})
            
        except Exception as e:
            # stream error
            if self.messages: self.messages.pop()
        return full_assistant_content

def main():
    bot = ZChat()
    bot.initialize()
    
    print("\n--- Z.AI Auto-Config Chat Console ---")
    print(f"Current Settings: Model={bot.model}, WebSearch={bot.use_web_search}, Thinking={bot.use_thinking}")
    print("Commands: /search, /thinking, /image, /preview, /new, /history, /exit\n")
    
    while True:
        try:
            user_input = input(f"[{len(bot.messages)}] {bot.user_name} > ").strip()
            if not user_input: continue
            
            if user_input.startswith("/"):
                cmd = user_input.split(" ")
                if cmd[0] == "/exit": break
                elif cmd[0] == "/new":
                    bot.messages = []
                    bot.chat_id = str(uuid.uuid4())
                    print("[*] History cleared. New conversation started.")
                elif cmd[0] == "/history":
                    print(f"\n--- Conversation ({len(bot.messages)} messages) ---")
                    for idx, m in enumerate(bot.messages):
                        content_peek = m['content'].replace("\n", " ")[:60]
                        print(f"[{idx}] {m['role'].upper()}: {content_peek}...")
                    print("-----------------------------\n")
                elif cmd[0] == "/search":
                    bot.use_web_search = not bot.use_web_search
                    print(f"[*] Web Search: {'ON' if bot.use_web_search else 'OFF'}")
                elif cmd[0] == "/thinking":
                    bot.use_thinking = not bot.use_thinking
                    print(f"[*] Thinking Mode: {'ON' if bot.use_thinking else 'OFF'}")
                elif cmd[0] == "/image":
                    bot.use_image_gen = not bot.use_image_gen
                    print(f"[*] Image Gen: {'ON' if bot.use_image_gen else 'OFF'}, Does not work, only returning a prompt")
                elif cmd[0] == "/preview":
                    bot.use_preview_mode = not bot.use_preview_mode
                    print(f"[*] Preview Mode: {'ON' if bot.use_preview_mode else 'OFF'}")
                else:
                    print("[!] Unknown command.")
                continue
                
            bot.chat(user_input)
        except KeyboardInterrupt:
            break
        except Exception as e:
            print(f"\n[!] Critical Error: {e}")

if __name__ == "__main__":
    main()
