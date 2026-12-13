package jobs

import (
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
)

// conversionOps mirrors CONVERSION_OPS in src/wgsextract_cli/core/conversion_evidence.py.
var conversionOps = map[string]struct{}{
	"bam/to-bam":   {},
	"bam/to-cram":  {},
	"bam/unalign":  {},
	"bam/to-ubam":  {},
	"reads/subset": {},
}

func isConversionOp(op string) bool {
	_, ok := conversionOps[op]
	return ok
}

func isExclusiveRemovalOp(op string) bool {
	return op == RemoveSourceOp || op == ReferenceRemovalOp
}

// conversionGuard ports src/wgsextract_cli/server/conversion_jobs.py:ConversionJobs.
// All methods except sign() require the owning Manager's mutex to be held.
type conversionGuard struct {
	key          [32]byte
	removalJobID string
}

func newConversionGuard() (*conversionGuard, error) {
	g := &conversionGuard{}
	if _, err := rand.Read(g.key[:]); err != nil {
		return nil, err
	}
	return g, nil
}

func (g *conversionGuard) reserveLocked(jobID, op string, busy bool) error {
	removal := isExclusiveRemovalOp(op)
	if g.removalJobID != "" || (removal && busy && defaultJobsPolicy.DestructivePolicy().ConversionRequiresIdleServer) {
		return &RequestError{
			Status:  http.StatusConflict,
			Code:    "in_use",
			Message: "Guarded removal requires an idle job server.",
		}
	}
	if removal {
		g.removalJobID = jobID
	}
	return nil
}

func (g *conversionGuard) releaseLocked(jobID string) {
	if g.removalJobID == jobID {
		g.removalJobID = ""
	}
}

func (g *conversionGuard) sign(jobID, op string, evidence map[string]any) (string, bool) {
	// encoding/json marshals map keys in sorted order, producing deterministic canonical JSON.
	raw, err := json.Marshal([]any{jobID, op, evidence})
	if err != nil {
		return "", false
	}
	mac := hmac.New(sha256.New, g.key[:])
	_, _ = mac.Write(raw)
	return hex.EncodeToString(mac.Sum(nil)), true
}

func extractJobEvidence(rec *JobRecord, field string) map[string]any {
	if rec == nil || rec.Result == nil {
		return nil
	}
	details, ok := rec.Result["details"].(map[string]any)
	if !ok || details == nil {
		return nil
	}
	ev, ok := details[field].(map[string]any)
	if !ok || len(ev) == 0 {
		return nil
	}
	return ev
}

func (g *conversionGuard) sealLocked(mj *managedJob) {
	if mj == nil || mj.rec == nil || mj.rec.Status != StatusSucceeded {
		return
	}
	var field string
	switch {
	case isConversionOp(mj.rec.Op):
		field = "conversion"
	case mj.rec.Op == VerifyConversionOp:
		field = "verification"
	default:
		return
	}
	ev := extractJobEvidence(mj.rec, field)
	if len(ev) == 0 {
		return
	}
	if sig, ok := g.sign(mj.rec.ID, mj.rec.Op, ev); ok {
		mj.conversionSignature = sig
	}
}

func (g *conversionGuard) prepareLocked(op string, params map[string]any, jobsByID map[string]*managedJob) (map[string]any, error) {
	destructive := defaultJobsPolicy.DestructivePolicy()
	var (
		prevID       string
		field        string
		requiredCode string
	)
	switch op {
	case VerifyConversionOp:
		prevID, _ = params["conversion_job_id"].(string)
		field = "conversion"
		requiredCode = defaultJobsPolicy.ConversionRequiredCode()
	case RemoveSourceOp:
		confirmed, ok := params["confirmed"].(bool)
		if destructive.ConversionRequiresConfirmed && (!ok || !confirmed) {
			return nil, &RequestError{
				Status:  http.StatusBadRequest,
				Code:    "confirmation_required",
				Message: "Confirm source removal explicitly.",
			}
		}
		prevID, _ = params["verification_job_id"].(string)
		field = "verification"
		requiredCode = "verification_required"
	default:
		return nil, nil
	}

	prev := jobsByID[prevID]
	var evidence map[string]any
	if prev != nil && prev.rec != nil && prev.rec.Status == StatusSucceeded {
		if (op == VerifyConversionOp && isConversionOp(prev.rec.Op)) ||
			(op == RemoveSourceOp && prev.rec.Op == VerifyConversionOp) {
			evidence = extractJobEvidence(prev.rec, field)
		}
	}

	valid := false
	if prev != nil && evidence != nil && prev.conversionSignature != "" {
		if expectedSig, ok := g.sign(prev.rec.ID, prev.rec.Op, evidence); ok &&
			hmac.Equal([]byte(expectedSig), []byte(prev.conversionSignature)) {
			if op == VerifyConversionOp {
				valid = true
			} else {
				statusStr, _ := evidence["status"].(string)
				removable, _ := evidence["removable"].(bool)
				valid = statusStr == defaultJobsPolicy.ConversionRequiredStatus() && removable
			}
		}
	}
	if !valid {
		return nil, &RequestError{
			Status:  http.StatusConflict,
			Code:    requiredCode,
			Message: "Use a successful, eligible " + field + " job from this server session.",
		}
	}
	return cloneMap(evidence), nil
}

// extractConversionSourcePaths extracts the verified source file paths from a verification
// evidence map so bam/remove-source can enforce allowed-root confinement and #2652 lab-original protection.
func extractConversionSourcePaths(evidence map[string]any) []string {
	if evidence == nil {
		return nil
	}
	rawSources, ok := evidence["source"].([]any)
	if !ok {
		return nil
	}
	paths := make([]string, 0, len(rawSources))
	for _, item := range rawSources {
		m, ok := item.(map[string]any)
		if !ok || m == nil {
			continue
		}
		if p, ok := m["path"].(string); ok && p != "" {
			paths = append(paths, p)
		}
	}
	return paths
}
