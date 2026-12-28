package runner

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

const (
	resultCardRole        = "result_card"
	manifestFileSuffix    = ".manifest.json"
	failedManifestSuffix  = ".failed.manifest.json"
	maxExistingManifestSz = 4 << 20 // 4 MiB
)

var (
	excludedTopCommands = map[string]struct{}{
		"help": {}, "config": {}, "tools": {}, "report-issue": {}, "library": {},
		"serve": {}, "ref": {}, "dev": {},
	}
	excludedFullCommands = map[string]struct{}{
		"reads index": {}, "reads unindex": {}, "reads unsort": {},
		"vcf index": {}, "sign verify": {},
	}
	excludedFlags = map[string]struct{}{
		"--list-presets": {}, "--status": {}, "--dry-run": {},
	}
	forceFlags = map[string]struct{}{
		"--force": {}, "--no-resume": {}, "--restart": {},
		"--force-extract": {}, "--force-step": {}, "--force-steps": {},
	}
	commandsSupportingForce = map[string]struct{}{
		"qc multiqc": {}, "annotate vep": {},
	}
	commandsSupportingRestart = map[string]struct{}{
		"reads realign": {}, "workflow run": {}, "annotate chain": {},
	}
	ignoredOptionFlags = map[string]struct{}{
		"config": {}, "result_file": {}, "card": {}, "no_card": {}, "json": {},
		"quiet": {}, "verbose": {}, "debug": {}, "keep_awake": {}, "atomic_output": {},
		"outdir": {}, "threads": {}, "tmp_dir": {}, "force": {}, "resume": {},
		"no_resume": {}, "restart": {}, "force_steps": {}, "log_file": {},
	}
	shortFlagAliases = map[string]string{
		"-i": "input",
		"-o": "outdir",
		"-r": "region",
		"-t": "threads",
	}
	globalValueFlags = map[string]struct{}{
		"--config": {}, "--result-file": {}, "--log-file": {},
		"--tmp-dir": {}, "--threads": {}, "-t": {},
	}
	globalBoolFlags = map[string]struct{}{
		"--json": {}, "--card": {}, "--no-card": {}, "--quiet": {},
		"--verbose": {}, "--debug": {}, "--keep-awake": {}, "--atomic-output": {},
	}
	primaryInputFlags = map[string]struct{}{
		"input": {}, "vcf_input": {}, "proband": {}, "r1": {}, "r2": {}, "se": {},
	}
	secondaryInputFlags = map[string]struct{}{
		"by": {}, "bed": {}, "gene_file": {}, "extra_vcf": {}, "pedigree": {},
		"mother": {}, "father": {}, "panel": {}, "targets": {}, "input2": {},
	}
	primaryInputRoles = map[string]struct{}{
		"input": {}, "vcf_input": {}, "proband": {}, "fastq_r1": {}, "fastq_r2": {},
	}
	aggregatingCommands = map[string]struct{}{
		"report make": {}, "qc multiqc": {},
	}
	differentiatingServerParams = []string{
		"detailed", "input2", "conflict", "output", "quick", "with_bins", "bins", "by", "wes", "region",
		"gene", "genes", "preset", "formats", "poz", "ybrowse", "export", "filter", "expr",
		"sample", "build", "table_format", "fraction", "mode", "caller", "variants", "engine",
		"model", "panel", "metrics_only", "dense_sa", "count_ns", "verify_md5", "header",
	}
	compressedSuffixes = []string{".gz", ".bgz", ".zip", ".bz2", ".xz", ".zst"}
	primaryKindGroups  = [][]string{
		{".bam", ".cram", ".sam"},
		{".fastq", ".fq", ".ora"},
		{".vcf", ".bcf", ".gvcf"},
		{".txt", ".csv", ".tsv", ".cfa", ".bfa", ".hfna"},
	}
	subcommandWordRe = regexp.MustCompile(`^[a-z][a-z0-9-]*$`)
	negNumStartRe    = regexp.MustCompile(`^-\d`)
)

