package server

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/http/httptrace"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

type deadlineRecorder struct {
	*httptest.ResponseRecorder
	readDeadlineErr error
	readDeadlines   []time.Time
}

func newDeadlineRecorder() *deadlineRecorder {
	return &deadlineRecorder{ResponseRecorder: httptest.NewRecorder()}
}

func (d *deadlineRecorder) SetReadDeadline(t time.Time) error {
	d.readDeadlines = append(d.readDeadlines, t)
	return d.readDeadlineErr
}

type countingReadCloser struct {
	r         io.Reader
	bytesRead int64
	sawEOF    bool
	closed    bool
}

func newCountingReadCloser(data []byte) *countingReadCloser {
	return &countingReadCloser{r: bytes.NewReader(data)}
}

func (c *countingReadCloser) Read(p []byte) (int, error) {
	n, err := c.r.Read(p)
	c.bytesRead += int64(n)
	if err == io.EOF {
		c.sawEOF = true
	}
	return n, err
}

func (c *countingReadCloser) Close() error {
	c.closed = true
	return nil
}

func newTestCLIOnlyEstimateServer(t *testing.T) (*Server, string) {
	t.Helper()
	tmp := t.TempDir()
	allowed := filepath.Join(tmp, "allowed")
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: filepath.Join(tmp, "jobs"),
		Allowed: []string{allowed},
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	t.Cleanup(func() { _ = mgr.Close(t.Context()) })

	token, err := auth.GenerateAPIToken()
	if err != nil {
		t.Fatalf("GenerateAPIToken: %v", err)
	}
	mcpToken, err := auth.GenerateAPIToken()
	if err != nil {
		t.Fatalf("GenerateAPIToken(mcp): %v", err)
	}
	srv, err := New(Config{
		APIToken:         token,
		CLIOnly:          true,
		CLIVersion:       "0.16.1-test",
		NativeJobManager: mgr,
		PreflightAllowed: []string{allowed},
		MCPEnabled:       true,
		MCPToken:         mcpToken,
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	t.Cleanup(func() { _ = srv.Close() })
	return srv, token
}

func newTestDesktopServerForDrain(t *testing.T) *Server {
	t.Helper()
	token, err := auth.GenerateAPIToken()
	if err != nil {
		t.Fatalf("GenerateAPIToken: %v", err)
	}
	mcpToken, err := auth.GenerateAPIToken()
	if err != nil {
		t.Fatalf("GenerateAPIToken(mcp): %v", err)
	}
	srv, err := New(Config{
		MCPJobManager: newTestMCPManager(t, false),
		APIToken:      token,
		MCPEnabled:    true,
		MCPToken:      mcpToken,
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	t.Cleanup(func() { _ = srv.Close() })
	return srv
}

func TestEarlyErrorBodyDrainSmallUnauthenticatedPOSTDrainsBefore401(t *testing.T) {
	const testPort = 43210
	payload := []byte(`{"op":"reads/sort","params":{"input":"/tmp/sample.bam","outdir":"/tmp/out","threads":1}}`)

	cliSrv, _ := newTestCLIOnlyEstimateServer(t)
	cliSrv.SetListenPort(testPort)
	desktopSrv := newTestDesktopServerForDrain(t)
	desktopSrv.SetListenPort(testPort)

	cases := []struct {
		name          string
		srv           *Server
		path          string
		contentLength int64
	}{
		{
			name:          "cli-only /v1/estimate fixed length",
			srv:           cliSrv,
			path:          "/v1/estimate",
			contentLength: int64(len(payload)),
		},
		{
			name:          "cli-only /v1/estimate chunked small",
			srv:           cliSrv,
			path:          "/v1/estimate",
			contentLength: -1,
		},
		{
			name:          "desktop /api/next/settings fixed length",
			srv:           desktopSrv,
			path:          "/api/next/settings",
			contentLength: int64(len(payload)),
		},
		{
			name:          "mcp /mcp fixed length",
			srv:           cliSrv,
			path:          "/mcp",
			contentLength: int64(len(payload)),
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			body := newCountingReadCloser(payload)
			req := httptest.NewRequest(http.MethodPost, fmt.Sprintf("http://127.0.0.1:%d%s", testPort, tc.path), nil)
			req.Body = body
			req.ContentLength = tc.contentLength
			req.RemoteAddr = "127.0.0.1:54321"
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("Connection", "close")
			req = auth.WithLocalPort(req, testPort)

			rec := newDeadlineRecorder()
			tc.srv.Handler().ServeHTTP(rec, req)

			if rec.Code != http.StatusUnauthorized {
				t.Fatalf("status = %d, want 401 (body=%q)", rec.Code, rec.Body.String())
			}
			if body.bytesRead != int64(len(payload)) || !body.sawEOF {
				t.Fatalf("small unread POST body was not drained: bytesRead=%d sawEOF=%v want bytesRead=%d sawEOF=true",
					body.bytesRead, body.sawEOF, len(payload))
			}
			if len(rec.readDeadlines) != 2 || rec.readDeadlines[0].IsZero() || !rec.readDeadlines[1].IsZero() {
				t.Fatalf("expected bounded read deadline to be set then cleared on EOF, got %v", rec.readDeadlines)
			}
		})
	}
}

func TestEarlyErrorBodyDrainSplitWriteConnectionCloseNoReset(t *testing.T) {
	srv, _ := newTestCLIOnlyEstimateServer(t)
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	port := ts.Listener.Addr().(*net.TCPAddr).Port
	srv.SetListenPort(port)

	// Reproduces Python urllib.request.urlopen's exact wire pattern:
	// Connection: close + headers in write #1, small JSON body in write #2.
	payload := `{"op":"reads/sort","params":{"input":"sample.bam","outdir":"new-output","threads":1}}`
	conn, err := net.DialTimeout("tcp", fmt.Sprintf("127.0.0.1:%d", port), 2*time.Second)
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(5 * time.Second))

	headers := fmt.Sprintf(
		"POST /v1/estimate HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n",
		port, len(payload),
	)
	if _, err := conn.Write([]byte(headers)); err != nil {
		t.Fatalf("write headers: %v", err)
	}

	// Before the client finishes sending the small body, the server must wait to
	// drain it rather than writing 401 and closing the socket prematurely (which
	// leaves unread body bytes in flight and triggers WinError 10054 on Windows).
	_ = conn.SetReadDeadline(time.Now().Add(30 * time.Millisecond))
	probe := make([]byte, 1)
	if n, perr := conn.Read(probe); n > 0 {
		t.Fatalf("server wrote response byte %q before small POST body was sent (TCP RST race)", string(probe[:n]))
	} else if perr != nil {
		if ne, ok := perr.(net.Error); !ok || !ne.Timeout() {
			t.Fatalf("unexpected read error before body send: %v", perr)
		}
	}

	_ = conn.SetDeadline(time.Now().Add(5 * time.Second))
	if _, err := conn.Write([]byte(payload)); err != nil {
		t.Fatalf("write body after header gap: %v", err)
	}

	dummyReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/v1/estimate", nil)
	resp, err := http.ReadResponse(bufio.NewReader(conn), dummyReq)
	if err != nil {
		t.Fatalf("ReadResponse failed (TCP RST race reproduced): %v", err)
	}
	defer resp.Body.Close()

	rawBody, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("read 401 response body: %v", err)
	}
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("status = %d, want 401 (body=%q)", resp.StatusCode, string(rawBody))
	}
	var parsed map[string]any
	if err := json.Unmarshal(rawBody, &parsed); err != nil {
		t.Fatalf("expected valid JSON 401 payload, got %q (%v)", string(rawBody), err)
	}
}

