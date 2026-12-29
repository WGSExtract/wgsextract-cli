//go:build linux

package library

import (
	"fmt"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"os"
	"syscall"
	"testing"
)

func TestVolumeLookupDoesNotApplyOuterBtrfsToOtherFilesystem(t *testing.T) {
	root := realTempDir(t)
	fd, err := os.Open(root)
	if err != nil {
		t.Fatal(err)
	}
	defer fd.Close()
	var st syscall.Statfs_t
	if err := syscall.Fstatfs(int(fd.Fd()), &st); err != nil {
		t.Fatal(err)
	}
	if st.Type == 0x9123683e {
		t.Skip("test requires non-Btrfs directory")
	}
	lookup := platformVolumeLookup{btrfsMounts: []btrfsMount{{mountPoint: root, device: "outer-device"}}}
	got, err := lookup.usage(fd, root, confined.FileMeta{Dev: 42})
	if err != nil || got.VolumeKey != fmt.Sprint("device:42") {
		t.Fatalf("non-Btrfs mount grouped into outer device: %+v, %v", got, err)
	}
}
