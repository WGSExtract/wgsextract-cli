package jobs

import (
	"bytes"
	"encoding/json"
	"strconv"
	"strings"
)

const (
	// DetectSexOp is the fast, bounded sample sex screening operation.
	DetectSexOp = "sample/detect-sex"
	// ChipInfoOp is the microarray chip identification / detailed inspection operation.
	ChipInfoOp = "info/chip"

	minValidSexInferenceVersion = 7
	alignmentSexDefaultMethod   = "chrX/chrY depth"
	microarraySexMethod         = "microarray sex-chromosome markers"
	sexMeasurementUnavailable   = "non-PAR measurement unavailable"
)

var legacySexMethods = map[string]string{
	"DNA-test kit sex-chromosome markers":              microarraySexMethod,
	"insufficient DNA-test kit sex-chromosome markers": "insufficient microarray sex-chromosome markers",
}

// SexEvidence matches LibrarySex in src/wgsextract_cli/server/transport.py.
type SexEvidence struct {
	Value      string `json:"value"`
	Method     string `json:"method"`
	Confidence string `json:"confidence"`
	Declared   bool   `json:"declared"`
}

// Clone returns a deep copy of s.
func (s *SexEvidence) Clone() *SexEvidence {
	if s == nil {
		return nil
	}
	cp := *s
	return &cp
}

// Supported reports whether s carries verified, non-low-confidence Male/Female evidence.
func (s SexEvidence) Supported() bool {
	if s.Value != "Male" && s.Value != "Female" {
		return false
	}
	return s.Declared || s.Confidence == "high" || s.Confidence == "medium"
}

// ReceiptFileIdentity binds a receipt to the exact local file identity measured
// at screening time (matching input_signature in core/alignment/info_cache.py).
type ReceiptFileIdentity struct {
	Size        int64
	MtimeNs     int64
	CtimeNs     int64
	Device      uint64
	Inode       uint64
	Fingerprint string
}

// Clone returns a copy of r.
func (r *ReceiptFileIdentity) Clone() *ReceiptFileIdentity {
	if r == nil {
		return nil
	}
	cp := *r
	return &cp
}

// SexReceipt is a validated, typed observed-sex receipt extracted from a succeeded
// sample/detect-sex or Y-corroborated detailed info/chip job record.
type SexReceipt struct {
	JobID          string
	Op             string
	InputPath      string
	CanonicalPath  string
	RequestedInput string
	SizeBytes      int64
	MtimeNs        int64
	Fingerprint    string
	InputSignature *ReceiptFileIdentity
	Finished       string
	RecordMtime    int64
	Pending        bool
	Evidence       SexEvidence
}

// Clone returns a deep copy of r.
func (r SexReceipt) Clone() SexReceipt {
	cp := r
	cp.InputSignature = r.InputSignature.Clone()
	return cp
}

// SexCandidate holds lightweight receipt identity fields for bounded digest lookup.
type SexCandidate struct {
	JobID          string
	Fingerprint    string
	InputSignature *ReceiptFileIdentity
	Finished       string
	RecordMtime    int64
	Pending        bool
	IsDetectOp     bool
}

func (r *SexReceipt) candidate() SexCandidate {
	return SexCandidate{
		JobID:          r.JobID,
		Fingerprint:    r.Fingerprint,
		InputSignature: r.InputSignature.Clone(),
		Finished:       r.Finished,
		RecordMtime:    r.RecordMtime,
		Pending:        r.Pending,
		IsDetectOp:     r.Op == DetectSexOp,
	}
}

func sexCandidateNewer(a, b SexCandidate) bool {
	if a.Finished != b.Finished {
		return a.Finished > b.Finished
	}
	if a.IsDetectOp != b.IsDetectOp {
		return a.IsDetectOp
	}
	if a.Pending != b.Pending {
		return a.Pending
	}
	if a.RecordMtime != b.RecordMtime {
		return a.RecordMtime > b.RecordMtime
	}
	return a.JobID > b.JobID
}

