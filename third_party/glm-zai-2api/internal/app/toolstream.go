// toolstream.go — streaming interceptor that converts tool-call text into
// OpenAI-style tool_calls deltas without leaking protocol markup or raw JSON
// to the client.
//
// Rewritten 2026-12-24: the old interceptor only understood the loud
// <<<TOOL_CALL>>> markers, so GLM's native <glm_block> blocks and plain JSON
// lines ({"name":"read","arguments":{...}}) were streamed to the client as
// ordinary text. The new interceptor detects any candidate region (legacy
// marker, glm_block, XML tool tag, json/tool fence, bare JSON object), holds
// it until complete, and either emits tool_calls deltas or releases it as
// normal text when it turns out not to be a call. Plain prose before a
// candidate still streams live.
package app

import (
	"encoding/json"
	"fmt"
	"log"
	"regexp"
	"strings"
	"unicode/utf8"
)

const agentToolCallStart = "<<<TOOL_CALL>>>"

// GLM corrupts the end marker now and then ("<<<END_TOOL_CALL   >>>"),
// so tolerate whitespace inside it.
var agentToolCallEndRe = regexp.MustCompile(`<<<END_TOOL_CALL\s*>>>`)

// repairJSONQuotes escapes stray double quotes and raw control characters
// inside JSON string values. Heuristic: while inside a string, a quote is a
// structural terminator only when the next non-space char is one of , } ] :;
// otherwise it's literal model content (typically unescaped Python f-strings).
// Raw newlines/tabs get escaped too. This is salvage — strict parsing always
// runs first.
func repairJSONQuotes(s string) string {
	var sb strings.Builder
	sb.Grow(len(s) + 64)
	inStr := false
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !inStr {
			sb.WriteByte(c)
			if c == '"' {
				inStr = true
			}
			continue
		}
		switch c {
		case '\\':
			sb.WriteByte(c)
			if i+1 < len(s) {
				sb.WriteByte(s[i+1])
				i++
			}
		case '\n':
			sb.WriteString(`\n`)
		case '\r':
			sb.WriteString(`\r`)
		case '\t':
			sb.WriteString(`\t`)
		case '"':
			j := i + 1
			for j < len(s) && (s[j] == ' ' || s[j] == '\t' || s[j] == '\n' || s[j] == '\r') {
				j++
			}
			if j >= len(s) || s[j] == ',' || s[j] == '}' || s[j] == ']' || s[j] == ':' {
				sb.WriteByte(c)
				inStr = false
			} else {
				sb.WriteString(`\"`)
			}
		default:
			sb.WriteByte(c)
		}
	}
	return sb.String()
}

// parseToolCallRegion parses one legacy block body, falling back to the quote
// repair for GLM's unescaped-quote output.
func parseToolCallRegion(region string) map[string]interface{} {
	var parsed map[string]interface{}
	if json.Unmarshal([]byte(region), &parsed) == nil {
		return parsed
	}
	repaired := repairJSONQuotes(region)
	if repaired != region && json.Unmarshal([]byte(repaired), &parsed) == nil {
		log.Printf("[Tools] repaired malformed tool-call JSON (%d chars)", len(region))
		return parsed
	}
	return nil
}

// ── Candidate detection ────────────────────────────────────────────────────

var (
	jsonLineStartRe  = regexp.MustCompile(`(?m)^[ \t]*\{`)
	jsonArrayStartRe = regexp.MustCompile(`(?m)^[ \t]*\[[ \t\r\n]*\{`)
	jsonInlineRe     = regexp.MustCompile(`(?i)\{[ \t\r\n]*"(?:name|tool|tool_name|toolname|function_name|function|tool_calls|toolcalls|calls|action|recipient|type)"[ \t\r\n]*:`)
	fenceCandidateRe = regexp.MustCompile("(?mi)^[ \\t]*```[ \\t]*(json|jsonc|json5|tool|tool_call|toolcall|call|function|function_call|invoke)?[ \\t]*\\r?$")
)

