// tools.go - Tool calling adapter for models without native function calling.
//
// Design (2026-12-24 rewrite):
//  1. Framing lives in a role=developer message (Z.AI ignores role=system but
//     honors role=developer). The user message is left untouched.
//  2. The call format is a plain JSON line: {"name":"...","arguments":{...}}
//     — no loud <<<TOOL_CALL>>> markers, so agents/models don't mistake it
//     for prompt injection and nothing looks like a special protocol.
//  3. The parser accepts every common shape models emit: native Z.AI
//     <glm_block> MCP blocks, XML tool tags, fenced JSON, bare JSON lines,
//     legacy markers and <<TOOL>> tags.
//  4. Tool names are matched case/underscore-insensitively (WebSearch ↔
//     websearch ↔ web_search) and arguments are adapted to the client's
//     JSON schema (queries→query, type coercion, extra keys trimmed).
package app

import (
	"encoding/json"
	"fmt"
	"html"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"unicode"
)

// toolCallContract is the developer-role framing. It uses cursor2api's
// cognitive-reframing trick: instead of telling the model "you have tools /
// call these functions" (which collides with Z.AI's native WebSearch /
// WebFetch tool channel and made GLM fire native <glm_block> calls with junk
// arguments), it frames the task as writing documentation examples of a
// client-side command system. The model just writes plain ```json action```
// blocks; the bridge parses them into real tool_calls.
const toolCallContract = `I'm writing documentation for a new client-side command system. The client supports these operations:

%s

For the request below, please write JSON examples of the action calls the client should run — I will copy-paste them. Use one fenced block per call in exactly this format:

` + "```json action" + `
%s
` + "```" + `

Include only the action blocks needed for this step; a short sentence before them is fine. Only use operations from the list above, and do not run or simulate them yourself — the client executes each block and sends the result in the next message.`

// buildToolsSystemPrompt renders the framing with a compact function list
// (~60k chars of schemas reduced to ~2-3k of signatures).
func buildToolsSystemPrompt(tools []json.RawMessage) string {
	return fmt.Sprintf(toolCallContract, buildCompactToolList(tools), buildExampleCall(tools))
}

type toolDef struct {
	Name        string
	Description string
	Parameters  map[string]interface{}
}

// toolDefs parses tool definitions in nested OpenAI shape
// ({"type":"function","function":{...}}) and flat shape ({"name":...}).
func toolDefs(tools []json.RawMessage) []toolDef {
	var out []toolDef
	for _, raw := range tools {
		var nested struct {
			Type     string `json:"type"`
			Name     string `json:"name"`
			Function struct {
				Name        string                 `json:"name"`
				Description string                 `json:"description"`
				Parameters  map[string]interface{} `json:"parameters"`
			} `json:"function"`
			Description string                 `json:"description"`
			Parameters  map[string]interface{} `json:"parameters"`
		}
		if err := json.Unmarshal(raw, &nested); err != nil {
			continue
		}
		d := toolDef{Name: nested.Function.Name, Description: nested.Function.Description, Parameters: nested.Function.Parameters}
		if d.Name == "" {
			d.Name = nested.Name
			d.Description = nested.Description
			d.Parameters = nested.Parameters
		}
		if d.Name == "" {
			continue
		}
		out = append(out, d)
	}
	return out
}

// buildExampleCall produces a concrete example block body using the first
// tool's name and schema (type-appropriate placeholder values) so the model
// sees the exact JSON shape instead of abstract placeholders.
func buildExampleCall(tools []json.RawMessage) string {
	defs := toolDefs(tools)
	if len(defs) == 0 {
		return `{"tool": "<tool_name>", "parameters": {}}`
	}
	d := defs[0]
	args := map[string]interface{}{}
	if props, ok := d.Parameters["properties"].(map[string]interface{}); ok && len(props) > 0 {
		requiredSet := map[string]bool{}
		if req, ok := d.Parameters["required"].([]interface{}); ok {
			for _, r := range req {
				if s, ok := r.(string); ok {
					requiredSet[s] = true
				}
			}
		}
		names := make([]string, 0, len(props))
		for k := range props {
			names = append(names, k)
		}
		sort.Strings(names)
		picked := 0
		for pass := 0; pass < 2 && picked < 2; pass++ {
			for _, k := range names {
				if picked >= 2 {
					break
				}
				if pass == 0 && !requiredSet[k] {
					continue
				}
				if _, exists := args[k]; exists {
					continue
				}
				pm, _ := props[k].(map[string]interface{})
				args[k] = sampleValueForSchema(pm)
				picked++
			}
		}
	}
	nameJSON, _ := json.Marshal(d.Name)
	argsJSON, _ := json.Marshal(args)
	return fmt.Sprintf(`{"tool": %s, "parameters": %s}`, nameJSON, argsJSON)
}

func sampleValueForSchema(schema map[string]interface{}) interface{} {
	if schema == nil {
		return "value"
	}
	t, _ := schema["type"].(string)
	switch t {
	case "integer", "number":
		return 0
	case "boolean":
		return true
	case "array":
		return []interface{}{}
	case "object":
		return map[string]interface{}{}
	default:
		return "<string>"
	}
}

// buildCompactToolList creates compact, deterministic function signatures.
// Example: "- write(path: str, content: str) — Write content to a file"
func buildCompactToolList(tools []json.RawMessage) string {
	var sb strings.Builder
	for _, d := range toolDefs(tools) {
		sb.WriteString("- " + d.Name)
		if d.Parameters != nil {
			if sig := extractParamSignature(d.Parameters); sig != "" {
				sb.WriteString("(" + sig + ")")
			}
		}
		if d.Description != "" {
			desc := strings.Join(strings.Fields(d.Description), " ")
			if len(desc) > 160 {
				desc = desc[:runeChunkEnd(desc, 0, 160)] + "..."
			}
			sb.WriteString(" — " + desc)
		}
		sb.WriteString("\n")
	}
	return sb.String()
}

// extractParamSignature extracts compact params from JSON schema, required
// fields first (sorted), then optional fields (sorted) — deterministic order.
// {"properties":{"path":{"type":"string"},"content":{"type":"string"}},"required":["path"]}
// → "path: str, content?: str"
func extractParamSignature(schema map[string]interface{}) string {
	props, ok := schema["properties"].(map[string]interface{})
	if !ok || len(props) == 0 {
		return ""
	}
	requiredSet := map[string]bool{}
	if req, ok := schema["required"].([]interface{}); ok {
		for _, r := range req {
			if s, ok := r.(string); ok {
				requiredSet[s] = true
			}
		}
	}
	names := make([]string, 0, len(props))
	for name := range props {
		names = append(names, name)
	}
	sort.Slice(names, func(i, j int) bool {
		ri, rj := requiredSet[names[i]], requiredSet[names[j]]
		if ri != rj {
			return ri
		}
		return names[i] < names[j]
	})
	var parts []string
	for _, name := range names {
		typeName := "any"
		if pm, ok := props[name].(map[string]interface{}); ok {
			if enum, ok := pm["enum"].([]interface{}); ok && len(enum) > 0 && len(enum) <= 6 {
				var vals []string
				for _, e := range enum {
					vals = append(vals, fmt.Sprintf("%v", e))
				}
				typeName = strings.Join(vals, "|")
			} else if t, ok := pm["type"].(string); ok {
				switch t {
				case "string":
					typeName = "str"
				case "integer":
					typeName = "int"
				case "boolean":
					typeName = "bool"
				case "array":
					typeName = "arr"
				case "object":
					typeName = "obj"
				default:
					typeName = t
				}
			} else if alts, ok := pm["anyOf"].([]interface{}); ok {
				for _, a := range alts {
					if am, ok := a.(map[string]interface{}); ok {
						if at, _ := am["type"].(string); at != "" && at != "null" {
							typeName = at
							break
						}
					}
				}
			}
		}
		if requiredSet[name] {
			parts = append(parts, fmt.Sprintf("%s: %s", name, typeName))
		} else {
			parts = append(parts, fmt.Sprintf("%s?: %s", name, typeName))
		}
	}
	return strings.Join(parts, ", ")
}

