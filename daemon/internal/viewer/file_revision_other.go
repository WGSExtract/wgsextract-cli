//go:build !windows

package viewer

import "os"

// Unix uses ctime as its normal write discriminator; same-kernel-tick changes
// can still collide. Whole-second timestamps use a bounded fingerprint.
func fileUSN(_ *os.File) (uint64, bool) { return 0, false }
