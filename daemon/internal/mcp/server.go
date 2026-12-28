package mcp

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"mime"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

const (
	defaultSessionTTL   = 24 * time.Hour
	defaultServerVer    = "0.0.0-dev"
	internalErrorString = "Internal server error."
	reportFileSuffix    = "_personal_report.json"
)

// Config configures the native Go MCP Streamable HTTP JSON-RPC 2.0 handler.
type Config struct {
	Manager            *jobs.Manager
	ManagerProvider    func() *jobs.Manager
	Preflight          jobs.PreflightEvaluator
	ContextProvider    func() jobs.PreflightContext
	OnlineOnlyCheck    func(ctx context.Context, path string) (bool, error)
	AllowJobs          bool
	AllowDestructive   bool
	Version            string
	MaxConcurrentCalls int
	MaxSessions        int
	SessionTTL         time.Duration
	MaxBodyBytes       int64
	InputTimeout       time.Duration
	Now                func() time.Time
}

type activeToolCall struct {
	cancel    context.CancelFunc
	mu        sync.Mutex
	jobID     string
	cancelled bool
}

func (c *activeToolCall) setJobID(jobID string, mgr *jobs.Manager) {
	c.mu.Lock()
	c.jobID = jobID
	late := c.cancelled
	c.mu.Unlock()
	if late && mgr != nil && jobID != "" {
		_, _ = mgr.Cancel(jobID, false)
	}
}

func (c *activeToolCall) cancelCall(mgr *jobs.Manager) {
	c.mu.Lock()
	c.cancelled = true
	jobID := c.jobID
	c.mu.Unlock()
	if c.cancel != nil {
		c.cancel()
	}
	if mgr != nil && jobID != "" {
		_, _ = mgr.Cancel(jobID, false)
	}
}

type session struct {
	id              string
	protocolVersion string
	initialized     bool
	createdAt       time.Time
	lastSeen        time.Time
	calls           map[string]*activeToolCall
}

// Handler implements the MCP Streamable HTTP JSON-RPC 2.0 endpoint backed by
// PreflightEvaluator and NativeJobManager.
type Handler struct {
	cfg Config
	now func() time.Time

	mu              sync.Mutex
	closing         bool
	sessions        map[string]*session
	activeCount     int
	onAfterSetJobID func(jobID string)
}

// NewHandler creates a new MCP JSON-RPC handler.
func NewHandler(cfg Config) *Handler {
	if cfg.MaxConcurrentCalls <= 0 {
		cfg.MaxConcurrentCalls = DefaultMaxConcurrentCalls
	}
	if cfg.MaxSessions <= 0 {
		cfg.MaxSessions = DefaultMaxSessions
	}
	if cfg.SessionTTL <= 0 {
		cfg.SessionTTL = defaultSessionTTL
	}
	if cfg.MaxBodyBytes <= 0 {
		cfg.MaxBodyBytes = DefaultMaxBodyBytes
	}
	if cfg.InputTimeout <= 0 {
		cfg.InputTimeout = DefaultInputTimeout
	}
	if cfg.OnlineOnlyCheck == nil {
		cfg.OnlineOnlyCheck = dataless.IsOnlineOnlyPath
	}
	if strings.TrimSpace(cfg.Version) == "" {
		cfg.Version = defaultServerVer
	}
	nowFn := cfg.Now
	if nowFn == nil {
		nowFn = time.Now
	}
	return &Handler{
		cfg:      cfg,
		now:      nowFn,
		sessions: make(map[string]*session),
	}
}

func (h *Handler) currentManager() *jobs.Manager {
	if h.cfg.ManagerProvider != nil {
		return h.cfg.ManagerProvider()
	}
	return h.cfg.Manager
}

// Close marks the handler closing and cancels all active MCP tool calls and sessions.
func (h *Handler) Close() {
	h.mu.Lock()
	h.closing = true
	var toCancel []*activeToolCall
	for _, sess := range h.sessions {
		for _, c := range sess.calls {
			toCancel = append(toCancel, c)
		}
	}
	h.sessions = make(map[string]*session)
	h.mu.Unlock()

	mgr := h.currentManager()
	for _, c := range toCancel {
		c.cancelCall(mgr)
	}
}

// HandleHTTP serves Streamable HTTP MCP requests (POST /mcp and DELETE /mcp).
// Callers are responsible for loopback, Host, Origin, singleton-header, and Bearer-token gating.
func (h *Handler) HandleHTTP(w http.ResponseWriter, r *http.Request) {
	switch r.Method {
	case http.MethodDelete:
		h.handleDelete(w, r)
	case http.MethodPost:
		h.handlePost(w, r)
	default:
		w.Header().Set("Allow", "POST, DELETE")
		writeHTTPJSON(w, http.StatusMethodNotAllowed, map[string]any{
			"error": map[string]any{
				"code":    "method_not_allowed",
				"message": "Method not allowed.",
			},
		})
	}
}

func (h *Handler) handleDelete(w http.ResponseWriter, r *http.Request) {
	sessionID := strings.TrimSpace(r.Header.Get(HeaderSessionID))
	if sessionID == "" {
		writeHTTPJSON(w, http.StatusBadRequest, map[string]any{
			"error": map[string]any{
				"code":    "bad_request",
				"message": "Missing Mcp-Session-Id header.",
			},
		})
		return
	}
	var toCancel []*activeToolCall
	h.mu.Lock()
	sess, ok := h.sessions[sessionID]
	if ok {
		for _, c := range sess.calls {
			toCancel = append(toCancel, c)
		}
		delete(h.sessions, sessionID)
	}
	h.mu.Unlock()

	if !ok {
		writeHTTPJSON(w, http.StatusNotFound, map[string]any{
			"error": map[string]any{
				"code":    "unknown_session",
				"message": "Unknown or expired MCP session.",
			},
		})
		return
	}
	mgr := h.currentManager()
	for _, c := range toCancel {
		c.cancelCall(mgr)
	}
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusNoContent)
}

