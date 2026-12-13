package jobs

import (
	"bytes"
	"encoding/json"
	"math"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode"
)

const (
	// CoverageExactOp is the operation name for exact whole-file/regional coverage.
	CoverageExactOp = "info/calculate-coverage"
	// CoverageSampleOp is the operation name for sampled coverage breadth/depth.
	CoverageSampleOp = "info/coverage-sample"

	coverageDepthSampledMethod = "depth of sampled 1 kb windows / effective genome length"
	maxCoverageRows            = 2048
	maxCoverageNameLen         = 255
	maxCoverageRegionLen       = 1024
)

var coverageDigestRe = regexp.MustCompile(`^wgse-fp1:[0-9a-f]{64}$`)

// CoverageChromosome matches CoverageChromosome in src/wgsextract_cli/server/transport.py.
type CoverageChromosome struct {
	Name       string   `json:"name"`
	Depth      *float64 `json:"depth,omitempty"`
	BreadthPct *float64 `json:"breadth_pct,omitempty"`
}

// Clone returns a deep copy of c.
func (c CoverageChromosome) Clone() CoverageChromosome {
	cp := c
	if c.Depth != nil {
		v := *c.Depth
		cp.Depth = &v
	}
	if c.BreadthPct != nil {
		v := *c.BreadthPct
		cp.BreadthPct = &v
	}
	return cp
}

// CoverageSummary matches CoverageSummary in src/wgsextract_cli/server/transport.py.
type CoverageSummary struct {
	JobID         string               `json:"job_id"`
	Scope         string               `json:"scope"`
	Region        string               `json:"region,omitempty"`
	Sampled       bool                 `json:"sampled"`
	DepthMethod   string               `json:"depth_method,omitempty"`
	BreadthMethod string               `json:"breadth_method,omitempty"`
	NGapsExcluded *bool                `json:"n_gaps_excluded,omitempty"`
	MeanDepth     *float64             `json:"mean_depth,omitempty"`
	MappedPct     *float64             `json:"mapped_pct,omitempty"`
	ReadLength    *float64             `json:"read_length,omitempty"`
	Paired        *bool                `json:"paired,omitempty"`
	Chromosomes   []CoverageChromosome `json:"chromosomes"`
}

// Clone returns a deep copy of s.
func (s CoverageSummary) Clone() CoverageSummary {
	cp := s
	if s.NGapsExcluded != nil {
		v := *s.NGapsExcluded
		cp.NGapsExcluded = &v
	}
	if s.MeanDepth != nil {
		v := *s.MeanDepth
		cp.MeanDepth = &v
	}
	if s.MappedPct != nil {
		v := *s.MappedPct
		cp.MappedPct = &v
	}
	if s.ReadLength != nil {
		v := *s.ReadLength
		cp.ReadLength = &v
	}
	if s.Paired != nil {
		v := *s.Paired
		cp.Paired = &v
	}
	cp.Chromosomes = make([]CoverageChromosome, len(s.Chromosomes))
	for i, row := range s.Chromosomes {
		cp.Chromosomes[i] = row.Clone()
	}
	return cp
}

// CoverageReceipt is a validated, typed coverage receipt extracted from a succeeded
// info/calculate-coverage or info/coverage-sample job record.
type CoverageReceipt struct {
	JobID          string
	InputPath      string
	CanonicalPath  string
	RequestedInput string
	SizeBytes      int64
	MtimeNs        int64
	Fingerprint    string
	Finished       string
	RecordMtime    int64
	Pending        bool
	Summary        CoverageSummary
}

// Clone returns a deep copy of r.
func (r CoverageReceipt) Clone() CoverageReceipt {
	cp := r
	cp.Summary = r.Summary.Clone()
	return cp
}

type coverageJobParams struct {
	Input  json.RawMessage `json:"input"`
	Status json.RawMessage `json:"status"`
	Region json.RawMessage `json:"region"`
	By     json.RawMessage `json:"by"`
}

type coverageInputRecord struct {
	Role          string  `json:"role"`
	Kind          string  `json:"kind"`
	Path          string  `json:"path"`
	CanonicalPath *string `json:"canonical_path"`
	Exists        *bool   `json:"exists"`
	SizeBytes     *int64  `json:"size_bytes"`
	Mtime         *string `json:"mtime"`
	Fingerprint   string  `json:"fingerprint"`
}