// ExistingOutputResult reports whether an action's declared output already exists on disk.
type ExistingOutputResult struct {
	Kind       string          `json:"kind"`
	Document   *ResultDocument `json:"document,omitempty"`
	CardPath   string          `json:"cardPath,omitempty"`
	OpenPath   string          `json:"openPath,omitempty"`
	Outputs    []string        `json:"outputs,omitempty"`
	FinishedAt string          `json:"finishedAt,omitempty"`
}

// ExistingOutputOptions provides configured output directory and config.toml path for freshness checks.
type ExistingOutputOptions struct {
	ConfiguredOutputDir string
	ConfigFilePath      string
	IsOnlineOnlyPath    OnlineOnlyCheckFunc
}

type parsedInvocation struct {
	args           []string
	flags          map[string]any // []string or bool
	positionals    []string
	explicitOutdir string
	inputPaths     []string
}

type recordedInput struct {
	path      string
	role      string
	sizeBytes *int64
}

// ActionWithForce returns action with --force (or --restart for step workflows) added when
// the user explicitly chose to force re-run an already-completed command.
func ActionWithForce(
	ctx context.Context,
	action ActionSpec,
	cmdCtx CommandContext,
	bundleRoot string,
	isOnlineOnly OnlineOnlyCheckFunc,
) (ActionSpec, error) {
	if action.Command == nil {
		return action, nil
	}
	resolvedCtx, err := ContextWithFileState(ctx, cmdCtx, bundleRoot, isOnlineOnly)
	if err != nil {
		return action, err
	}
	args := RenderedCommand(*action.Command, resolvedCtx).Arguments
	mode := forceModeForArgs(args)
	if mode == "" {
		return action, nil
	}
	for _, a := range args {
		if _, isForce := forceFlags[a]; isForce {
			return action, nil
		}
	}
	cliFlag := "--force"
	paramKey := "force"
	if mode == "restart" {
		cliFlag = "--restart"
		paramKey = "restart"
	}
	cp := action
	cmdCopy := *action.Command
	optCopy := make([][]string, len(cmdCopy.OptionalArguments)+1)
	copy(optCopy, cmdCopy.OptionalArguments)
	optCopy[len(cmdCopy.OptionalArguments)] = []string{cliFlag}
	cmdCopy.OptionalArguments = optCopy
	cp.Command = &cmdCopy
	if action.ServerOperation != nil {
		soCopy := make(map[string]any, len(action.ServerOperation))
		for k, v := range action.ServerOperation {
			soCopy[k] = v
		}
		params := make(map[string]any)
		if existing, ok := action.ServerOperation["parameters"].(map[string]any); ok {
			for k, v := range existing {
				params[k] = v
			}
		}
		params[paramKey] = true
		soCopy["parameters"] = params
		cp.ServerOperation = soCopy
	}
	return cp, nil
}

func forceModeForArgs(args []string) string {
	two := ""
	if len(args) >= 2 {
		two = args[0] + " " + args[1]
	}
	one := ""
	if len(args) >= 1 {
		one = args[0]
	}
	if two == "call small" {
		for i := 0; i+1 < len(args); i++ {
			if args[i] == "--caller" && args[i+1] == "deepvariant" {
				return "restart"
			}
		}
	}
	if _, ok := commandsSupportingRestart[two]; ok {
		return "restart"
	}
	if _, ok := commandsSupportingRestart[one]; ok {
		return "restart"
	}
	if _, ok := commandsSupportingForce[two]; ok {
		return "force"
	}
	if _, ok := commandsSupportingForce[one]; ok {
		return "force"
	}
	return ""
}

// FindExistingOutput checks whether action has already been run with matching inputs and options
// and all of its permanent outputs exist inside outdir and are newer than inputs.
func FindExistingOutput(
	ctx context.Context,
	manifest *BundleManifest,
	action ActionSpec,
	cmdCtx CommandContext,
	bundleRoot string,
	opts ExistingOutputOptions,
) (ExistingOutputResult, string, error) {
	none := ExistingOutputResult{Kind: "none"}
	spec := ResultDocumentSpecFor(manifest, action)
	if spec == nil || action.Command == nil || action.ViewerInput != "" || action.Confirm != nil || action.Role == "destructive" {
		return none, "", nil
	}
	resolvedCtx, err := ContextWithFileState(ctx, cmdCtx, bundleRoot, opts.IsOnlineOnlyPath)
	if err != nil {
		return none, "", err
	}
	return findExistingOutputResolved(ctx, manifest, action, resolvedCtx, bundleRoot, opts)
}

