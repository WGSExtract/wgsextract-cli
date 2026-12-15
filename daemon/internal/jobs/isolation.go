package jobs

import (
	"crypto/rand"
	"fmt"
	"path/filepath"
	"strings"
)

// Operations that write fixed (non-sample-stemmed) report filenames inside outdir
// or produce per-person saved report artifacts verified by /v1/jobs?source=... .
// Matches ALWAYS_ISOLATED_RUN_PREFIXES in src/wgsextract_cli/server/job_paths.py.
var alwaysIsolatedRunOps = map[string]struct{}{
	"ancestry/admixture":  {},
	"ancestry/relate":     {},
	"extract/hirisplex-s": {},
	"lineage/y":           {},
	"lineage/mt":          {},
	"lineage/y-str":       {},
}

var autoIsolatedRunPrefixes = []string{
	"ancestry",
	"batch",
	"convert",
	"dfasta",
	"hirisplex",
	"relate",
	"yfull",
}

// IsAlwaysIsolatedRunOp reports whether op always needs an isolated per-run
// output directory when the caller omits an explicit outdir.
func IsAlwaysIsolatedRunOp(op string) bool {
	_, ok := alwaysIsolatedRunOps[op]
	return ok
}

// NeedsPreGeneratedJobID reports whether a submission or estimate needs a
// UUIDv4 job ID before PrepareSubmission so Python can isolate its default outdir.
func NeedsPreGeneratedJobID(op string, origin *JobOrigin) bool {
	if IsAlwaysIsolatedRunOp(op) {
		return true
	}
	if origin != nil {
		switch origin.Surface {
		case "guided", "batch", "person":
			return true
		}
	}
	return false
}

// HasAutoIsolatedOutdir reports whether outdir ends in a server-generated
// <prefix>-<origJobID> directory segment for origJobID.
func HasAutoIsolatedOutdir(origJobID, outdir string) bool {
	if origJobID == "" || outdir == "" {
		return false
	}
	base := filepath.Base(filepath.Clean(outdir))
	for _, prefix := range autoIsolatedRunPrefixes {
		if base == prefix+"-"+origJobID {
			return true
		}
	}
	return false
}

// GenerateUUIDv4 returns a fresh lowercase RFC 4122 UUIDv4 string.
func GenerateUUIDv4() (string, error) {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	return strings.ToLower(fmt.Sprintf("%08x-%04x-%04x-%04x-%012x",
		b[0:4], b[4:6], b[6:8], b[8:10], b[10:16])), nil
}