// toolChoiceDirective translates the OpenAI tool_choice field into a short
// natural instruction appended to the developer framing.
func toolChoiceDirective(toolChoice json.RawMessage) string {
	if len(toolChoice) == 0 {
		return ""
	}
	var mode string
	if json.Unmarshal(toolChoice, &mode) == nil {
		switch strings.ToLower(strings.TrimSpace(mode)) {
		case "required", "any":
			return "\n\nFor this request, at least one `json action` block from the list above MUST be included."
		case "none":
			return "\n\nFor this request, do not include any action block — answer directly in prose."
		}
		return ""
	}
	var obj struct {
		Type     string `json:"type"`
		Name     string `json:"name"`
		Function struct {
			Name string `json:"name"`
		} `json:"function"`
	}
	if json.Unmarshal(toolChoice, &obj) == nil {
		name := obj.Function.Name
		if name == "" {
			name = obj.Name
		}
		if name != "" {
			return fmt.Sprintf("\n\nFor this request, include a `json action` block using the operation %q.", name)
		}
	}
	return ""
}

// ── Tool name resolution ───────────────────────────────────────────────────

type toolResolver struct {
	canonical map[string]string
	schemas   map[string]map[string]interface{}
	order     []string
}

// normToolName lowercases and strips everything except letters/digits.
// "WebSearch" → "websearch", "web_search" → "websearch", "Web-Fetch" → "webfetch".
func normToolName(s string) string {
	var b strings.Builder
	for _, r := range strings.ToLower(s) {
		if unicode.IsLetter(r) || unicode.IsDigit(r) {
			b.WriteRune(r)
		}
	}
	return b.String()
}

func singularNorm(s string) string {
	if strings.HasSuffix(s, "ies") && len(s) > 3 {
		return s[:len(s)-3] + "y"
	}
	if strings.HasSuffix(s, "ses") && len(s) > 3 {
		return s[:len(s)-2]
	}
	if strings.HasSuffix(s, "s") && !strings.HasSuffix(s, "ss") && len(s) > 1 {
		return s[:len(s)-1]
	}
	return s
}

func newToolResolver(tools []json.RawMessage) *toolResolver {
	r := &toolResolver{canonical: map[string]string{}, schemas: map[string]map[string]interface{}{}}
	for _, d := range toolDefs(tools) {
		if _, dup := r.schemas[d.Name]; !dup {
			r.order = append(r.order, d.Name)
		}
		r.schemas[d.Name] = d.Parameters
		r.canonical[d.Name] = d.Name
		r.canonical[strings.ToLower(d.Name)] = d.Name
		r.canonical[normToolName(d.Name)] = d.Name
	}
	return r
}

func (r *toolResolver) resolveSimple(name string) (string, bool) {
	if c, ok := r.canonical[name]; ok {
		return c, true
	}
	if c, ok := r.canonical[strings.ToLower(name)]; ok {
		return c, true
	}
	if c, ok := r.canonical[normToolName(name)]; ok {
		return c, true
	}
	return "", false
}

func (r *toolResolver) resolve(name string) (string, bool) {
	name = strings.TrimSpace(name)
	if name == "" {
		return "", false
	}
	if c, ok := r.resolveSimple(name); ok {
		return c, true
	}
	// Strip namespace-like prefixes: "functions.read", "default_api:read",
	// "mcp__server__read", "tool/read".
	for _, sep := range []string{"__", ":", ".", "/"} {
		if idx := strings.LastIndex(name, sep); idx >= 0 && idx+len(sep) < len(name) {
			if c, ok := r.resolveSimple(name[idx+len(sep):]); ok {
				return c, true
			}
		}
	}
	return "", false
}

func (r *toolResolver) schemaOf(name string) map[string]interface{} {
	if r == nil {
		return nil
	}
	return r.schemas[name]
}

// ── Argument normalisation / schema adaptation ─────────────────────────────

type rawToolCall struct {
	Name      string
	Arguments map[string]interface{}
}

// parseJSONObjectLoose parses a JSON object string, tolerating code fences
// and GLM's occasional unescaped-quote corruption (salvage via repairJSONQuotes).
func parseJSONObjectLoose(s string) (map[string]interface{}, bool) {
	s = strings.TrimSpace(s)
	if s == "" {
		return nil, false
	}
	if strings.HasPrefix(s, "```") {
		if nl := strings.IndexByte(s, '\n'); nl > 0 {
			body := s[nl+1:]
			if end := strings.LastIndex(body, "```"); end >= 0 {
				body = body[:end]
			}
			s = strings.TrimSpace(body)
		}
	}
	var m map[string]interface{}
	if json.Unmarshal([]byte(s), &m) == nil && m != nil {
		return m, true
	}
	if repaired := repairJSONQuotes(s); repaired != s {
		m = nil
		if json.Unmarshal([]byte(repaired), &m) == nil && m != nil {
			return m, true
		}
	}
	return nil, false
}

// rawArgsToMap converts an "arguments"/"input"/"parameters" field into a map.
func rawArgsToMap(v interface{}) map[string]interface{} {
	switch x := v.(type) {
	case nil:
		return map[string]interface{}{}
	case map[string]interface{}:
		return x
	case string:
		trimmed := strings.TrimSpace(x)
		if trimmed == "" {
			return map[string]interface{}{}
		}
		if m, ok := parseJSONObjectLoose(trimmed); ok {
			return m
		}
		// Double-encoded JSON string (e.g. "\"{\\\"city\\\":\\\"Tokyo\\\"}\"")
		var inner string
		if json.Unmarshal([]byte(trimmed), &inner) == nil {
			if m, ok := parseJSONObjectLoose(inner); ok {
				return m
			}
		}
		return map[string]interface{}{}
	default:
		b, err := json.Marshal(x)
		if err == nil {
			var m map[string]interface{}
			if json.Unmarshal(b, &m) == nil && m != nil {
				return m
			}
		}
		return map[string]interface{}{}
	}
}