type coverageMetricsPayload struct {
	ArdMapped      json.RawMessage `json:"ard_mapped"`
	ReadsMappedPct json.RawMessage `json:"reads_mapped_pct"`
	AvgReadLen     json.RawMessage `json:"avg_read_len"`
	IsPaired       json.RawMessage `json:"is_paired"`
}

type coverageChromosomeRow struct {
	SeqName         json.RawMessage `json:"Seq Name"`
	MapARD          json.RawMessage `json:"Map ARD"`
	SegsMap         json.RawMessage `json:"# Segs Map"`
	BreadthCoverage json.RawMessage `json:"Breadth Coverage"`
}

type coverageDetailsPayload struct {
	Region           json.RawMessage            `json:"region"`
	DepthMethod      string                     `json:"depth_method"`
	RefinedNs        json.RawMessage            `json:"refined_ns"`
	AvgReadLen       json.RawMessage            `json:"avg_read_len"`
	IsPaired         json.RawMessage            `json:"is_paired"`
	Chromosomes      []coverageChromosomeRow    `json:"chromosomes"`
	ChromosomeDepths map[string]json.RawMessage `json:"chromosome_depths"`
	Breadth          map[string]json.RawMessage `json:"breadth"`
	Metrics          *coverageMetricsPayload    `json:"metrics"`
}

type coverageJobResult struct {
	Status  string                  `json:"status"`
	Inputs  []coverageInputRecord   `json:"inputs"`
	Metrics *coverageMetricsPayload `json:"metrics"`
	Details *coverageDetailsPayload `json:"details"`
}

