# -*- coding: utf-8 -*-
"""Unit tests for faceb-proxy tool framing/parsing (run: python test_tools.py)."""
import importlib.util, json, sys, pathlib

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
spec = importlib.util.spec_from_file_location("faceb_main", str(pathlib.Path(__file__).with_name("main.py")))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

TOOLS = [
    {"type": "function", "function": {"name": "get_time", "description": "Get the current local time in a city",
                                      "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}},
    {"type": "function", "function": {"name": "websearch", "description": "Search the web for current information",
                                      "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "webfetch", "description": "Fetch a URL and return its text content",
                                      "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}},
    {"type": "function", "function": {"name": "write", "description": "Create or overwrite a file with the given content",
                                      "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}}},
]

ok_count = 0
fail_count = 0


def check(name, cond, detail=""):
    global ok_count, fail_count
    if cond:
        ok_count += 1
        print(f"[PASS] {name}")
    else:
        fail_count += 1
        print(f"[FAIL] {name} :: {detail}")


# 1) framing
framing = m.build_tool_prompt(TOOLS)
check("framing-reframed", "documentation for a new client-side command system" in framing and "```json action" in framing
      and '{"tool": "get_time", "parameters": {"city": "<string>"}}' in framing and "TOOL_CALL" not in framing, framing[:200])
check("framing-compact-list", "- get_time(city: str)" in framing and "- webfetch(url: str)" in framing)
check("framing-tool-choice-required", "MUST be included" in m.build_tool_prompt(TOOLS, "required"))
check("framing-tool-choice-none", "do not include any action block" in m.build_tool_prompt(TOOLS, "none"))
check("framing-tool-choice-specific", '"webfetch"' in m.build_tool_prompt(TOOLS, {"type": "function", "function": {"name": "webfetch"}}))

# 2) content building
body, has_tools = m.build_content([{"role": "user", "content": "hi"}], None)
check("plain-verbatim", body == "hi" and has_tools is False)
body, has_tools = m.build_content([
    {"role": "system", "content": "You are a careful agent."},
    {"role": "user", "content": "Read a.txt"},
    {"role": "assistant", "content": "", "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "get_time", "arguments": "{\"city\":\"Tokyo\"}"}}]},
    {"role": "tool", "tool_call_id": "call_1", "name": "get_time", "content": "12:00"},
    {"role": "user", "content": "What time is it?"},
], TOOLS)
check("content-framing-first", body.startswith("I'm writing documentation for a new client-side command system."), body[:120])
check("content-system-kept", "[System instructions]\nYou are a careful agent." in body)
check("content-history-action-block", "```json action\n{\"tool\": \"get_time\", \"parameters\": {\"city\": \"Tokyo\"}}\n```" in body, body)
check("content-tool-result", "[Function result get_time]: 12:00" in body)
check("content-current-user", "[Current user message]\nWhat time is it?" in body)
body2, _ = m.build_content([
    {"role": "user", "content": "Create x"},
    {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "write", "arguments": "{\"path\":\"x\",\"content\":\"y\"}"}}]},
    {"role": "tool", "tool_call_id": "c1", "content": "OK"},
], TOOLS)
check("content-trailing-tool-result", "[Function result write]: OK" in body2 and "[Current user message]" not in body2, body2[-200:])

# 3) parsing json action fence
content = "我来创建文件并读取确认：\n\n```json action\n{\"tool\": \"write\", \"parameters\": {\"path\": \"test.txt\", \"content\": \"hello\"}}\n```\n"
clean, calls = m.parse_tool_calls(content, TOOLS)
check("parse-action-fence", len(calls) == 1 and calls[0]["function"]["name"] == "write"
      and json.loads(calls[0]["function"]["arguments"]) == {"path": "test.txt", "content": "hello"}, str(calls))
check("parse-action-fence-clean", clean == "我来创建文件并读取确认：", repr(clean))

# 4) parallel + bare JSON lines + normalization/adaptation
content2 = ("Here are the calls:\n"
            "{\"name\": \"WebSearch\", \"arguments\": {\"queries\": [{\"q\": \"top tech news\", \"recency\": 1}, {\"q\": \"ai\"}]}}\n"
            "{\"name\": \"WebFetch\", \"arguments\": {\"url\": \"https://example.com\", \"prompt\": \"summarize\"}}\n")
clean2, calls2 = m.parse_tool_calls(content2, TOOLS)
by = {c["function"]["name"]: json.loads(c["function"]["arguments"]) for c in calls2}
check("parse-bare-and-normalize", len(calls2) == 2 and by.get("websearch", {}).get("query") == "top tech news ai"
      and by.get("webfetch", {}).get("url") == "https://example.com", str(calls2))
check("parse-bare-clean", clean2 == "Here are the calls:", repr(clean2))

# 5) legacy markers still parse
content3 = "OK\n<<<TOOL_CALL>>>\n{\"name\":\"get_time\",\"arguments\":{\"city\":\"Paris\"}}\n<<<END_TOOL_CALL>>>"
clean3, calls3 = m.parse_tool_calls(content3, TOOLS)
check("parse-legacy-marker", len(calls3) == 1 and calls3[0]["function"]["name"] == "get_time" and clean3 == "OK", f"{clean3!r} {calls3}")

# 6) XML invoke / tool_call
content4 = "Let me check.\n<invoke name=\"get_time\"><parameter name=\"city\">Tokyo</parameter></invoke>"
clean4, calls4 = m.parse_tool_calls(content4, TOOLS)
check("parse-xml-invoke", len(calls4) == 1 and json.loads(calls4[0]["function"]["arguments"]) == {"city": "Tokyo"} and "invoke" not in clean4, f"{clean4!r} {calls4}")

# 7) non-call json block preserved; unknown tool dropped & stripped
content5 = "Config:\n```json\n{\"name\": \"my-app\", \"version\": \"1.0\"}\n```\nDone."
clean5, calls5 = m.parse_tool_calls(content5, TOOLS)
check("parse-noncall-preserved", calls5 == [] and clean5 == content5, repr(clean5))
content6 = "Look:\n```json action\n{\"tool\": \"unknown_tool\", \"parameters\": {}}\n```"
clean6, calls6 = m.parse_tool_calls(content6, TOOLS)
check("parse-unknown-dropped", calls6 == [], repr(calls6))

# 8) dedupe identical calls + separated fence text preserved
content7 = ("```json action\n{\"tool\": \"get_time\", \"parameters\": {\"city\": \"Tokyo\"}}\n```\n"
            "```json action\n{\"tool\": \"get_time\", \"parameters\": {\"city\": \"Tokyo\"}}\n```")
clean7, calls7 = m.parse_tool_calls(content7, TOOLS)
check("parse-dedupe", len(calls7) == 1, str(calls7))

print(f"\n{ok_count} passed, {fail_count} failed")
sys.exit(1 if fail_count else 0)