var xmlStartTokens = []struct {
	token string
	kind  string
}{
	{"<glm_block", "glm"},
	{"<tool_call", "xml"},
	{"<tool_use", "xml"},
	{"<function_call", "xml"},
	{"<function=", "xml"},
	{"<invoke", "xml"},
	{"<antml:invoke", "xml"},
}

var (
	xmlCloseRe = regexp.MustCompile(`(?i)</(?:antml:)?(?:tool_call|tool_use|function_call|invoke|function)\s*>`)
	glmCloseRe = regexp.MustCompile(`(?i)</glm_block\s*>`)
)

var partialStarterTokens = []string{
	"<<<TOOL_CALL>>>", "<glm_block", "<tool_call", "<tool_use", "<function_call",
	"<function=", "<invoke", "<antml:invoke", "```",
}

var allowedFenceInfos = []string{
	"json", "jsonc", "json5", "tool", "tool_call", "toolcall", "call", "function", "function_call", "invoke",
}

func fenceInfoAllowed(info string) bool {
	v := strings.ToLower(strings.TrimSpace(info))
	if v == "" {
		return true
	}
	for _, a := range allowedFenceInfos {
		if v == a {
			return true
		}
	}
	return false
}

// isFenceLine reports whether a line (without trailing newline) is a code
// fence opener/closer; info is the text after the backticks.
func isFenceLine(line string) (info string, ok bool) {
	t := strings.TrimLeft(strings.TrimSuffix(line, "\r"), " \t")
	if !strings.HasPrefix(t, "```") {
		return "", false
	}
	return strings.TrimSpace(t[3:]), true
}

// firstValidLineMatch searches `data[from:]` with a (?m)^-anchored regex and
// discards a match at offset 0 when `from` is not actually a line start
// (regex ^ would otherwise treat the slice boundary as a line start).
func firstValidLineMatch(re *regexp.Regexp, data string, from int) int {
	locs := re.FindAllStringIndex(data[from:], -1)
	for _, loc := range locs {
		abs := from + loc[0]
		if abs == from && from > 0 && data[from-1] != '\n' {
			continue
		}
		return abs
	}
	return -1
}

// findCandidate returns the earliest position >= from where a tool-call-like
// region may begin, plus its kind.
func findCandidate(data string, from int) (int, string) {
	bestPos, bestKind := -1, ""
	consider := func(p int, k string) {
		if p >= 0 && (bestPos < 0 || p < bestPos) {
			bestPos, bestKind = p, k
		}
	}
	if idx := strings.Index(data[from:], agentToolCallStart); idx >= 0 {
		consider(from+idx, "marker")
	}
	for _, t := range xmlStartTokens {
		if idx := strings.Index(data[from:], t.token); idx >= 0 {
			consider(from+idx, t.kind)
		}
	}
	if pos := firstValidLineMatch(fenceCandidateRe, data, from); pos >= 0 {
		consider(pos, "fence")
	}
	if pos := firstValidLineMatch(jsonLineStartRe, data, from); pos >= 0 {
		consider(pos, "json")
	}
	if pos := firstValidLineMatch(jsonArrayStartRe, data, from); pos >= 0 {
		consider(pos, "json")
	}
	if loc := jsonInlineRe.FindStringIndex(data[from:]); loc != nil {
		consider(from+loc[0], "json")
	}
	return bestPos, bestKind
}

