//go:build linux

package jobs

import (
	"encoding/binary"
	"fmt"
	"os"
	"strconv"
	"strings"
	"sync"
	"unsafe"
)

var (
	linuxBootOnce   sync.Once
	linuxBootSec    uint64
	linuxClkTck     uint64
	linuxBootErr    error
	linuxNativeEndi binary.ByteOrder
)

func initLinuxBootInfo() error {
	linuxBootOnce.Do(func() {
		// Determine host endianness for parsing /proc/self/auxv.
		var test uint16 = 0x0102
		if *(*byte)(unsafe.Pointer(&test)) == 0x02 {
			linuxNativeEndi = binary.LittleEndian
		} else {
			linuxNativeEndi = binary.BigEndian
		}

		// Read AT_CLKTCK (key 17) from /proc/self/auxv; default to 100.
		linuxClkTck = 100
		if rawAux, err := os.ReadFile("/proc/self/auxv"); err == nil {
			wordSize := int(unsafe.Sizeof(uintptr(0)))
			step := wordSize * 2
			for i := 0; i+step <= len(rawAux); i += step {
				var key, val uint64
				if wordSize == 8 {
					key = linuxNativeEndi.Uint64(rawAux[i : i+8])
					val = linuxNativeEndi.Uint64(rawAux[i+8 : i+16])
				} else {
					key = uint64(linuxNativeEndi.Uint32(rawAux[i : i+4]))
					val = uint64(linuxNativeEndi.Uint32(rawAux[i+4 : i+8]))
				}
				if key == 0 {
					break
				}
				if key == 17 && val > 0 { // AT_CLKTCK
					linuxClkTck = val
					break
				}
			}
		}

		rawStat, err := os.ReadFile("/proc/stat")
		if err != nil {
			linuxBootErr = err
			return
		}
		for _, line := range strings.Split(string(rawStat), "\n") {
			if strings.HasPrefix(line, "btime ") {
				fields := strings.Fields(line)
				if len(fields) >= 2 {
					if v, perr := strconv.ParseUint(fields[1], 10, 64); perr == nil {
						linuxBootSec = v
						return
					}
				}
			}
		}
		linuxBootErr = fmt.Errorf("btime missing from /proc/stat")
	})
	return linuxBootErr
}

func processStartMicros(pid int) (int64, processStartStatus) {
	if pid <= 0 {
		return 0, processStartMissing
	}
	if err := initLinuxBootInfo(); err != nil {
		return 0, processStartAccessDenied
	}
	raw, err := os.ReadFile(fmt.Sprintf("/proc/%d/stat", pid))
	if err != nil {
		if os.IsNotExist(err) {
			return 0, processStartMissing
		}
		if os.IsPermission(err) {
			return 0, processStartAccessDenied
		}
		return 0, processStartMissing
	}
	text := string(raw)
	rparen := strings.LastIndexByte(text, ')')
	if rparen < 0 || rparen+2 >= len(text) {
		return 0, processStartMissing
	}
	fields := strings.Fields(text[rparen+2:])
	// Field 22 overall (starttime) is index 19 after the closing ')' of comm.
	if len(fields) <= 19 {
		return 0, processStartMissing
	}
	startTicks, err := strconv.ParseUint(fields[19], 10, 64)
	if err != nil {
		return 0, processStartMissing
	}
	createTimeSec := float64(linuxBootSec) + float64(startTicks)/float64(linuxClkTck)
	return int64(createTimeSec * 1_000_000), processStartOK
}
