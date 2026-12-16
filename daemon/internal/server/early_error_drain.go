package server

import (
	"errors"
	"io"
	"net/http"
	"strings"
	"sync/atomic"
	"time"
)

const (
	// maxEarlyErrorBodyDrainBytes caps how much of an unread request body is
	// drained before writing an early error response so closing a Connection: close
	// socket (for example Python urllib.request.urlopen) does not leave unread bytes
	// in the kernel receive buffer and trigger TCP RST (WinError 10054) on Windows (#2708).
	maxEarlyErrorBodyDrainBytes = 64 << 10 // 64 KiB

	// earlyErrorBodyDrainTimeout bounds draining a small unread request body so
	// stalled unauthenticated clients cannot hold handler goroutines.
	earlyErrorBodyDrainTimeout = 250 * time.Millisecond
)

type trackedRequestBody struct {
	raw     io.ReadCloser
	touched atomic.Bool
}

func (tb *trackedRequestBody) Read(p []byte) (int, error) {
	tb.touched.Store(true)
	return tb.raw.Read(p)
}

func (tb *trackedRequestBody) Close() error {
	tb.touched.Store(true)
	return tb.raw.Close()
}

type earlyErrorDrainResponseWriter struct {
	w           http.ResponseWriter
	req         *http.Request
	body        *trackedRequestBody
	wroteHeader bool
}

type earlyErrorDrainFlusher struct {
	*earlyErrorDrainResponseWriter
	flusher http.Flusher
}

func (ef *earlyErrorDrainFlusher) Flush() {
	ef.wroteHeader = true
	ef.flusher.Flush()
}

func wrapEarlyErrorBodyDrain(w http.ResponseWriter, r *http.Request) (http.ResponseWriter, *http.Request) {
	if r == nil || r.Body == nil || r.Body == http.NoBody || r.ContentLength == 0 {
		return w, r
	}
	tb := &trackedRequestBody{raw: r.Body}
	reqCopy := *r
	reqCopy.Body = tb
	reqPtr := &reqCopy
	ew := &earlyErrorDrainResponseWriter{w: w, req: reqPtr, body: tb}
	if f, ok := w.(http.Flusher); ok {
		return &earlyErrorDrainFlusher{earlyErrorDrainResponseWriter: ew, flusher: f}, reqPtr
	}
	return ew, reqPtr
}

func (ew *earlyErrorDrainResponseWriter) Header() http.Header {
	return ew.w.Header()
}

func (ew *earlyErrorDrainResponseWriter) WriteHeader(statusCode int) {
	if statusCode >= 100 && statusCode <= 199 && statusCode != http.StatusSwitchingProtocols {
		ew.w.WriteHeader(statusCode)
		return
	}
	if !ew.wroteHeader {
		ew.wroteHeader = true
		if statusCode >= http.StatusBadRequest && !ew.body.touched.Load() {
			ew.body.touched.Store(true)
			if statusCode == http.StatusRequestEntityTooLarge || statusCode == http.StatusRequestTimeout {
				rejectUnreadBodyWithoutDrain(ew.w)
			} else {
				drainSmallUnreadBody(ew.w, ew.req, ew.body.raw)
			}
		}
	}
	ew.w.WriteHeader(statusCode)
}

func (ew *earlyErrorDrainResponseWriter) Write(p []byte) (int, error) {
	ew.wroteHeader = true
	return ew.w.Write(p)
}

func (ew *earlyErrorDrainResponseWriter) FlushError() error {
	err := http.NewResponseController(ew.w).Flush()
	if !errors.Is(err, http.ErrNotSupported) {
		ew.wroteHeader = true
	}
	return err
}

func (ew *earlyErrorDrainResponseWriter) Unwrap() http.ResponseWriter {
	return ew.w
}

func hasExpectContinueHeader(r *http.Request) bool {
	if r == nil {
		return false
	}
	for _, raw := range r.Header.Values("Expect") {
		for _, part := range strings.Split(raw, ",") {
			if strings.EqualFold(strings.TrimSpace(part), "100-continue") {
				return true
			}
		}
	}
	return false
}

func rejectUnreadBodyWithoutDrain(w http.ResponseWriter) {
	w.Header().Set("Connection", "close")
	// Expire any pending socket read so net/http's finishRequest body close does not
	// block trying to drain an oversized, stalled, or Expect: 100-continue body.
	_ = http.NewResponseController(w).SetReadDeadline(time.Now())
}

func drainSmallUnreadBody(w http.ResponseWriter, r *http.Request, body io.ReadCloser) {
	if r == nil || body == nil || body == http.NoBody || r.ContentLength == 0 {
		return
	}
	if hasExpectContinueHeader(r) {
		// Never read r.Body when Expect: 100-continue is set: the first Read
		// triggers net/http to emit "HTTP/1.1 100 Continue" to a rejected caller.
		rejectUnreadBodyWithoutDrain(w)
		return
	}
	if r.ContentLength > maxEarlyErrorBodyDrainBytes {
		rejectUnreadBodyWithoutDrain(w)
		return
	}
	rc := http.NewResponseController(w)
	if rc.SetReadDeadline(time.Now().Add(earlyErrorBodyDrainTimeout)) != nil {
		// Fail closed: without an enforced read deadline, draining could block
		// indefinitely on a stalled unauthenticated body.
		w.Header().Set("Connection", "close")
		return
	}
	n, err := io.CopyN(io.Discard, body, maxEarlyErrorBodyDrainBytes+1)
	if err == io.EOF && n <= maxEarlyErrorBodyDrainBytes {
		_ = rc.SetReadDeadline(time.Time{})
		return
	}
	w.Header().Set("Connection", "close")
	_ = rc.SetReadDeadline(time.Now())
}