func TestEarlyErrorBodyDrainKeepAliveReusedAfterSmall401(t *testing.T) {
	srv, token := newTestCLIOnlyEstimateServer(t)
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	srv.SetListenPort(ts.Listener.Addr().(*net.TCPAddr).Port)

	client := &http.Client{
		Transport: &http.Transport{
			MaxIdleConnsPerHost: 1,
		},
	}
	defer client.CloseIdleConnections()

	// 1. Unauthenticated POST with small JSON body returns 401 and drains cleanly.
	req1, err := http.NewRequest(http.MethodPost, ts.URL+"/v1/estimate",
		strings.NewReader(`{"op":"reads/sort","params":{"threads":1}}`))
	if err != nil {
		t.Fatalf("new req1: %v", err)
	}
	req1.Header.Set("Content-Type", "application/json")
	resp1, err := client.Do(req1)
	if err != nil {
		t.Fatalf("unauthenticated POST /v1/estimate: %v", err)
	}
	_, _ = io.Copy(io.Discard, resp1.Body)
	resp1.Body.Close()
	if resp1.StatusCode != http.StatusUnauthorized {
		t.Fatalf("req1 status = %d, want 401", resp1.StatusCode)
	}
	if resp1.Close {
		t.Fatalf("expected keep-alive connection to stay open after small 401, got Connection: close")
	}

	// 2. Follow-up request reuses the exact same TCP connection.
	var reused bool
	req2, err := http.NewRequest(http.MethodGet, ts.URL+"/v1/jobs", nil)
	if err != nil {
		t.Fatalf("new req2: %v", err)
	}
	req2.Header.Set("Authorization", "Bearer "+token)
	req2 = req2.WithContext(httptrace.WithClientTrace(req2.Context(), &httptrace.ClientTrace{
		GotConn: func(info httptrace.GotConnInfo) {
			reused = info.Reused
		},
	}))
	resp2, err := client.Do(req2)
	if err != nil {
		t.Fatalf("follow-up GET /v1/jobs: %v", err)
	}
	_, _ = io.Copy(io.Discard, resp2.Body)
	resp2.Body.Close()
	if resp2.StatusCode != http.StatusOK {
		t.Fatalf("req2 status = %d, want 200", resp2.StatusCode)
	}
	if !reused {
		t.Fatalf("expected keep-alive connection to be reused after small unauthenticated POST 401")
	}
}

