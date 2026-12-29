package server

import (
	"bufio"
	"fmt"
	"io"
	"net"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestLimitListenerCapsConnectionsAndUnblocksOnClose(t *testing.T) {
	rawLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	ln := LimitListener(rawLn, 2)
	defer ln.Close()

	accepted := make(chan net.Conn, 4)
	acceptErr := make(chan error, 1)
	go func() {
		for {
			c, aerr := ln.Accept()
			if aerr != nil {
				acceptErr <- aerr
				return
			}
			accepted <- c
		}
	}()

	c1, err := net.Dial("tcp", ln.Addr().String())
	if err != nil {
		t.Fatalf("dial 1: %v", err)
	}
	defer c1.Close()
	c2, err := net.Dial("tcp", ln.Addr().String())
	if err != nil {
		t.Fatalf("dial 2: %v", err)
	}
	defer c2.Close()

	s1 := <-accepted
	s2 := <-accepted

	// 3rd connection must NOT be accepted while 2 slots are occupied.
	c3, err := net.Dial("tcp", ln.Addr().String())
	if err != nil {
		t.Fatalf("dial 3: %v", err)
	}
	defer c3.Close()

	select {
	case unexpected := <-accepted:
		unexpected.Close()
		t.Fatal("3rd connection was accepted while 2 slots were still held")
	case <-time.After(100 * time.Millisecond):
	}

	// Closing s1 twice must release only one slot, admitting c3.
	_ = s1.Close()
	_ = s1.Close()

	var s3 net.Conn
	select {
	case s3 = <-accepted:
	case <-time.After(2 * time.Second):
		t.Fatal("3rd connection was not accepted after releasing a slot")
	}

	// Now 2 slots are occupied again (s2 and s3). Closing ln must unblock Accept immediately.
	if err := ln.Close(); err != nil {
		t.Fatalf("ln.Close: %v", err)
	}
	select {
	case err := <-acceptErr:
		if err == nil {
			t.Fatal("expected non-nil Accept error after Close")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("Accept deadlocked after Close with all slots occupied")
	}
	_ = s2.Close()
	_ = s3.Close()
}

func TestRemoteListenerEnforcesConnectionHeaderIdleLimitsWithoutBreakingSSE(t *testing.T) {
	t.Run("max_connections", func(t *testing.T) {
		release := make(chan struct{})
		var inFlight atomic.Int32
		var maxSeen atomic.Int32
		entered := make(chan struct{}, 4)

		rl := NewRemoteListener(RemoteListenerOptions{
			GetDesktopPort: func() int { return 0 },
			BindHosts:      []string{"127.0.0.1"},
			DiscoverAddresses: func(_ []string) (DiscoveredRemoteAddresses, error) {
				return DiscoveredRemoteAddresses{}, nil
			},
			MaxConnections: 2,
			Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				cur := inFlight.Add(1)
				for {
					prev := maxSeen.Load()
					if cur <= prev || maxSeen.CompareAndSwap(prev, cur) {
						break
					}
				}
				entered <- struct{}{}
				<-release
				inFlight.Add(-1)
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte("ok"))
			}),
		})
		defer rl.Stop()

		status, herr := rl.Sync(RemoteListenerSyncOptions{Enabled: true})
		if herr != nil || !status.Listening {
			t.Fatalf("Sync failed: status=%+v err=%v", status, herr)
		}
		target := fmt.Sprintf("http://127.0.0.1:%d/slow", status.Port)

		var wg sync.WaitGroup
		errs := make(chan error, 3)
		for i := 0; i < 3; i++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
				resp, err := client.Get(target)
				if err != nil {
					errs <- err
					return
				}
				_, _ = io.Copy(io.Discard, resp.Body)
				_ = resp.Body.Close()
			}()
		}

		// Exactly 2 requests enter the handler while 3rd waits on the connection cap.
		<-entered
		<-entered
		select {
		case <-entered:
			t.Fatal("3rd request entered handler despite MaxConnections=2")
		case <-time.After(100 * time.Millisecond):
		}
		if got := maxSeen.Load(); got > 2 {
			t.Fatalf("max concurrent requests = %d, want <= 2", got)
		}

		close(release)
		wg.Wait()
		close(errs)
		for err := range errs {
			t.Fatalf("request failed: %v", err)
		}
	})

	t.Run("read_header_timeout_idle_timeout_max_header_and_sse", func(t *testing.T) {
		rl := NewRemoteListener(RemoteListenerOptions{
			GetDesktopPort: func() int { return 0 },
			BindHosts:      []string{"127.0.0.1"},
			DiscoverAddresses: func(_ []string) (DiscoveredRemoteAddresses, error) {
				return DiscoveredRemoteAddresses{}, nil
			},
			ReadHeaderTimeout: 150 * time.Millisecond,
			IdleTimeout:       180 * time.Millisecond,
			MaxHeaderBytes:    2048,
			MaxConnections:    8,
			Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/events" {
					w.Header().Set("Content-Type", "text/event-stream")
					w.WriteHeader(http.StatusOK)
					flusher, _ := w.(http.Flusher)
					for i := 0; i < 3; i++ {
						_, _ = fmt.Fprintf(w, "data: tick-%d\n\n", i)
						if flusher != nil {
							flusher.Flush()
						}
						// Sleep longer than ReadHeaderTimeout + IdleTimeout total
						// to verify no server WriteTimeout kills SSE streams.
						time.Sleep(110 * time.Millisecond)
					}
					return
				}
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte("ok"))
			}),
		})
		defer rl.Stop()

		status, herr := rl.Sync(RemoteListenerSyncOptions{Enabled: true})
		if herr != nil || !status.Listening {
			t.Fatalf("Sync failed: status=%+v err=%v", status, herr)
		}
		addr := fmt.Sprintf("127.0.0.1:%d", status.Port)

		// 1. Slowloris partial header is closed by ReadHeaderTimeout.
		slowConn, err := net.Dial("tcp", addr)
		if err != nil {
			t.Fatalf("dial slow: %v", err)
		}
		defer slowConn.Close()
		_, _ = slowConn.Write([]byte("GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n"))
		_ = slowConn.SetReadDeadline(time.Now().Add(2 * time.Second))
		buf := make([]byte, 64)
		if _, err := slowConn.Read(buf); err != io.EOF {
			t.Fatal("expected slow partial-header connection to be closed by ReadHeaderTimeout")
		}

		// 2. Idle keep-alive connection is closed after IdleTimeout.
		idleConn, err := net.Dial("tcp", addr)
		if err != nil {
			t.Fatalf("dial idle: %v", err)
		}
		defer idleConn.Close()
		_, _ = fmt.Fprintf(idleConn, "GET / HTTP/1.1\r\nHost: %s\r\nConnection: keep-alive\r\n\r\n", addr)
		br := bufio.NewReader(idleConn)
		resp, err := http.ReadResponse(br, nil)
		if err != nil {
			t.Fatalf("read keep-alive response: %v", err)
		}
		_, _ = io.Copy(io.Discard, resp.Body)
		_ = resp.Body.Close()
		_ = idleConn.SetReadDeadline(time.Now().Add(2 * time.Second))
		if _, err := br.ReadByte(); err != io.EOF {
			t.Fatal("expected idle keep-alive connection to be closed by IdleTimeout")
		}

		// 3. Oversized request headers are rejected with 431.
		req, err := http.NewRequest(http.MethodGet, "http://"+addr+"/", nil)
		if err != nil {
			t.Fatalf("new request: %v", err)
		}
		req.Header.Set("X-Large", strings.Repeat("a", 8192))
		client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
		bigResp, err := client.Do(req)
		if err != nil {
			t.Fatalf("oversized header request: %v", err)
		}
		_, _ = io.Copy(io.Discard, bigResp.Body)
		_ = bigResp.Body.Close()
		if bigResp.StatusCode != http.StatusRequestHeaderFieldsTooLarge {
			t.Fatalf("oversized header status = %d, want 431", bigResp.StatusCode)
		}

		// 4. Long-lived SSE stream (330ms > ReadHeaderTimeout 150ms and IdleTimeout 180ms)
		// completes intact without being aborted.
		sseResp, err := client.Get("http://" + addr + "/events")
		if err != nil {
			t.Fatalf("SSE request failed: %v", err)
		}
		body, err := io.ReadAll(sseResp.Body)
		_ = sseResp.Body.Close()
		if err != nil {
			t.Fatalf("read SSE body: %v", err)
		}
		want := "data: tick-0\n\ndata: tick-1\n\ndata: tick-2\n\n"
		if string(body) != want {
			t.Fatalf("SSE body = %q, want %q", string(body), want)
		}
	})
}