func findExistingOutputResolved(
	ctx context.Context,
	manifest *BundleManifest,
	action ActionSpec,
	resolvedCtx CommandContext,
	bundleRoot string,
	opts ExistingOutputOptions,
) (ExistingOutputResult, string, error) {
	none := ExistingOutputResult{Kind: "none"}
	spec := ResultDocumentSpecFor(manifest, action)
	if spec == nil || action.Command == nil || action.ViewerInput != "" || action.Confirm != nil || action.Role == "destructive" {
		return none, "", nil
	}
	rendered := RenderedCommand(*action.Command, resolvedCtx)
	args := rendered.Arguments
	if len(args) == 0 || !isEligibleExistingArgs(args, action) {
		return none, "", nil
	}
	parsed := parseExistingArgs(args, 0, bundleRoot)
	cfgOutdir := opts.ConfiguredOutputDir
	if parsed.explicitOutdir != "" {
		cfgOutdir = ""
	}
	outdir := resolveExistingOutdir(args, parsed.explicitOutdir, cfgOutdir, parsed.inputPaths, bundleRoot)
	if outdir == "" {
		return none, "", nil
	}
	realOutdir, err := filepath.EvalSymlinks(outdir)
	if err != nil {
		return none, "", nil
	}
	manifestPaths := listExistingManifestFiles(realOutdir)
	if len(manifestPaths) == 0 {
		return none, "", nil
	}

	var bestResult *ExistingOutputResult
	var bestTS int64
	for _, mp := range manifestPaths {
		res, ts, ok := evaluateExistingManifest(ctx, mp, realOutdir, manifestPaths, args, action, spec.Format, bundleRoot, opts.ConfigFilePath, opts.IsOnlineOnlyPath)
		if ok && (bestResult == nil || ts > bestTS) {
			cp := res
			bestResult = &cp
			bestTS = ts
		}
	}
	if bestResult == nil {
		return none, "", nil
	}
	return *bestResult, realOutdir, nil
}

func isEligibleExistingArgs(args []string, action ActionSpec) bool {
	if len(args) == 0 {
		return false
	}
	first := args[0]
	if first == "" || strings.HasPrefix(first, "-") {
		return false
	}
	if _, ok := excludedTopCommands[first]; ok {
		return false
	}
	if len(args) >= 2 {
		if _, ok := excludedFullCommands[args[0]+" "+args[1]]; ok {
			return false
		}
	}
	for _, a := range args {
		if _, ok := excludedFlags[a]; ok {
			return false
		}
		if _, ok := forceFlags[a]; ok {
			return false
		}
	}
	if action.ServerOperation != nil {
		if params, ok := action.ServerOperation["parameters"].(map[string]any); ok {
			if params["force"] == true || params["restart"] == true {
				return false
			}
		}
	}
	return true
}

