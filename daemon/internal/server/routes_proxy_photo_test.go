package server

import (
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
)

func TestNextPhotoContentErrorShape(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/html")
		w.Write([]byte("not a photo"))
	}))
	defer upstream.Close()
	u, _ := url.Parse(upstream.URL)
	srv, err := New(Config{APIToken: testDesktopToken, UpstreamURL: u, UpstreamToken: "secret"})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)
	resp, body := doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/api/next/people/"+strings.Repeat("a", 32)+"/photo", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != 502 || body["code"] != "upstream_proxy_error" {
		t.Fatalf("Next error: status=%d body=%v", resp.StatusCode, body)
	}
}
