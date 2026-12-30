package app

import (
	"encoding/json"
	"strings"
	"testing"
	"unicode/utf8"
)

func mustTools(t *testing.T, defs ...map[string]interface{}) []json.RawMessage {
	t.Helper()
	var out []json.RawMessage
	for _, d := range defs {
		b, err := json.Marshal(d)
		if err != nil {
			t.Fatal(err)
		}
		out = append(out, b)
	}
	return out
}

func fnDef(name, desc string, params map[string]interface{}) map[string]interface{} {
	return map[string]interface{}{
		"type": "function",
		"function": map[string]interface{}{
			"name": name, "description": desc, "parameters": params,
		},
	}
}

func argsMap(t *testing.T, c parsedToolCall) map[string]interface{} {
	t.Helper()
	var m map[string]interface{}
	if err := json.Unmarshal([]byte(c.Function.Arguments), &m); err != nil {
		t.Fatalf("bad arguments JSON %q: %v", c.Function.Arguments, err)
	}
	return m
}

func TestParseBareJSONLines(t *testing.T) {
	tools := mustTools(t,
		fnDef("get_time", "Get time", map[string]interface{}{"type": "object", "properties": map[string]interface{}{"city": map[string]interface{}{"type": "string"}}, "required": []interface{}{"city"}}),
		fnDef("get_weather", "Get weather", map[string]interface{}{"type": "object", "properties": map[string]interface{}{"city": map[string]interface{}{"type": "string"}}, "required": []interface{}{"city"}}),
	)
	content := `{"name": "get_time", "arguments": {"city": "Tokyo"}}
{"name": "get_weather", "arguments": {"city": "Tokyo"}}`
	calls := parseToolCalls(content, tools)
	if len(calls) != 2 {
		t.Fatalf("want 2 calls, got %d: %+v", len(calls), calls)
	}
	if calls[0].Function.Name != "get_time" || argsMap(t, calls[0])["city"] != "Tokyo" {
		t.Errorf("call0 wrong: %+v", calls[0])
	}
	if calls[1].Function.Name != "get_weather" {
		t.Errorf("call1 wrong: %+v", calls[1])
	}
	if calls[0].ID == calls[1].ID || !strings.HasPrefix(calls[0].ID, "call_") {
		t.Errorf("ids not unique/valid: %q %q", calls[0].ID, calls[1].ID)
	}
}

func TestParsePreambleBareJSON(t *testing.T) {
	tools := mustTools(t, fnDef("read", "Read a file", map[string]interface{}{
		"type": "object", "properties": map[string]interface{}{"path": map[string]interface{}{"type": "string"}}, "required": []interface{}{"path"},
	}))
	content := "Sure, let me open it:\n{\"name\":\"read\",\"arguments\":{\"path\":\"a.txt\"}}"
	calls := parseToolCalls(content, tools)
	if len(calls) != 1 || calls[0].Function.Name != "read" {
		t.Fatalf("want 1 read call, got %+v", calls)
	}
	if argsMap(t, calls[0])["path"] != "a.txt" {
		t.Errorf("args wrong: %s", calls[0].Function.Arguments)
	}
	clean := stripToolContent(content, tools)
	if strings.TrimSpace(clean) != "Sure, let me open it:" {
		t.Errorf("clean content = %q", clean)
	}
}