// partialTokenHoldback returns a byte offset >= flushed from which buffered
// text must be held back because it could be the beginning of a candidate
// token (or an incomplete trailing UTF-8 rune). Returns -1 when nothing needs
// to be held.
func partialTokenHoldback(data string, flushed int) int {
	n := len(data)
	if n <= flushed {
		return -1
	}
	hold := n
	start := n - 32
	if start < flushed {
		start = flushed
	}
	for start < n && !utf8.RuneStart(data[start]) {
		start++
	}
	for i := start; i < n; i++ {
		tail := data[i:]
		for _, tok := range partialStarterTokens {
			if len(tail) < len(tok) && strings.HasPrefix(tok, tail) {
				if i < hold {
					hold = i
				}
			}
		}
	}
	// last (incomplete) line: partial fence opener
	lastNL := strings.LastIndexByte(data[:n], '\n')
	lineStart := lastNL + 1
	if lineStart < flushed {
		lineStart = flushed
		// lineStart may be mid-rune — move forward to a rune boundary
		for lineStart < n && !utf8.RuneStart(data[lineStart]) {
			lineStart++
		}
	}
	line := data[lineStart:]
	trimmed := strings.TrimLeft(line, " \t")
	if trimmed != "" && len(trimmed) <= 3 && strings.HasPrefix("```", trimmed) {
		if lineStart < hold {
			hold = lineStart
		}
	} else if strings.HasPrefix(trimmed, "```") {
		rest := strings.ToLower(strings.TrimSpace(trimmed[3:]))
		allowedPartial := rest == ""
		for _, info := range allowedFenceInfos {
			if strings.HasPrefix(info, rest) {
				allowedPartial = true
				break
			}
		}
		if allowedPartial && lineStart < hold {
			hold = lineStart
		}
	}
	// partial inline JSON key: e.g. '{"na' at buffer end
	for i := n - 1; i >= start; i-- {
		if data[i] != '{' {
			continue
		}
		rest := strings.TrimLeft(data[i+1:], " \t\r\n")
		if rest == "" {
			if i < hold {
				hold = i
			}
			break
		}
		if rest[0] == '"' && !strings.Contains(rest, ":") {
			key := strings.ToLower(rest)
			for _, k := range []string{`"name"`, `"tool"`, `"tool_name"`, `"toolname"`, `"function_name"`, `"function"`, `"tool_calls"`, `"toolcalls"`, `"calls"`, `"action"`, `"recipient"`, `"type"`} {
				if strings.HasPrefix(k, key) {
					if i < hold {
						hold = i
					}
					break
				}
			}
		}
		break
	}
	if hold < n {
		return hold
	}
	return -1
}

// tailRuneSafe backs end up until data[start:end] contains no dangling
// partial UTF-8 rune at its tail.
func tailRuneSafe(s string, start, end int) int {
	for end > start {
		r, size := utf8.DecodeLastRuneInString(s[start:end])
		if r == utf8.RuneError && size == 1 {
			end--
			continue
		}
		break
	}
	return end
}

func skipNewlines(s string, pos int) int {
	for pos < len(s) && (s[pos] == '\n' || s[pos] == '\r') {
		pos++
	}
	return pos
}

// ── Interceptor ────────────────────────────────────────────────────────────

type toolStreamInterceptor struct {
	buf       strings.Builder
	flushed   int    // bytes already emitted as content
	pending   bool   // currently holding a candidate region
	pendStart int    // absolute offset where the candidate begins
	pendKind  string // marker | glm | xml | fence | json
	afterCall bool   // a tool call was just emitted — skip separator whitespace
	seen      map[string]bool
	resolver  *toolResolver
	callIndex int
}

func newToolStreamInterceptor() *toolStreamInterceptor {
	return &toolStreamInterceptor{callIndex: -1}
}

// newToolStreamInterceptorWithTools builds an interceptor that resolves calls
// against the request's tool list and adapts their arguments.
func newToolStreamInterceptorWithTools(tools []json.RawMessage) *toolStreamInterceptor {
	return &toolStreamInterceptor{callIndex: -1, resolver: newToolResolver(tools)}
}