func evaluateExistingManifest(
	ctx context.Context,
	manifestPath, realOutdir string,
	allManifestFiles, currentArgs []string,
	action ActionSpec,
	format, bundleRoot, configFile string,
	isOnlineOnly OnlineOnlyCheckFunc,
) (ExistingOutputResult, int64, bool) {
	rel, err := filepath.Rel(realOutdir, manifestPath)
	if err != nil || strings.HasPrefix(rel, "..") {
		return ExistingOutputResult{}, 0, false
	}
	rawBytes, err := confined.ReadRegularInRootNoFollow(ctx, realOutdir, filepath.ToSlash(rel), maxExistingManifestSz, isOnlineOnly)
	if err != nil {
		return ExistingOutputResult{}, 0, false
	}
	doc := ParseResultDocumentText(string(rawBytes), format)
	if doc == nil || doc.Status != "ok" || doc.ExitCode == nil || *doc.ExitCode != 0 || len(doc.Outputs) == 0 {
		return ExistingOutputResult{}, 0, false
	}
	cmdWords := strings.Fields(doc.Command)
	if !existingCommandMatches(currentArgs, cmdWords) {
		return ExistingOutputResult{}, 0, false
	}
	current := parseExistingArgs(currentArgs, len(cmdWords), bundleRoot)
	recordedInputs := extractRecordedInputs(doc.Raw)
	if len(recordedInputs) == 0 || !existingInputsMatch(current.inputPaths, recordedInputs, bundleRoot) {
		return ExistingOutputResult{}, 0, false
	}
	if !existingOptionsMatch(current, doc.Raw, cmdWords, bundleRoot) {
		return ExistingOutputResult{}, 0, false
	}
	validatedDoc, ts, fresh := checkExistingFreshnessAndContainment(doc, recordedInputs, realOutdir, allManifestFiles, manifestPath, configFile)
	if !fresh || validatedDoc == nil {
		return ExistingOutputResult{}, 0, false
	}

	var cardPath, openPath string
	if action.ResultCard {
		if card := findResultCardOutput(validatedDoc); card != nil {
			cardPath = card.Path
		}
	}
	if rep := findPreferredOutput(validatedDoc, action.OpenOutput); rep != nil {
		openPath = rep.Path
	}
	nonCard := make([]string, 0, len(validatedDoc.Outputs))
	for _, out := range validatedDoc.Outputs {
		if out.Role != resultCardRole && out.Exists {
			nonCard = append(nonCard, filepath.Base(out.Path))
		}
	}
	finishedAt := ""
	if prov := provenanceMap(validatedDoc.Raw); prov != nil {
		finishedAt, _ = prov["finished"].(string)
	}

	if cardPath != "" || openPath != "" {
		return ExistingOutputResult{
			Kind:       "display",
			Document:   validatedDoc,
			CardPath:   cardPath,
			OpenPath:   openPath,
			Outputs:    nonCard,
			FinishedAt: finishedAt,
		}, ts, true
	}
	if len(nonCard) > 0 {
		return ExistingOutputResult{
			Kind:       "already-run",
			Document:   validatedDoc,
			Outputs:    nonCard,
			FinishedAt: finishedAt,
		}, ts, true
	}
	return ExistingOutputResult{}, 0, false
}

func findResultCardOutput(doc *ResultDocument) *ResultFile {
	if doc == nil {
		return nil
	}
	for i := range doc.Outputs {
		if doc.Outputs[i].Exists && doc.Outputs[i].Role == resultCardRole && strings.HasSuffix(doc.Outputs[i].Path, ".card.html") {
			return &doc.Outputs[i]
		}
	}
	return nil
}

func findPreferredOutput(doc *ResultDocument, roles []string) *ResultFile {
	if doc == nil || len(roles) == 0 {
		return nil
	}
	for _, want := range roles {
		for i := range doc.Outputs {
			if doc.Outputs[i].Exists && doc.Outputs[i].Role == want {
				return &doc.Outputs[i]
			}
		}
	}
	return nil
}

func extractRecordedInputs(raw map[string]any) []recordedInput {
	list, ok := raw["inputs"].([]any)
	if !ok {
		return nil
	}
	out := make([]recordedInput, 0, len(list))
	for _, item := range list {
		m, ok := item.(map[string]any)
		if !ok || m == nil {
			continue
		}
		p, _ := m["path"].(string)
		if p == "" {
			continue
		}
		role, _ := m["role"].(string)
		if role == "" {
			role = "input"
		}
		ri := recordedInput{path: p, role: role}
		if sb, ok := floatField(m["size_bytes"]); ok {
			n := int64(sb)
			ri.sizeBytes = &n
		}
		out = append(out, ri)
	}
	return out
}

func existingInputsMatch(currentInputs []string, recorded []recordedInput, bundleRoot string) bool {
	recordedSet := make(map[string]struct{}, len(recorded))
	for _, r := range recorded {
		recordedSet[normalizeExistingPath(r.path, bundleRoot)] = struct{}{}
	}
	currentSet := make(map[string]struct{}, len(currentInputs))
	for _, c := range currentInputs {
		currentSet[normalizeExistingPath(c, bundleRoot)] = struct{}{}
	}
	if len(currentSet) == 0 {
		return false
	}
	for c := range currentSet {
		if _, ok := recordedSet[c]; !ok {
			return false
		}
	}
	for _, r := range recorded {
		_, isPrimary := primaryInputRoles[r.role]
		if isPrimary || strings.HasPrefix(r.role, "raw_file_") {
			if _, ok := currentSet[normalizeExistingPath(r.path, bundleRoot)]; !ok {
				return false
			}
		}
	}
	return true
}