func (h *Handler) handlePost(w http.ResponseWriter, r *http.Request) {
	mt, _, _ := strings.Cut(r.Header.Get("Content-Type"), ";")
	if strings.ToLower(strings.TrimSpace(mt)) != "application/json" {
		writeHTTPJSON(w, http.StatusUnsupportedMediaType, map[string]any{
			"error": map[string]any{
				"code":    "not_json",
				"message": "Send MCP JSON-RPC requests as application/json.",
			},
		})
		return
	}

	if protoHdr := strings.TrimSpace(r.Header.Get(HeaderProtocolVersion)); protoHdr != "" {
		if !IsSupportedProtocolVersion(protoHdr) {
			writeHTTPJSON(w, http.StatusBadRequest, map[string]any{
				"error": map[string]any{
					"code":    "unsupported_protocol_version",
					"message": fmt.Sprintf("Unsupported %s header %q.", HeaderProtocolVersion, protoHdr),
				},
			})
			return
		}
	}

	if r.ContentLength > h.cfg.MaxBodyBytes {
		writeHTTPJSON(w, http.StatusRequestEntityTooLarge, map[string]any{
			"error": map[string]any{
				"code":    "too_large",
				"message": "The request body is too large.",
			},
		})
		return
	}
	rc := http.NewResponseController(w)
	if h.cfg.InputTimeout > 0 {
		_ = rc.SetReadDeadline(time.Now().Add(h.cfg.InputTimeout))
	}
	raw, err := io.ReadAll(io.LimitReader(r.Body, h.cfg.MaxBodyBytes+1))
	if h.cfg.InputTimeout > 0 {
		_ = rc.SetReadDeadline(time.Time{})
	}
	if err != nil {
		var netErr net.Error
		if errors.As(err, &netErr) && netErr.Timeout() {
			w.Header().Set("Connection", "close")
			writeHTTPJSON(w, http.StatusRequestTimeout, map[string]any{
				"error": map[string]any{
					"code":    "timeout",
					"message": "Request body read timed out.",
				},
			})
			return
		}
		writeRPCError(w, http.StatusBadRequest, nil, CodeParseError, "Could not read request body.")
		return
	}
	if int64(len(raw)) > h.cfg.MaxBodyBytes {
		writeHTTPJSON(w, http.StatusRequestEntityTooLarge, map[string]any{
			"error": map[string]any{
				"code":    "too_large",
				"message": "The request body is too large.",
			},
		})
		return
	}

	msg, parseErr := parseJSONRPCMessage(raw)
	if parseErr != nil {
		writeRPCError(w, http.StatusBadRequest, parseErr.id, parseErr.code, parseErr.message)
		return
	}

	// Handle initialize without requiring an existing session.
	if msg.method == "initialize" {
		if msg.isNotification {
			writeRPCError(w, http.StatusBadRequest, nil, CodeInvalidRequest, "initialize requires a request id.")
			return
		}
		if msg.paramsErr != "" {
			writeRPCError(w, http.StatusOK, msg.idRaw, CodeInvalidParams, msg.paramsErr)
			return
		}
		asked := ""
		if v, ok := msg.params["protocolVersion"].(string); ok {
			asked = v
		}
		version := NegotiateProtocolVersion(asked)
		sid, err := h.createSession(version)
		if err != nil {
			writeRPCError(w, http.StatusOK, msg.idRaw, CodeServerBusy, err.Error())
			return
		}
		w.Header().Set(HeaderSessionID, sid)
		w.Header().Set(HeaderProtocolVersion, version)
		writeRPCResult(w, msg.idRaw, map[string]any{
			"protocolVersion": version,
			"capabilities": map[string]any{
				"tools": map[string]any{"listChanged": false},
			},
			"serverInfo": map[string]any{
				"name":    "wgsextract",
				"version": h.cfg.Version,
			},
			"instructions": Instructions,
		})
		return
	}

	// All non-initialize methods require a valid active Mcp-Session-Id.
	sessionID := strings.TrimSpace(r.Header.Get(HeaderSessionID))
	if sessionID == "" {
		writeHTTPJSON(w, http.StatusBadRequest, map[string]any{
			"error": map[string]any{
				"code":    "bad_request",
				"message": "Missing Mcp-Session-Id header.",
			},
		})
		return
	}
	sessVersion, ok := h.touchSession(sessionID)
	if !ok {
		writeHTTPJSON(w, http.StatusNotFound, map[string]any{
			"error": map[string]any{
				"code":    "unknown_session",
				"message": "Unknown or expired MCP session.",
			},
		})
		return
	}
	w.Header().Set(HeaderSessionID, sessionID)
	w.Header().Set(HeaderProtocolVersion, sessVersion)

	if msg.isNotification {
		h.handleNotification(sessionID, msg.method, msg.params)
		w.Header().Set("Cache-Control", "no-store")
		w.WriteHeader(http.StatusAccepted)
		return
	}

	if msg.paramsErr != "" {
		writeRPCError(w, http.StatusOK, msg.idRaw, CodeInvalidParams, msg.paramsErr)
		return
	}

	switch msg.method {
	case "ping":
		writeRPCResult(w, msg.idRaw, map[string]any{})
	case "tools/list":
		tools, err := h.listTools(r.Context())
		if err != nil {
			var reqErr *jobs.RequestError
			if errors.As(err, &reqErr) && reqErr != nil && (reqErr.Status == http.StatusTooManyRequests || reqErr.Code == "busy") {
				writeRPCError(w, http.StatusOK, msg.idRaw, CodeServerBusy, reqErr.Message)
				return
			}
			writeRPCError(w, http.StatusOK, msg.idRaw, CodeInternalError, internalErrorString)
			return
		}
		writeRPCResult(w, msg.idRaw, map[string]any{"tools": tools})
	case "tools/call":
		h.handleToolsCall(w, r, sessionID, msg)
	default:
		writeRPCError(w, http.StatusOK, msg.idRaw, CodeMethodNotFound, fmt.Sprintf("Unknown method %q.", msg.method))
	}
}