type sexTopDigests struct {
	limit int
	items []SexCandidate
}

func (s *sexTopDigests) consider(cand SexCandidate) {
	if s.limit <= 0 || cand.Fingerprint == "" {
		return
	}
	for i := range s.items {
		if s.items[i].Fingerprint == cand.Fingerprint {
			if sexCandidateNewer(cand, s.items[i]) {
				s.items[i] = cand
			}
			return
		}
	}
	if len(s.items) < s.limit {
		s.items = append(s.items, cand)
		return
	}
	oldestIdx := 0
	for i := 1; i < len(s.items); i++ {
		if sexCandidateNewer(s.items[oldestIdx], s.items[i]) {
			oldestIdx = i
		}
	}
	if sexCandidateNewer(cand, s.items[oldestIdx]) {
		s.items[oldestIdx] = cand
	}
}

func sexReceiptIndexKey(r *SexReceipt) (coverageIndexKey, bool) {
	if r == nil || !r.Evidence.Supported() || r.Evidence.Declared {
		return coverageIndexKey{}, false
	}
	if !isLocalAbsCoveragePath(r.InputPath) || !isLocalAbsCoveragePath(r.RequestedInput) {
		return coverageIndexKey{}, false
	}
	if r.CanonicalPath != "" && !isLocalAbsCoveragePath(r.CanonicalPath) {
		return coverageIndexKey{}, false
	}
	expected := r.InputPath
	if r.CanonicalPath != "" {
		expected = r.CanonicalPath
	}
	return coverageIndexKey{
		path:      normCoveragePath(expected),
		sizeBytes: r.SizeBytes,
	}, true
}

func sexReceiptMatchesTarget(
	r *SexReceipt,
	t CoverageQueryTarget,
	authPaths map[string]struct{},
	mtimeMatches func(fileMtimeNs, receiptMtimeNs int64) bool,
) bool {
	if r == nil || !r.Evidence.Supported() || r.Evidence.Declared {
		return false
	}
	if r.SizeBytes != t.SizeBytes {
		return false
	}
	if !isLocalAbsCoveragePath(r.InputPath) || !isLocalAbsCoveragePath(r.RequestedInput) {
		return false
	}
	if r.CanonicalPath != "" && !isLocalAbsCoveragePath(r.CanonicalPath) {
		return false
	}
	expected := r.InputPath
	if r.CanonicalPath != "" {
		expected = r.CanonicalPath
	}
	if _, ok := authPaths[normCoveragePath(expected)]; !ok {
		return false
	}
	if _, ok := authPaths[normCoveragePath(r.InputPath)]; !ok {
		return false
	}
	if _, ok := authPaths[normCoveragePath(r.RequestedInput)]; !ok {
		return false
	}
	if r.InputSignature != nil && t.HasStampIdentity {
		if r.InputSignature.Size != t.SizeBytes ||
			r.InputSignature.MtimeNs != t.MtimeNs ||
			r.InputSignature.CtimeNs != t.CtimeNs ||
			r.InputSignature.Device != t.Device ||
			r.InputSignature.Inode != t.Inode {
			return false
		}
	} else if mtimeMatches != nil && !mtimeMatches(t.MtimeNs, r.MtimeNs) {
		return false
	}
	return true
}

func parseSexInferenceVersion(raw json.RawMessage) (version int, present bool, valid bool) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return 0, false, true
	}
	if bytes.Equal(trimmed, []byte("true")) || bytes.Equal(trimmed, []byte("false")) {
		return 0, true, false
	}
	n, err := strconv.Atoi(string(trimmed))
	if err != nil {
		return 0, true, false
	}
	return n, true, true
}