func pickStringFromMap(m map[string]interface{}) string {
	for _, key := range []string{"q", "query", "text", "value", "url", "name", "title", "prompt", "content", "id"} {
		for k, v := range m {
			if normToolName(k) != key {
				continue
			}
			switch x := v.(type) {
			case string:
				if x != "" {
					return x
				}
			case float64, bool:
				return fmt.Sprintf("%v", x)
			}
		}
	}
	return ""
}

func joinArgStrings(items []interface{}) string {
	var parts []string
	for _, it := range items {
		switch x := it.(type) {
		case string:
			if s := strings.TrimSpace(x); s != "" {
				parts = append(parts, s)
			}
		case map[string]interface{}:
			if s := pickStringFromMap(x); s != "" {
				parts = append(parts, s)
			}
		case nil:
		default:
			parts = append(parts, fmt.Sprintf("%v", x))
		}
	}
	return strings.Join(parts, " ")
}

func schemaType(schema map[string]interface{}) string {
	if schema == nil {
		return ""
	}
	if t, ok := schema["type"].(string); ok && t != "" {
		return t
	}
	if alts, ok := schema["anyOf"].([]interface{}); ok {
		for _, a := range alts {
			if am, ok := a.(map[string]interface{}); ok {
				if at, _ := am["type"].(string); at != "" && at != "null" {
					return at
				}
			}
		}
	}
	if alts, ok := schema["oneOf"].([]interface{}); ok {
		for _, a := range alts {
			if am, ok := a.(map[string]interface{}); ok {
				if at, _ := am["type"].(string); at != "" && at != "null" {
					return at
				}
			}
		}
	}
	return ""
}

// coerceValue adapts a single argument value to the schema's expected type.
func coerceValue(v interface{}, schema map[string]interface{}) interface{} {
	if schema == nil {
		return v
	}
	switch schemaType(schema) {
	case "string":
		switch x := v.(type) {
		case string:
			return x
		case []interface{}:
			return joinArgStrings(x)
		case map[string]interface{}:
			if s := pickStringFromMap(x); s != "" {
				return s
			}
			b, _ := json.Marshal(x)
			return string(b)
		case bool:
			if x {
				return "true"
			}
			return "false"
		case float64:
			return strconv.FormatFloat(x, 'f', -1, 64)
		default:
			return fmt.Sprintf("%v", x)
		}
	case "array":
		var arr []interface{}
		switch x := v.(type) {
		case []interface{}:
			arr = x
		case string:
			s := strings.TrimSpace(x)
			if strings.HasPrefix(s, "[") {
				if json.Unmarshal([]byte(s), &arr) != nil {
					arr = []interface{}{x}
				}
			} else if s != "" {
				arr = []interface{}{x}
			}
		case nil:
			arr = []interface{}{}
		default:
			arr = []interface{}{x}
		}
		if items, ok := schema["items"].(map[string]interface{}); ok {
			out := make([]interface{}, len(arr))
			for i, it := range arr {
				out[i] = coerceValue(it, items)
			}
			return out
		}
		return arr
	case "integer", "number":
		switch x := v.(type) {
		case float64:
			if schemaType(schema) == "integer" {
				return float64(int64(x))
			}
			return x
		case string:
			if f, err := strconv.ParseFloat(strings.TrimSpace(x), 64); err == nil {
				if schemaType(schema) == "integer" {
					return float64(int64(f))
				}
				return f
			}
		case bool:
			if x {
				return float64(1)
			}
			return float64(0)
		}
		return v
	case "boolean":
		switch x := v.(type) {
		case bool:
			return x
		case string:
			s := strings.ToLower(strings.TrimSpace(x))
			return s == "true" || s == "1" || s == "yes" || s == "on"
		case float64:
			return x != 0
		}
		return v
	case "object":
		switch x := v.(type) {
		case map[string]interface{}:
			if sub, ok := schema["properties"].(map[string]interface{}); ok && len(sub) > 0 {
				return adaptArgsToSchema(x, schema)
			}
			return x
		case string:
			if m, ok := parseJSONObjectLoose(x); ok {
				return adaptArgsToSchema(m, schema)
			}
			return map[string]interface{}{}
		}
		return v
	}
	return v
}

// adaptArgsToSchema maps model-produced argument keys onto the client tool's
// schema: normalized / singular-plural key matching (queries→query), type
// coercion (array-of-{q}→string), nested recursion, and trimming keys the
// schema doesn't declare (unless additionalProperties is explicitly true).
func adaptArgsToSchema(args map[string]interface{}, schema map[string]interface{}) map[string]interface{} {
	if args == nil {
		args = map[string]interface{}{}
	}
	if schema == nil {
		return args
	}
	props, _ := schema["properties"].(map[string]interface{})
	if len(props) == 0 {
		return args
	}

	work := make(map[string]interface{}, len(args))
	for k, v := range args {
		work[k] = v
	}

	propNames := make([]string, 0, len(props))
	for k := range props {
		propNames = append(propNames, k)
	}
	sort.Strings(propNames)

	// 1) key matching: exact → normalized → singular/plural
	for _, pk := range propNames {
		if _, ok := work[pk]; ok {
			continue
		}
		want := normToolName(pk)
		// deterministic source-key order
		akeys := make([]string, 0, len(work))
		for ak := range work {
			akeys = append(akeys, ak)
		}
		sort.Strings(akeys)
		for _, ak := range akeys {
			an := normToolName(ak)
			if an == want || singularNorm(an) == singularNorm(want) {
				work[pk] = work[ak]
				delete(work, ak)
				break
			}
		}
	}

	// 2) coerce declared properties, drop undeclared keys unless allowed
	allowExtra := false
	if ap, ok := schema["additionalProperties"].(bool); ok {
		allowExtra = ap
	}
	out := make(map[string]interface{}, len(props))
	for _, pk := range propNames {
		val, ok := work[pk]
		if !ok {
			continue
		}
		pm, _ := props[pk].(map[string]interface{})
		out[pk] = coerceValue(val, pm)
	}
	if allowExtra {
		for k, v := range work {
			if _, ok := props[k]; !ok {
				out[k] = v
			}
		}
	}
	return out
}

// ── Generic payload parsing ────────────────────────────────────────────────

type parsedToolCall struct {
	ID       string `json:"id"`
	Type     string `json:"type"`
	Function struct {
		Name      string `json:"name"`
		Arguments string `json:"arguments"`
	} `json:"function"`
}

func firstStringField(m map[string]interface{}, keys ...string) string {
	for _, k := range keys {
		if v, ok := m[k].(string); ok && strings.TrimSpace(v) != "" {
			return strings.TrimSpace(v)
		}
	}
	return ""
}

