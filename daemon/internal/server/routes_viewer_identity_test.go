package server

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestViewerTrackAlreadySeenRequiresCompleteIdentity(t *testing.T) {
	full := confined.FileMeta{Dev: 17, Ino: 42, Ino128: "20614310289346718769086466"}
	collision := full
	collision.Ino128 = "20614310289346718769086467"
	alias := full
	alias.Ino = 99 // The complete ID and legacy index are independent on ReFS.
	unavailable := full
	unavailable.Ino128, unavailable.Ino128Unavailable = "", true
	legacy := confined.FileMeta{Dev: 17, Ino: 42}
	for _, tc := range []struct {
		name              string
		previous, current confined.FileMeta
		err               error
		wantSeen          bool
	}{
		{name: "distinct full IDs sharing a legacy index", previous: full, current: collision},
		{name: "same full ID", previous: full, current: full, wantSeen: true},
		{name: "same full ID with a different legacy index", previous: full, current: alias, wantSeen: true},
		{name: "unavailable full ID", previous: unavailable, current: unavailable},
		{name: "legacy ID cannot prove full ID", previous: legacy, current: full},
		{name: "unchanged legacy identity", previous: legacy, current: legacy, wantSeen: true},
		{name: "metadata error", previous: full, current: full, err: os.ErrPermission},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			previous, current := filepath.Join(dir, "Sample.bed"), filepath.Join(dir, "sample.bed")
			original := statViewerTrack
			t.Cleanup(func() { statViewerTrack = original })
			statViewerTrack = func(path string, follow bool) (confined.FileMeta, error) {
				if !follow {
					t.Fatal("track alias lookup must follow links as before")
				}
				if path == previous {
					return tc.previous, nil
				}
				if path != current {
					t.Fatalf("unexpected lookup %q", path)
				}
				return tc.current, tc.err
			}
			seen := map[string][]string{}
			if viewerTrackAlreadySeen(seen, previous) {
				t.Fatal("first track was already seen")
			}
			if got := viewerTrackAlreadySeen(seen, current); got != tc.wantSeen {
				t.Fatalf("case-colliding track already seen = %v, want %v", got, tc.wantSeen)
			}
			if !viewerTrackAlreadySeen(seen, current) {
				t.Fatal("repeated track path was not remembered")
			}
		})
	}
}