func normalizeObservedSex(sex, method, confidence, defaultMethod string) *SexEvidence {
	if sex != "Male" && sex != "Female" {
		return nil
	}
	if confidence != "high" && confidence != "medium" {
		return nil
	}
	m := strings.TrimSpace(method)
	if m == "" {
		m = defaultMethod
	}
	if mapped, ok := legacySexMethods[m]; ok {
		m = mapped
	}
	if !isValidCoverageContigName(m) || m == sexMeasurementUnavailable {
		return nil
	}
	return &SexEvidence{
		Value:      sex,
		Method:     m,
		Confidence: confidence,
		Declared:   false,
	}
}

func parseSexCallTriple(raw json.RawMessage) (sex, method, confidence string, ok bool) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return "", "", "", false
	}
	var parts []string
	if err := json.Unmarshal(trimmed, &parts); err != nil || len(parts) != 3 {
		return "", "", "", false
	}
	return parts[0], parts[1], parts[2], true
}

// extractCoverageSexEvidence extracts verified observed sex evidence from a whole-file
// coverage job's metrics and details, matching coverage_results.py:_sex_evidence().
func extractCoverageSexEvidence(
	resultMetrics *coverageMetricsPayload,
	details *coverageDetailsPayload,
) *SexEvidence {
	if details != nil {
		if ver, present, valid := parseSexInferenceVersion(details.SexInferenceVersion); present && (!valid || ver < minValidSexInferenceVersion) {
			return nil
		}
	}

	var callSex, callMethod, callConf string
	var hasCall bool
	if details != nil {
		callSex, callMethod, callConf, hasCall = parseSexCallTriple(details.SexCall)
	}

	var detailsMetrics *coverageMetricsPayload
	if details != nil {
		detailsMetrics = details.Metrics
	}
	metricSex, hasMetricSex := parseJSONString(pickRaw(resultMetrics, detailsMetrics, func(m *coverageMetricsPayload) json.RawMessage { return m.Sex }))
	metricMethod, _ := parseJSONString(pickRaw(resultMetrics, detailsMetrics, func(m *coverageMetricsPayload) json.RawMessage { return m.SexMethod }))
	metricConf, hasMetricConf := parseJSONString(pickRaw(resultMetrics, detailsMetrics, func(m *coverageMetricsPayload) json.RawMessage { return m.SexConfidence }))

	if hasMetricSex && hasCall && metricSex != callSex {
		return nil
	}
	sex := metricSex
	if !hasMetricSex {
		sex = callSex
	}

	if hasMetricConf && hasCall && metricConf != callConf {
		return nil
	}
	conf := metricConf
	if !hasMetricConf {
		conf = callConf
	}

	method := metricMethod
	if method == "" {
		method = callMethod
	}

	return normalizeObservedSex(sex, method, conf, alignmentSexDefaultMethod)
}

type sexJobParams struct {
	Input         json.RawMessage `json:"input"`
	Detailed      json.RawMessage `json:"detailed"`
	ListRevisions json.RawMessage `json:"list_revisions"`
}

type sexObservedPayload struct {
	Value      json.RawMessage `json:"value"`
	Method     json.RawMessage `json:"method"`
	Confidence json.RawMessage `json:"confidence"`
}

type sexMetricsPayload struct {
	Sex                   json.RawMessage `json:"sex"`
	SexMethod             json.RawMessage `json:"sex_method"`
	SexConfidence         json.RawMessage `json:"sex_confidence"`
	Declared              json.RawMessage `json:"declared"`
	ObservedSex           json.RawMessage `json:"observed_sex"`
	ObservedSexMethod     json.RawMessage `json:"observed_sex_method"`
	ObservedSexConfidence json.RawMessage `json:"observed_sex_confidence"`
	InferredSex           json.RawMessage `json:"inferred_sex"`
}

type chipSequencePayload struct {
	Name      string `json:"name"`
	NumProbes *int64 `json:"num_probes"`
	Nocalls   *int64 `json:"nocalls"`
	Called    *int64 `json:"called"`
}

type rawInputSignaturePayload struct {
	Size        *int64  `json:"size"`
	MtimeNs     *int64  `json:"mtime_ns"`
	CtimeNs     *int64  `json:"ctime_ns"`
	Device      *uint64 `json:"device"`
	Inode       *uint64 `json:"inode"`
	Fingerprint string  `json:"fingerprint"`
}

