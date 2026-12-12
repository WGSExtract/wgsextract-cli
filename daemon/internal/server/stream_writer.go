package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"sync"
)

func wantsSSE(r *http.Request) bool {
	if strings.EqualFold(r.URL.Query().Get("stream"), "sse") {
		return true
	}
	accept := strings.ToLower(r.Header.Get("Accept"))
	return strings.Contains(accept, "text/event-stream")
}

// eventStreamWriter writes streaming progress/output/completion events as either
// NDJSON (default, matching Node's streamNDJSON) or SSE (when client requests text/event-stream).
type eventStreamWriter struct {
	mu      sync.Mutex
	w       http.ResponseWriter
	flusher http.Flusher
	sse     bool
	started bool
	closed  bool
}

func newEventStreamWriter(w http.ResponseWriter, r *http.Request) *eventStreamWriter {
	f, _ := w.(http.Flusher)
	return &eventStreamWriter{
		w:       w,
		flusher: f,
		sse:     wantsSSE(r),
	}
}

func (sw *eventStreamWriter) Start() {
	sw.mu.Lock()
	defer sw.mu.Unlock()
	if sw.started {
		return
	}
	sw.started = true
	if sw.sse {
		sw.w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
		sw.w.Header().Set("X-Accel-Buffering", "no")
	} else {
		sw.w.Header().Set("Content-Type", "application/x-ndjson; charset=utf-8")
	}
	sw.w.Header().Set("Cache-Control", "no-store, max-age=0")
	sw.w.WriteHeader(http.StatusOK)
	if sw.flusher != nil {
		sw.flusher.Flush()
	}
}

func (sw *eventStreamWriter) Emit(event any) error {
	payload, err := json.Marshal(event)
	if err != nil {
		return err
	}
	sw.mu.Lock()
	defer sw.mu.Unlock()
	if sw.closed {
		return nil
	}
	if !sw.started {
		sw.started = true
		if sw.sse {
			sw.w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
			sw.w.Header().Set("X-Accel-Buffering", "no")
		} else {
			sw.w.Header().Set("Content-Type", "application/x-ndjson; charset=utf-8")
		}
		sw.w.Header().Set("Cache-Control", "no-store, max-age=0")
		sw.w.WriteHeader(http.StatusOK)
	}
	if sw.sse {
		eventName := extractEventType(payload)
		if eventName != "" {
			if _, err := fmt.Fprintf(sw.w, "event: %s\n", eventName); err != nil {
				return err
			}
		}
		if _, err := fmt.Fprintf(sw.w, "data: %s\n\n", payload); err != nil {
			return err
		}
	} else {
		if _, err := sw.w.Write(append(payload, '\n')); err != nil {
			return err
		}
	}
	if sw.flusher != nil {
		sw.flusher.Flush()
	}
	return nil
}

func (sw *eventStreamWriter) Close() {
	sw.mu.Lock()
	sw.closed = true
	sw.mu.Unlock()
}

func extractEventType(raw []byte) string {
	var header struct {
		Type string `json:"type"`
	}
	if err := json.Unmarshal(raw, &header); err != nil {
		return ""
	}
	if strings.ContainsAny(header.Type, "\r\n") {
		return ""
	}
	return header.Type
}