type parsedRPCMessage struct {
	method         string
	idRaw          json.RawMessage
	idKey          string
	isNotification bool
	params         map[string]any
	paramsErr      string
}

type rpcParseFailure struct {
	id      json.RawMessage
	code    int
	message string
}

func parseJSONRPCMessage(raw []byte) (*parsedRPCMessage, *rpcParseFailure) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return nil, &rpcParseFailure{code: CodeParseError, message: "Parse error: empty body."}
	}
	dec := json.NewDecoder(bytes.NewReader(trimmed))
	dec.UseNumber()
	var env map[string]json.RawMessage
	if err := dec.Decode(&env); err != nil {
		return nil, &rpcParseFailure{code: CodeParseError, message: fmt.Sprintf("Parse error: %v", err)}
	}
	var extra any
	if err := dec.Decode(&extra); err != io.EOF {
		return nil, &rpcParseFailure{code: CodeParseError, message: "Parse error: unexpected trailing content."}
	}
	if env == nil {
		return nil, &rpcParseFailure{code: CodeInvalidRequest, message: "Invalid request."}
	}

	var jsonrpcVer string
	if rawVer, ok := env["jsonrpc"]; !ok || json.Unmarshal(rawVer, &jsonrpcVer) != nil || jsonrpcVer != "2.0" {
		return nil, &rpcParseFailure{code: CodeInvalidRequest, message: "Invalid request: jsonrpc must be '2.0'."}
	}

	var method string
	if rawMethod, ok := env["method"]; !ok || json.Unmarshal(rawMethod, &method) != nil || method == "" {
		return nil, &rpcParseFailure{code: CodeInvalidRequest, message: "Invalid request: method must be a non-empty string."}
	}

	out := &parsedRPCMessage{
		method: method,
		params: map[string]any{},
	}

	rawID, hasID := env["id"]
	if !hasID {
		out.isNotification = true
	} else {
		idKey, valid := parseRequestIDKey(rawID)
		if !valid {
			return nil, &rpcParseFailure{code: CodeInvalidRequest, message: "Invalid request ID."}
		}
		out.idRaw = rawID
		out.idKey = idKey
	}

	if rawParams, ok := env["params"]; ok && !bytes.Equal(bytes.TrimSpace(rawParams), []byte("null")) {
		pdec := json.NewDecoder(bytes.NewReader(rawParams))
		pdec.UseNumber()
		var p map[string]any
		if err := pdec.Decode(&p); err != nil || p == nil {
			out.paramsErr = "params must be an object."
		} else {
			if meta, hasMeta := p["_meta"]; hasMeta && meta != nil {
				if _, ok := meta.(map[string]any); !ok {
					out.paramsErr = "params must be an object."
				}
			}
			out.params = p
		}
	}
	return out, nil
}

func parseRequestIDKey(raw json.RawMessage) (string, bool) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return "", false
	}
	if trimmed[0] == '"' {
		var s string
		if err := json.Unmarshal(trimmed, &s); err != nil {
			return "", false
		}
		return "s:" + s, true
	}
	// Reject booleans, arrays, objects, and non-integer numbers.
	if trimmed[0] == 't' || trimmed[0] == 'f' || trimmed[0] == '{' || trimmed[0] == '[' {
		return "", false
	}
	var num int64
	if err := json.Unmarshal(trimmed, &num); err != nil {
		return "", false
	}
	return "i:" + strconv.FormatInt(num, 10), true
}

func (h *Handler) createSession(protocolVersion string) (string, error) {
	b := make([]byte, 16)
	if _, err := rand.Read(b); err != nil {
		return "", errors.New("could not generate session id")
	}
	sid := hex.EncodeToString(b)
	now := h.now()

	h.mu.Lock()
	defer h.mu.Unlock()
	if h.closing {
		return "", errors.New("Server is shutting down.")
	}
	// Evict expired sessions first.
	for id, s := range h.sessions {
		if now.Sub(s.lastSeen) > h.cfg.SessionTTL && len(s.calls) == 0 {
			delete(h.sessions, id)
		}
	}
	if len(h.sessions) >= h.cfg.MaxSessions {
		var oldestID string
		var oldestTime time.Time
		for id, s := range h.sessions {
			if len(s.calls) > 0 {
				continue
			}
			if oldestID == "" || s.lastSeen.Before(oldestTime) {
				oldestID = id
				oldestTime = s.lastSeen
			}
		}
		if oldestID != "" {
			delete(h.sessions, oldestID)
		} else {
			return "", errors.New("Too many active MCP sessions.")
		}
	}
	h.sessions[sid] = &session{
		id:              sid,
		protocolVersion: protocolVersion,
		createdAt:       now,
		lastSeen:        now,
		calls:           make(map[string]*activeToolCall),
	}
	return sid, nil
}