func TestEarlyErrorBodyDrainOversizedUnauthenticatedPOSTRejectedWithoutDraining(t *testing.T) {
	const testPort = 43211
	cliSrv, _ := newTestCLIOnlyEstimateServer(t)
	cliSrv.SetListenPort(testPort)
	desktopSrv := newTestDesktopServerForDrain(t)
	desktopSrv.SetListenPort(testPort)

	oversized := bytes.Repeat([]byte("a"), 100<<10) // 100 KiB > 64 KiB cap

	t.Run("declared oversized fixed-length rejected with zero bytes drained", func(t *testing.T) {
		for _, tc := range []struct {
			name string
			srv  *Server
			path string
		}{
			{"cli-only /v1/estimate", cliSrv, "/v1/estimate"},
			{"desktop /api/next/settings", desktopSrv, "/api/next/settings"},
			{"mcp /mcp", cliSrv, "/mcp"},
		} {
			t.Run(tc.name, func(t *testing.T) {
				body := newCountingReadCloser(oversized)
				req := httptest.NewRequest(http.MethodPost, fmt.Sprintf("http://127.0.0.1:%d%s", testPort, tc.path), nil)
				req.Body = body
				req.ContentLength = int64(len(oversized))
				req.RemoteAddr = "127.0.0.1:54321"
				req.Header.Set("Content-Type", "application/json")
				req = auth.WithLocalPort(req, testPort)

				rec := httptest.NewRecorder()
				tc.srv.Handler().ServeHTTP(rec, req)

				if rec.Code != http.StatusUnauthorized {
					t.Fatalf("status = %d, want 401", rec.Code)
				}
				if body.bytesRead != 0 {
					t.Fatalf("oversized unauthenticated body must not be drained: bytesRead=%d, want 0", body.bytesRead)
				}
				if got := rec.Header().Get("Connection"); !strings.EqualFold(got, "close") {
					t.Fatalf("Connection header = %q, want close", got)
				}
			})
		}
	})

	t.Run("unknown-length chunked oversized body stops at bounded cap", func(t *testing.T) {
		huge := bytes.Repeat([]byte("b"), 256<<10)
		body := newCountingReadCloser(huge)
		req := httptest.NewRequest(http.MethodPost, fmt.Sprintf("http://127.0.0.1:%d/v1/estimate", testPort), nil)
		req.Body = body
		req.ContentLength = -1
		req.RemoteAddr = "127.0.0.1:54321"
		req.Header.Set("Content-Type", "application/json")
		req = auth.WithLocalPort(req, testPort)

		rec := newDeadlineRecorder()
		cliSrv.Handler().ServeHTTP(rec, req)

		if rec.Code != http.StatusUnauthorized {
			t.Fatalf("status = %d, want 401", rec.Code)
		}
		if body.bytesRead != (64<<10)+1 {
			t.Fatalf("chunked drain bytesRead=%d, want %d", body.bytesRead, (64<<10)+1)
		}
		if body.sawEOF {
			t.Fatalf("256 KiB chunked unauthenticated body should not be drained to EOF")
		}
		if got := rec.Header().Get("Connection"); !strings.EqualFold(got, "close") {
			t.Fatalf("Connection header = %q, want close", got)
		}
	})

	t.Run("tcp declared oversized body rejected immediately without waiting for bytes", func(t *testing.T) {
		ts := httptest.NewServer(cliSrv.Handler())
		defer ts.Close()
		port := ts.Listener.Addr().(*net.TCPAddr).Port
		cliSrv.SetListenPort(port)

		conn, err := net.DialTimeout("tcp", fmt.Sprintf("127.0.0.1:%d", port), 2*time.Second)
		if err != nil {
			t.Fatalf("dial: %v", err)
		}
		defer conn.Close()
		_ = conn.SetDeadline(time.Now().Add(2 * time.Second))

		start := time.Now()
		rawReq := fmt.Sprintf(
			"POST /v1/estimate HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n",
			port, 10<<20,
		)
		if _, err := conn.Write([]byte(rawReq)); err != nil {
			t.Fatalf("write headers: %v", err)
		}

		dummyReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/v1/estimate", nil)
		resp, err := http.ReadResponse(bufio.NewReader(conn), dummyReq)
		if err != nil {
			t.Fatalf("ReadResponse: %v", err)
		}
		defer resp.Body.Close()
		elapsed := time.Since(start)

		if resp.StatusCode != http.StatusUnauthorized {
			t.Fatalf("status = %d, want 401", resp.StatusCode)
		}
		if !resp.Close {
			t.Fatalf("expected Connection: close on oversized unauthenticated POST")
		}
		if elapsed > 150*time.Millisecond {
			t.Fatalf("oversized unauthenticated POST took %v, expected immediate rejection", elapsed)
		}
	})
}

