package jobs

import (
	"encoding/json"
	"errors"
	"net/http"
	"reflect"
	"regexp"
	"slices"
)

// TestEstimateConstraintsMatchSchema checks these decoder rules against the
// response definitions, including the open RepairHint nested in a diagnostic.
const (
	downloadRerunKind     = "public-download"
	offlineRerunKind      = "offline"
	repairRequiresConsent = true
)

var (
	repairOps            = []string{"reads/index", "reads/sort", "vcf/index", "vcf/compress", "vcf/sort", "ref/index", "ref/list", "ref/get"}
	diagnosticSeverities = []string{"error", "warning"}
	publicDownloadKinds  = []string{"analysis", "resource", "reference"}
	wallTimeClasses      = []string{"under_hour", "one_to_four_hours", "over_four_hours"}
	estimateDimensions   = []string{"disk", "memory_bytes", "output_bytes", "temp_bytes", "download_bytes", "threads", "wall_time_class"}
	estimateDigest       = regexp.MustCompile(`^[a-f0-9]{64}$`)
)

func stringOrBoolValues(options map[string]any) bool {
	for _, v := range options {
		switch v.(type) {
		case string, bool:
		default:
			return false
		}
	}
	return true
}

// Check the declared RepairHint fields without dropping its open extensions.
func validRepairHint(hint map[string]any) bool {
	op, _ := hint["op"].(string)
	_, path := hint["path"].(string)
	params, ok := hint["params"].(map[string]any)
	consent, present := hint["requires_consent"]
	return slices.Contains(repairOps, op) && path && ok && stringOrBoolValues(params) && (!present || consent == repairRequiresConsent)
}

func validatePreflightFields(value any) error {
	switch v := value.(type) {
	case *Diagnostic:
		if !slices.Contains(diagnosticSeverities, v.Severity) {
			return errors.New("invalid severity")
		}
		if v.RepairOp != nil && !slices.Contains(repairOps, *v.RepairOp) {
			return errors.New("invalid repair_op")
		}
		if v.Repair != nil && !validRepairHint(v.Repair) {
			return errors.New("invalid repair hint")
		}
	case *PublicDownloadTarget:
		if !slices.Contains(publicDownloadKinds, v.Kind) {
			return errors.New("invalid download kind")
		}
		if v.Options != nil && !stringOrBoolValues(*v.Options) {
			return errors.New("options must contain strings or booleans")
		}
	case *Estimate:
		if v.OnlineOnlyDigest != nil && !estimateDigest.MatchString(*v.OnlineOnlyDigest) {
			return errors.New("invalid online_only_digest")
		}
		if v.WallTimeClass != nil && !slices.Contains(wallTimeClasses, *v.WallTimeClass) {
			return errors.New("invalid wall_time_class")
		}
		for _, dim := range v.Unknown {
			if !slices.Contains(estimateDimensions, dim) {
				return errors.New("invalid unknown dimension")
			}
		}
	case *DownloadRerun:
		if v.Kind != downloadRerunKind {
			return errors.New("expected public-download kind")
		}
	case *OfflineRerun:
		if v.Kind != offlineRerunKind {
			return errors.New("expected offline kind")
		}
	}
	return nil
}

func invalidPreflightReply(name string, err error) error {
	return &RequestError{Status: http.StatusInternalServerError, Code: "internal", Message: "Invalid " + name + " response from preflight: " + err.Error()}
}

func decodeEstimate(fields map[string]json.RawMessage) (*Estimate, error) {
	var out Estimate
	if err := decodeResponseFields(fields, reflect.ValueOf(&out).Elem()); err != nil {
		return nil, invalidPreflightReply("estimate", err)
	}
	return &out, nil
}

// RerunDescription is the public GET union, not a desktop approval reply.
type RerunDescription interface{ rerunDescription() }

func (*DownloadRerun) rerunDescription() {}
func (*OfflineRerun) rerunDescription()  {}

// DecodeRerunDescription accepts exactly the two public GET reply shapes.
func DecodeRerunDescription(raw []byte) (RerunDescription, error) {
	fields, err := responseObject(raw)
	if err != nil {
		return nil, invalidPreflightReply("rerun plan", err)
	}
	var kind string
	if json.Unmarshal(fields["kind"], &kind) != nil {
		return nil, invalidPreflightReply("rerun plan", errors.New("missing or invalid kind"))
	}
	var out RerunDescription
	switch kind {
	case offlineRerunKind:
		out = &OfflineRerun{}
	case downloadRerunKind:
		out = &DownloadRerun{}
	default:
		return nil, invalidPreflightReply("rerun plan", errors.New("unknown kind"))
	}
	if err := decodeResponseFields(fields, reflect.ValueOf(out).Elem()); err != nil {
		return nil, invalidPreflightReply("rerun plan", err)
	}
	return out, nil
}

// DecodeDownloadRerun checks a plan from a download review or launch.
func DecodeDownloadRerun(raw []byte) (*DownloadRerun, error) {
	var out DownloadRerun
	if err := decodeResponseValue(raw, reflect.ValueOf(&out).Elem()); err != nil {
		return nil, invalidPreflightReply("public download plan", err)
	}
	return &out, nil
}