type sexDetailsPayload struct {
	SexInferenceVersion json.RawMessage       `json:"sex_inference_version"`
	InputSignature      json.RawMessage       `json:"input_signature"`
	Observed            *sexObservedPayload   `json:"observed"`
	InferredSex         json.RawMessage       `json:"inferred_sex"`
	Sequences           []chipSequencePayload `json:"sequences"`
}

type sexJobResult struct {
	Status  string                `json:"status"`
	Inputs  []coverageInputRecord `json:"inputs"`
	Metrics *sexMetricsPayload    `json:"metrics"`
	Details *sexDetailsPayload    `json:"details"`
}

func parseReceiptInputSignature(raw json.RawMessage, expectedSize int64, expectedFP string) (sig *ReceiptFileIdentity, valid bool) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return nil, true
	}
	var payload rawInputSignaturePayload
	if err := json.Unmarshal(trimmed, &payload); err != nil {
		return nil, false
	}
	if payload.Size == nil || payload.MtimeNs == nil || payload.CtimeNs == nil ||
		payload.Device == nil || payload.Inode == nil {
		return nil, false
	}
	if *payload.Size != expectedSize || payload.Fingerprint != expectedFP {
		return nil, false
	}
	return &ReceiptFileIdentity{
		Size:        *payload.Size,
		MtimeNs:     *payload.MtimeNs,
		CtimeNs:     *payload.CtimeNs,
		Device:      *payload.Device,
		Inode:       *payload.Inode,
		Fingerprint: payload.Fingerprint,
	}, true
}

func chipYCorroborated(sex string, sequences []chipSequencePayload) bool {
	for _, seq := range sequences {
		name := strings.ToUpper(strings.TrimSpace(seq.Name))
		if name != "Y" && name != "CHRY" {
			continue
		}
		if seq.NumProbes == nil || seq.Nocalls == nil {
			return false
		}
		probes := *seq.NumProbes
		nocalls := *seq.Nocalls
		if probes <= 0 || nocalls < 0 || nocalls > probes {
			return false
		}
		called := probes - nocalls
		if seq.Called != nil && *seq.Called != called {
			return false
		}
		switch sex {
		case "Male":
			return called >= 10
		case "Female":
			return called == 0
		default:
			return false
		}
	}
	return false
}

func parseInferredChipSex(raw json.RawMessage, sequences []chipSequencePayload) *SexEvidence {
	s, ok := parseJSONString(raw)
	if !ok {
		return nil
	}
	trimmed := strings.TrimSpace(s)
	switch {
	case trimmed == "Male" || trimmed == "Male (XY)":
		if !chipYCorroborated("Male", sequences) {
			return nil
		}
		return normalizeObservedSex("Male", microarraySexMethod, "medium", microarraySexMethod)
	case trimmed == "Female" || trimmed == "Female (XX)":
		if !chipYCorroborated("Female", sequences) {
			return nil
		}
		return normalizeObservedSex("Female", microarraySexMethod, "medium", microarraySexMethod)
	default:
		return nil
	}
}