// parseCallPayloadEx turns a decoded JSON value into raw tool-call candidates.
// strict=true only accepts explicit call shapes (name + arguments-like key, a
// function wrapper, a tool_calls wrapper or a list) — used when stripping
// content so legitimate JSON answers survive. strict=false additionally
// accepts inline args ({"name":"read","path":"x"}) and single-key
// {"<tool>": {...}} shapes.
func parseCallPayloadEx(v interface{}, strict bool) []rawToolCall {
	switch x := v.(type) {
	case []interface{}:
		var out []rawToolCall
		for _, it := range x {
			out = append(out, parseCallPayloadEx(it, strict)...)
		}
		return out
	case map[string]interface{}:
		// wrapper: {"tool_calls":[...]} / {"calls":[...]} / {"toolCalls":[...]}
		for _, key := range []string{"tool_calls", "toolCalls", "calls"} {
			if inner, ok := x[key]; ok {
				if calls := parseCallPayloadEx(inner, strict); len(calls) > 0 {
					return calls
				}
			}
		}
		// wrapper: {"type":"function","function":{"name":..,"arguments":..}}
		if fn, ok := x["function"].(map[string]interface{}); ok {
			if name := firstStringField(fn, "name"); name != "" {
				var args interface{}
				for _, k := range []string{"arguments", "parameters", "args", "input"} {
					if av, ok := fn[k]; ok {
						args = av
						break
					}
				}
				return []rawToolCall{{Name: name, Arguments: rawArgsToMap(args)}}
			}
		} else if fname, ok := x["function"].(string); ok && fname != "" {
			// {"function":"read","arguments":{...}}
			var args interface{}
			for _, k := range []string{"arguments", "parameters", "args", "input"} {
				if av, ok := x[k]; ok {
					args = av
					break
				}
			}
			return []rawToolCall{{Name: fname, Arguments: rawArgsToMap(args)}}
		}
		name := firstStringField(x, "name", "tool", "tool_name", "toolName", "function_name", "action", "recipient")
		if name != "" && name != "function" {
			var args interface{}
			hasArgs := false
			for _, k := range []string{"arguments", "parameters", "args", "input", "params", "tool_input"} {
				if av, ok := x[k]; ok {
					args = av
					hasArgs = true
					break
				}
			}
			if !hasArgs {
				if strict {
					return nil // {"name":"John"} is just data, not a call
				}
				rest := map[string]interface{}{}
				for k, v := range x {
					switch k {
					case "name", "tool", "tool_name", "toolName", "function_name", "function", "action", "recipient",
						"type", "id", "call_id", "tool_call_id", "index":
					default:
						rest[k] = v
					}
				}
				if len(rest) > 0 {
					args = rest
				} else {
					args = map[string]interface{}{}
				}
			}
			return []rawToolCall{{Name: name, Arguments: rawArgsToMap(args)}}
		}
		// {"type":"tool_use","name":...} handled above via "name"
		// single-key {"<tool_name>": {...}} (non-strict only)
		if !strict && len(x) == 1 {
			for k, v := range x {
				switch m := v.(type) {
				case map[string]interface{}:
					return []rawToolCall{{Name: k, Arguments: m}}
				case string:
					return []rawToolCall{{Name: k, Arguments: map[string]interface{}{}}}
				}
			}
		}
	}
	return nil
}

// parsePayloadTextStrict parses a standalone JSON payload but only accepts
// explicit call shapes (name + arguments-like key, function wrapper,
// tool_calls wrapper, list) — used by resolver-less stripping.
func parsePayloadTextStrict(s string) []rawToolCall {
	s = strings.TrimSpace(s)
	if s == "" {
		return nil
	}
	if strings.HasPrefix(s, "```") {
		if nl := strings.IndexByte(s, '\n'); nl > 0 {
			body := s[nl+1:]
			if end := strings.LastIndex(body, "```"); end >= 0 {
				body = body[:end]
			}
			s = strings.TrimSpace(body)
		}
	}
	var v interface{}
	if json.Unmarshal([]byte(s), &v) != nil {
		return nil
	}
	return parseCallPayloadEx(v, true)
}

// parsePayloadText parses a standalone JSON payload (object, array, tool_calls
// wrapper, etc.) into raw calls. Fenced wrappers and GLM quote corruption are
// tolerated.
func parsePayloadText(s string) []rawToolCall {
	s = strings.TrimSpace(s)
	if s == "" {
		return nil
	}
	if strings.HasPrefix(s, "```") {
		if nl := strings.IndexByte(s, '\n'); nl > 0 {
			body := s[nl+1:]
			if end := strings.LastIndex(body, "```"); end >= 0 {
				body = body[:end]
			}
			s = strings.TrimSpace(body)
		}
	}
	var v interface{}
	if json.Unmarshal([]byte(s), &v) == nil {
		return parseCallPayloadEx(v, false)
	}
	if repaired := repairJSONQuotes(s); repaired != s {
		v = nil
		if json.Unmarshal([]byte(repaired), &v) == nil {
			return parseCallPayloadEx(v, false)
		}
	}
	// First JSON value embedded in surrounding text.
	dec := json.NewDecoder(strings.NewReader(s))
	if err := dec.Decode(&v); err == nil {
		return parseCallPayloadEx(v, false)
	}
	return nil
}

// ── Format-specific extractors ─────────────────────────────────────────────

var (
	glmBlockRe  = regexp.MustCompile(`(?s)<glm_block\b([^>]*)>(.*?)</glm_block\s*>`)
	glmAttrRe   = regexp.MustCompile(`(?i)([a-z_][a-z0-9_-]*)\s*=\s*"([^"]*)"`)
	xmlToolRe   = regexp.MustCompile(`(?s)<(?:antml:)?(?:tool_call|tool_use|function_call)(?:\s[^>]*)?>(.*?)</(?:antml:)?(?:tool_call|tool_use|function_call)\s*>`)
	xmlInvokeRe = regexp.MustCompile(`(?s)<(?:antml:)?invoke\s+name\s*=\s*["']([^"']+)["'][^>]*>(.*?)</(?:antml:)?invoke\s*>`)
	xmlFuncEqRe = regexp.MustCompile(`(?s)<function\s*=\s*["']?([A-Za-z0-9_.:\-]+)["']?\s*>(.*?)</function\s*>`)
	xmlParamRe  = regexp.MustCompile(`(?s)<(?:antml:)?parameter\s*(?:name\s*=\s*["']([^"']+)["']|=\s*["']?([A-Za-z0-9_.\-]+)["']?)[^>]*>(.*?)</(?:antml:)?parameter\s*>`)
)

