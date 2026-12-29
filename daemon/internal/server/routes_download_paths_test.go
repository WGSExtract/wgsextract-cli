package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestPublicDownloadResourcePaths(t *testing.T) {
	t.Parallel()
	stub := &stubParityPreflight{downloadReviewPlan: &jobs.DownloadRerun{Kind: "public-download", Plan: strings.Repeat("a", 64), Origins: []string{}, Files: []string{}, Folders: []string{}}}
	mode := "full"
	_, ts, _, _, _ := startParityTestServer(t, stub, &recordingWorkerSpawner{}, []string{t.TempDir()}, "", &mode, false, false)
	headers := map[string]string{auth.APITokenHeader: testDesktopToken}
	for _, tc := range []struct {
		path, kind, id string
		status         int
		code, correct  string
	}{
		{"/v1/ref/downloads", "reference", "hs38", 200, "", ""},
		{"/v1/data/downloads", "resource", "clinvar", 200, "", ""},
		{"/v1/data/downloads", "analysis", "health/pgs", 200, "", ""},
		{"/v1/data/downloads", "example", "example", 200, "", ""},
		{"/v1/data/downloads", "reference", "hs38", 400, "use_ref_downloads", "/v1/ref/downloads"},
		{"/v1/ref/downloads", "resource", "clinvar", 400, "use_data_downloads", "/v1/data/downloads"},
		{"/v1/ref/downloads", "analysis", "health/pgs", 400, "use_data_downloads", "/v1/data/downloads"},
		{"/v1/ref/downloads", "example", "example", 400, "use_data_downloads", "/v1/data/downloads"},
		{"/v1/data/downloads", "typo", "example", 400, "usage", ""},
		{"/v1/ref/downloads", "typo", "example", 400, "usage", ""},
		{"/v1/downloads", "resource", "clinvar", 404, "", ""},
	} {
		t.Run(tc.path+"/"+tc.kind, func(t *testing.T) {
			status, body := doParityRequest(t, http.MethodPost, ts.URL+tc.path, map[string]any{"kind": tc.kind, "id": tc.id}, headers)
			if status != tc.status {
				t.Fatalf("got %d %v, want %d", status, body, tc.status)
			}
			if tc.code != "" {
				e, _ := body["error"].(map[string]any)
				if e["code"] != tc.code || !strings.Contains(fmt.Sprint(e["message"]), tc.correct) {
					t.Fatalf("wrong routing error: %v", body)
				}
			}
		})
	}
}

func TestDesktopDownloadUpstreamResourcePaths(t *testing.T) {
	t.Parallel()
	for _, kind := range []string{"reference", "resource", "analysis", "example", "example-tag", "example-all"} {
		t.Run(kind, func(t *testing.T) {
			want := "/v1/data/downloads"
			if kind == "reference" {
				want = "/v1/ref/downloads"
			}
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != want || r.Method != http.MethodPost {
					t.Errorf("got %s %s, want POST %s", r.Method, r.URL.Path, want)
				}
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(`{"kind":"public-download","plan":"p","files":[],"folders":[],"origins":[],"download_bytes":null}`))
			}))
			defer upstream.Close()
			u, err := url.Parse(upstream.URL)
			if err != nil {
				t.Fatal(err)
			}
			s := &Server{upstreamClient: upstream.Client()}
			_, herr := s.reviewPublicDownloadPlan(context.Background(), testWorkspaceView(t, workspaceSnapshot{upstream: u}), refServerCaps{}, map[string]any{"kind": kind})
			if herr != nil {
				t.Fatal(herr)
			}
		})
	}
}

func TestDesktopDownloadReviewBytes(t *testing.T) {
	plan := &jobs.DownloadRerun{Kind: "public-download", Plan: "p", Origins: []string{"o"}, Files: []string{"f"}, Folders: []string{"d"}}
	got, err := json.Marshal(desktopDownloadReview(plan, "blocked", ""))
	if err != nil || string(got) != `{"download_bytes":null,"files":["f"],"folders":["d"],"kind":"public-download","mode":"blocked","origins":["o"],"plan":"p"}` {
		t.Fatalf("blocked=%s err=%v", got, err)
	}
	plan.Licences = &[]string{"CC0"}
	plan.DownloadBytes = new(float64(123))
	got, err = json.Marshal(desktopDownloadReview(plan, "full", "ticket"))
	if err != nil || string(got) != `{"approval":"ticket","download_bytes":123,"files":["f"],"folders":["d"],"kind":"public-download","licences":["CC0"],"mode":"full","origins":["o"],"plan":"p"}` {
		t.Fatalf("review=%s err=%v", got, err)
	}
}

func TestUpstreamPlansRejectDesktopFields(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"kind":"public-download","plan":%q,"files":["f"],"folders":["d"],"origins":["o"],"download_bytes":null,"mode":"blocked"}`, strings.Repeat("a", 64))
	}))
	defer upstream.Close()
	u, err := url.Parse(upstream.URL)
	if err != nil {
		t.Fatal(err)
	}
	s := &Server{upstreamClient: upstream.Client()}
	s.cfg.UpstreamResponseHeaderTimeout = 5 * time.Second
	ws := testWorkspaceView(t, workspaceSnapshot{upstream: u})
	if _, err := s.readUpstreamRerunPlan(t.Context(), ws, "/v1/jobs/j/rerun", ""); err == nil {
		t.Fatal("accepted desktop mode in a public rerun plan")
	}
	if _, err := s.reviewPublicDownloadPlan(t.Context(), ws, refServerCaps{}, map[string]any{"kind": "analysis"}); err == nil {
		t.Fatal("accepted desktop mode in a public download plan")
	}
}