func checkExistingFreshnessAndContainment(
	doc *ResultDocument,
	recorded []recordedInput,
	realOutdir string,
	allManifestFiles []string,
	manifestPath, configFile string,
) (*ResultDocument, int64, bool) {
	var configMtimeNs int64
	if configFile != "" {
		if info, err := os.Stat(configFile); err == nil {
			configMtimeNs = info.ModTime().UnixNano()
		}
	}
	var maxInputMtimeNs int64
	for _, inp := range recorded {
		if strings.Contains(inp.path, "://") {
			continue
		}
		info, err := os.Stat(inp.path)
		if err != nil {
			return nil, 0, false
		}
		if inp.sizeBytes != nil && info.Mode().IsRegular() && info.Size() != *inp.sizeBytes {
			return nil, 0, false
		}
		if mt := info.ModTime().UnixNano(); mt > maxInputMtimeNs {
			maxInputMtimeNs = mt
		}
	}

	minOutputMtimeNs := int64(math.MaxInt64)
	var maxOutputMtimeNs int64
	validatedOutputs := make([]ResultFile, 0, len(doc.Outputs))
	for _, out := range doc.Outputs {
		if !out.Exists {
			continue
		}
		resolved := out.Path
		if !filepath.IsAbs(resolved) {
			resolved = filepath.Join(realOutdir, resolved)
		}
		canonical, err := filepath.EvalSymlinks(resolved)
		if err != nil || !isStrictlyInsideDir(canonical, realOutdir) {
			return nil, 0, false
		}
		info, err := os.Stat(canonical)
		if err != nil {
			return nil, 0, false
		}
		mt := info.ModTime().UnixNano()
		if mt < minOutputMtimeNs {
			minOutputMtimeNs = mt
		}
		if mt > maxOutputMtimeNs {
			maxOutputMtimeNs = mt
		}
		cp := out
		cp.Path = canonical
		validatedOutputs = append(validatedOutputs, cp)
	}
	if minOutputMtimeNs == math.MaxInt64 || minOutputMtimeNs < maxInputMtimeNs {
		return nil, 0, false
	}
	if configMtimeNs > 0 {
		runMtimeNs := maxOutputMtimeNs
		if info, err := os.Stat(manifestPath); err == nil {
			if mt := info.ModTime().UnixNano(); mt > runMtimeNs {
				runMtimeNs = mt
			}
		}
		if runMtimeNs < configMtimeNs {
			return nil, 0, false
		}
	}
	if _, isAgg := aggregatingCommands[doc.Command]; isAgg {
		for _, other := range allManifestFiles {
			if other == manifestPath {
				continue
			}
			if info, err := os.Stat(other); err == nil {
				if info.ModTime().UnixNano() > minOutputMtimeNs {
					return nil, 0, false
				}
			}
		}
	}
	validated := *doc
	validated.Outputs = validatedOutputs
	mp := manifestPath
	validated.ManifestPath = &mp
	return &validated, maxOutputMtimeNs, true
}

func isStrictlyInsideDir(candidate, parent string) bool {
	rel, err := filepath.Rel(parent, candidate)
	if err != nil || rel == "" || rel == "." || strings.HasPrefix(rel, "..") || filepath.IsAbs(rel) {
		return false
	}
	return true
}

func existingCommandMatches(currentArgs, cmdWords []string) bool {
	if len(cmdWords) == 0 || len(currentArgs) < len(cmdWords) {
		return false
	}
	for i, w := range cmdWords {
		if currentArgs[i] != w {
			return false
		}
	}
	if len(cmdWords) == 1 && len(currentArgs) > 1 {
		next := currentArgs[1]
		if next != "" && !strings.HasPrefix(next, "-") && subcommandWordRe.MatchString(next) {
			return false
		}
	}
	return true
}