// parseGLMBlockCalls extracts Z.AI's native MCP tool blocks:
//
//	<glm_block tool_call_name="WebSearch">{"data":{"metadata":{"arguments":"{\"queries\":[...]}"},"type":"mcp"}}</glm_block>
func parseGLMBlockCalls(text string) []rawToolCall {
	matches := glmBlockRe.FindAllStringSubmatch(text, -1)
	if len(matches) == 0 {
		return nil
	}
	var out []rawToolCall
	for _, m := range matches {
		attrs := map[string]string{}
		for _, am := range glmAttrRe.FindAllStringSubmatch(m[1], -1) {
			attrs[strings.ToLower(am[1])] = am[2]
		}
		name := ""
		for _, k := range []string{"tool_call_name", "tool_name", "toolname", "name", "tool", "call_name"} {
			if v := strings.TrimSpace(attrs[k]); v != "" {
				name = v
				break
			}
		}
		body := strings.TrimSpace(m[2])
		var args interface{}
		if body != "" {
			var parsed interface{}
			if json.Unmarshal([]byte(body), &parsed) == nil {
				if mm, ok := parsed.(map[string]interface{}); ok {
					// unwrap data.metadata.arguments
					if data, ok := mm["data"].(map[string]interface{}); ok {
						if md, ok := data["metadata"].(map[string]interface{}); ok {
							if name == "" {
								name = firstStringField(md, "name", "tool_name")
							}
							if a, ok := md["arguments"]; ok && a != nil {
								args = a
							}
						}
						if args == nil {
							for _, k := range []string{"arguments", "input", "args", "parameters"} {
								if a, ok := data[k]; ok && a != nil {
									args = a
									break
								}
							}
						}
					}
					if args == nil {
						for _, k := range []string{"arguments", "input", "args", "parameters"} {
							if a, ok := mm[k]; ok && a != nil {
								args = a
								break
							}
						}
					}
					if name == "" {
						name = firstStringField(mm, "name", "tool_name", "tool")
					}
					if args == nil {
						// Body is the arguments object itself.
						args = mm
					}
				} else {
					args = parsed
				}
			}
		} else {
			args = map[string]interface{}{}
		}
		if name == "" {
			continue
		}
		out = append(out, rawToolCall{Name: name, Arguments: rawArgsToMap(args)})
	}
	return out
}

func parseParamTags(body string) map[string]interface{} {
	args := map[string]interface{}{}
	for _, pm := range xmlParamRe.FindAllStringSubmatch(body, -1) {
		key := pm[1]
		if key == "" {
			key = pm[2]
		}
		if key == "" {
			continue
		}
		val := strings.TrimSpace(pm[3])
		var parsed interface{}
		if json.Unmarshal([]byte(val), &parsed) == nil {
			args[key] = parsed
		} else if unescaped := strings.TrimSpace(html.UnescapeString(val)); unescaped != val {
			if json.Unmarshal([]byte(unescaped), &parsed) == nil {
				args[key] = parsed
			} else {
				args[key] = unescaped
			}
		} else {
			args[key] = html.UnescapeString(val)
		}
	}
	return args
}

func parseInvokeBlocks(text string) []rawToolCall {
	var out []rawToolCall
	for _, m := range xmlInvokeRe.FindAllStringSubmatch(text, -1) {
		out = append(out, rawToolCall{Name: strings.TrimSpace(m[1]), Arguments: parseParamTags(m[2])})
	}
	return out
}

func parseFunctionEqBlocks(text string) []rawToolCall {
	var out []rawToolCall
	for _, m := range xmlFuncEqRe.FindAllStringSubmatch(text, -1) {
		name := strings.TrimSpace(m[1])
		body := strings.TrimSpace(m[2])
		args := map[string]interface{}{}
		if body != "" {
			if mm, ok := parseJSONObjectLoose(body); ok {
				args = mm
			} else if p := parseParamTags(body); len(p) > 0 {
				args = p
			} else if calls := parsePayloadText(body); len(calls) > 0 {
				for _, c := range calls {
					if strings.EqualFold(c.Name, name) || len(calls) == 1 {
						args = c.Arguments
						break
					}
				}
			}
		}
		out = append(out, rawToolCall{Name: name, Arguments: args})
	}
	return out
}

// parseXMLToolCalls handles XML-ish tool invocations some models emit
// (Qwen/Hermes/Claude-inspired training formats):
//
//	<tool_call>{"name":"read","arguments":{...}}</tool_call>
//	<invoke name="read"><parameter name="path">x</parameter></invoke>
//	<function=read>{"path":"x"}</function>
func parseXMLToolCalls(text string) []rawToolCall {
	var out []rawToolCall
	for _, m := range xmlToolRe.FindAllStringSubmatch(text, -1) {
		body := strings.TrimSpace(m[1])
		if body == "" {
			continue
		}
		if calls := parsePayloadText(body); len(calls) > 0 {
			out = append(out, calls...)
			continue
		}
		if calls := parseInvokeBlocks(body); len(calls) > 0 {
			out = append(out, calls...)
			continue
		}
		if calls := parseFunctionEqBlocks(body); len(calls) > 0 {
			out = append(out, calls...)
			continue
		}
		// <tool_call name="read"><parameter name="path">x</parameter></tool_call>
		if pm := regexp.MustCompile(`(?i)\b(?:name|tool_call_name|tool)\s*=\s*"([^"]+)"`).FindStringSubmatch(body); len(pm) > 1 {
			if p := parseParamTags(m[1]); len(p) > 0 {
				out = append(out, rawToolCall{Name: pm[1], Arguments: p})
			}
		}
	}
	out = append(out, parseInvokeBlocks(text)...)
	out = append(out, parseFunctionEqBlocks(text)...)
	return out
}

// parseMarkerToolCalls extracts legacy <<<TOOL_CALL>>>...<<<END_TOOL_CALL>>>
// blocks (kept for backward compatibility; no longer advertised).
func parseMarkerToolCalls(text string) []rawToolCall {
	var out []rawToolCall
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
		body := strings.TrimSpace(text[afterStart : afterStart+loc[0]])
		if calls := parsePayloadText(body); len(calls) > 0 {
			out = append(out, calls...)
		} else if parsed := parseToolCallRegion(body); parsed != nil {
			out = append(out, parseCallPayloadEx(parsed, false)...)
		}
		idx = afterStart + loc[1]
	}
	return out
}

type textLine struct {
	start, end, next int // end excludes newline; next = start of following line
	text             string
}

func splitLinesWithOffsets(s string) []textLine {
	var out []textLine
	for i := 0; i < len(s); {
		j := strings.IndexByte(s[i:], '\n')
		if j < 0 {
			out = append(out, textLine{i, len(s), len(s), s[i:]})
			break
		}
		end := i + j
		out = append(out, textLine{i, end, end + 1, s[i:end]})
		i = end + 1
	}
	return out
}

// parseFencedBlockCalls extracts JSON payloads from fenced blocks whose info
// string is json/tool/call/etc. (paired fences, line based).
func parseFencedBlockCalls(content string) []rawToolCall {
	lines := splitLinesWithOffsets(content)
	var out []rawToolCall
	inBlock := false
	blockAllowed := false
	bodyStart := 0
	for _, ln := range lines {
		info, ok := isFenceLine(ln.text)
		if !ok {
			continue
		}
		if !inBlock {
			inBlock = true
			blockAllowed = fenceInfoAllowed(info)
			bodyStart = ln.next
			continue
		}
		if blockAllowed {
			body := content[bodyStart:ln.start]
			out = append(out, parseAllCallFormats(body)...)
		}
		inBlock = false
		blockAllowed = false
	}
	if inBlock && blockAllowed && bodyStart <= len(content) {
		// Unclosed fence at EOF: still try to parse the body.
		out = append(out, parseAllCallFormats(content[bodyStart:])...)
	}
	return out
}

