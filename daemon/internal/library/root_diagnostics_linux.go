package library

import (
	"context"
	"strings"
)

func mountedFilesystemRoot(_ context.Context, path string) bool {
	data, err := readLinuxMountinfo()
	if err != nil {
		return false
	}
	for line := range strings.SplitSeq(string(data), "\n") {
		fields := strings.Fields(line)
		// Field 4 is the mounted subtree; a bind of a subfolder doesn't count.
		if len(fields) >= 6 && fields[3] == "/" && unescapeMountPath(fields[4]) == path {
			return true
		}
	}
	return false
}