func TestParseGLMBlockWebSearchAdapt(t *testing.T) {
	tools := mustTools(t,
		fnDef("WebSearch", "Search the web", map[string]interface{}{
			"type": "object", "properties": map[string]interface{}{"query": map[string]interface{}{"type": "string"}}, "required": []interface{}{"query"},
		}),
		fnDef("web_fetch", "Fetch URL", map[string]interface{}{
			"type": "object", "properties": map[string]interface{}{"url": map[string]interface{}{"type": "string"}, "prompt": map[string]interface{}{"type": "string"}}, "required": []interface{}{"url"},
		}),
	)
	content := `I'll search and fetch in parallel.

<glm_block tool_call_name="WebSearch">{"data":{"metadata":{"arguments":"{\"queries\":[{\"q\": \"top technology news today\", \"recency\": 1}]}","display_result":"","duration":"0s","id":"call_6557","is_error":false,"mcp_server":{"name":"mcp-server"},"name":"WebSearch","result":"","status":""}},"type":"mcp"}</glm_block>
<glm_block tool_call_name="WebFetch">{"data":{"metadata":{"arguments":"{\"prompt\":\"Summarize this page\",\"url\":\"https://example.com\"}","is_error":false,"name":"WebFetch"}},"type":"mcp"}</glm_block>`
	calls := parseToolCalls(content, tools)
	if len(calls) != 2 {
		t.Fatalf("want 2 calls, got %d: %+v", len(calls), calls)
	}
	if calls[0].Function.Name != "WebSearch" {
		t.Errorf("call0 name = %q", calls[0].Function.Name)
	}
	if got := argsMap(t, calls[0])["query"]; got != "top technology news today" {
		t.Errorf("WebSearch query = %v", got)
	}
	if _, ok := argsMap(t, calls[0])["recency"]; ok {
		t.Errorf("recency should be trimmed: %s", calls[0].Function.Arguments)
	}
	if calls[1].Function.Name != "web_fetch" {
		t.Errorf("call1 name = %q", calls[1].Function.Name)
	}
	args := argsMap(t, calls[1])
	if args["url"] != "https://example.com" || args["prompt"] != "Summarize this page" {
		t.Errorf("WebFetch args = %v", args)
	}
	clean := stripToolContent(content, tools)
	if strings.TrimSpace(clean) != "I'll search and fetch in parallel." {
		t.Errorf("clean = %q", clean)
	}
}

func TestParseGLMBlockQueriesJoin(t *testing.T) {
	tools := mustTools(t, fnDef("websearch", "search", map[string]interface{}{
		"type": "object", "properties": map[string]interface{}{"query": map[string]interface{}{"type": "string"}}, "required": []interface{}{"query"},
	}))
	content := `<glm_block tool_call_name="WebSearch">{"data":{"metadata":{"arguments":"{\"queries\":[{\"q\":\"alpha\"},{\"q\":\"beta\"}]}"}},"type":"mcp"}</glm_block>`
	calls := parseToolCalls(content, tools)
	if len(calls) != 1 || calls[0].Function.Name != "websearch" {
		t.Fatalf("calls = %+v", calls)
	}
	if got := argsMap(t, calls[0])["query"]; got != "alpha beta" {
		t.Errorf("query = %v", got)
	}
}

func TestParseFencedAndXML(t *testing.T) {
	tools := mustTools(t,
		fnDef("read", "read", map[string]interface{}{"type": "object", "properties": map[string]interface{}{"path": map[string]interface{}{"type": "string"}}, "required": []interface{}{"path"}}),
		fnDef("grep", "grep", map[string]interface{}{"type": "object", "properties": map[string]interface{}{"pattern": map[string]interface{}{"type": "string"}}, "required": []interface{}{"pattern"}}),
	)
	fenced := "I'll check.\n```json\n{\"name\": \"read\", \"arguments\": {\"path\": \"x.go\"}}\n```\n"
	calls := parseToolCalls(fenced, tools)
	if len(calls) != 1 || calls[0].Function.Name != "read" || argsMap(t, calls[0])["path"] != "x.go" {
		t.Fatalf("fenced calls = %+v", calls)
	}
	if clean := stripToolContent(fenced, tools); clean != "I'll check." {
		t.Errorf("fenced clean = %q", clean)
	}

	xml := `<tool_call>{"name":"grep","arguments":{"pattern":"TODO"}}</tool_call>`
	calls = parseToolCalls(xml, tools)
	if len(calls) != 1 || calls[0].Function.Name != "grep" || argsMap(t, calls[0])["pattern"] != "TODO" {
		t.Fatalf("xml calls = %+v", calls)
	}

	invoke := `<invoke name="read"><parameter name="path">y.txt</parameter></invoke>`
	calls = parseToolCalls(invoke, tools)
	if len(calls) != 1 || calls[0].Function.Name != "read" || argsMap(t, calls[0])["path"] != "y.txt" {
		t.Fatalf("invoke calls = %+v", calls)
	}

	funcEq := `<function=grep>{"pattern":"FIXME"}</function>`
	calls = parseToolCalls(funcEq, tools)
	if len(calls) != 1 || calls[0].Function.Name != "grep" || argsMap(t, calls[0])["pattern"] != "FIXME" {
		t.Fatalf("function= calls = %+v", calls)
	}
}

