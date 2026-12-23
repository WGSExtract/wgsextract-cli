package server

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testhome"
)

func TestMain(m *testing.M) {
	os.Exit(testhome.Run(m.Run, jobs.DefaultServerActivityDir))
}

// testManagerOptions keeps activity outside user defaults while preserving explicit
// directories used by tests of shared admission or workspace leases.
func testManagerOptions(t *testing.T, opts jobs.ManagerOptions) jobs.ManagerOptions {
	t.Helper()
	if opts.ServerActivityDir == "" {
		opts.ServerActivityDir = t.TempDir()
	}
	if opts.DesktopDataDir == "" {
		opts.DesktopDataDir = filepath.Join(t.TempDir(), "desktop")
	}
	return opts
}