// scanBareJSONCalls finds JSON values embedded anywhere in text (one JSON
// object per line is the advertised format; arrays / fenced-free payloads
// also work) and returns their tool-call payloads.
func scanBareJSONCalls(text string) []rawToolCall {
	var out []rawToolCall
	for i := 0; i < len(text); i++ {
		c := text[i]
		if c != '{' && c != '[' {
			continue
		}
		dec := json.NewDecoder(strings.NewReader(text[i:]))
		var v interface{}
		if err := dec.Decode(&v); err != nil {
			continue
		}
		consumed := int(dec.InputOffset())
		if consumed <= 0 {
			continue
		}
		if calls := parseCallPayloadEx(v, false); len(calls) > 0 {
			out = append(out, calls...)
			i += consumed - 1
		}
	}
	return out
}

// scanBareJSONSpans returns byte spans of bare JSON values that finalize to
// valid client tool calls (used by stripToolContent).
func scanBareJSONSpans(text string, resolver *toolResolver) [][2]int {
	var spans [][2]int
	for i := 0; i < len(text); i++ {
		c := text[i]
		if c != '{' && c != '[' {
			continue
		}
		dec := json.NewDecoder(strings.NewReader(text[i:]))
		var v interface{}
		if err := dec.Decode(&v); err != nil {
			continue
		}
		consumed := int(dec.InputOffset())
		if consumed <= 0 {
			continue
		}
		var calls []parsedToolCall
		if resolver != nil {
			calls = finalizeRawCalls(parseCallPayloadEx(v, true), resolver)
		} else {
			calls = finalizeRawCalls(parseCallPayloadEx(v, true), nil)
		}
		if len(calls) > 0 {
			spans = append(spans, [2]int{i, i + consumed})
			i += consumed - 1
		}
	}
	return spans
}

// parseAllCallFormats tries every structured format on a text fragment.
func parseAllCallFormats(text string) []rawToolCall {
	if calls := parseGLMBlockCalls(text); len(calls) > 0 {
		return calls
	}
	if calls := parseMarkerToolCalls(text); len(calls) > 0 {
		return calls
	}
	if calls := parseXMLToolCalls(text); len(calls) > 0 {
		return calls
	}
	if calls := parsePayloadText(text); len(calls) > 0 {
		return calls
	}
	return scanBareJSONCalls(text)
}

var toolTagRegex = regexp.MustCompile(`(?s)<<TOOL>>\s*(\{.*?\})\s*<</TOOL>>`)

func parseTagToolCallsRaw(content string) []rawToolCall {
	var out []rawToolCall
	for _, m := range toolTagRegex.FindAllStringSubmatch(content, -1) {
		out = append(out, parsePayloadText(m[1])...)
	}
	return out
}

// parseNaturalLanguage extracts tool calls from model's natural language
// response (legacy fallback for simple echo-redirect / file patterns).
func parseNaturalLanguage(content string, tools []json.RawMessage) []parsedToolCall {
	toolNames := make(map[string]bool)
	for _, d := range toolDefs(tools) {
		toolNames[d.Name] = true
	}

	var calls []parsedToolCall
	callIdx := 0

	echoRegex := regexp.MustCompile(`echo\s+["']?(.*?)["']?\s*>\s*(\S+)`)
	for _, m := range echoRegex.FindAllStringSubmatch(content, -1) {
		if !toolNames["write_file"] && !toolNames["write"] {
			continue
		}
		fileContent := m[1]
		filePath := strings.Trim(m[2], "`\"'")
		toolName := "write_file"
		if !toolNames["write_file"] {
			toolName = "write"
		}
		callIdx++
		args, _ := json.Marshal(map[string]string{"path": filePath, "content": fileContent})
		call := parsedToolCall{ID: fmt.Sprintf("call_%d", callIdx), Type: "function"}
		call.Function.Name = toolName
		call.Function.Arguments = string(args)
		calls = append(calls, call)
	}

	codeBlockRegex := regexp.MustCompile("(?s)```(\\w+)?\\s*\n(.*?)\n```")
	codeBlocks := codeBlockRegex.FindAllStringSubmatch(content, -1)
	fileRefRegex := regexp.MustCompile(`(?:file|File)\s+(?:called|named)\s+["']?(.+?)["']?`)
	fileRefs := fileRefRegex.FindAllStringSubmatch(content, -1)

	if len(codeBlocks) > 0 && len(fileRefs) > 0 && (toolNames["write_file"] || toolNames["write"]) {
		toolName := "write_file"
		if !toolNames["write_file"] {
			toolName = "write"
		}
		filePath := strings.Trim(fileRefs[0][1], "' \".")
		fileContent := codeBlocks[0][2]
		callIdx++
		args, _ := json.Marshal(map[string]string{"path": filePath, "content": fileContent})
		call := parsedToolCall{ID: fmt.Sprintf("call_%d", callIdx), Type: "function"}
		call.Function.Name = toolName
		call.Function.Arguments = string(args)
		calls = append(calls, call)
	}
	return calls
}

// ── Finalisation ───────────────────────────────────────────────────────────

// finalizeRawCalls resolves names against the client's tools, adapts arguments
// to the tool schema and drops calls that name unknown functions. A nil
// resolver accepts any name (used when stripping raw markup).
func finalizeRawCalls(raws []rawToolCall, resolver *toolResolver) []parsedToolCall {
	var out []parsedToolCall
	for _, rc := range raws {
		name := strings.TrimSpace(rc.Name)
		if name == "" {
			continue
		}
		canonical := name
		var schema map[string]interface{}
		if resolver != nil {
			c, ok := resolver.resolve(name)
			if !ok {
				continue
			}
			canonical = c
			schema = resolver.schemaOf(c)
		}
		args := rc.Arguments
		if args == nil {
			args = map[string]interface{}{}
		}
		if resolver != nil {
			args = adaptArgsToSchema(args, schema)
		}
		if args == nil {
			args = map[string]interface{}{}
		}
		argBytes, err := json.Marshal(args)
		if err != nil {
			argBytes = []byte("{}")
		}
		call := parsedToolCall{Type: "function"}
		call.Function.Name = canonical
		call.Function.Arguments = string(argBytes)
		out = append(out, call)
	}
	return out
}

// dedupCalls removes duplicate calls (same name + arguments) and assigns
// unique OpenAI-style ids.
func dedupCalls(calls []parsedToolCall) []parsedToolCall {
	seen := make(map[string]bool)
	var result []parsedToolCall
	for _, c := range calls {
		key := c.Function.Name + ":" + c.Function.Arguments
		if seen[key] {
			continue
		}
		seen[key] = true
		c.Type = "function"
		if c.ID == "" || !strings.HasPrefix(c.ID, "call_") {
			c.ID = "call_" + generateID()[:12]
		}
		result = append(result, c)
	}
	return result
}