// ExtractSexReceipt normalizes a succeeded sample/detect-sex or detailed info/chip
// job's structured result without touching the filesystem.
func ExtractSexReceipt(rec *JobRecord, recordMtime int64, pending bool) *SexReceipt {
	if rec == nil || rec.Status != StatusSucceeded {
		return nil
	}
	if rec.Op != DetectSexOp && rec.Op != ChipInfoOp {
		return nil
	}
	if rec.Result == nil || rec.Params == nil {
		return nil
	}

	rawParams, err := json.Marshal(rec.Params)
	if err != nil {
		return nil
	}
	var params sexJobParams
	if err := json.Unmarshal(rawParams, &params); err != nil {
		return nil
	}
	if rec.Op == ChipInfoOp {
		if !isJSONTrue(params.Detailed) || isJSONTrue(params.ListRevisions) {
			return nil
		}
	}
	requestedInput, ok := parseJSONString(params.Input)
	if !ok || requestedInput == "" {
		return nil
	}

	rawResult, err := json.Marshal(rec.Result)
	if err != nil {
		return nil
	}
	var result sexJobResult
	if err := json.Unmarshal(rawResult, &result); err != nil {
		return nil
	}
	if result.Status != "ok" {
		return nil
	}

	var source *coverageInputRecord
	inputCount := 0
	for i := range result.Inputs {
		if result.Inputs[i].Role == "input" {
			inputCount++
			source = &result.Inputs[i]
		}
	}
	if inputCount != 1 || source == nil {
		return nil
	}
	if source.Path == "" || source.Exists == nil || !*source.Exists ||
		source.SizeBytes == nil || *source.SizeBytes < 0 || source.Mtime == nil {
		return nil
	}
	if !coverageDigestRe.MatchString(source.Fingerprint) {
		return nil
	}
	mtimeNs, ok := parseCoverageTimestampNs(*source.Mtime)
	if !ok {
		return nil
	}

	var inputSig *ReceiptFileIdentity
	if result.Details != nil {
		var sigValid bool
		inputSig, sigValid = parseReceiptInputSignature(result.Details.InputSignature, *source.SizeBytes, source.Fingerprint)
		if !sigValid {
			return nil
		}
	}

	var ev *SexEvidence
	switch rec.Op {
	case DetectSexOp:
		if result.Details != nil {
			if ver, present, valid := parseSexInferenceVersion(result.Details.SexInferenceVersion); present && (!valid || ver < minValidSexInferenceVersion) {
				return nil
			}
			if result.Details.Observed != nil {
				val, _ := parseJSONString(result.Details.Observed.Value)
				method, _ := parseJSONString(result.Details.Observed.Method)
				conf, _ := parseJSONString(result.Details.Observed.Confidence)
				ev = normalizeObservedSex(val, method, conf, "recorded evidence")
			}
		}
		if ev == nil && result.Metrics != nil {
			if isJSONTrue(result.Metrics.Declared) {
				val, _ := parseJSONString(result.Metrics.ObservedSex)
				method, _ := parseJSONString(result.Metrics.ObservedSexMethod)
				conf, _ := parseJSONString(result.Metrics.ObservedSexConfidence)
				ev = normalizeObservedSex(val, method, conf, "recorded evidence")
			} else {
				val, _ := parseJSONString(result.Metrics.Sex)
				method, _ := parseJSONString(result.Metrics.SexMethod)
				conf, _ := parseJSONString(result.Metrics.SexConfidence)
				ev = normalizeObservedSex(val, method, conf, "recorded evidence")
			}
		}
	case ChipInfoOp:
		var seqs []chipSequencePayload
		if result.Details != nil {
			seqs = result.Details.Sequences
		}
		if result.Metrics != nil {
			ev = parseInferredChipSex(result.Metrics.InferredSex, seqs)
		}
		if ev == nil && result.Details != nil {
			ev = parseInferredChipSex(result.Details.InferredSex, seqs)
		}
	}

	if ev == nil || !ev.Supported() || ev.Declared {
		return nil
	}

	canonicalPath := ""
	if source.CanonicalPath != nil {
		canonicalPath = *source.CanonicalPath
	}
	finished := ""
	if rec.Finished != nil {
		finished = *rec.Finished
	}

	return &SexReceipt{
		JobID:          rec.ID,
		Op:             rec.Op,
		InputPath:      source.Path,
		CanonicalPath:  canonicalPath,
		RequestedInput: requestedInput,
		SizeBytes:      *source.SizeBytes,
		MtimeNs:        mtimeNs,
		Fingerprint:    source.Fingerprint,
		InputSignature: inputSig,
		Finished:       finished,
		RecordMtime:    recordMtime,
		Pending:        pending,
		Evidence:       *ev,
	}
}