func provenanceMap(raw map[string]any) map[string]any {
	if raw == nil {
		return nil
	}
	p, _ := raw["provenance"].(map[string]any)
	return p
}

func existingOptionsMatch(current parsedInvocation, raw map[string]any, cmdWords []string, bundleRoot string) bool {
	prov := provenanceMap(raw)
	if prov == nil {
		return false
	}
	if rawArgv, ok := prov["argv"].([]any); ok && len(rawArgv) > 0 {
		argv := make([]string, 0, len(rawArgv))
		for _, item := range rawArgv {
			if s, ok := item.(string); ok {
				argv = append(argv, s)
			}
		}
		if len(argv) > 0 {
			stripped := stripLeadingGlobalFlags(argv)
			if existingCommandMatches(stripped, cmdWords) {
				prev := parseExistingArgs(stripped, len(cmdWords), bundleRoot)
				return comparableFlagsEqual(current, prev, bundleRoot)
			}
		}
	}
	params, ok := prov["params"].(map[string]any)
	if !ok || params == nil {
		return false
	}
	return paramsMatch(current, params, bundleRoot)
}

func stripLeadingGlobalFlags(argv []string) []string {
	idx := 0
	for idx < len(argv) {
		tok := argv[idx]
		if _, ok := globalValueFlags[tok]; ok {
			idx += 2
			continue
		}
		if _, ok := globalBoolFlags[tok]; ok {
			idx++
			continue
		}
		matchedEq := false
		for f := range globalValueFlags {
			if strings.HasPrefix(tok, f+"=") {
				matchedEq = true
				break
			}
		}
		if matchedEq {
			idx++
			continue
		}
		break
	}
	if idx > len(argv) {
		return nil
	}
	return argv[idx:]
}

func comparableFlagsEqual(left, right parsedInvocation, bundleRoot string) bool {
	lm := semanticFlags(left.flags, bundleRoot)
	rm := semanticFlags(right.flags, bundleRoot)
	if len(lm) != len(rm) {
		return false
	}
	for k, v := range lm {
		if rm[k] != v {
			return false
		}
	}
	if len(left.positionals) != len(right.positionals) {
		return false
	}
	for i := range left.positionals {
		if normalizeExistingValue(left.positionals[i], bundleRoot) != normalizeExistingValue(right.positionals[i], bundleRoot) {
			return false
		}
	}
	return true
}

func semanticFlags(flags map[string]any, bundleRoot string) map[string]string {
	out := make(map[string]string)
	for k, v := range flags {
		if _, ign := ignoredOptionFlags[k]; ign {
			continue
		}
		switch x := v.(type) {
		case bool:
			if k == "html" && x {
				continue
			}
			out[k] = strconv.FormatBool(x)
		case []string:
			if k == "y_scope" {
				if len(x) > 0 && x[len(x)-1] != "primary" {
					out[k] = x[len(x)-1]
				}
			} else {
				norm := make([]string, len(x))
				for i, item := range x {
					norm[i] = normalizeExistingValue(item, bundleRoot)
				}
				b, _ := json.Marshal(norm)
				out[k] = string(b)
			}
		}
	}
	return out
}

func paramsMatch(current parsedInvocation, params map[string]any, bundleRoot string) bool {
	for k, v := range current.flags {
		if _, ign := ignoredOptionFlags[k]; ign {
			continue
		}
		rec, exists := params[k]
		if k == "y_scope" && !exists {
			rec = "primary"
		}
		if k == "html" && (!exists || rec == nil) {
			rec = true
		}
		switch x := v.(type) {
		case bool:
			if truthyParam(rec) != x {
				return false
			}
		case []string:
			if !existingValuesEqual(x, rec, bundleRoot) {
				return false
			}
		}
	}
	for _, k := range differentiatingServerParams {
		if _, present := current.flags[k]; present {
			continue
		}
		rec := params[k]
		if rec == nil || rec == false || rec == "" {
			continue
		}
		if arr, ok := rec.([]any); ok && len(arr) == 0 {
			continue
		}
		return false
	}
	if len(current.positionals) > 0 {
		if arr, ok := params["inputs"].([]any); ok {
			if !existingValuesEqual(current.positionals, arr, bundleRoot) {
				return false
			}
		}
	}
	if _, hasY := current.flags["y_scope"]; !hasY {
		if yv, ok := params["y_scope"]; ok && yv != nil && yv != "primary" {
			return false
		}
	}
	if _, hasHTML := current.flags["html"]; !hasHTML {
		if hv, ok := params["html"]; ok && hv != nil && !truthyParam(hv) {
			return false
		}
	}
	return true
}