// ExtractCoverageReceipt normalizes a succeeded coverage job's structured result
// without touching the filesystem, matching src/wgsextract_cli/server/coverage_results.py:coverage_receipt().
func ExtractCoverageReceipt(rec *JobRecord, recordMtime int64, pending bool) *CoverageReceipt {
	if rec == nil || rec.Status != StatusSucceeded {
		return nil
	}
	if rec.Op != CoverageExactOp && rec.Op != CoverageSampleOp {
		return nil
	}
	if rec.Result == nil || rec.Params == nil {
		return nil
	}

	rawParams, err := json.Marshal(rec.Params)
	if err != nil {
		return nil
	}
	var params coverageJobParams
	if err := json.Unmarshal(rawParams, &params); err != nil {
		return nil
	}
	if isJSONTrue(params.Status) {
		return nil
	}

	requestedInput, ok := parseJSONString(params.Input)
	if !ok || requestedInput == "" {
		return nil
	}

	rawResult, err := json.Marshal(rec.Result)
	if err != nil {
		return nil
	}
	var result coverageJobResult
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
	if inputCount != 1 || source == nil || (source.Kind != "bam" && source.Kind != "cram") {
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

	details := result.Details
	if details == nil {
		details = &coverageDetailsPayload{}
	}

	paramRegion, hasParamRegion, paramRegionInvalid := parseOptionalCoverageRegion(params.Region)
	detailRegion, hasDetailRegion, detailRegionInvalid := parseOptionalCoverageRegion(details.Region)
	if paramRegionInvalid || detailRegionInvalid {
		return nil
	}
	if hasParamRegion && hasDetailRegion && paramRegion != detailRegion {
		return nil
	}
	region := detailRegion
	if region == "" {
		region = paramRegion
	}
	if region != "" && (!isPrintableCoverageString(region) || len(region) > maxCoverageRegionLen) {
		return nil
	}

	hasBy := isTruthyCoverageRaw(params.By)
	scope := "whole_file"
	if hasBy {
		scope = "targets"
	} else if region != "" {
		scope = "region"
	}

	sampledBreadth := rec.Op == CoverageSampleOp
	sampledDepth := details.DepthMethod == coverageDepthSampledMethod
	scoped := hasBy || region != ""

	chromosomes := extractCoverageChromosomes(details, sampledDepth)
	summary := CoverageSummary{
		JobID:       rec.ID,
		Scope:       scope,
		Region:      region,
		Sampled:     sampledBreadth || sampledDepth,
		Chromosomes: chromosomes,
	}
	if excluded, ok := parseJSONBool(details.RefinedNs); ok {
		summary.NGapsExcluded = &excluded
	}
	for i := range chromosomes {
		if chromosomes[i].BreadthPct != nil {
			if sampledBreadth {
				summary.BreadthMethod = "sampled_windows"
			} else {
				summary.BreadthMethod = "exact"
			}
			break
		}
	}

	if !scoped {
		ardRaw := pickRaw(result.Metrics, details.Metrics, func(m *coverageMetricsPayload) json.RawMessage { return m.ArdMapped })
		if depth, ok := parseCoverageNumber(ardRaw, math.Inf(1)); ok {
			summary.MeanDepth = &depth
			if sampledDepth {
				summary.DepthMethod = "sampled_windows"
			} else {
				summary.DepthMethod = "read_counts"
			}
		}

		mappedRaw := pickRaw(result.Metrics, details.Metrics, func(m *coverageMetricsPayload) json.RawMessage { return m.ReadsMappedPct })
		if mapped, ok := parseCoverageNumber(mappedRaw, 100); ok {
			summary.MappedPct = &mapped
		}

		avgLenRaw := pickRaw(result.Metrics, details.Metrics, func(m *coverageMetricsPayload) json.RawMessage { return m.AvgReadLen })
		if isAbsentRaw(avgLenRaw) {
			avgLenRaw = details.AvgReadLen
		}
		if length, ok := parseCoverageNumber(avgLenRaw, math.Inf(1)); ok && length > 0 {
			summary.ReadLength = &length
			pairedRaw := pickRaw(result.Metrics, details.Metrics, func(m *coverageMetricsPayload) json.RawMessage { return m.IsPaired })
			if isAbsentRaw(pairedRaw) {
				pairedRaw = details.IsPaired
			}
			if paired, ok := parseJSONBool(pairedRaw); ok {
				summary.Paired = &paired
			}
		}
	}

	canonicalPath := ""
	if source.CanonicalPath != nil {
		canonicalPath = *source.CanonicalPath
	}
	finished := ""
	if rec.Finished != nil {
		finished = *rec.Finished
	}

	return &CoverageReceipt{
		JobID:          rec.ID,
		InputPath:      source.Path,
		CanonicalPath:  canonicalPath,
		RequestedInput: requestedInput,
		SizeBytes:      *source.SizeBytes,
		MtimeNs:        mtimeNs,
		Fingerprint:    source.Fingerprint,
		Finished:       finished,
		RecordMtime:    recordMtime,
		Pending:        pending,
		Summary:        summary,
	}
}

func extractCoverageChromosomes(details *coverageDetailsPayload, sampledDepth bool) []CoverageChromosome {
	rows := make([]CoverageChromosome, 0)
	byName := make(map[string]int)

	limit := len(details.Chromosomes)
	if limit > maxCoverageRows {
		limit = maxCoverageRows
	}
	for i := 0; i < limit; i++ {
		entry := details.Chromosomes[i]
		name, ok := parseJSONString(entry.SeqName)
		if !ok || !isValidCoverageContigName(name) || name == "Total" || name == "Other" || name == "*" {
			continue
		}
		var (
			depth    float64
			hasDepth bool
		)
		if details.ChromosomeDepths != nil {
			if raw, exists := details.ChromosomeDepths[name]; exists {
				depth, hasDepth = parseCoverageNumber(raw, math.Inf(1))
			}
		} else if !sampledDepth {
			depth, hasDepth = parseCoverageNumber(entry.MapARD, math.Inf(1))
			if hasDepth && depth == 0 {
				segs, hasSegs := parseCoverageNumber(entry.SegsMap, math.Inf(1))
				if !hasSegs || segs != 0 {
					hasDepth = false
				}
			}
		}
		breadth, hasBreadth := parseCoveragePercent(entry.BreadthCoverage)
		if !hasDepth && !hasBreadth {
			continue
		}
		item := CoverageChromosome{Name: name}
		if hasDepth {
			d := depth
			item.Depth = &d
		}
		if hasBreadth {
			b := breadth
			item.BreadthPct = &b
		}
		if idx, exists := byName[name]; exists {
			rows[idx] = item
		} else {
			byName[name] = len(rows)
			rows = append(rows, item)
		}
	}

	if len(details.Breadth) > 0 {
		names := make([]string, 0, len(details.Breadth))
		for name := range details.Breadth {
			names = append(names, name)
		}
		sort.Strings(names)
		for _, name := range names {
			if !isValidCoverageContigName(name) {
				continue
			}
			breadth, ok := parseCoveragePercent(details.Breadth[name])
			if !ok {
				continue
			}
			if idx, exists := byName[name]; exists {
				b := breadth
				rows[idx].BreadthPct = &b
				continue
			}
			if len(rows) >= maxCoverageRows {
				break
			}
			b := breadth
			byName[name] = len(rows)
			rows = append(rows, CoverageChromosome{Name: name, BreadthPct: &b})
		}
	}

	return rows
}

func pickRaw(
	primary *coverageMetricsPayload,
	fallback *coverageMetricsPayload,
	field func(*coverageMetricsPayload) json.RawMessage,
) json.RawMessage {
	if primary != nil {
		if raw := field(primary); !isAbsentRaw(raw) {
			return raw
		}
	}
	if fallback != nil {
		return field(fallback)
	}
	return nil
}

func isAbsentRaw(raw json.RawMessage) bool {
	trimmed := bytes.TrimSpace(raw)
	return len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null"))
}

func isJSONTrue(raw json.RawMessage) bool {
	v, ok := parseJSONBool(raw)
	return ok && v
}

func parseJSONBool(raw json.RawMessage) (bool, bool) {
	trimmed := bytes.TrimSpace(raw)
	if bytes.Equal(trimmed, []byte("true")) {
		return true, true
	}
	if bytes.Equal(trimmed, []byte("false")) {
		return false, true
	}
	return false, false
}

func parseJSONString(raw json.RawMessage) (string, bool) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != '"' {
		return "", false
	}
	var s string
	if err := json.Unmarshal(trimmed, &s); err != nil {
		return "", false
	}
	return s, true
}

