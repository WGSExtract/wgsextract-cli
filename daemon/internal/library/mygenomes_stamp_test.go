package library

import (
	"context"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"os"
	"path/filepath"
	"testing"
)

func TestReadConfinedChildBytesPreservesKernelStamp(t *testing.T) {
	root := realTempDir(t)
	name := "state.json"
	content := []byte(`{"sample":"synthetic"}`)
	if err := os.WriteFile(filepath.Join(root, name), content, 0600); err != nil {
		t.Fatal(err)
	}
	parent, err := confined.OpenDirNoFollow(root)
	if err != nil {
		t.Fatal(err)
	}
	defer parent.Close()
	meta, err := confined.StatChildNoFollow(parent, name)
	if err != nil {
		t.Fatal(err)
	}
	for _, online := range []bool{false, true} {
		data, stamp, gotOnline, exists, err := readConfinedChildBytes(context.Background(), parent, root, name, 1024, func(context.Context, string) (bool, error) { return online, nil })
		if err != nil || !exists || gotOnline != online {
			t.Fatalf("read result: %v %v %v", err, exists, gotOnline)
		}
		if !online && string(data) != string(content) {
			t.Fatalf("content=%q", data)
		}
		if stamp != stampFromMeta(meta) {
			t.Fatalf("online=%v: dropped kernel identity: got %+v want %+v", online, stamp, stampFromMeta(meta))
		}
	}
}