func TestEarlyErrorBodyDrainStalledSmallPOSTTimesOutAndCloses(t *testing.T) {
	srv, _ := newTestCLIOnlyEstimateServer(t)
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	port := ts.Listener.Addr().(*net.TCPAddr).Port
	srv.SetListenPort(port)

	conn, err := net.DialTimeout("tcp", fmt.Sprintf("127.0.0.1:%d", port), 2*time.Second)
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(3 * time.Second))

	rawReq := fmt.Sprintf(
		"POST /v1/estimate HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{\"op\":",
		port,
	)
	if _, err := conn.Write([]byte(rawReq)); err != nil {
		t.Fatalf("write partial request: %v", err)
	}

	dummyReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/v1/estimate", nil)
	resp, err := http.ReadResponse(bufio.NewReader(conn), dummyReq)
	if err != nil {
		t.Fatalf("ReadResponse on stalled small POST: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("status = %d, want 401", resp.StatusCode)
	}
	if !resp.Close {
		t.Fatalf("expected Connection: close after stalled drain timeout")
	}
}

func TestEarlyErrorBodyDrainExpectContinueDoesNotSend100Continue(t *testing.T) {
	srv, _ := newTestCLIOnlyEstimateServer(t)
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	port := ts.Listener.Addr().(*net.TCPAddr).Port
	srv.SetListenPort(port)

	conn, err := net.DialTimeout("tcp", fmt.Sprintf("127.0.0.1:%d", port), 2*time.Second)
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(2 * time.Second))

	start := time.Now()
	rawReq := fmt.Sprintf(
		"POST /v1/estimate HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nExpect: 100-continue\r\nContent-Type: application/json\r\nContent-Length: 42\r\n\r\n",
		port,
	)
	if _, err := conn.Write([]byte(rawReq)); err != nil {
		t.Fatalf("write headers: %v", err)
	}

	rawResp, err := io.ReadAll(conn)
	if err != nil {
		t.Fatalf("read response: %v", err)
	}
	elapsed := time.Since(start)
	respText := string(rawResp)
	if strings.Contains(respText, "100 Continue") {
		t.Fatalf("must not emit 100 Continue for unauthenticated request: %q", respText)
	}
	if !strings.HasPrefix(respText, "HTTP/1.1 401 Unauthorized") {
		t.Fatalf("expected 401 Unauthorized response, got: %q", respText)
	}
	if elapsed > 150*time.Millisecond {
		t.Fatalf("Expect: 100-continue 401 took %v, expected immediate rejection", elapsed)
	}
}

