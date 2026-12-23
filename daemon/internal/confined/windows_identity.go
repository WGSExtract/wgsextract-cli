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
			return dev, ino, "", false
		default:
			return dev, ino, "", true
		}
	}
	var ino128 string
	ino128Unavailable := true
	if idInfo.VolumeSerialNumber != 0 {
		// FILE_ID_128 is a little-endian unsigned integer, unlike the legacy file index.
		fullID := new(big.Int).SetUint64(binary.LittleEndian.Uint64(idInfo.FileId[8:]))
		fullID.Lsh(fullID, 64)
		fullID.Or(fullID, new(big.Int).SetUint64(binary.LittleEndian.Uint64(idInfo.FileId[:8])))
		ino128 = fullID.String()
		ino128Unavailable = false
		// Match CPython 3.12+ os.stat(path).st_dev (64-bit NTFS VolumeSerialNumber from FileIdInfo).
		dev = idInfo.VolumeSerialNumber
		if idInfo.FileId[8]|idInfo.FileId[9]|idInfo.FileId[10]|idInfo.FileId[11]|idInfo.FileId[12]|idInfo.FileId[13]|idInfo.FileId[14]|idInfo.FileId[15] == 0 {
			if idLo := binary.LittleEndian.Uint64(idInfo.FileId[:8]); idLo != 0 {
				ino = idLo
			}
		}
	}
	return dev, ino, ino128, ino128Unavailable
}