// findPendingEnd locates the end (exclusive) of the pending candidate region.
func (a *toolStreamInterceptor) findPendingEnd(data string) (int, bool) {
	switch a.pendKind {
	case "marker":
		after := a.pendStart + len(agentToolCallStart)
		if after > len(data) {
			return 0, false
		}
		if loc := agentToolCallEndRe.FindStringIndex(data[after:]); loc != nil {
			return after + loc[1], true
		}
		return 0, false

	case "glm":
		gt := strings.IndexByte(data[a.pendStart:], '>')
		if gt < 0 {
			return 0, false
		}
		bodyStart := a.pendStart + gt + 1
		if loc := glmCloseRe.FindStringIndex(data[bodyStart:]); loc != nil {
			return bodyStart + loc[1], true
		}
		return 0, false

	case "xml":
		gt := strings.IndexByte(data[a.pendStart:], '>')
		if gt < 0 {
			return 0, false
		}
		bodyStart := a.pendStart + gt + 1
		if loc := xmlCloseRe.FindStringIndex(data[bodyStart:]); loc != nil {
			return bodyStart + loc[1], true
		}
		return 0, false

	case "fence":
		nl := strings.IndexByte(data[a.pendStart:], '\n')
		if nl < 0 {
			return 0, false
		}
		pos := a.pendStart + nl + 1
		for pos < len(data) {
			rel := strings.IndexByte(data[pos:], '\n')
			var line string
			var next int
			if rel < 0 {
				line = data[pos:]
				next = len(data)
			} else {
				line = data[pos : pos+rel]
				next = pos + rel + 1
			}
			if _, ok := isFenceLine(line); ok {
				end := pos + len(strings.TrimSuffix(line, "\r"))
				return end, true
			}
			if rel < 0 {
				break
			}
			pos = next
		}
		return 0, false

	case "json":
		start := -1
		for i := a.pendStart; i < len(data); i++ {
			c := data[i]
			if c == '{' || c == '[' {
				start = i
				break
			}
			if c != ' ' && c != '\t' && c != '\r' && c != '\n' {
				return 0, false
			}
		}
		if start < 0 {
			return 0, false
		}
		depth := 0
		inStr := false
		esc := false
		for i := start; i < len(data); i++ {
			c := data[i]
			if inStr {
				if esc {
					esc = false
					continue
				}
				if c == '\\' {
					esc = true
					continue
				}
				if c == '"' {
					inStr = false
				}
				continue
			}
			switch c {
			case '"':
				inStr = true
			case '{', '[':
				depth++
			case '}', ']':
				depth--
				if depth == 0 {
					return i + 1, true
				}
				if depth < 0 {
					return 0, false
				}
			}
		}
		return 0, false
	}
	return 0, false
}

// finalizeRegion parses a complete candidate region into validated tool calls.
func (a *toolStreamInterceptor) finalizeRegion(region string) []parsedToolCall {
	switch a.pendKind {
	case "glm":
		return finalizeRawCalls(parseGLMBlockCalls(region), a.resolver)

	case "marker":
		after := len(agentToolCallStart)
		if len(region) <= after {
			return nil
		}
		body := region[after:]
		if loc := agentToolCallEndRe.FindStringIndex(body); loc != nil {
			body = body[:loc[0]]
		}
		raw := parsePayloadText(body)
		if len(raw) == 0 {
			if parsed := parseToolCallRegion(strings.TrimSpace(body)); parsed != nil {
				raw = parseCallPayloadEx(parsed, false)
			}
		}
		return finalizeRawCalls(raw, a.resolver)

	case "xml":
		return finalizeRawCalls(parseXMLToolCalls(region), a.resolver)

	case "fence":
		nl := strings.IndexByte(region, '\n')
		if nl < 0 {
			return nil
		}
		body := region[nl+1:]
		if last := strings.LastIndexByte(body, '\n'); last >= 0 {
			body = body[:last]
		} else {
			body = ""
		}
		return finalizeRawCalls(parseAllCallFormats(body), a.resolver)

	case "json":
		trimmed := strings.TrimSpace(region)
		raw := parsePayloadText(trimmed)
		if len(raw) == 0 {
			if m, ok := parseJSONObjectLoose(trimmed); ok {
				raw = parseCallPayloadEx(m, false)
			}
		}
		return finalizeRawCalls(raw, a.resolver)
	}
	return nil
}

