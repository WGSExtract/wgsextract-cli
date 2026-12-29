package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestRerunCLIQueryValidation(t *testing.T) {
	digest := strings.Repeat("a", 64)
	valid := []string{
		"", "resume=0", "resume=1", "offline=0", "offline=1",
		"review=0", "review=1", "allow_online_only=0", "allow_online_only=1",
		"allow_online_only=1&online_only_digest=" + digest,
		"resume=1&offline=1&allow_online_only=1&online_only_digest=" + digest,
		"review=1&allow_online_only=1&online_only_digest=" + digest,
	}
	invalid := []string{
		"full=1", "download=1", "allow_large_download=1", "plan=" + digest,
		"network=full", "resume=1&download=1", "resume=1&review=1",
		"online_only_digest=" + digest,
		"allow_online_only=0&online_only_digest=" + digest,
		"allow_online_only=1&online_only_digest=bad",
		"allow_online_only=1&online_only_digest=",
		"online_only_digest=", "resume=%ZZ", "resume=1;offline=1",
	}
	for _, key := range []string{"resume", "offline", "review", "allow_online_only"} {
		for _, value := range []string{"", "true", "2", "-1"} {
			invalid = append(invalid, key+"="+value)
		}
		invalid = append(invalid, key+"=1&"+key+"=1", key+"=0&"+key+"=1")
	}
	invalid = append(invalid, "allow_online_only=1&online_only_digest="+digest+"&online_only_digest="+digest)
	for _, cli := range []bool{true, false} {
		srv, err := New(Config{APIToken: testDesktopToken, CLIOnly: cli})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = srv.Close() })
		for _, query := range append(valid, invalid...) {
			for _, body := range []string{"", `{"resume":false}`} {
				rec := httptest.NewRecorder()
				req := httptest.NewRequest("POST", "http://127.0.0.1:48201/v1/jobs/job/rerun?"+query, strings.NewReader(body))
				req.RemoteAddr = "127.0.0.1:12345"
				srv.handleJobRerun(rec, req, requestAuthInfo{listenPort: 48201, desktopAuthenticated: true}, "job", true)
				want := http.StatusBadRequest
				for _, allowed := range valid {
					if query == allowed && ((cli && body == "") || (query == "" && body != "")) {
						want = http.StatusServiceUnavailable
					}
				}
				if rec.Code != want {
					t.Errorf("CLIOnly=%v query=%q body=%q: got %d want %d: %s", cli, query, body, rec.Code, want, rec.Body)
				}
			}
		}
	}
}

func TestRerunCLIQueryDispatchAndConsent(t *testing.T) {
	digest := strings.Repeat("a", 64)
	for _, tc := range []struct {
		name, query, kind, mode string
		wantPlan, wantPost      url.Values
		wantStatus              int
	}{
		{"default", "", "offline", "full", url.Values{}, url.Values{"offline": {"1"}}, http.StatusAccepted},
		{"offline-zero", "offline=0", "offline", "full", url.Values{}, url.Values{"offline": {"1"}}, http.StatusAccepted},
		{"resume", "resume=1&offline=1&allow_online_only=1&online_only_digest=" + digest, "offline", "full",
			url.Values{"allow_online_only": {"1"}, "online_only_digest": {digest}},
			url.Values{"resume": {"1"}, "offline": {"1"}, "allow_online_only": {"1"}, "online_only_digest": {digest}}, http.StatusAccepted},
		{"online-only", "allow_online_only=1&online_only_digest=" + digest, "offline", "full", url.Values{},
			url.Values{"offline": {"1"}, "allow_online_only": {"1"}, "online_only_digest": {digest}}, http.StatusAccepted},
		{"review", "review=1", "public-download", "low", url.Values{"download": {"1"}}, nil, http.StatusConflict},
		{"download-resume", "resume=1&offline=1", "public-download", "low", url.Values{}, nil, http.StatusConflict},
		{"download-blocked", "resume=1", "public-download", "off", url.Values{}, nil, http.StatusForbidden},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var gotPlan, gotPost url.Values
			var mu sync.Mutex
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				mu.Lock()
				defer mu.Unlock()
				if r.Method == http.MethodGet {
					gotPlan = r.URL.Query()
					var plan jobs.RerunDescription = &jobs.OfflineRerun{Kind: tc.kind}
					if tc.kind == "public-download" {
						plan = &jobs.DownloadRerun{
							Kind: tc.kind, Plan: digest, Origins: []string{"https://example.org"},
							Files: []string{"ref.fa.gz"}, Folders: []string{"reference"}, DownloadBytes: nil,
						}
					}
					_ = json.NewEncoder(w).Encode(plan)
				} else {
					gotPost = r.URL.Query()
					w.WriteHeader(http.StatusAccepted)
					_, _ = w.Write([]byte(`{"id":"new-job"}`))
				}
			}))
			defer upstream.Close()
			upURL, _ := url.Parse(upstream.URL)
			stateDir := t.TempDir()
			mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
				JobsDir: filepath.Join(stateDir, "jobs"), Allowed: []string{stateDir},
				Spawner: &recordingWorkerSpawner{}, DesktopDataDir: filepath.Join(stateDir, "desktop"),
				ServerActivityDir: filepath.Join(stateDir, "activity"),
			}))
			if err != nil {
				t.Fatal(err)
			}
			defer mgr.Close(context.Background())
			srv, err := New(Config{
				NativeJobManager: mgr,
				APIToken:         testDesktopToken, CLIOnly: true, UpstreamURL: upURL, UpstreamToken: "upstream-token",
				EffectiveNetworkMode: func() string { return tc.mode },
			})
			if err != nil {
				t.Fatal(err)
			}
			defer srv.Close()
			ts, _ := startDesktopTestServer(t, srv)
			resp, body := doRawJSON(t, ts.Client(), http.MethodPost, ts.URL+"/v1/jobs/job/rerun?"+tc.query, nil,
				map[string]string{"Authorization": "Bearer " + testDesktopToken})
			if resp.StatusCode != tc.wantStatus {
				t.Fatalf("got %d want %d: %s", resp.StatusCode, tc.wantStatus, body)
			}
			mu.Lock()
			plan, post := gotPlan, gotPost
			mu.Unlock()
			if !reflect.DeepEqual(plan, tc.wantPlan) || !reflect.DeepEqual(post, tc.wantPost) {
				t.Fatalf("plan=%v post=%v; want plan=%v post=%v", plan, post, tc.wantPlan, tc.wantPost)
			}
			if tc.wantStatus == http.StatusConflict {
				var reply struct {
					Consent struct{ Approval string }
				}
				if err := json.Unmarshal(body, &reply); err != nil || reply.Consent.Approval == "" {
					t.Fatalf("missing approval ticket: %s (%v)", body, err)
				}
				resp, body = doRawJSON(t, ts.Client(), http.MethodPost, ts.URL+"/v1/jobs/job/rerun", map[string]any{
					"resume": tc.name == "download-resume", "review": tc.name == "review", "approval": reply.Consent.Approval,
				}, map[string]string{"Authorization": "Bearer " + testDesktopToken})
				mu.Lock()
				post = gotPost
				mu.Unlock()
				if resp.StatusCode != http.StatusAccepted || post.Get("download") != "1" || post.Get("network") != "low" || post.Get("plan") != digest || post.Get("allow_large_download") != "1" {
					t.Fatalf("approved dispatch: status=%d query=%v body=%s", resp.StatusCode, post, body)
				}
			}
		})
	}
}