func (h *Handler) touchSession(sessionID string) (string, bool) {
	now := h.now()
	h.mu.Lock()
	defer h.mu.Unlock()
	sess, ok := h.sessions[sessionID]
	if !ok {
		return "", false
	}
	if now.Sub(sess.lastSeen) > h.cfg.SessionTTL && len(sess.calls) == 0 {
		delete(h.sessions, sessionID)
		return "", false
	}
	if now.After(sess.lastSeen) {
		sess.lastSeen = now
	}
	return sess.protocolVersion, true
}

func (h *Handler) handleNotification(sessionID, method string, params map[string]any) {
	switch method {
	case "notifications/initialized":
		h.mu.Lock()
		if sess, ok := h.sessions[sessionID]; ok {
			sess.initialized = true
		}
		h.mu.Unlock()
	case "notifications/cancelled":
		rawReqID, ok := params["requestId"]
		if !ok || rawReqID == nil {
			return
		}
		var idKey string
		switch v := rawReqID.(type) {
		case string:
			idKey = "s:" + v
		case json.Number:
			if n, err := v.Int64(); err == nil {
				idKey = "i:" + strconv.FormatInt(n, 10)
			}
		case float64:
			if v == math.Trunc(v) {
				idKey = "i:" + strconv.FormatInt(int64(v), 10)
			}
		default:
			return
		}
		if idKey == "" {
			return
		}
		h.mu.Lock()
		var target *activeToolCall
		if sess, ok := h.sessions[sessionID]; ok {
			target = sess.calls[idKey]
		}
		h.mu.Unlock()
		if target != nil {
			target.cancelCall(h.currentManager())
		}
	}
}

func (h *Handler) preflightContext() jobs.PreflightContext {
	if h.cfg.ContextProvider != nil {
		pctx := h.cfg.ContextProvider()
		pctx.AllowDestructive = pctx.AllowDestructive || h.cfg.AllowDestructive
		pctx.Local = true
		return pctx
	}
	if mgr := h.currentManager(); mgr != nil {
		pctx := mgr.PreflightContext(h.cfg.AllowDestructive, false)
		pctx.Local = true
		return pctx
	}
	return jobs.PreflightContext{
		Allowed:          []string{},
		AllowDestructive: h.cfg.AllowDestructive,
		Local:            true,
	}
}

func (h *Handler) isOpOffered(op jobs.OperationSpec) bool {
	if jobs.IsGuardedRemovalOrReceiptOp(op.Op) {
		return false
	}
	if op.Deletes && !h.cfg.AllowDestructive {
		return false
	}
	return op.Kind == jobs.KindQuery || h.cfg.AllowJobs
}

func (h *Handler) listTools(ctx context.Context) ([]Tool, error) {
	readOnly := !h.cfg.AllowJobs
	tools := make([]Tool, 0, 16)
	pctx := h.preflightContext()

	if h.cfg.Preflight != nil {
		ops, err := h.cfg.Preflight.ListOperations(ctx, pctx)
		if err != nil {
			return nil, err
		}
		for _, op := range ops {
			if !h.isOpOffered(op) {
				continue
			}
			toolName := op.ToolName
			if toolName == "" {
				toolName = strings.NewReplacer("/", "_", "-", "_").Replace(op.Op)
			}
			desc := op.Description
			if desc == "" {
				desc = op.Summary
			}
			schema := op.InputSchema
			if readOnly && op.ReadOnlySchema != nil {
				schema = op.ReadOnlySchema
			}
			if schema == nil {
				schema = map[string]any{"type": "object", "properties": map[string]any{}, "additionalProperties": false}
			}
			tools = append(tools, Tool{
				Name:        toolName,
				Description: desc,
				InputSchema: schema,
				Annotations: ToolAnnotations{
					ReadOnlyHint:    readOnly,
					DestructiveHint: op.Destructive && h.cfg.AllowDestructive,
					OpenWorldHint:   false,
				},
			})
		}

		if lookupEval, ok := h.cfg.Preflight.(jobs.LookupEvaluator); ok {
			lookups, lerr := lookupEval.ListLookups(ctx, pctx)
			if lerr != nil {
				var reqErr *jobs.RequestError
				if errors.As(lerr, &reqErr) && reqErr != nil && (reqErr.Status == http.StatusTooManyRequests || reqErr.Code == "busy") {
					return nil, reqErr
				}
			} else {
				for _, q := range lookups {
					schema := q.InputSchema
					if schema == nil {
						schema = map[string]any{"type": "object", "properties": map[string]any{}}
					}
					tools = append(tools, Tool{
						Name:        q.Name,
						Description: q.Summary,
						InputSchema: schema,
						Annotations: ToolAnnotations{
							ReadOnlyHint:    true,
							DestructiveHint: false,
							OpenWorldHint:   false,
						},
					})
				}
			}
		}
	}

	tools = append(tools,
		Tool{
			Name:        "list_jobs",
			Description: "List this server's jobs: id, op, status and times.",
			InputSchema: objectSchema(map[string]any{
				"status": map[string]any{"type": "string"},
			}),
			Annotations: ToolAnnotations{ReadOnlyHint: true},
		},
		Tool{
			Name:        "job_status",
			Description: "A job's status, progress and, once finished, its result.",
			InputSchema: objectSchema(map[string]any{
				"job_id": map[string]any{"type": "string", "description": "The job's id."},
				"wait_seconds": map[string]any{
					"type":        "number",
					"minimum":     0,
					"maximum":     MaxWaitSeconds,
					"description": "Wait up to this long for it to finish.",
				},
			}, "job_id"),
			Annotations: ToolAnnotations{ReadOnlyHint: true},
		},
	)
	if h.cfg.AllowJobs {
		tools = append(tools, Tool{
			Name:        "cancel_job",
			Description: "Cancel a queued or running job.",
			InputSchema: objectSchema(map[string]any{
				"job_id": map[string]any{"type": "string", "description": "The job's id."},
			}, "job_id"),
			Annotations: ToolAnnotations{ReadOnlyHint: false},
		})
	}
	return tools, nil
}