func parseOptionalCoverageRegion(raw json.RawMessage) (val string, present bool, invalid bool) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) || bytes.Equal(trimmed, []byte("false")) {
		return "", false, false
	}
	if s, ok := parseJSONString(trimmed); ok {
		if s == "" {
			return "", false, false
		}
		return s, true, false
	}
	// Non-string truthy region value fails validation (matching coverage_results.py).
	if isTruthyCoverageRaw(trimmed) {
		return "", false, true
	}
	return "", false, false
}

func isTruthyCoverageRaw(raw json.RawMessage) bool {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 ||
		bytes.Equal(trimmed, []byte("null")) ||
		bytes.Equal(trimmed, []byte("false")) ||
		bytes.Equal(trimmed, []byte(`""`)) ||
		bytes.Equal(trimmed, []byte("[]")) ||
		bytes.Equal(trimmed, []byte("{}")) {
		return false
	}
	if n, err := strconv.ParseFloat(string(trimmed), 64); err == nil {
		return n != 0
	}
	return true
}

func parseCoverageNumber(raw json.RawMessage, maxVal float64) (float64, bool) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) ||
		bytes.Equal(trimmed, []byte("true")) || bytes.Equal(trimmed, []byte("false")) {
		return 0, false
	}
	var num float64
	if trimmed[0] == '"' {
		var s string
		if err := json.Unmarshal(trimmed, &s); err != nil {
			return 0, false
		}
		parsed, err := strconv.ParseFloat(strings.TrimSpace(s), 64)
		if err != nil {
			return 0, false
		}
		num = parsed
	} else {
		parsed, err := strconv.ParseFloat(string(trimmed), 64)
		if err != nil {
			return 0, false
		}
		num = parsed
	}
	if math.IsNaN(num) || math.IsInf(num, 0) || num < 0 || num > maxVal {
		return 0, false
	}
	return num, true
}

func parseCoveragePercent(raw json.RawMessage) (float64, bool) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return 0, false
	}
	if trimmed[0] == '"' {
		var s string
		if err := json.Unmarshal(trimmed, &s); err != nil {
			return 0, false
		}
		s = strings.TrimPrefix(s, "~")
		s = strings.TrimSpace(s)
		s = strings.TrimSuffix(s, "%")
		s = strings.TrimSpace(s)
		parsed, err := strconv.ParseFloat(s, 64)
		if err != nil || math.IsNaN(parsed) || math.IsInf(parsed, 0) || parsed < 0 || parsed > 100 {
			return 0, false
		}
		return parsed, true
	}
	return parseCoverageNumber(trimmed, 100)
}

func isPrintableCoverageString(s string) bool {
	for _, r := range s {
		if !unicode.IsPrint(r) {
			return false
		}
	}
	return true
}

func isValidCoverageContigName(s string) bool {
	return len(s) > 0 && len(s) <= maxCoverageNameLen && isPrintableCoverageString(s)
}

func parseCoverageTimestampNs(mtime string) (int64, bool) {
	trimmed := strings.TrimSpace(mtime)
	if trimmed == "" {
		return 0, false
	}
	parsed, err := time.Parse(time.RFC3339Nano, trimmed)
	if err != nil {
		return 0, false
	}
	return parsed.UnixNano(), true
}