func TestParseUnknownToolDroppedAndStripped(t *testing.T) {
	tools := mustTools(t, fnDef("read", "read", map[string]interface{}{"type": "object", "properties": map[string]interface{}{"path": map[string]interface{}{"type": "string"}}}))
	content := "Let me look.\n<glm_block tool_call_name=\"WebSearch\">{\"data\":{\"metadata\":{\"arguments\":\"{\\\"queries\\\":[{\\\"q\\\":\\\"x\\\"}]}\"}}}<glm_block>"
	if calls := parseToolCalls(content, tools); len(calls) != 0 {
		t.Fatalf("expected no calls, got %+v", calls)
	}
	clean := stripToolContent(content, tools)
	if strings.Contains(clean, "glm_block") || strings.Contains(clean, "WebSearch") {
		t.Errorf("raw block leaked: %q", clean)
	}
}

func TestParseInvalidJSONNotCall(t *testing.T) {
	tools := mustTools(t, fnDef("read", "read", nil))
	content := "Here is a config:\n```json\n{\"name\": \"my-app\", \"version\": \"1.0\"}\n```\nDone."
	if calls := parseToolCalls(content, tools); len(calls) != 0 {
		t.Fatalf("non-call JSON parsed as tool call: %+v", calls)
	}
	if clean := stripToolContent(content, tools); clean != content {
		t.Errorf("non-call content modified:\n got=%q\nwant=%q", clean, content)
	}
}

func TestInterceptorJSONLines(t *testing.T) {
	tools := mustTools(t,
		fnDef("read", "read", map[string]interface{}{"type": "object", "properties": map[string]interface{}{"path": map[string]interface{}{"type": "string"}}, "required": []interface{}{"path"}}),
		fnDef("grep", "grep", map[string]interface{}{"type": "object", "properties": map[string]interface{}{"pattern": map[string]interface{}{"type": "string"}}}),
	)
	text := "Let me check two things.\n{\"name\":\"read\",\"arguments\":{\"path\":\"a.txt\"}}\n{\"name\":\"grep\",\"arguments\":{\"pattern\":\"foo\"}}\n"
	for _, cs := range []int{1, 2, 3, 7, 64, 1024} {
		a := newToolStreamInterceptorWithTools(tools)
		var content strings.Builder
		var names []string
		for i := 0; i < len(text); i += cs {
			j := i + cs
			if j > len(text) {
				j = len(text)
			}
			cd, tcs, _ := a.feed(text[i:j])
			if !utf8.ValidString(cd) {
				t.Fatalf("cs=%d invalid utf8 delta %q", cs, cd)
			}
			content.WriteString(cd)
			for _, tc := range tcs {
				fn := tc["function"].(map[string]interface{})
				names = append(names, fn["name"].(string))
			}
		}
		content.WriteString(a.flushFinal())
		if content.String() != "Let me check two things.\n" {
			t.Errorf("cs=%d content=%q", cs, content.String())
		}
		if len(names) != 2 || names[0] != "read" || names[1] != "grep" {
			t.Errorf("cs=%d names=%v", cs, names)
		}
	}
}