func objectSchema(properties map[string]any, required ...string) map[string]any {
	req := required
	if req == nil {
		req = []string{}
	}
	return map[string]any{
		"type":                 "object",
		"properties":           properties,
		"required":             req,
		"additionalProperties": false,
	}
}

type invalidParamsErr struct {
	message string
}

func (e *invalidParamsErr) Error() string { return e.message }

func (h *Handler) handleToolsCall(w http.ResponseWriter, r *http.Request, sessionID string, msg *parsedRPCMessage) {
	name, ok := msg.params["name"].(string)
	if !ok || strings.TrimSpace(name) == "" {
		writeRPCError(w, http.StatusOK, msg.idRaw, CodeInvalidParams, "Tool name must be a non-empty string.")
		return
	}
	args := map[string]any{}
	if rawArgs, exists := msg.params["arguments"]; exists && rawArgs != nil {
		obj, ok := rawArgs.(map[string]any)
		if !ok {
			writeRPCError(w, http.StatusOK, msg.idRaw, CodeInvalidParams, "arguments must be an object.")
			return
		}
		args = obj
	}

	callCtx, cancel := context.WithCancel(r.Context())
	call := &activeToolCall{cancel: cancel}

	h.mu.Lock()
	if h.closing {
		h.mu.Unlock()
		cancel()
		writeRPCError(w, http.StatusOK, msg.idRaw, CodeServerBusy, "Server is shutting down.")
		return
	}
	sess, ok := h.sessions[sessionID]
	if !ok {
		h.mu.Unlock()
		cancel()
		writeHTTPJSON(w, http.StatusNotFound, map[string]any{
			"error": map[string]any{
				"code":    "unknown_session",
				"message": "Unknown or expired MCP session.",
			},
		})
		return
	}
	if _, dup := sess.calls[msg.idKey]; dup {
		h.mu.Unlock()
		cancel()
		writeRPCError(w, http.StatusOK, msg.idRaw, CodeInvalidRequest, "Request ID already in use.")
		return
	}
	if h.activeCount >= h.cfg.MaxConcurrentCalls {
		h.mu.Unlock()
		cancel()
		writeRPCError(w, http.StatusOK, msg.idRaw, CodeServerBusy, "Too many active tool calls.")
		return
	}
	sess.calls[msg.idKey] = call
	h.activeCount++
	h.mu.Unlock()

	// Cancel any submitted job if the HTTP client disconnects before completion.
	stopWatch := context.AfterFunc(r.Context(), func() {
		call.cancelCall(h.currentManager())
	})
	defer func() {
		stopWatch()
		cancel()
		h.mu.Lock()
		if s, exists := h.sessions[sessionID]; exists {
			delete(s.calls, msg.idKey)
		}
		h.activeCount--
		h.mu.Unlock()
	}()

	var (
		progressToken any
		sseStarted    bool
		sseMu         sync.Mutex
	)
	if meta, ok := msg.params["_meta"].(map[string]any); ok && meta != nil {
		if tok, ok := parseProgressToken(meta["progressToken"]); ok {
			progressToken = tok
		}
	}
	var onProgress func(seq int64, message string)
	if progressToken != nil && acceptsEventStream(r.Header.Get("Accept")) {
		flusher, _ := w.(http.Flusher)
		onProgress = func(seq int64, message string) {
			sseMu.Lock()
			defer sseMu.Unlock()
			if !sseStarted {
				sseStarted = true
				w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
				w.Header().Set("Cache-Control", "no-store")
				w.Header().Set("X-Accel-Buffering", "no")
				w.WriteHeader(http.StatusOK)
			}
			frame, merr := json.Marshal(RPCNotification{
				JSONRPC: "2.0",
				Method:  "notifications/progress",
				Params: map[string]any{
					"progressToken": progressToken,
					"progress":      seq,
					"message":       message,
				},
			})
			if merr == nil {
				_, _ = fmt.Fprintf(w, "event: message\ndata: %s\n\n", frame)
				if flusher != nil {
					flusher.Flush()
				}
			}
		}
	}

	res, err := h.dispatchTool(callCtx, name, args, func(jobID string) {
		call.setJobID(jobID, h.currentManager())
		if h.onAfterSetJobID != nil {
			h.onAfterSetJobID(jobID)
		}
	}, onProgress)

	sseMu.Lock()
	streaming := sseStarted
	sseMu.Unlock()
	if streaming {
		var env RPCResponse
		if err != nil {
			code := CodeInternalError
			message := internalErrorString
			var ipErr *invalidParamsErr
			var busyErr *serverBusyErr
			if errors.As(err, &ipErr) {
				code = CodeInvalidParams
				message = ipErr.message
			} else if errors.As(err, &busyErr) {
				code = CodeServerBusy
				message = busyErr.message
			}
			env = RPCResponse{
				JSONRPC: "2.0",
				ID:      msg.idRaw,
				Error:   &RPCError{Code: code, Message: message},
			}
		} else {
			env = RPCResponse{
				JSONRPC: "2.0",
				ID:      msg.idRaw,
				Result:  res,
			}
		}
		if frame, merr := json.Marshal(env); merr == nil {
			_, _ = fmt.Fprintf(w, "event: message\ndata: %s\n\n", frame)
			if flusher, ok := w.(http.Flusher); ok {
				flusher.Flush()
			}
		}
		return
	}

	if err != nil {
		var ipErr *invalidParamsErr
		if errors.As(err, &ipErr) {
			writeRPCError(w, http.StatusOK, msg.idRaw, CodeInvalidParams, ipErr.message)
			return
		}
		var busyErr *serverBusyErr
		if errors.As(err, &busyErr) {
			writeRPCError(w, http.StatusOK, msg.idRaw, CodeServerBusy, busyErr.message)
			return
		}
		writeRPCError(w, http.StatusOK, msg.idRaw, CodeInternalError, internalErrorString)
		return
	}
	writeRPCResult(w, msg.idRaw, res)
}