// feed accepts a new chunk of assistant text and returns:
//   - contentDelta: text to emit as a content delta (may be "")
//   - toolCalls: parsed tool call deltas to emit (may be nil)
//   - finishToolCalls: true if a complete tool call was just emitted
func (a *toolStreamInterceptor) feed(chunk string) (contentDelta string, toolCalls []map[string]interface{}, finishToolCalls bool) {
	a.buf.WriteString(chunk)
	data := a.buf.String()

	for {
		if a.pending {
			end, complete := a.findPendingEnd(data)
			if !complete {
				return
			}
			region := data[a.pendStart:end]
			calls := dedupCalls(a.finalizeRegion(region))
			if len(calls) > 0 {
				if a.seen == nil {
					a.seen = map[string]bool{}
				}
				for _, c := range calls {
					key := c.Function.Name + ":" + c.Function.Arguments
					if a.seen[key] {
						continue // model repeated an already-emitted call
					}
					a.seen[key] = true
					a.callIndex++
					toolCalls = append(toolCalls, map[string]interface{}{
						"index": a.callIndex,
						"id":    fmt.Sprintf("call_%s_%d", generateID()[:8], a.callIndex),
						"type":  "function",
						"function": map[string]interface{}{
							"name":      c.Function.Name,
							"arguments": c.Function.Arguments,
						},
					})
				}
				if len(toolCalls) > 0 {
					finishToolCalls = true
				}
				a.flushed = end
				a.afterCall = true
			} else {
				switch a.pendKind {
				case "marker", "glm":
					// Protocol markup is never shown to the client.
					a.flushed = skipNewlines(data, end)
					log.Printf("[Tools] stripped unparseable %s block (%d bytes)", a.pendKind, end-a.pendStart)
				default:
					// Not actually a tool call — release as normal text.
					contentDelta += region
					a.flushed = end
				}
			}
			a.pending = false
			continue
		}

		// Right after a call, skip the separator whitespace/newlines so no
		// stray blank content deltas are emitted; real following text still
		// streams normally.
		if a.afterCall {
			for a.flushed < len(data) {
				switch data[a.flushed] {
				case ' ', '\t', '\n', '\r':
					a.flushed++
					continue
				}
				break
			}
			if a.flushed >= len(data) {
				return
			}
			a.afterCall = false
		}

		pos, kind := findCandidate(data, a.flushed)
		if pos < 0 {
			emitEnd := len(data)
			if hb := partialTokenHoldback(data, a.flushed); hb >= 0 && hb < emitEnd {
				emitEnd = hb
			}
			emitEnd = tailRuneSafe(data, a.flushed, emitEnd)
			if emitEnd > a.flushed {
				contentDelta += data[a.flushed:emitEnd]
				a.flushed = emitEnd
			}
			return
		}
		if pos > a.flushed {
			contentDelta += data[a.flushed:pos]
			a.flushed = pos
		}
		a.pending = true
		a.pendStart = pos
		a.pendKind = kind
	}
}

// flushFinal releases whatever text is still buffered (called at stream end).
// Note: protocol markup (marker/glm) is dropped rather than leaked; other
// pending candidates are released so the caller's parseToolCalls fallback can
// still recover them.
func (a *toolStreamInterceptor) flushFinal() string {
	data := a.buf.String()
	if a.flushed >= len(data) {
		a.pending = false
		return ""
	}
	rem := data[a.flushed:]
	if a.pending && (a.pendKind == "marker" || a.pendKind == "glm") {
		rem = ""
	}
	a.flushed = len(data)
	a.pending = false
	return rem
}

// extractAgentToolCalls parses all legacy <<<TOOL_CALL>>>...<<<END_TOOL_CALL>>>
// blocks from text and returns OpenAI-style tool_calls entries (kept for
// backward compatibility with callers/tests).
func extractAgentToolCalls(text string) []map[string]interface{} {
	var out []map[string]interface{}
	idx := 0
	for {
		start := strings.Index(text[idx:], agentToolCallStart)
		if start < 0 {
			break
		}
		afterStart := idx + start + len(agentToolCallStart)
		loc := agentToolCallEndRe.FindStringIndex(text[afterStart:])
		if loc == nil {
			break
		}
		jsonRegion := strings.TrimSpace(text[afterStart : afterStart+loc[0]])
		if parsed := parseToolCallRegion(jsonRegion); parsed != nil {
			name, _ := parsed["name"].(string)
			args := parsed["arguments"]
			if args == nil {
				args = map[string]interface{}{}
			}
			argsJSON, _ := json.Marshal(args)
			out = append(out, map[string]interface{}{
				"id":   "call_" + generateID()[:8],
				"type": "function",
				"function": map[string]interface{}{
					"name":      name,
					"arguments": string(argsJSON),
				},
			})
		}
		idx = afterStart + loc[1]
	}
	return out
}
