package mcp

import (
	"encoding/json"
	"slices"
	"time"
)

const (
	// HeaderSessionID is the MCP Streamable HTTP session identifier header.
	HeaderSessionID = "Mcp-Session-Id"
	// HeaderProtocolVersion is the negotiated MCP protocol version header.
	HeaderProtocolVersion = "MCP-Protocol-Version"

	// JSON-RPC 2.0 & MCP error codes matching src/wgsextract_cli/server/mcp_server.py.
	CodeParseError     = -32700
	CodeInvalidRequest = -32600
	CodeMethodNotFound = -32601
	CodeInvalidParams  = -32602
	CodeInternalError  = -32603
	CodeServerBusy     = -32000

	// DefaultMaxConcurrentCalls bounds concurrent tools/call executions.
	DefaultMaxConcurrentCalls = 16
	// DefaultMaxSessions bounds active MCP HTTP sessions in memory.
	DefaultMaxSessions = 128
	// DefaultMaxBodyBytes matches MAX_BODY_BYTES (1 MiB) in http_request.py.
	DefaultMaxBodyBytes int64 = 1 << 20
	// DefaultInputTimeout matches INPUT_TIMEOUT_SECONDS (10s) in mcp_http.py.
	DefaultInputTimeout = 10 * time.Second
	// MaxWaitSeconds matches MAX_WAIT_SECONDS in job_api.py / mcp_server.py.
	MaxWaitSeconds = 600.0
)

// ProtocolVersions lists supported MCP protocol versions newest-first, matching mcp_server.py.
var ProtocolVersions = []string{
	"2025-11-25",
	"2025-06-18",
	"2025-03-26",
	"2024-11-05",
}

// Instructions matches INSTRUCTIONS in src/wgsextract_cli/server/mcp_server.py.
const Instructions = "WGS Extract analyses a person's whole-genome BAM/CRAM/VCF on this " +
	"computer. Paths must be absolute and inside the folders the user allowed " +
	"(see read_manifest errors). Query tools return the result manifest: " +
	"read `metrics` and `outputs` first. Job tools start a background job; " +
	"follow it with job_status (wait_seconds) and stop it with cancel_job."

// IsSupportedProtocolVersion reports whether v is in ProtocolVersions.
func IsSupportedProtocolVersion(v string) bool {
	return slices.Contains(ProtocolVersions, v)
}

// NegotiateProtocolVersion returns asked if supported, otherwise the newest supported version.
func NegotiateProtocolVersion(asked string) string {
	if IsSupportedProtocolVersion(asked) {
		return asked
	}
	return ProtocolVersions[0]
}

// RPCError is a JSON-RPC 2.0 error object.
type RPCError struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
	Data    any    `json:"data,omitempty"`
}

// RPCResponse is a JSON-RPC 2.0 response envelope.
type RPCResponse struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      json.RawMessage `json:"id"`
	Result  any             `json:"result,omitempty"`
	Error   *RPCError       `json:"error,omitempty"`
}

// RPCNotification is a JSON-RPC 2.0 server-to-client notification envelope (e.g. notifications/progress).
type RPCNotification struct {
	JSONRPC string `json:"jsonrpc"`
	Method  string `json:"method"`
	Params  any    `json:"params,omitempty"`
}

// ToolAnnotations matches MCP ToolAnnotations emitted by mcp_server.py.
type ToolAnnotations struct {
	ReadOnlyHint    bool `json:"readOnlyHint"`
	DestructiveHint bool `json:"destructiveHint"`
	OpenWorldHint   bool `json:"openWorldHint"`
}

// Tool matches an MCP tool definition in tools/list.
type Tool struct {
	Name        string          `json:"name"`
	Description string          `json:"description"`
	InputSchema map[string]any  `json:"inputSchema"`
	Annotations ToolAnnotations `json:"annotations"`
}

// TextContent is a text content block inside CallToolResult.
type TextContent struct {
	Type string `json:"type"`
	Text string `json:"text"`
}

// CallToolResult matches MCP CallToolResult emitted by McpTools.call() in mcp_server.py.
type CallToolResult struct {
	Content           []TextContent `json:"content"`
	StructuredContent any           `json:"structuredContent,omitempty"`
	IsError           bool          `json:"isError"`
}