type serverBusyErr struct {
	message string
}

func (e *serverBusyErr) Error() string { return e.message }

func parseProgressToken(raw any) (any, bool) {
	switch v := raw.(type) {
	case string:
		if v == "" {
			return nil, false
		}
		return v, true
	case json.Number:
		if n, err := v.Int64(); err == nil {
			return n, true
		}
		return nil, false
	case float64:
		if v == math.Trunc(v) && !math.IsNaN(v) && !math.IsInf(v, 0) {
			return int64(v), true
		}
		return nil, false
	case int:
		return int64(v), true
	case int64:
		return v, true
	default:
		return nil, false
	}
}

func acceptsEventStream(accept string) bool {
	trimmed := strings.TrimSpace(accept)
	if trimmed == "" {
		return true
	}
	best, quality := -1, 0.0
	for _, item := range strings.Split(trimmed, ",") {
		media, params, err := mime.ParseMediaType(strings.TrimSpace(item))
		if err != nil {
			continue
		}
		specificity := -1
		switch media {
		case "*/*":
			specificity = 0
		case "text/*":
			specificity = 1
		case "text/event-stream":
			specificity = 2
		}
		if specificity < 0 {
			continue
		}
		q := 1.0
		if raw, ok := params["q"]; ok {
			q, err = strconv.ParseFloat(raw, 64)
			if err != nil || math.IsNaN(q) || q < 0 || q > 1 {
				q = 0
			}
		}
		if specificity > best || (specificity == best && q > quality) {
			best, quality = specificity, q
		}
	}
	return quality > 0
}

func (h *Handler) dispatchTool(
	ctx context.Context,
	name string,
	args map[string]any,
	onStarted func(jobID string),
	onProgress func(seq int64, message string),
) (*CallToolResult, error) {
	payload, failed, err := h.runTool(ctx, name, args, onStarted, onProgress)
	if err != nil {
		var ipErr *invalidParamsErr
		if errors.As(err, &ipErr) {
			return nil, ipErr
		}
		var reqErr *jobs.RequestError
		if errors.As(err, &reqErr) && reqErr != nil {
			if reqErr.Status == http.StatusTooManyRequests || reqErr.Code == "busy" {
				return nil, &serverBusyErr{message: reqErr.Message}
			}
			payload = reqErr.ToPayload()
			failed = true
		} else {
			payload = map[string]any{
				"error": map[string]any{
					"code":    "internal",
					"message": internalErrorString,
				},
			}
			failed = true
		}
	}
	encoded, merr := json.Marshal(payload)
	if merr != nil {
		payload = map[string]any{
			"error": map[string]any{
				"code":    "internal",
				"message": internalErrorString,
			},
		}
		encoded, _ = json.Marshal(payload)
		failed = true
	}
	return &CallToolResult{
		Content:           []TextContent{{Type: "text", Text: string(encoded)}},
		StructuredContent: payload,
		IsError:           failed,
	}, nil
}