func TestInterceptorGLMBlock(t *testing.T) {
	tools := mustTools(t, fnDef("websearch", "search", map[string]interface{}{
		"type": "object", "properties": map[string]interface{}{"query": map[string]interface{}{"type": "string"}}, "required": []interface{}{"query"},
	}))
	text := "Searching now...\n<glm_block tool_call_name=\"WebSearch\">{\"data\":{\"metadata\":{\"arguments\":\"{\\\"queries\\\":[{\\\"q\\\":\\\"hello world\\\"}]}\"}}}</glm_block>\n"
	for _, cs := range []int{1, 5, 17, 1024} {
		a := newToolStreamInterceptorWithTools(tools)
		var content strings.Builder
		var calls []map[string]interface{}
		for i := 0; i < len(text); i += cs {
			j := i + cs
			if j > len(text) {
				j = len(text)
			}
			cd, tcs, _ := a.feed(text[i:j])
			content.WriteString(cd)
			calls = append(calls, tcs...)
		}
		content.WriteString(a.flushFinal())
		if content.String() != "Searching now...\n" {
			t.Errorf("cs=%d content=%q", cs, content.String())
		}
		if len(calls) != 1 {
			t.Fatalf("cs=%d want 1 call, got %d", cs, len(calls))
		}
		fn := calls[0]["function"].(map[string]interface{})
		if fn["name"] != "websearch" || !strings.Contains(fn["arguments"].(string), "hello world") {
			t.Errorf("cs=%d call=%v", cs, fn)
		}
	}
}

func TestInterceptorNonCallReleased(t *testing.T) {
	tools := mustTools(t, fnDef("read", "read", nil))
	text := "Here is data:\n```json\n{\"a\": 1}\n```\nand inline {\"name\": \"John\", \"age\": 3} ok\nDone."
	a := newToolStreamInterceptorWithTools(tools)
	var content strings.Builder
	var calls []map[string]interface{}
	for i := 0; i < len(text); i += 3 {
		j := i + 3
		if j > len(text) {
			j = len(text)
		}
		cd, tcs, _ := a.feed(text[i:j])
		content.WriteString(cd)
		calls = append(calls, tcs...)
	}
	content.WriteString(a.flushFinal())
	if len(calls) != 0 {
		t.Fatalf("unexpected calls: %v", calls)
	}
	if content.String() != text {
		t.Errorf("non-call text modified:\n got=%q\nwant=%q", content.String(), text)
	}
}

func TestConvertToolMessagesDeveloper(t *testing.T) {
	tools := mustTools(t, fnDef("read", "Read a file", map[string]interface{}{
		"type": "object", "properties": map[string]interface{}{"path": map[string]interface{}{"type": "string"}}, "required": []interface{}{"path"},
	}))
	msgs := []json.RawMessage{
		json.RawMessage(`{"role":"system","content":"You are a careful agent."}`),
		json.RawMessage(`{"role":"user","content":"Read a.txt"}`),
		json.RawMessage(`{"role":"assistant","content":"","tool_calls":[{"id":"call_1","type":"function","function":{"name":"read","arguments":"{\"path\":\"a.txt\"}"}}]}`),
		json.RawMessage(`{"role":"tool","tool_call_id":"call_1","content":"HELLO"}`),
		json.RawMessage(`{"role":"user","content":"What did it say?"}`),
	}
	choice := json.RawMessage(`"required"`)
	out := convertToolMessagesWithChoice(msgs, tools, choice)
	if len(out) != 6 {
		t.Fatalf("want 6 messages, got %d", len(out))
	}
	var first, second, user1, assistant, toolUser, last map[string]interface{}
	json.Unmarshal(out[0], &first)
	json.Unmarshal(out[1], &second)
	json.Unmarshal(out[2], &user1)
	json.Unmarshal(out[3], &assistant)
	json.Unmarshal(out[4], &toolUser)
	json.Unmarshal(out[5], &last)
	if first["role"] != "developer" || first["content"] != "You are a careful agent." {
		t.Errorf("system not converted to developer: %v", first)
	}
	if second["role"] != "developer" || !strings.Contains(second["content"].(string), "client-side command system") {
		t.Errorf("framing message wrong role/content: %v", second)
	}
	framing := second["content"].(string)
	if !strings.Contains(framing, "read(path: str)") {
		t.Errorf("framing missing compact signature: %s", framing)
	}
	if strings.Contains(framing, "TOOL_CALL") || strings.Contains(framing, "EXECUTION LAW") {
		t.Errorf("framing still mentions legacy loud markers: %s", framing)
	}
	if !strings.Contains(framing, "call at least one function") && !strings.Contains(framing, "`json action` block from the list above MUST be included") {
		t.Errorf("tool_choice directive missing: %s", framing)
	}
	if user1["role"] != "user" || user1["content"] != "Read a.txt" {
		t.Errorf("user message modified: %v", user1)
	}
	ac, _ := assistant["content"].(string)
	if assistant["role"] != "assistant" || !strings.Contains(ac, "```json action") || !strings.Contains(ac, `"tool":"read"`) || !strings.Contains(ac, `"parameters":{"path":"a.txt"}`) {
		t.Errorf("assistant tool_calls not serialized as json action block: %v", assistant)
	}
	if toolUser["role"] != "user" || !strings.Contains(toolUser["content"].(string), "HELLO") || !strings.Contains(toolUser["content"].(string), "[Function result read]") {
		t.Errorf("tool result not converted: %v", toolUser)
	}
	if last["role"] != "user" || last["content"] != "What did it say?" {
		t.Errorf("last user message modified: %v", last)
	}
}

