package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	defaultStreamWriteTimeout         = 5 * time.Second
	defaultTerminalStreamWriteTimeout = 1 * time.Second
)

// ErrStreamBroken indicates the streaming response failed or timed out writing to the client.
var ErrStreamBroken = errors.New("event stream write failed")

func wantsSSE(r *http.Request) bool {
	if strings.EqualFold(r.URL.Query().Get("stream"), "sse") {
		return true
	}
	accept := strings.ToLower(r.Header.Get("Accept"))
	return strings.Contains(accept, "text/event-stream")
}

// eventStreamWriter writes streaming progress/output/completion events as either
// NDJSON (default, matching Node's streamNDJSON) or SSE (when client requests text/event-stream).
// Every write is bounded by a write deadline via http.ResponseController and can be interrupted
// concurrently on stop/disconnect so a stalled reader can never block cancellation.
type eventStreamWriter struct {
	mu           sync.Mutex
	w            http.ResponseWriter
	rc           *http.ResponseController
	flusher      http.Flusher
	writeTimeout time.Duration
	sse          bool
	started      bool
	closed       bool
	interrupted  atomic.Bool
	broken       atomic.Bool
}

func newEventStreamWriter(w http.ResponseWriter, r *http.Request) *eventStreamWriter {
	return newEventStreamWriterWithTimeout(w, r, defaultStreamWriteTimeout)
}

func newEventStreamWriterWithTimeout(w http.ResponseWriter, r *http.Request, writeTimeout time.Duration) *eventStreamWriter {
	if writeTimeout <= 0 {
		writeTimeout = defaultStreamWriteTimeout
	}
	f, _ := w.(http.Flusher)
	return &eventStreamWriter{
		w:            w,
		rc:           http.NewResponseController(w),
		flusher:      f,
		writeTimeout: writeTimeout,
		sse:          wantsSSE(r),
	}
}

// Interrupt immediately unblocks any in-flight HTTP write by expiring the underlying
// connection's write deadline without waiting for sw.mu.
func (sw *eventStreamWriter) Interrupt() {
	sw.interrupt(0)
}

func (sw *eventStreamWriter) interrupt(grace time.Duration) {
	if sw == nil {
		return
	}
	sw.interrupted.Store(true)
	if sw.rc != nil && grace < sw.writeTimeout {
		_ = sw.rc.SetWriteDeadline(time.Now().Add(grace))
	}
}

// BindCancel wires ctx cancellation to sw.Interrupt and returns an unbind function.
func (sw *eventStreamWriter) BindCancel(ctx context.Context) func() {
	return sw.bindCancel(ctx, sw.Interrupt)
}

func (sw *eventStreamWriter) bindCancel(ctx context.Context, interrupt func()) func() {
	if sw == nil || ctx == nil {
		return func() {}
	}
	done := make(chan struct{})
	stop := context.AfterFunc(ctx, func() {
		defer close(done)
		interrupt()
	})
	// A callback already in flight must not change the connection deadline after Close.
	return sync.OnceFunc(func() {
		if !stop() {
			<-done
		}
	})
}

func (sw *eventStreamWriter) Start() {
	if sw.broken.Load() {
		return
	}
	sw.mu.Lock()
	defer sw.mu.Unlock()
	if sw.started || sw.closed {
		return
	}
	if sw.rc != nil {
		_ = sw.rc.SetWriteDeadline(time.Now().Add(sw.writeTimeout))
	}
	if sw.interrupted.Load() {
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
		if err := sw.rc.Flush(); err != nil {
			sw.broken.Store(true)
			return
		}
	}
	if sw.rc != nil && !sw.broken.Load() && !sw.interrupted.Load() {
		_ = sw.rc.SetWriteDeadline(time.Time{})
	}
}

func (sw *eventStreamWriter) Emit(event any) error {
	if sw.broken.Load() || sw.interrupted.Load() {
		return ErrStreamBroken
	}
	return sw.emitWithTimeout(event, sw.writeTimeout, false)
}

// EmitTerminal writes a final stream event (such as cancelled/error/complete) with a bounded
// short deadline even after Interrupt() was called, unless the connection already broke/timed out.
func (sw *eventStreamWriter) EmitTerminal(event any) error {
	if sw.broken.Load() {
		return ErrStreamBroken
	}
	timeout := sw.writeTimeout
	if timeout > defaultTerminalStreamWriteTimeout {
		timeout = defaultTerminalStreamWriteTimeout
	}
	return sw.emitWithTimeout(event, timeout, true)
}

func (sw *eventStreamWriter) emitWithTimeout(event any, timeout time.Duration, terminal bool) error {
	payload, err := json.Marshal(event)
	if err != nil {
		return err
	}
	sw.mu.Lock()
	defer sw.mu.Unlock()
	if sw.closed || sw.broken.Load() {
		return ErrStreamBroken
	}
	if sw.rc != nil {
		_ = sw.rc.SetWriteDeadline(time.Now().Add(timeout))
	}
	// Check after arming the write so we cannot overwrite an interrupt and then block.
	if !terminal && sw.interrupted.Load() {
		return ErrStreamBroken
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
	var writeErr error
	if sw.sse {
		eventName := extractEventType(payload)
		if eventName != "" {
			if _, err := fmt.Fprintf(sw.w, "event: %s\n", eventName); err != nil {
				writeErr = err
			}
		}
		if writeErr == nil {
			if _, err := fmt.Fprintf(sw.w, "data: %s\n\n", payload); err != nil {
				writeErr = err
			}
		}
	} else {
		if _, err := sw.w.Write(append(payload, '\n')); err != nil {
			writeErr = err
		}
	}
	if writeErr != nil {
		sw.broken.Store(true)
		return writeErr
	}
	if sw.flusher != nil {
		if err := sw.rc.Flush(); err != nil {
			sw.broken.Store(true)
			return err
		}
	}
	if sw.rc != nil && !sw.broken.Load() && (terminal || !sw.interrupted.Load()) {
		_ = sw.rc.SetWriteDeadline(time.Time{})
	}
	return nil
}

func (sw *eventStreamWriter) Close() {
	if sw == nil {
		return
	}
	if !sw.mu.TryLock() {
		sw.Interrupt()
		sw.mu.Lock()
	}
	sw.closed = true
	broken := sw.broken.Load()
	rc := sw.rc
	sw.mu.Unlock()
	if !broken && rc != nil {
		_ = rc.SetWriteDeadline(time.Time{})
	}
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