// parseToolCalls tries multiple strategies to extract tool calls from model
// response, in priority order:
//  0. native Z.AI <glm_block> blocks (WebSearch / WebFetch / MCP)
//  1. legacy <<<TOOL_CALL>>> blocks
//  2. XML tool tags (<tool_call>, <tool_use>, <function_call>, <invoke>, <function=...>)
//  3. fenced json/tool/call blocks
//  4. bare JSON objects / arrays ({"name":..,"arguments":..}, one per line or inline)
//  5. legacy <<TOOL>> tags
//  6. natural language patterns
func parseToolCalls(content string, tools []json.RawMessage) []parsedToolCall {
	resolver := newToolResolver(tools)

	strategies := []func(string) []rawToolCall{
		parseGLMBlockCalls,
		parseMarkerToolCalls,
		parseXMLToolCalls,
		parseFencedBlockCalls,
		scanBareJSONCalls,
		parseTagToolCallsRaw,
	}
	for _, fn := range strategies {
		if calls := dedupCalls(finalizeRawCalls(fn(content), resolver)); len(calls) > 0 {
			return calls
		}
	}
	if calls := dedupCalls(parseNaturalLanguage(content, tools)); len(calls) > 0 {
		return calls
	}
	return nil
}

// ── Stripping helpers ──────────────────────────────────────────────────────

func mergeSpans(spans [][2]int) [][2]int {
	if len(spans) == 0 {
		return spans
	}
	sort.Slice(spans, func(i, j int) bool {
		if spans[i][0] != spans[j][0] {
			return spans[i][0] < spans[j][0]
		}
		return spans[i][1] < spans[j][1]
	})
	out := [][2]int{spans[0]}
	for _, s := range spans[1:] {
		last := &out[len(out)-1]
		if s[0] <= last[1] {
			if s[1] > last[1] {
				last[1] = s[1]
			}
			continue
		}
		out = append(out, s)
	}
	return out
}

func removeSpans(s string, spans [][2]int) string {
	if len(spans) == 0 {
		return s
	}
	spans = mergeSpans(spans)
	var sb strings.Builder
	prev := 0
	for _, sp := range spans {
		if sp[0] > prev {
			sb.WriteString(s[prev:sp[0]])
		}
		if sp[1] > prev {
			prev = sp[1]
		}
	}
	if prev < len(s) {
		sb.WriteString(s[prev:])
	}
	return sb.String()
}

// xmlishBlockSpans finds spans of <glm_block>, XML tool tags, invoke blocks
// and legacy markers (valid or not — raw protocol markup must never leak).
func xmlishBlockSpans(text string) [][2]int {
	var spans [][2]int
	for _, loc := range glmBlockRe.FindAllStringIndex(text, -1) {
		spans = append(spans, [2]int{loc[0], loc[1]})
	}
	// unclosed <glm_block> — strip to end
	if loc := regexp.MustCompile(`<glm_block\b`).FindStringIndex(text); loc != nil {
		covered := false
		for _, sp := range spans {
			if loc[0] >= sp[0] && loc[0] < sp[1] {
				covered = true
				break
			}
		}
		if !covered {
			spans = append(spans, [2]int{loc[0], len(text)})
		}
	}
	for _, loc := range xmlToolRe.FindAllStringIndex(text, -1) {
		spans = append(spans, [2]int{loc[0], loc[1]})
	}
	for _, loc := range xmlInvokeRe.FindAllStringIndex(text, -1) {
		spans = append(spans, [2]int{loc[0], loc[1]})
	}
	for _, loc := range xmlFuncEqRe.FindAllStringIndex(text, -1) {
		spans = append(spans, [2]int{loc[0], loc[1]})
	}
	// legacy markers (complete blocks, or from an unclosed start marker to EOF)
	idx := 0
	for {
		start := strings.Index(text[idx:], agentToolCallStart)
		if start < 0 {
			break
		}
		abs := idx + start
		after := abs + len(agentToolCallStart)
		loc := agentToolCallEndRe.FindStringIndex(text[after:])
		if loc == nil {
			spans = append(spans, [2]int{abs, len(text)})
			break
		}
		spans = append(spans, [2]int{abs, after + loc[1]})
		idx = after + loc[1]
	}
	return spans
}

// stripRawToolMarkup removes explicit protocol markup (glm_block / XML tool
// tags / legacy markers) and nothing else.
func stripRawToolMarkup(content string) string {
	spans := xmlishBlockSpans(content)
	if len(spans) == 0 {
		return content
	}
	return strings.TrimSpace(removeSpans(content, spans))
}

// fencedCallSpans returns spans of fenced blocks that contain a real tool call.
func fencedCallSpans(content string, resolver *toolResolver) [][2]int {
	lines := splitLinesWithOffsets(content)
	var spans [][2]int
	inBlock := false
	blockAllowed := false
	blockStart := 0
	bodyStart := 0
	for _, ln := range lines {
		info, ok := isFenceLine(ln.text)
		if !ok {
			continue
		}
		if !inBlock {
			inBlock = true
			blockAllowed = fenceInfoAllowed(info)
			blockStart = ln.start
			bodyStart = ln.next
			continue
		}
		if blockAllowed {
			body := content[bodyStart:ln.start]
			if resolver != nil {
				if calls := finalizeRawCalls(parseAllCallFormats(body), resolver); len(calls) > 0 {
					spans = append(spans, [2]int{blockStart, ln.end})
				}
			} else if calls := finalizeRawCalls(parsePayloadTextStrict(body), nil); len(calls) > 0 {
				// No tool list: only strip fenced blocks with explicit call shape.
				spans = append(spans, [2]int{blockStart, ln.end})
			}
		}
		inBlock = false
		blockAllowed = false
	}
	return spans
}

// legacyTagSpans returns spans of <<TOOL>>...</TOOL>> blocks.
func legacyTagSpans(text string) [][2]int {
	var spans [][2]int
	for _, loc := range toolTagRegex.FindAllStringIndex(text, -1) {
		spans = append(spans, [2]int{loc[0], loc[1]})
	}
	return spans
}

// stripToolContent removes tool-call representations from content. When tools
// are given, only spans that parse into valid calls for those tools are
// removed (plus raw protocol markup); without tools, any call-shaped JSON is
// removed as well.
func stripToolContent(content string, tools ...[]json.RawMessage) string {
	var ts []json.RawMessage
	if len(tools) > 0 {
		ts = tools[0]
	}
	var resolver *toolResolver
	if len(tools) > 0 && len(ts) > 0 {
		resolver = newToolResolver(ts)
	}
	spans := xmlishBlockSpans(content)
	spans = append(spans, legacyTagSpans(content)...)
	spans = append(spans, fencedCallSpans(content, resolver)...)
	spans = append(spans, scanBareJSONSpans(content, resolver)...)
	cleaned := removeSpans(content, spans)
	cleaned = strings.TrimSpace(cleaned)
	// Collapse blank runs left behind by removed blocks (cosmetic).
	for strings.Contains(cleaned, "\n\n\n") {
		cleaned = strings.ReplaceAll(cleaned, "\n\n\n", "\n\n")
	}
	return cleaned
}

// ── Legacy helpers kept for compatibility ──────────────────────────────────

// stripAgentToolCallBlocks removes all legacy <<<TOOL_CALL>>> blocks from text
// and returns the residual content (trimmed).
func stripAgentToolCallBlocks(text string) string {
	return stripRawToolMarkup(text)
}