func truthyParam(v any) bool {
	if v == nil {
		return false
	}
	switch x := v.(type) {
	case bool:
		return x
	case string:
		return x != ""
	case float64:
		return x != 0
	default:
		return true
	}
}

func existingValuesEqual(given []string, recorded any, bundleRoot string) bool {
	if recorded == nil {
		return false
	}
	if arr, ok := recorded.([]any); ok {
		expected := make([]string, len(arr))
		for i, item := range arr {
			expected[i] = normalizeExistingValue(fmt.Sprint(item), bundleRoot)
		}
		actual := make([]string, 0, len(given))
		for _, g := range given {
			if strings.Contains(g, ",") && len(expected) > 1 {
				for _, part := range strings.Split(g, ",") {
					actual = append(actual, normalizeExistingValue(part, bundleRoot))
				}
			} else {
				actual = append(actual, normalizeExistingValue(g, bundleRoot))
			}
		}
		if len(actual) != len(expected) {
			return false
		}
		for i := range actual {
			if actual[i] != expected[i] {
				return false
			}
		}
		return true
	}
	single := ""
	if len(given) > 0 {
		single = given[len(given)-1]
	}
	switch r := recorded.(type) {
	case float64:
		n, err := strconv.ParseFloat(single, 64)
		return err == nil && n == r
	case bool:
		return (strings.ToLower(single) == "true") == r
	default:
		return normalizeExistingValue(single, bundleRoot) == normalizeExistingValue(fmt.Sprint(r), bundleRoot)
	}
}

func parseExistingArgs(args []string, startIndex int, bundleRoot string) parsedInvocation {
	flags := make(map[string]any)
	var positionals, inputPaths, secondaryPaths []string
	var explicitOutdir string

	for i := startIndex; i < len(args); i++ {
		tok := args[i]
		if !strings.HasPrefix(tok, "-") || tok == "-" {
			positionals = append(positionals, tok)
			if looksLikeExistingPath(tok) {
				inputPaths = append(inputPaths, normalizeExistingPath(tok, bundleRoot))
			}
			continue
		}
		rawFlag := tok
		inlineVal := ""
		hasInline := false
		if eq := strings.IndexByte(tok, '='); eq >= 0 {
			rawFlag = tok[:eq]
			inlineVal = tok[eq+1:]
			hasInline = true
		}
		key := normalizeExistingFlagName(rawFlag)
		var nextTok string
		hasNext := i+1 < len(args)
		if hasNext {
			nextTok = args[i+1]
		}
		nextIsVal := hasNext && (!strings.HasPrefix(nextTok, "-") || negNumStartRe.MatchString(nextTok))

		var valStr string
		var isBool bool
		var boolVal bool
		if hasInline {
			valStr = inlineVal
		} else if strings.HasPrefix(rawFlag, "--no-") {
			if _, isG := globalValueFlags[rawFlag]; !isG {
				key = normalizeExistingFlagName("--" + rawFlag[5:])
				isBool = true
				boolVal = false
			}
		}
		if !hasInline && !isBool {
			if nextIsVal {
				valStr = nextTok
				i++
			} else {
				isBool = true
				boolVal = true
			}
		}

		if isBool {
			flags[key] = boolVal
		} else {
			if prev, ok := flags[key].([]string); ok {
				flags[key] = append(prev, valStr)
			} else {
				flags[key] = []string{valStr}
			}
			if key == "outdir" {
				explicitOutdir = normalizeExistingPath(valStr, bundleRoot)
			} else if _, ok := primaryInputFlags[key]; ok {
				inputPaths = append(inputPaths, normalizeExistingPath(valStr, bundleRoot))
			} else if _, ok := secondaryInputFlags[key]; ok {
				secondaryPaths = append(secondaryPaths, normalizeExistingPath(valStr, bundleRoot))
			}
		}
	}
	return parsedInvocation{
		args:           args,
		flags:          flags,
		positionals:    positionals,
		explicitOutdir: explicitOutdir,
		inputPaths:     append(inputPaths, secondaryPaths...),
	}
}

