package server

import (
	"fmt"
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestProbeContentMetadataFallbackStable(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.toml")
	if err := os.WriteFile(path, []byte("setting = 'value'\n"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, failure := range []error{confined.ErrOnlineOnly, confined.ErrOutsideRoot, confined.ErrSymlink, os.ErrPermission} {
		t.Run(failure.Error(), func(t *testing.T) {
			reader := func(string) ([]byte, bool, error) { return nil, false, fmt.Errorf("probe: %w", failure) }
			first := contentPathStampWithReader(path, reader)
			second := contentPathStampWithReader(path, reader)
			want := statPathStamp(path)
			if first != want || second != want || first.ReadFailure != 0 || first.Digest != ([32]byte{}) {
				t.Fatalf("metadata fallback unstable: first=%+v second=%+v want=%+v", first, second, want)
			}
		})
	}
}
