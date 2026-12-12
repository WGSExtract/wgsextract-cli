//go:build windows

package server

import "os"

func statIdentity(info os.FileInfo) FileIdentity {
	ns := info.ModTime().UnixNano()
	return FileIdentity{
		Size:      info.Size(),
		MtimeNs:   ns,
		CtimeNs:   ns,
		IsRegular: info.Mode().IsRegular(),
	}
}

func freeDiskBytes(_ string) (uint64, bool) {
	return 0, false
}