func (h *Handler) runTool(
	ctx context.Context,
	name string,
	args map[string]any,
	onStarted func(jobID string),
	onProgress func(seq int64, message string),
) (any, bool, error) {
	mgr := h.currentManager()
	switch name {
	case "list_jobs":
		if mgr == nil {
			return nil, true, &jobs.RequestError{Status: http.StatusServiceUnavailable, Code: "unavailable", Message: "Job manager is unavailable."}
		}
		var status string
		if rawStatus, ok := args["status"]; ok && rawStatus != nil {
			s, ok := rawStatus.(string)
			if !ok {
				return nil, true, &jobs.RequestError{Status: http.StatusBadRequest, Code: "usage", Message: "status must be a string."}
			}
			status = s
		}
		summaries := mgr.Summaries(status)
		items := make([]map[string]any, 0, len(summaries))
		for _, s := range summaries {
			items = append(items, map[string]any{
				"id":      s.ID,
				"op":      s.Op,
				"status":  s.Status,
				"created": s.Created,
			})
		}
		return map[string]any{"jobs": items}, false, nil

	case "job_status":
		if mgr == nil {
			return nil, true, &jobs.RequestError{Status: http.StatusServiceUnavailable, Code: "unavailable", Message: "Job manager is unavailable."}
		}
		jobID, _ := args["job_id"].(string)
		if strings.TrimSpace(jobID) == "" {
			return nil, true, &jobs.RequestError{Status: http.StatusNotFound, Code: "unknown_job", Message: fmt.Sprintf("No job %v.", args["job_id"])}
		}
		var waitSec float64
		if rawWait, exists := args["wait_seconds"]; exists && rawWait != nil {
			v, ok := parseNumberArg(rawWait)
			if !ok || math.IsNaN(v) || math.IsInf(v, 0) || v < 0 || v > MaxWaitSeconds {
				return nil, true, &jobs.RequestError{
					Status:  http.StatusBadRequest,
					Code:    "usage",
					Message: fmt.Sprintf("wait_seconds must be 0 to %g.", MaxWaitSeconds),
				}
			}
			waitSec = v
		}
		var (
			snap *jobs.JobSnapshot
			err  error
		)
		if waitSec > 0 {
			snap, err = mgr.Wait(ctx, jobID, time.Duration(waitSec*float64(time.Second)))
		} else {
			snap, err = mgr.Get(jobID)
		}
		if err != nil {
			return nil, true, err
		}
		return snap.View(jobs.ViewOptions{}), false, nil

	case "cancel_job":
		if !h.cfg.AllowJobs {
			return nil, true, &invalidParamsErr{message: fmt.Sprintf("Unknown tool %q.", name)}
		}
		if mgr == nil {
			return nil, true, &jobs.RequestError{Status: http.StatusServiceUnavailable, Code: "unavailable", Message: "Job manager is unavailable."}
		}
		jobID, _ := args["job_id"].(string)
		snap, err := mgr.Cancel(jobID, true)
		if err != nil {
			return nil, true, err
		}
		return snap.View(jobs.ViewOptions{}), false, nil
	}

	pctx := h.preflightContext()

	// Check registered read-only lookups first (read_manifest, query_variants, report_section).
	if lookupEval, ok := h.cfg.Preflight.(jobs.LookupEvaluator); ok {
		lookups, lerr := lookupEval.ListLookups(ctx, pctx)
		if lerr != nil {
			var reqErr *jobs.RequestError
			if errors.As(lerr, &reqErr) && reqErr != nil && (reqErr.Status == http.StatusTooManyRequests || reqErr.Code == "busy") {
				return nil, true, reqErr
			}
		} else {
			for _, q := range lookups {
				if q.Name == name {
					if err := h.checkLookupOnlineOnly(ctx, name, args, pctx); err != nil {
						return nil, true, err
					}
					res, rerr := lookupEval.RunLookup(ctx, name, args, pctx)
					if rerr != nil {
						return nil, true, rerr
					}
					return res, false, nil
				}
			}
		}
	}

	// Dispatch operations through PreflightEvaluator + ValidateSubmissionAdmission + NativeJobManager.
	if h.cfg.Preflight != nil {
		ops, err := h.cfg.Preflight.ListOperations(ctx, pctx)
		if err != nil {
			return nil, true, err
		}
		var matched *jobs.OperationSpec
		for i := range ops {
			tn := ops[i].ToolName
			if tn == "" {
				tn = strings.NewReplacer("/", "_", "-", "_").Replace(ops[i].Op)
			}
			if tn == name && h.isOpOffered(ops[i]) {
				matched = &ops[i]
				break
			}
		}
		if matched != nil {
			if mgr == nil {
				return nil, true, &jobs.RequestError{Status: http.StatusServiceUnavailable, Code: "unavailable", Message: "Job manager is unavailable."}
			}
			wsLease, leaseErr := mgr.HoldWorkspace()
			if leaseErr != nil {
				return nil, true, leaseErr
			}
			leaseTransferred := false
			defer func() {
				if !leaseTransferred && wsLease != nil {
					wsLease.Release()
				}
			}()

			var jobID string
			if jobs.IsAlwaysIsolatedRunOp(matched.Op) {
				genID, gerr := jobs.GenerateUUIDv4()
				if gerr != nil {
					return nil, true, gerr
				}
				jobID = genID
			}
			origin := &jobs.JobOrigin{Surface: "api"}
			sub, err := h.cfg.Preflight.PrepareSubmission(ctx, jobs.PrepareRequest{
				Op:       matched.Op,
				Params:   args,
				JobID:    jobID,
				Origin:   origin,
				ReadOnly: !h.cfg.AllowJobs,
				Context:  pctx,
			})
			if err != nil {
				return nil, true, err
			}
			if sub.Op == "" {
				sub.Op = matched.Op
			}
			if sub.Kind == "" {
				sub.Kind = matched.Kind
			}
			approvedKeys, err := jobs.ValidateSubmissionAdmission(sub, pctx, false, "")
			if err != nil {
				return nil, true, err
			}
			var card *bool
			if !h.cfg.AllowJobs {
				f := false
				card = &f
			}
			leaseTransferred = true
			snap, err := mgr.Submit(jobs.SubmitRequest{
				ID:                   jobID,
				Op:                   sub.Op,
				Kind:                 sub.Kind,
				Params:               sub.Params,
				WriteFolders:         sub.WriteFolders,
				IsolatedOutdir:       sub.IsolatedOutdir,
				Card:                 card,
				ApprovedDownloadPlan: sub.ApprovedDownloadPlan,
				ApprovedOnlineOnly:   approvedKeys,
				ConversionEvidence:   sub.ConversionEvidence,
				Origin:               origin,
				HeldWorkspaceLease:   wsLease,
			})
			if err != nil {
				return nil, true, err
			}
			if sub.Kind != jobs.KindQuery {
				return snap.View(jobs.ViewOptions{}), false, nil
			}
			if onStarted != nil {
				onStarted(snap.ID())
			}
			finalSnap, werr := waitForJobCompletion(ctx, mgr, snap, onProgress)
			if werr != nil {
				return nil, true, werr
			}
			return finalSnap.View(jobs.ViewOptions{}), finalSnap.Status() != jobs.StatusSucceeded, nil
		}
	}

	return nil, true, &invalidParamsErr{message: fmt.Sprintf("Unknown tool %q.", name)}
}

