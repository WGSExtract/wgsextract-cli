//go:build windows

package viewer

import (
	"encoding/binary"
	"os"
	"syscall"
	"unsafe"
)

// FSCTL_READ_FILE_USN_DATA reads the change-journal sequence from the confined
// handle without reading file data. ReFS uses the v3 record's 128-bit file IDs.
func fileUSN(f *os.File) (uint64, bool) {
	const readFileUSNData = 0x000900eb
	// METHOD_NEITHER requires aligned input as well as aligned output.
	// A byte-array request can fail with ERROR_INVALID_USER_BUFFER (1784).
	var versions [1]uint64
	request := unsafe.Slice((*byte)(unsafe.Pointer(&versions[0])), 4)
	binary.LittleEndian.PutUint16(request[:2], 2)
	binary.LittleEndian.PutUint16(request[2:], 3)
	var backing [128]uint64
	record := unsafe.Slice((*byte)(unsafe.Pointer(&backing[0])), int(unsafe.Sizeof(backing)))
	var returned uint32
	err := syscall.DeviceIoControl(syscall.Handle(f.Fd()), readFileUSNData, &request[0], uint32(len(request)), &record[0], uint32(len(record)), &returned, nil)
	if err != nil || returned > uint32(len(record)) {
		return 0, false
	}
	return parseFileUSNRecord(record[:returned])
}

func parseFileUSNRecord(record []byte) (uint64, bool) {
	if len(record) < 8 {
		return 0, false
	}
	length := binary.LittleEndian.Uint32(record[:4])
	if length > uint32(len(record)) {
		return 0, false
	}
	var offset uint32
	switch binary.LittleEndian.Uint16(record[4:6]) {
	case 2:
		offset = 24
	case 3:
		offset = 40
	default:
		return 0, false
	}
	if length < offset+8 {
		return 0, false
	}
	usn := binary.LittleEndian.Uint64(record[offset : offset+8])
	return usn, usn != 0
}
