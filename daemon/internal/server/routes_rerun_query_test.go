package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestRerunCLIQueryReachesDispatch(t *testing.T) {
	for _, cli := range []bool{true, false} {
		srv, err := New(Config{APIToken: testDesktopToken, CLIOnly: cli})
		if err != nil {
			t.Fatal(err)
		}
		rec := httptest.NewRecorder()
		req := httptest.NewRequest("POST", "http://127.0.0.1:48201/v1/jobs/job/rerun?resume=1&offline=1", strings.NewReader(""))
		req.RemoteAddr = "127.0.0.1:12345"
		srv.handleJobRerun(rec, req, requestAuthInfo{listenPort: 48201, desktopAuthenticated: true}, "job", true)
		want := http.StatusServiceUnavailable
		if !cli {
			want = http.StatusBadRequest
		}
		if rec.Code != want {
			t.Errorf("CLIOnly=%v: got %d want %d: %s", cli, rec.Code, want, rec.Body)
		}
		srv.Close()
	}
}
