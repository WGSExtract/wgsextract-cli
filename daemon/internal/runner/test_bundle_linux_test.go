//go:build linux

package runner

import (
	"bytes"
	"path/filepath"
	"testing"
)

func TestBundleTestCLIFailsWhenLogIsFull(t *testing.T) {
	root := t.TempDir()
	bundle := filepath.Join(root, "bundle")
	createMinimalValidBundle(t, bundle)
	var out, errs bytes.Buffer
	code := RunBundleTestCLI(t.Context(), []string{"--dry-run", "--action", "run", "--workspace", filepath.Join(root, "workspace"), "--report", filepath.Join(root, "report.json"), "--log", "/dev/full", bundle}, &out, &errs, nil)
	if code == 0 {
		t.Fatalf("success despite failed log: %s", out.String())
	}
}
