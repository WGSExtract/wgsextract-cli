package server_test

import (
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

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