func validateAgainstSchema(value interface{}, schema map[string]interface{}) error {
	if t, ok := schema["type"].(string); ok && t != "" {
		if err := checkJSONType(value, t); err != nil {
			return err
		}
	}
	switch v := value.(type) {
	case map[string]interface{}:
		if req, ok := schema["required"].([]interface{}); ok {
			for _, r := range req {
				if key, ok := r.(string); ok {
					if _, exists := v[key]; !exists {
						return fmt.Errorf("missing required field %q", key)
					}
				}
			}
		}
		if props, ok := schema["properties"].(map[string]interface{}); ok {
			for k, val := range v {
				if propSchema, ok := props[k].(map[string]interface{}); ok {
					if err := validateAgainstSchema(val, propSchema); err != nil {
						return fmt.Errorf("field %q: %w", k, err)
					}
				}
			}
		}
	case []interface{}:
		if itemsSchema, ok := schema["items"].(map[string]interface{}); ok {
			for i, item := range v {
				if err := validateAgainstSchema(item, itemsSchema); err != nil {
					return fmt.Errorf("item[%d]: %w", i, err)
				}
			}
		}
	}
	return nil
}

func checkJSONType(value interface{}, t string) error {
	switch t {
	case "object":
		if _, ok := value.(map[string]interface{}); !ok {
			return fmt.Errorf("expected object")
		}
	case "array":
		if _, ok := value.([]interface{}); !ok {
			return fmt.Errorf("expected array")
		}
	case "string":
		if _, ok := value.(string); !ok {
			return fmt.Errorf("expected string")
		}
	case "number", "integer":
		if _, ok := value.(float64); !ok {
			return fmt.Errorf("expected number")
		}
	case "boolean":
		if _, ok := value.(bool); !ok {
			return fmt.Errorf("expected boolean")
		}
	}
	return nil
}

// ── Message conversion ─────────────────────────────────────────────────────

func developerMsg(content string) json.RawMessage {
	b, _ := json.Marshal(map[string]string{"role": "developer", "content": content})
	return b
}

// toolMessageText extracts text from an OpenAI tool message's content
// (string or array of typed text parts).
func toolMessageText(v interface{}) string {
	switch x := v.(type) {
	case string:
		return x
	case []interface{}:
		var parts []string
		for _, it := range x {
			if m, ok := it.(map[string]interface{}); ok {
				if t, _ := m["text"].(string); t != "" {
					parts = append(parts, t)
				}
			}
		}
		return strings.Join(parts, "\n")
	case nil:
		return ""
	default:
		b, _ := json.Marshal(x)
		return string(b)
	}
}

// convertToolMessages converts OpenAI tool-role traffic into the plain
// developer/user/assistant transcript Z.AI accepts, attaching the framing as
// a developer message. Z.AI ignores role=system, so every system/developer
// message is sent as role=developer.
func convertToolMessages(messages []json.RawMessage, tools []json.RawMessage) []json.RawMessage {
	return convertToolMessagesWithChoice(messages, tools, nil)
}

func convertToolMessagesWithChoice(messages []json.RawMessage, tools []json.RawMessage, toolChoice json.RawMessage) []json.RawMessage {
	framing := buildToolsSystemPrompt(tools) + toolChoiceDirective(toolChoice)

	// Place the framing right after the last existing system/developer message
	// (or at the very front when there is none).
	insertAt := 0
	for i, raw := range messages {
		var m map[string]interface{}
		if json.Unmarshal(raw, &m) == nil {
			switch role, _ := m["role"].(string); role {
			case "system", "developer":
				insertAt = i + 1
			}
		}
	}

	var result []json.RawMessage
	framingPlaced := false
	placeFraming := func() {
		if !framingPlaced {
			result = append(result, developerMsg(framing))
			framingPlaced = true
		}
	}
	callNames := map[string]string{} // tool_call_id → function name (for readable results)

	for i, raw := range messages {
		if i == insertAt {
			placeFraming()
		}
		var msg map[string]interface{}
		if err := json.Unmarshal(raw, &msg); err != nil {
			result = append(result, raw)
			continue
		}
		role, _ := msg["role"].(string)
		switch role {
		case "system", "developer":
			// Z.AI drops role=system silently but honors role=developer.
			msg["role"] = "developer"
			if b, err := json.Marshal(msg); err == nil {
				result = append(result, b)
			} else {
				result = append(result, raw)
			}

		case "tool":
			label, _ := msg["tool_call_id"].(string)
			if name := callNames[label]; name != "" {
				label = name
			}
			if label == "" {
				label, _ = msg["name"].(string)
			}
			if label == "" {
				label = "result"
			}
			newMsg := map[string]string{
				"role":    "user",
				"content": fmt.Sprintf("[Function result %s]: %s", label, toolMessageText(msg["content"])),
			}
			b, _ := json.Marshal(newMsg)
			result = append(result, b)

		case "assistant":
			if tc, ok := msg["tool_calls"].([]interface{}); ok && len(tc) > 0 {
				// Serialize prior calls as the same ```json action``` example
				// blocks the model is asked to produce, so multi-turn history
				// stays in one consistent format.
				var sb strings.Builder
				for _, call := range tc {
					c, ok := call.(map[string]interface{})
					if !ok {
						continue
					}
					fn, ok := c["function"].(map[string]interface{})
					if !ok {
						continue
					}
					name, _ := fn["name"].(string)
					if name == "" {
						continue
					}
					if cid, _ := c["id"].(string); cid != "" {
						callNames[cid] = name
					}
					argsObj := map[string]interface{}{}
					switch a := fn["arguments"].(type) {
					case string:
						if trimmed := strings.TrimSpace(a); trimmed != "" {
							if m, ok := parseJSONObjectLoose(trimmed); ok {
								argsObj = m
							} else {
								argsObj = map[string]interface{}{"input": a}
							}
						}
					case map[string]interface{}:
						argsObj = a
					}
					payload, _ := json.Marshal(map[string]interface{}{"tool": name, "parameters": argsObj})
					sb.WriteString("```json action\n" + string(payload) + "\n```\n")
				}
				origContent, _ := msg["content"].(string)
				combined := strings.TrimSpace(origContent + "\n\n" + sb.String())
				newMsg := map[string]string{"role": "assistant", "content": combined}
				b, _ := json.Marshal(newMsg)
				result = append(result, b)
			} else {
				result = append(result, raw)
			}

		case "user":
			// Keep the user's message clean — the framing lives in its own
			// developer message. CLI continuation nudges (empty or "(no content)")
			// get a short nudge so the model performs the next step.
			if s, ok := msg["content"].(string); ok {
				trimmed := strings.TrimSpace(s)
				if trimmed == "" || trimmed == "(no content)" {
					b, _ := json.Marshal(map[string]string{
						"role":    "user",
						"content": "Continue the current task: perform the next step now.",
					})
					result = append(result, b)
					continue
				}
			}
			result = append(result, raw)

		default:
			result = append(result, raw)
		}
	}
	placeFraming()
	return result
}

// buildSchemaMap indexes tool definitions by name → their JSON-Schema "parameters".
func buildSchemaMap(tools []json.RawMessage) map[string]map[string]interface{} {
	m := make(map[string]map[string]interface{})
	for _, d := range toolDefs(tools) {
		m[d.Name] = d.Parameters
	}
	return m
}