func TestEarlyErrorBodyDrainFailsClosedWhenReadDeadlineUnsupported(t *testing.T) {
	const testPort = 43212
	payload := []byte(`{"op":"reads/sort","params":{"threads":1}}`)

	cliSrv, _ := newTestCLIOnlyEstimateServer(t)
	cliSrv.SetListenPort(testPort)

	t.Run("SetReadDeadline returns custom error", func(t *testing.T) {
		body := newCountingReadCloser(payload)
		req := httptest.NewRequest(http.MethodPost, fmt.Sprintf("http://127.0.0.1:%d/v1/estimate", testPort), nil)
		req.Body = body
		req.ContentLength = int64(len(payload))
		req.RemoteAddr = "127.0.0.1:54321"
		req.Header.Set("Content-Type", "application/json")
		req = auth.WithLocalPort(req, testPort)

		rec := newDeadlineRecorder()
		rec.readDeadlineErr = errors.New("deadlines unsupported")
		cliSrv.Handler().ServeHTTP(rec, req)

		if rec.Code != http.StatusUnauthorized {
			t.Fatalf("status = %d, want 401", rec.Code)
		}
		if body.bytesRead != 0 {
			t.Fatalf("must fail closed with zero body reads when SetReadDeadline fails: bytesRead=%d", body.bytesRead)
		}
		if got := rec.Header().Get("Connection"); !strings.EqualFold(got, "close") {
			t.Fatalf("Connection header = %q, want close", got)
		}
	})

	t.Run("plain httptest.ResponseRecorder without SetReadDeadline", func(t *testing.T) {
		body := newCountingReadCloser(payload)
		req := httptest.NewRequest(http.MethodPost, fmt.Sprintf("http://127.0.0.1:%d/v1/estimate", testPort), nil)
		req.Body = body
		req.ContentLength = int64(len(payload))
		req.RemoteAddr = "127.0.0.1:54321"
		req.Header.Set("Content-Type", "application/json")
		req = auth.WithLocalPort(req, testPort)

		rec := httptest.NewRecorder()
		cliSrv.Handler().ServeHTTP(rec, req)

		if rec.Code != http.StatusUnauthorized {
			t.Fatalf("status = %d, want 401", rec.Code)
		}
		if body.bytesRead != 0 {
			t.Fatalf("must fail closed with zero body reads when ResponseWriter lacks SetReadDeadline: bytesRead=%d", body.bytesRead)
		}
		if got := rec.Header().Get("Connection"); !strings.EqualFold(got, "close") {
			t.Fatalf("Connection header = %q, want close", got)
		}
	})
}

func TestEarlyErrorBodyDrainExpectContinueRegardlessOfProtoVersion(t *testing.T) {
	const testPort = 43213
	payload := []byte(`{"op":"reads/sort","params":{"threads":1}}`)

	cliSrv, _ := newTestCLIOnlyEstimateServer(t)
	cliSrv.SetListenPort(testPort)

	for _, tc := range []struct {
		name       string
		protoMajor int
		protoMinor int
		expectHdr  string
	}{
		{"HTTP/1.2 exact token", 1, 2, "100-continue"},
		{"HTTP/1.2 comma-separated mixed case", 1, 2, "x-custom, 100-Continue"},
		{"HTTP/2.0 token", 2, 0, "100-continue"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			body := newCountingReadCloser(payload)
			req := httptest.NewRequest(http.MethodPost, fmt.Sprintf("http://127.0.0.1:%d/v1/estimate", testPort), nil)
			req.ProtoMajor = tc.protoMajor
			req.ProtoMinor = tc.protoMinor
			req.Proto = fmt.Sprintf("HTTP/%d.%d", tc.protoMajor, tc.protoMinor)
			req.Body = body
			req.ContentLength = int64(len(payload))
			req.RemoteAddr = "127.0.0.1:54321"
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("Expect", tc.expectHdr)
			req = auth.WithLocalPort(req, testPort)

			rec := newDeadlineRecorder()
			cliSrv.Handler().ServeHTTP(rec, req)

			if rec.Code != http.StatusUnauthorized {
				t.Fatalf("status = %d, want 401", rec.Code)
			}
			if body.bytesRead != 0 {
				t.Fatalf("Expect: %q on %s must not drain body: bytesRead=%d", tc.expectHdr, req.Proto, body.bytesRead)
			}
			if got := rec.Header().Get("Connection"); !strings.EqualFold(got, "close") {
				t.Fatalf("Connection header = %q, want close", got)
			}
		})
	}
}

