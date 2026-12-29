//go:build !windows

package viewer

import "os"

// Unix nanosecond ctime is the write revision; coarse timestamps use a bounded
// fingerprint in readFileRevision.
func fileUSN(_ *os.File) (uint64, bool) { return 0, false }