func normalizeExistingFlagName(rawFlag string) string {
	if alias, ok := shortFlagAliases[rawFlag]; ok {
		return alias
	}
	return strings.ReplaceAll(strings.TrimLeft(rawFlag, "-"), "-", "_")
}

func resolveExistingOutdir(args []string, explicitOutdir, configuredOutdir string, inputPaths []string, bundleRoot string) string {
	if explicitOutdir != "" {
		return explicitOutdir
	}
	if configuredOutdir != "" {
		return configuredOutdir
	}
	primary := choosePrimaryExistingInput(inputPaths)
	if primary == "" {
		return ""
	}
	parent := filepath.Dir(normalizeExistingPath(primary, bundleRoot))
	if len(args) >= 2 && args[0] == "sign" && args[1] == "create" {
		return parent
	}
	base := strings.ToLower(filepath.Base(parent))
	if base == "wgsev6" || base == "wgse" {
		return parent
	}
	return filepath.Join(parent, "WGSEv6")
}

func choosePrimaryExistingInput(paths []string) string {
	bestRank := -1
	bestFile := ""
	for _, p := range paths {
		if p == "" || strings.Contains(p, "://") {
			continue
		}
		if r, ok := primaryInputRank(p); ok && (bestRank < 0 || r < bestRank) {
			bestRank = r
			bestFile = p
		}
	}
	return bestFile
}

func primaryInputRank(p string) (int, bool) {
	rawName := strings.ToLower(filepath.Base(p))
	name := rawName
	for _, suf := range compressedSuffixes {
		if strings.HasSuffix(name, suf) {
			name = strings.TrimSuffix(name, suf)
			break
		}
	}
	for rank, group := range primaryKindGroups {
		for _, suf := range group {
			if strings.HasSuffix(name, suf) {
				return rank, true
			}
		}
	}
	if strings.HasSuffix(rawName, ".zip") {
		return len(primaryKindGroups) - 1, true
	}
	return 0, false
}

func looksLikeExistingPath(v string) bool {
	if strings.ContainsAny(v, `/\`) || strings.HasPrefix(v, "~") {
		return true
	}
	_, ok := primaryInputRank(v)
	return ok
}

func normalizeExistingPath(p, bundleRoot string) string {
	trimmed := strings.TrimSpace(p)
	if trimmed == "" || strings.Contains(trimmed, "://") {
		return trimmed
	}
	return ResolveUserPath(trimmed, bundleRoot)
}

func normalizeExistingValue(v, bundleRoot string) string {
	if looksLikeExistingPath(v) {
		return normalizeExistingPath(v, bundleRoot)
	}
	return strings.TrimSpace(v)
}

func listExistingManifestFiles(realOutdir string) []string {
	folders := []string{filepath.Join(realOutdir, "manifests"), realOutdir}
	// Some tools write outputs and their manifests into a dedicated subdirectory
	// under outdir (e.g. outdir/yleaf/manifests/, outdir/ystr/manifests/).
	if topEntries, err := os.ReadDir(realOutdir); err == nil {
		for _, e := range topEntries {
			if !e.IsDir() || e.Type()&os.ModeSymlink != 0 {
				continue
			}
			name := e.Name()
			if name == "manifests" || strings.HasPrefix(name, ".") {
				continue
			}
			sub := filepath.Join(realOutdir, name)
			folders = append(folders, filepath.Join(sub, "manifests"), sub)
		}
	}
	var out []string
	for _, folder := range folders {
		entries, err := os.ReadDir(folder)
		if err != nil {
			continue
		}
		for _, e := range entries {
			if e.IsDir() || e.Type()&os.ModeSymlink != 0 {
				continue
			}
			name := e.Name()
			if strings.HasSuffix(name, manifestFileSuffix) && !strings.HasSuffix(name, failedManifestSuffix) {
				out = append(out, filepath.Join(folder, name))
			}
		}
	}
	return out
}