func TestConvertToolMessagesNoSystem(t *testing.T) {
	tools := mustTools(t, fnDef("read", "Read", nil))
	msgs := []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)}
	out := convertToolMessages(msgs, tools)
	if len(out) != 2 {
		t.Fatalf("want 2, got %d", len(out))
	}
	var dev map[string]interface{}
	json.Unmarshal(out[0], &dev)
	if dev["role"] != "developer" {
		t.Errorf("framing should be developer, got %v", dev["role"])
	}
	var usr map[string]interface{}
	json.Unmarshal(out[1], &usr)
	if usr["content"] != "hi" {
		t.Errorf("user content changed: %v", usr)
	}
}

func TestSSESplitMultipleDetails(t *testing.T) {
	p := newSSEParser("")
	feed := func(s string) {
		j, _ := json.Marshal(map[string]interface{}{"data": map[string]interface{}{"content": s}})
		if err := p.feedLine("data: "+string(j), nil, nil); err != nil && err.Error() != "EOF" {
			t.Fatalf("feedLine: %v", err)
		}
	}
	feed("I'll check.\n" + `{"name":"read","arguments":{"path":"a.txt"}}` + "\n")
	feed("<details type=\"reasoning\" done=\"true\">\n> thinking one\n</details>\n")
	feed("More prose.\n<details type=\"reasoning\" done=\"true\">\n> thinking two\n" + `{"name":"read","arguments":{"path":"dup.txt"}}` + "\n</details>\nDone")
	content, reasoning := p.split()
	if strings.Contains(content, "<details") || strings.Contains(content, "thinking two") || strings.Contains(content, "dup.txt") {
		t.Errorf("details block leaked into content: %q", content)
	}
	if !strings.Contains(content, `"path":"a.txt"`) || !strings.Contains(content, "I'll check.") || !strings.Contains(content, "Done") {
		t.Errorf("real content lost: %q", content)
	}
	if !strings.Contains(reasoning, "thinking one") || !strings.Contains(reasoning, "thinking two") {
		t.Errorf("reasoning missing blocks: %q", reasoning)
	}
	tools := mustTools(t, fnDef("read", "read", map[string]interface{}{"type": "object", "properties": map[string]interface{}{"path": map[string]interface{}{"type": "string"}}}))
	calls := parseToolCalls(content, tools)
	if len(calls) != 1 || argsMap(t, calls[0])["path"] != "a.txt" {
		t.Errorf("calls from content = %+v", calls)
	}
}

