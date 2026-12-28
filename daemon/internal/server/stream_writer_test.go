package server

import (
	"context"
	"net"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestStreamWriterStartAfterInterrupt(t *testing.T) {
	rec := httptest.NewRecorder()
	sw := newEventStreamWriter(rec, httptest.NewRequest("GET", "/", nil))
	sw.Interrupt()
	sw.Start()
	if rec.Flushed || rec.Header().Get("Content-Type") != "" {
		t.Fatal("interrupted Start wrote headers")
	}
}

func TestStreamWriterReportsFlushFailure(t *testing.T) {
	type connectionKey struct{}
	type result struct {
		err    error
		broken bool
	}
	done := make(chan result, 1)
	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn := r.Context().Value(connectionKey{}).(net.Conn)
		conn.Close()
		sw := newEventStreamWriter(w, r)
		err := sw.Emit(map[string]string{"type": "progress"})
		done <- result{err, sw.broken.Load()}
	}))
	srv.Config.ConnContext = func(ctx context.Context, c net.Conn) context.Context {
		return context.WithValue(ctx, connectionKey{}, c)
	}
	srv.Start()
	defer srv.Close()
	resp, _ := srv.Client().Get(srv.URL)
	if resp != nil {
		resp.Body.Close()
	}
	select {
	case got := <-done:
		if got.err == nil {
			t.Fatal("flush failure reported success")
		}
		if !got.broken {
			t.Fatal("flush failure did not break stream")
		}
	case <-time.After(5 * time.Second):
		t.Fatal("flush did not finish")
	}
}
