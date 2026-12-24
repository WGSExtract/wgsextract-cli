package confined

import (
	"encoding/binary"
	"math/big"
	"syscall"
)

type fileIdInfo struct {
	VolumeSerialNumber uint64
	FileId             [16]byte
}

func (idInfo fileIdInfo) identity(dev, ino uint64, success bool, queryErr error) (uint64, uint64, string, bool) {
	// Match windows_no_reparse.py's unsupported FileIdInfo errors. Only on
	// those volumes is the by-handle index the complete identity.
	if !success {
		const (
			invalidFunction  = syscall.Errno(1)
			notSupported     = syscall.Errno(50)
			invalidParameter = syscall.Errno(87)
		)
		switch queryErr {
		case invalidFunction, notSupported, invalidParameter:
			return dev, ino, "", dev == 0 || ino == 0
		default:
			return dev, ino, "", true
		}
	}
	if idInfo.VolumeSerialNumber == 0 {
		return dev, ino, "", true
	}
	// CPython uses the full volume serial. Preserve main's NTFS index and
	// disk-cache representation when that index is the complete file ID.
	dev = idInfo.VolumeSerialNumber
	lo := binary.LittleEndian.Uint64(idInfo.FileId[:8])
	hi := binary.LittleEndian.Uint64(idInfo.FileId[8:])
	if lo == 0 && hi == 0 {
		return dev, ino, "", true
	}
	if hi == 0 {
		return dev, lo, "", false
	}
	fullID := new(big.Int).SetUint64(hi)
	fullID.Lsh(fullID, 64)
	fullID.Or(fullID, new(big.Int).SetUint64(lo))
	return dev, ino, fullID.String(), false
}