type nonFlusherWriter struct {
	hdr  http.Header
	code int
}

func (n *nonFlusherWriter) Header() http.Header         { return n.hdr }
func (n *nonFlusherWriter) WriteHeader(statusCode int)  { n.code = statusCode }
func (n *nonFlusherWriter) Write(p []byte) (int, error) { return len(p), nil }

type flushErrorWriter struct {
	*deadlineRecorder
	flushErr error
	flushed  bool
}

func (f *flushErrorWriter) FlushError() error {
	f.flushed = true
	return f.flushErr
}

func TestEarlyErrorBodyDrainFlushTransparency(t *testing.T) {
	payload := []byte(`{"op":"reads/sort"}`)

	t.Run("non-flusher underlying writer is not advertised as http.Flusher", func(t *testing.T) {
		body := newCountingReadCloser(payload)
		req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1/v1/estimate", nil)
		req.Body = body
		req.ContentLength = int64(len(payload))

		base := &nonFlusherWriter{hdr: make(http.Header)}
		wrapped, _ := wrapEarlyErrorBodyDrain(base, req)

		if _, ok := wrapped.(http.Flusher); ok {
			t.Fatalf("wrapper must not advertise http.Flusher when underlying writer does not implement it")
		}
		if err := http.NewResponseController(wrapped).Flush(); !errors.Is(err, http.ErrNotSupported) {
			t.Fatalf("ResponseController.Flush() = %v, want http.ErrNotSupported", err)
		}
	})

	t.Run("FlushError propagates real error and marks implicit wroteHeader", func(t *testing.T) {
		body := newCountingReadCloser(payload)
		req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1/v1/estimate", nil)
		req.Body = body
		req.ContentLength = int64(len(payload))

		wantErr := errors.New("broken pipe on flush")
		base := &flushErrorWriter{deadlineRecorder: newDeadlineRecorder(), flushErr: wantErr}
		wrapped, _ := wrapEarlyErrorBodyDrain(base, req)

		if _, ok := wrapped.(http.Flusher); !ok {
			t.Fatalf("expected wrapped writer to preserve http.Flusher when underlying writer implements it")
		}
		if err := http.NewResponseController(wrapped).Flush(); !errors.Is(err, wantErr) {
			t.Fatalf("ResponseController.Flush() = %v, want %v", err, wantErr)
		}
		if !base.flushed {
			t.Fatalf("expected underlying FlushError to be invoked")
		}
		// Because Flush already implicitly wrote headers, a later WriteHeader(401) must NOT drain body.
		wrapped.WriteHeader(http.StatusUnauthorized)
		if body.bytesRead != 0 {
			t.Fatalf("superfluous WriteHeader after Flush must not drain body: bytesRead=%d", body.bytesRead)
		}
	})

	t.Run("direct Flusher.Flush marks implicit wroteHeader", func(t *testing.T) {
		body := newCountingReadCloser(payload)
		req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1/v1/estimate", nil)
		req.Body = body
		req.ContentLength = int64(len(payload))

		base := newDeadlineRecorder()
		wrapped, _ := wrapEarlyErrorBodyDrain(base, req)

		f, ok := wrapped.(http.Flusher)
		if !ok {
			t.Fatalf("expected wrapped ResponseRecorder to implement http.Flusher")
		}
		f.Flush()
		if !base.Flushed {
			t.Fatalf("expected underlying Flush to be called")
		}
		wrapped.WriteHeader(http.StatusUnauthorized)
		if body.bytesRead != 0 {
			t.Fatalf("superfluous WriteHeader after direct Flush must not drain body: bytesRead=%d", body.bytesRead)
		}
	})
}
