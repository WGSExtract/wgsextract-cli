package server

import (
	"context"
	"errors"
	"net/http"
	"path/filepath"
	"reflect"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestNewMCPManagerPreservesAllowedRoots(t *testing.T) {
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name    string
		allowed []string
	}{
		{"nil_config_defaults_to_deny_all", nil},
		{"empty_config_denies_all", []string{}},
		{"nonempty_config_is_copied", []string{root}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv, err := New(Config{
				APIToken:          testDesktopToken,
				MCPEnabled:        true,
				PreflightAllowed:  tc.allowed,
				DetectNetworkCost: func() string { return "unconstrained" },
			})
			if err != nil {
				t.Fatal(err)
			}
			defer srv.Close()
			got := srv.MCPJobManager().Allowed()
			want := tc.allowed
			if want == nil {
				want = []string{}
			}
			if !reflect.DeepEqual(got, want) {
				t.Errorf("MCP Allowed() = %#v, want %#v", got, want)
			}
			pathErr := jobs.ValidateLookupPath("source", filepath.Join(root, "synthetic.vcf"), got)
			if len(want) == 0 {
				var requestErr *jobs.RequestError
				if !errors.As(pathErr, &requestErr) || requestErr.Status != http.StatusForbidden || requestErr.Code != "path_not_allowed" {
					t.Fatalf("path validation = %v, want path_not_allowed (403)", pathErr)
				}
			} else {
				if pathErr != nil {
					t.Fatal(pathErr)
				}
				tc.allowed[0] = t.TempDir()
				got[0] = t.TempDir()
				if actual := srv.MCPJobManager().Allowed(); !reflect.DeepEqual(actual, []string{root}) {
					t.Fatalf("manager roots changed through a copy: %#v", actual)
				}
			}
		})
	}
}

func TestNewMCPManagerPreservesUnrestrictedSuppliedManager(t *testing.T) {
	for _, native := range []bool{false, true} {
		name := "injected_mcp"
		if native {
			name = "cloned_native"
		}
		t.Run(name, func(t *testing.T) {
			mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{JobsDir: t.TempDir(), Allowed: nil}))
			if err != nil {
				t.Fatal(err)
			}
			defer mgr.Close(context.Background())
			cfg := Config{APIToken: testDesktopToken, MCPEnabled: true, DetectNetworkCost: func() string { return "unconstrained" }}
			if native {
				cfg.NativeJobManager = mgr
			} else {
				cfg.MCPJobManager = mgr
			}
			srv, err := New(cfg)
			if err != nil {
				t.Fatal(err)
			}
			defer srv.Close()
			got := srv.MCPJobManager().Allowed()
			if got != nil {
				t.Fatalf("MCP Allowed() = %#v, want unrestricted nil", got)
			}
			if err := jobs.ValidateLookupPath("source", filepath.Join(t.TempDir(), "synthetic.vcf"), got); err != nil {
				t.Fatal(err)
			}
		})
	}
}
