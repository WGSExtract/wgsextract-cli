//go:build linux

package runner

import (
	"bytes"
	"os"
	"strconv"
	"strings"
)

func listProcesses() ([]procEntry, bool) {
	entries, err := os.ReadDir("/proc")
	if err != nil {
		return nil, false
	}
	out := make([]procEntry, 0, len(entries))
	for _, de := range entries {
		if !de.IsDir() {
			continue
		}
		name := de.Name()
		if len(name) == 0 || name[0] < '0' || name[0] > '9' {
			continue
		}
		pid, err := strconv.Atoi(name)
		if err != nil || pid <= 0 {
			continue
		}
		raw, err := os.ReadFile("/proc/" + name + "/stat")
		if err != nil {
			continue
		}
		idx := bytes.LastIndexByte(raw, ')')
		if idx < 0 || idx+2 >= len(raw) {
			continue
		}
		fields := strings.Fields(string(raw[idx+2:]))
		if len(fields) < 4 {
			continue
		}
		state := fields[0]
		ppid, err1 := strconv.Atoi(fields[1])
		pgid, err2 := strconv.Atoi(fields[2])
		if err1 != nil || err2 != nil {
			continue
		}
		out = append(out, procEntry{
			pid:    pid,
			ppid:   ppid,
			pgid:   pgid,
			zombie: state == "Z" || state == "X",
		})
	}
	return out, true
}

func isDirectChildRunning(pid int) bool {
	raw, err := os.ReadFile("/proc/" + strconv.Itoa(pid) + "/stat")
	if err != nil {
		return false
	}
	idx := bytes.LastIndexByte(raw, ')')
	if idx < 0 || idx+2 >= len(raw) {
		return false
	}
	fields := strings.Fields(string(raw[idx+2:]))
	if len(fields) < 1 {
		return false
	}
	return fields[0] != "Z" && fields[0] != "X"
}
