//go:build !windows

package server

import (
	"os"
	"syscall"
)

func statIdentity(info os.FileInfo) FileIdentity {
	id := FileIdentity{
		Size:      info.Size(),
		MtimeNs:   info.ModTime().UnixNano(),
		CtimeNs:   info.ModTime().UnixNano(),
		IsRegular: info.Mode().IsRegular(),
	}
	if st, ok := info.Sys().(*syscall.Stat_t); ok && st != nil {
		id.Dev = uint64(st.Dev)
		id.Ino = uint64(st.Ino)
		id.MtimeNs = statMtimeNs(st)
		id.CtimeNs = statCtimeNs(st)
	}
	return id
}

func freeDiskBytes(dir string) (uint64, bool) {
	if dir == "" {
		return 0, false
	}
	var st syscall.Statfs_t
	if err := syscall.Statfs(dir, &st); err != nil {
		return 0, false
	}
	return uint64(st.Bavail) * uint64(st.Bsize), true
}