func TestInterceptorDedupesRepeatedCalls(t *testing.T) {
	tools := mustTools(t, fnDef("read", "read", map[string]interface{}{"type": "object", "properties": map[string]interface{}{"path": map[string]interface{}{"type": "string"}}}))
	line := "{\"name\":\"read\",\"arguments\":{\"path\":\"a.txt\"}}\n"
	text := line + line + line
	a := newToolStreamInterceptorWithTools(tools)
	var content strings.Builder
	var calls []map[string]interface{}
	for i := 0; i < len(text); i += 7 {
		j := i + 7
		if j > len(text) {
			j = len(text)
		}
		cd, tcs, _ := a.feed(text[i:j])
		content.WriteString(cd)
		calls = append(calls, tcs...)
	}
	content.WriteString(a.flushFinal())
	if len(calls) != 1 {
		t.Errorf("want 1 deduped call, got %d", len(calls))
	}
	if content.String() != "" {
		t.Errorf("leaked content: %q", content.String())
	}
}

func TestToolChoiceDirectives(t *testing.T) {
	tools := mustTools(t, fnDef("get_time", "Get time", nil))
	if s := toolChoiceDirective(json.RawMessage(`"none"`)); !strings.Contains(s, "do not include any action block") {
		t.Errorf("none directive: %q", s)
	}
	if s := toolChoiceDirective(json.RawMessage(`{"type":"function","function":{"name":"get_time"}}`)); !strings.Contains(s, `"get_time"`) {
		t.Errorf("function directive: %q", s)
	}
	if s := toolChoiceDirective(json.RawMessage(`"required"`)); !strings.Contains(s, "`json action` block") {
		t.Errorf("required directive: %q", s)
	}
	s := buildToolsSystemPrompt(tools)
	if !strings.Contains(s, `{"tool": "get_time", "parameters": {}}`) {
		t.Errorf("example call wrong: %s", s)
	}
	if !strings.Contains(s, "```json action") || !strings.Contains(s, "documentation for a new client-side command system") {
		t.Errorf("framing not reframed: %s", s)
	}
}

func TestParseJSONActionBlocks(t *testing.T) {
	tools := mustTools(t,
		fnDef("read", "Read a file", map[string]interface{}{"type": "object", "properties": map[string]interface{}{"path": map[string]interface{}{"type": "string"}}, "required": []interface{}{"path"}}),
		fnDef("write", "Write a file", map[string]interface{}{"type": "object", "properties": map[string]interface{}{"path": map[string]interface{}{"type": "string"}, "content": map[string]interface{}{"type": "string"}}, "required": []interface{}{"path", "content"}}),
	)
	content := "I'll write the file first.\n\n```json action\n{\"tool\": \"write\", \"parameters\": {\"path\": \"a.txt\", \"content\": \"hi\"}}\n```\n"
	calls := parseToolCalls(content, tools)
	if len(calls) != 1 || calls[0].Function.Name != "write" || argsMap(t, calls[0])["content"] != "hi" {
		t.Fatalf("calls = %+v", calls)
	}
	if clean := stripToolContent(content, tools); strings.TrimSpace(clean) != "I'll write the file first." {
		t.Errorf("clean = %q", clean)
	}
	// streaming interceptor over a json action fence, small chunks
	for _, cs := range []int{1, 2, 5, 13, 1024} {
		a := newToolStreamInterceptorWithTools(tools)
		var text strings.Builder
		var got []map[string]interface{}
		for i := 0; i < len(content); i += cs {
			j := i + cs
			if j > len(content) {
				j = len(content)
			}
			cd, tcs, _ := a.feed(content[i:j])
			if !utf8.ValidString(cd) {
				t.Fatalf("cs=%d invalid utf8 %q", cs, cd)
			}
			text.WriteString(cd)
			got = append(got, tcs...)
		}
		text.WriteString(a.flushFinal())
		if strings.TrimSpace(text.String()) != "I'll write the file first." {
			t.Errorf("cs=%d stream text=%q", cs, text.String())
		}
		if len(got) != 1 {
			t.Fatalf("cs=%d calls=%d %v", cs, len(got), got)
		}
		fn := got[0]["function"].(map[string]interface{})
		if fn["name"] != "write" || !strings.Contains(fn["arguments"].(string), `"content":"hi"`) {
			t.Errorf("cs=%d call=%v", cs, fn)
		}
	}
}
