//go:build linux

package library

import (
	"bufio"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"syscall"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

type btrfsMount struct {
	mountPoint string
	device     string
}

type platformVolumeLookup struct {
	btrfsMounts []btrfsMount
}

func newPlatformVolumeLookup() *platformVolumeLookup {
	return &platformVolumeLookup{
		btrfsMounts: readLinuxBtrfsMounts(),
	}
}

// readLinuxBtrfsMounts parses /proc/self/mountinfo so distinct Btrfs subvolumes on the
// same backing block device deduplicate to one disk pool (matching disk_reservations.py).
func readLinuxBtrfsMounts() []btrfsMount {
	f, err := os.Open("/proc/self/mountinfo")
	if err != nil {
		return nil
	}
	defer f.Close()

	var mounts []btrfsMount
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		line := sc.Text()
		left, right, ok := strings.Cut(line, " - ")
		if !ok {
			continue
		}
		leftFields := strings.Fields(left)
		rightFields := strings.Fields(right)
		if len(leftFields) < 5 || len(rightFields) < 2 {
			continue
		}
		fsType := rightFields[0]
		if fsType != "btrfs" {
			continue
		}
		mp := unescapeMountInfoField(leftFields[4])
		dev := unescapeMountInfoField(rightFields[1])
		if mp != "" && dev != "" {
			mounts = append(mounts, btrfsMount{
				mountPoint: filepath.Clean(mp),
				device:     dev,
			})
		}
	}
	sort.Slice(mounts, func(i, j int) bool {
		return len(mounts[i].mountPoint) > len(mounts[j].mountPoint)
	})
	return mounts
}

func unescapeMountInfoField(s string) string {
	if !strings.ContainsRune(s, '\\') {
		return s
	}
	r := strings.NewReplacer(`\040`, " ", `\011`, "\t", `\012`, "\n", `\134`, `\`)
	return r.Replace(s)
}

func (l *platformVolumeLookup) usage(dirFD *os.File, path string, meta confined.FileMeta) (volumeUsage, error) {
	var st syscall.Statfs_t
	if err := syscall.Fstatfs(int(dirFD.Fd()), &st); err != nil {
		return volumeUsage{}, err
	}
	bsize := uint64(st.Bsize)
	freeBytes := uint64(st.Bavail) * bsize
	totalBytes := uint64(st.Blocks) * bsize

	volKey := fmt.Sprintf("device:%d", meta.Dev)
	for _, m := range l.btrfsMounts {
		if st.Type == 0x9123683e && isPathWithinRoot(path, m.mountPoint) {
			volKey = "btrfs:" + m.device
			break
		}
	}
	return volumeUsage{
		VolumeKey:  volKey,
		FreeBytes:  clampUint64ToInt64(freeBytes),
		TotalBytes: clampUint64ToInt64(totalBytes),
	}, nil
}

func clampUint64ToInt64(v uint64) int64 {
	const maxInt64 = 1<<63 - 1
	if v > maxInt64 {
		return maxInt64
	}
	return int64(v)
}