func expandLeadingTilde(raw string) string {
	if raw == "~" || strings.HasPrefix(raw, "~/") || strings.HasPrefix(raw, `~\`) {
		if home, err := os.UserHomeDir(); err == nil && home != "" {
			return home + raw[1:]
		}
	}
	return raw
}

func reportCandidateMtime(meta confined.FileMeta) (float64, bool) {
	stamp := time.Unix(0, meta.MtimeNs)
	return float64(stamp.Unix()) + float64(stamp.Nanosecond())*1e-9, meta.IsRegular
}

func selectReportFileInDir(dir string) (string, error) {
	directory, err := os.Open(dir)
	if err != nil {
		return "", nil
	}
	defer directory.Close()
	entries, err := directory.ReadDir(-1)
	if err != nil {
		return "", nil
	}
	type candidate struct {
		path  string
		mtime float64
	}
	var found []candidate
	for _, entry := range entries {
		if !strings.HasSuffix(entry.Name(), reportFileSuffix) {
			continue
		}
		p := filepath.Join(dir, entry.Name())
		meta, serr := confined.StatChildNoFollow(directory, entry.Name())
		if serr != nil {
			continue
		}
		mtime, regular := reportCandidateMtime(meta)
		if regular {
			found = append(found, candidate{path: p, mtime: mtime})
		}
	}
	if len(found) == 0 {
		return "", nil
	}
	sort.Slice(found, func(i, j int) bool {
		if found[i].mtime != found[j].mtime {
			return found[i].mtime < found[j].mtime
		}
		return found[i].path < found[j].path
	})
	return found[len(found)-1].path, nil
}

// checkLookupOnlineOnly inspects the actual target file selected by a read-only MCP lookup
// (including a report chosen from a directory) before opening or reading it, returning a
// 409 file_online_only refusal without hydrating cloud placeholders.
func (h *Handler) checkLookupOnlineOnly(ctx context.Context, name string, args map[string]any, pctx jobs.PreflightContext) error {
	rawPath, ok := args["path"].(string)
	if !ok || strings.TrimSpace(rawPath) == "" {
		return nil
	}
	expanded := expandLeadingTilde(rawPath)
	if err := jobs.ValidateLookupPath("path", expanded, pctx.Allowed); err != nil {
		return err
	}

	target := expanded
	if name == "report_section" {
		var selected string
		_ = dataless.WithoutMaterialization(func() error {
			info, err := os.Stat(expanded)
			if err != nil || !info.IsDir() {
				return nil
			}
			sel, _ := selectReportFileInDir(expanded)
			selected = sel
			return nil
		})
		if selected != "" {
			if err := jobs.ValidateLookupPath("path", selected, pctx.Allowed); err != nil {
				return err
			}
			target = selected
		}
	}

	online, err := h.cfg.OnlineOnlyCheck(ctx, target)
	if err != nil || online {
		base := filepath.Base(target)
		return &jobs.RequestError{
			Status:  http.StatusConflict,
			Code:    "file_online_only",
			Message: fmt.Sprintf("Make %s available on this device first.", base),
			OnlineOnly: &jobs.OnlineOnlyDisclosure{
				Files:  []string{base},
				Digest: jobs.ComputeOnlineOnlyDigest([]string{target}),
			},
		}
	}
	return nil
}

func formatProgressMessage(ev jobs.JobEvent) string {
	stage := "status"
	if ev.Stage != "" {
		stage = ev.Stage
	}
	text := ev.Message
	if text == "" {
		text = string(ev.Status)
	}
	return stage + ": " + text
}

func waitForJobCompletion(
	ctx context.Context,
	mgr *jobs.Manager,
	initial *jobs.JobSnapshot,
	onProgress func(seq int64, message string),
) (*jobs.JobSnapshot, error) {
	sub, err := mgr.SubscribeJob(initial.ID(), 0)
	if err != nil {
		if initial.Done() {
			return initial, nil
		}
		return initial, err
	}
	defer sub.Unsubscribe()

	var lastSeq int64
	emit := func(ev jobs.JobEvent) {
		if onProgress == nil {
			return
		}
		if ev.Seq > 0 {
			if ev.Seq <= lastSeq {
				return
			}
			lastSeq = ev.Seq
		} else {
			lastSeq++
		}
		onProgress(lastSeq, formatProgressMessage(ev))
	}

	for _, ev := range sub.Replay() {
		emit(ev)
		if ev.Type == "status" && ev.Status.IsFinished() {
			if snap, gerr := mgr.Get(initial.ID()); gerr == nil {
				return snap, nil
			}
			return initial, nil
		}
	}

	if initial.Done() {
		return initial, nil
	}

	for {
		select {
		case <-ctx.Done():
			_, _ = mgr.Cancel(initial.ID(), false)
			if snap, gerr := mgr.Get(initial.ID()); gerr == nil {
				return snap, nil
			}
			return initial, nil
		case ev, ok := <-sub.Events():
			if !ok {
				if snap, gerr := mgr.Get(initial.ID()); gerr == nil {
					return snap, nil
				}
				return initial, nil
			}
			emit(ev)
			if ev.Type == "status" && ev.Status.IsFinished() {
				if snap, gerr := mgr.Get(initial.ID()); gerr == nil {
					return snap, nil
				}
				return initial, nil
			}
		}
	}
}

func parseNumberArg(v any) (float64, bool) {
	switch n := v.(type) {
	case json.Number:
		f, err := n.Float64()
		return f, err == nil
	case float64:
		return n, true
	case int:
		return float64(n), true
	case int64:
		return float64(n), true
	default:
		return 0, false
	}
}

func writeHTTPJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

func writeRPCResult(w http.ResponseWriter, id json.RawMessage, result any) {
	writeHTTPJSON(w, http.StatusOK, RPCResponse{
		JSONRPC: "2.0",
		ID:      id,
		Result:  result,
	})
}

func writeRPCError(w http.ResponseWriter, httpStatus int, id json.RawMessage, code int, message string) {
	if len(id) == 0 {
		id = json.RawMessage("null")
	}
	writeHTTPJSON(w, httpStatus, RPCResponse{
		JSONRPC: "2.0",
		ID:      id,
		Error: &RPCError{
			Code:    code,
			Message: message,
		},
	})
}
