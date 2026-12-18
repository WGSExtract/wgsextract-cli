package runner

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"math"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/pelletier/go-toml/v2"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/classic"
)

const (
	defaultBootstrapTimeout    = 30 * time.Second
	defaultBundleTestMaxOutput = 1_048_576
	defaultBundleTestMaxError  = 65_536
)

// BundleTestStringMap decodes a JSON object whose scalar values (strings, numbers, booleans)
// coerce to strings, matching bundle-test-runtime.ts's String(value) expansion.
type BundleTestStringMap map[string]string

// UnmarshalJSON decodes scalar JSON values into strings.
func (m *BundleTestStringMap) UnmarshalJSON(data []byte) error {
	trimmed := bytes.TrimSpace(data)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		*m = nil
		return nil
	}
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(trimmed, &raw); err != nil {
		return err
	}
	out := make(BundleTestStringMap, len(raw))
	for k, v := range raw {
		out[k] = rawJSONScalarToString(v)
	}
	*m = out
	return nil
}

// BundleTestCheckedMap decodes a JSON object mapping control IDs to string arrays.
type BundleTestCheckedMap map[string][]string

// UnmarshalJSON decodes each checkedOptions entry as a list of scalar strings.
func (m *BundleTestCheckedMap) UnmarshalJSON(data []byte) error {
	trimmed := bytes.TrimSpace(data)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		*m = nil
		return nil
	}
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(trimmed, &raw); err != nil {
		return err
	}
	out := make(BundleTestCheckedMap, len(raw))
	for k, v := range raw {
		var items []json.RawMessage
		if err := json.Unmarshal(v, &items); err != nil {
			return fmt.Errorf("checkedOptions.%s must be an array", k)
		}
		strs := make([]string, len(items))
		for i, item := range items {
			strs[i] = rawJSONScalarToString(item)
		}
		out[k] = strs
	}
	*m = out
	return nil
}

func rawJSONScalarToString(raw json.RawMessage) string {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return ""
	}
	var s string
	if err := json.Unmarshal(trimmed, &s); err == nil {
		return s
	}
	var b bool
	if err := json.Unmarshal(trimmed, &b); err == nil {
		return strconv.FormatBool(b)
	}
	var num json.Number
	dec := json.NewDecoder(bytes.NewReader(trimmed))
	dec.UseNumber()
	if err := dec.Decode(&num); err == nil && num.String() != "" {
		return num.String()
	}
	return string(trimmed)
}

// BundleTestInputs holds plan or step input overrides before path-token expansion.
type BundleTestInputs struct {
	FieldValues    BundleTestStringMap  `json:"fieldValues,omitempty"`
	ConfigValues   BundleTestStringMap  `json:"configValues,omitempty"`
	CheckedOptions BundleTestCheckedMap `json:"checkedOptions,omitempty"`
}

// BundleTestExpectedResult checks an action's wgsextract.result/1 document.
type BundleTestExpectedResult struct {
	Status    *string  `json:"status,omitempty"`
	Outputs   []string `json:"outputs,omitempty"`
	ErrorKind *string  `json:"errorKind,omitempty"`
}

// BundleTestStep defines a single setup, action, or dataSource step in a test plan.
type BundleTestStep struct {
	Kind              string                    `json:"kind"`
	ID                string                    `json:"id,omitempty"`
	ActionID          string                    `json:"actionID,omitempty"`
	PageID            string                    `json:"pageID,omitempty"`
	SectionID         string                    `json:"sectionID,omitempty"`
	ControlID         string                    `json:"controlID,omitempty"`
	SettingID         string                    `json:"settingID,omitempty"`
	RowID             string                    `json:"rowID,omitempty"`
	RowValues         BundleTestStringMap       `json:"rowValues,omitempty"`
	Inputs            *BundleTestInputs         `json:"inputs,omitempty"`
	ExpectedExitCodes []*int                    `json:"expectedExitCodes,omitempty"`
	RequiredOutput    []string                  `json:"requiredOutput,omitempty"`
	ForbiddenOutput   []string                  `json:"forbiddenOutput,omitempty"`
	ExpectedResult    *BundleTestExpectedResult `json:"expectedResult,omitempty"`
	MinimumOptions    *int                      `json:"minimumOptions,omitempty"`
	TimeoutSeconds    float64                   `json:"timeoutSeconds,omitempty"`
	ContinueOnFailure bool                      `json:"continueOnFailure,omitempty"`
}

// BundleTestPlan is a JSON bundle test plan file.
type BundleTestPlan struct {
	Name   string            `json:"name,omitempty"`
	Inputs *BundleTestInputs `json:"inputs,omitempty"`
	Steps  []BundleTestStep  `json:"steps,omitempty"`
}

// BundleTestEvent represents a live progress event emitted during RunBundleTest.
type BundleTestEvent struct {
	Type string `json:"type"` // "message" or "command-output"
	Text string `json:"text"`
}

// BundleTestEmit receives live progress events.
type BundleTestEmit func(event BundleTestEvent)

// BundleTestStepReport is the JSON report entry for one step.
type BundleTestStepReport struct {
	Index           int             `json:"index"`
	ID              string          `json:"id,omitempty"`
	Kind            string          `json:"kind"`
	ActionID        string          `json:"actionID,omitempty"`
	Status          string          `json:"status"` // "passed", "failed", "skipped"
	Command         string          `json:"command,omitempty"`
	ExitCode        *int            `json:"exitCode,omitempty"`
	TimedOut        bool            `json:"timedOut,omitempty"`
	StartedAt       string          `json:"startedAt"`
	FinishedAt      string          `json:"finishedAt"`
	DurationSeconds float64         `json:"durationSeconds"`
	Output          string          `json:"output"`
	Result          json.RawMessage `json:"result,omitempty"`
	Error           *string         `json:"error"`
}

// BundleTestSummary summarizes passed/failed/skipped step counts.
type BundleTestSummary struct {
	Total   int `json:"total"`
	Passed  int `json:"passed"`
	Failed  int `json:"failed"`
	Skipped int `json:"skipped"`
}

// BundleTestReport is the top-level JSON report emitted by RunBundleTest.
type BundleTestReport struct {
	PlanName      string                 `json:"planName,omitempty"`
	BundleID      string                 `json:"bundleID"`
	BundleName    string                 `json:"bundleName"`
	BundleVersion string                 `json:"bundleVersion,omitempty"`
	BundleRoot    string                 `json:"bundleRoot"`
	Status        string                 `json:"status"` // "passed" or "failed"
	StartedAt     string                 `json:"startedAt"`
	FinishedAt    string                 `json:"finishedAt"`
	Summary       BundleTestSummary      `json:"summary"`
	Messages      []string               `json:"messages"`
	Steps         []BundleTestStepReport `json:"steps"`
}

// BundleTestOptions configures RunBundleTest.
type BundleTestOptions struct {
	WorkspaceDir      string
	UsersWorkspaceDir string
	AppDataDir        string
	BootstrapConfig   *bool
	DryRun            bool
	ProgressHandler   BundleTestEmit
	ProcessManager    *ProcessManager
	MaxOutputBytes    int
	MaxErrorBytes     int
}

// BundleTestCLIArgs holds parsed CLI flags for `wgsextractd test-bundle`.
type BundleTestCLIArgs struct {
	Actions        []string
	Bundle         string
	DryRun         bool
	Help           bool
	Inputs         BundleTestInputs
	LogPath        string
	PlanPath       string
	Quiet          bool
	ReportPath     string
	RunSetup       bool
	Workspace      string
	UsersWorkspace string
}

// ConditionMatches evaluates a single Classic manifest condition against ctx.
func ConditionMatches(cond ConditionSpec, ctx CommandContext) bool {
	value := strings.TrimSpace(ContextValue(ctx, cond.Placeholder))
	if cond.Exists != nil && *cond.Exists != (len(value) > 0) {
		return false
	}
	if cond.Equals != nil && value != Interpolate(*cond.Equals, ctx) {
		return false
	}
	if cond.NotEquals != nil && value == Interpolate(*cond.NotEquals, ctx) {
		return false
	}
	if len(cond.In) > 0 {
		matched := false
		for _, item := range cond.In {
			if value == Interpolate(item, ctx) {
				matched = true
				break
			}
		}
		if !matched {
			return false
		}
	}
	for _, item := range cond.NotIn {
		if value == Interpolate(item, ctx) {
			return false
		}
	}
	if cond.LessThan != nil && !compareConditionNumeric(value, Interpolate(*cond.LessThan, ctx), func(l, r float64) bool { return l < r }) {
		return false
	}
	if cond.LessThanOrEqual != nil && !compareConditionNumeric(value, Interpolate(*cond.LessThanOrEqual, ctx), func(l, r float64) bool { return l <= r }) {
		return false
	}
	if cond.GreaterThan != nil && !compareConditionNumeric(value, Interpolate(*cond.GreaterThan, ctx), func(l, r float64) bool { return l > r }) {
		return false
	}
	if cond.GreaterThanOrEqual != nil && !compareConditionNumeric(value, Interpolate(*cond.GreaterThanOrEqual, ctx), func(l, r float64) bool { return l >= r }) {
		return false
	}
	return true
}

func compareConditionNumeric(left, right string, op func(l, r float64) bool) bool {
	lv := EvaluateNumeric(left)
	rv := EvaluateNumeric(right)
	return !math.IsNaN(lv) && !math.IsInf(lv, 0) && !math.IsNaN(rv) && !math.IsInf(rv, 0) && op(lv, rv)
}

// IsActionVisible returns true when all visibleWhen conditions match ctx.
func IsActionVisible(action ActionSpec, ctx CommandContext) bool {
	for _, cond := range action.VisibleWhen {
		if !ConditionMatches(cond, ctx) {
			return false
		}
	}
	return true
}

// DisabledReason returns the interpolated disabled tooltip when any disabledWhen condition matches.
func DisabledReason(action ActionSpec, ctx CommandContext) string {
	for _, cond := range action.DisabledWhen {
		if ConditionMatches(cond, ctx) {
			if action.DisabledTooltip != "" {
				return Interpolate(action.DisabledTooltip, ctx)
			}
			return "This action is not available."
		}
	}
	return ""
}

// HydrateRows expands control.Items through control.RowTemplate (or returns static control.Rows).
func HydrateRows(control ControlSpec) []RowSpec {
	if len(control.Items) == 0 {
		return control.Rows
	}
	tmpl := control.RowTemplate
	if tmpl == nil {
		vals := make(map[string]string, len(control.Columns))
		for _, col := range control.Columns {
			vals[col.ID] = "{{" + col.ID + "}}"
		}
		tmpl = &RowTemplateSpec{
			ID:     "{{id}}",
			Title:  "{{name}}",
			Values: vals,
			Status: "{{status}}",
		}
	}
	rows := make([]RowSpec, 0, len(control.Items))
	for i, rawItem := range control.Items {
		itemVals := flattenRowItem(rawItem)
		fallbackID := nonEmptyTrim(itemVals["id"])
		if fallbackID == "" {
			fallbackID = fmt.Sprintf("row-%d", i+1)
		}
		id := nonEmptyTrim(interpolateRowItem(tmpl.ID, itemVals))
		if id == "" {
			id = fallbackID
		}
		title := nonEmptyTrim(interpolateRowItem(tmpl.Title, itemVals))
		if title == "" {
			title = nonEmptyTrim(itemVals["title"])
		}
		status := nonEmptyTrim(interpolateRowItem(tmpl.Status, itemVals))
		if status == "" {
			status = nonEmptyTrim(itemVals["status"])
		}
		renderedVals := make(map[string]string, len(tmpl.Values))
		for k, v := range tmpl.Values {
			renderedVals[k] = interpolateRowItem(v, itemVals)
		}
		rows = append(rows, RowSpec{
			ID:     id,
			Title:  title,
			Values: renderedVals,
			Status: status,
		})
	}
	return rows
}

func flattenRowItem(raw json.RawMessage) map[string]string {
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil {
		return nil
	}
	out := make(map[string]string, len(fields))
	for k, v := range fields {
		if k == "values" {
			continue
		}
		out[k] = rawJSONScalarToString(v)
	}
	if nestedRaw, ok := fields["values"]; ok {
		var nested map[string]json.RawMessage
		if err := json.Unmarshal(nestedRaw, &nested); err == nil {
			for k, v := range nested {
				out[k] = rawJSONScalarToString(v)
			}
		}
	}
	return out
}

func interpolateRowItem(template string, values map[string]string) string {
	if template == "" {
		return ""
	}
	return placeholderPattern.ReplaceAllStringFunc(template, func(match string) string {
		inner := strings.TrimSpace(match[2 : len(match)-2])
		inner = strings.TrimPrefix(inner, "item.")
		return values[inner]
	})
}

func nonEmptyTrim(v string) string {
	return strings.TrimSpace(v)
}

// RowContext clones base with row values merged into RowValues.
func RowContext(base CommandContext, row RowSpec) CommandContext {
	rv := make(map[string]any, len(row.Values)+3)
	for k, v := range row.Values {
		rv[k] = v
	}
	rv["id"] = row.ID
	if row.Title != "" {
		rv["title"] = row.Title
	} else {
		rv["title"] = row.ID
	}
	if row.Status != "" {
		rv["status"] = row.Status
	}
	cp := base
	cp.RowValues = rv
	return cp
}

// CheckedOptionsForContext formats checked option lists as comma-delimited context strings.
func CheckedOptionsForContext(checked map[string][]string) map[string]string {
	out := make(map[string]string, len(checked))
	for k, vals := range checked {
		out[k] = strings.Join(vals, ",")
	}
	return out
}

// LoadBundleTestPlan reads and parses a JSON (or JSONC) bundle test plan file.
// When planPath is empty, returns an empty plan.
func LoadBundleTestPlan(planPath string) (BundleTestPlan, error) {
	if strings.TrimSpace(planPath) == "" {
		return BundleTestPlan{}, nil
	}
	raw, err := os.ReadFile(planPath)
	if err != nil {
		return BundleTestPlan{}, fmt.Errorf("Could not read bundle test plan %s: %w", planPath, err)
	}
	var plan BundleTestPlan
	if err := json.Unmarshal(StripJSONComments(raw), &plan); err != nil {
		return BundleTestPlan{}, fmt.Errorf("Could not parse bundle test plan %s: %w", planPath, err)
	}
	return plan, nil
}

// WriteBundleTestReport writes a JSON bundle test report to reportPath (creating parent dirs).
func WriteBundleTestReport(report BundleTestReport, reportPath string) (string, error) {
	outPath := reportPath
	if strings.TrimSpace(outPath) == "" {
		outPath = defaultBundleTestReportPath(bundleTestRunStamp())
	}
	absPath, err := filepath.Abs(outPath)
	if err != nil {
		return "", err
	}
	if err := os.MkdirAll(filepath.Dir(absPath), 0o755); err != nil {
		return "", err
	}
	encoded, err := json.MarshalIndent(report, "", "  ")
	if err != nil {
		return "", err
	}
	encoded = append(encoded, '\n')
	if err := os.WriteFile(absPath, encoded, 0o644); err != nil {
		return "", err
	}
	return absPath, nil
}

// ParseBundleTestArgs parses `wgsextractd test-bundle` CLI arguments matching bundle-test-cli.ts.
func ParseBundleTestArgs(argv []string) (BundleTestCLIArgs, error) {
	parsed := BundleTestCLIArgs{
		Inputs: BundleTestInputs{
			FieldValues:    make(BundleTestStringMap),
			ConfigValues:   make(BundleTestStringMap),
			CheckedOptions: make(BundleTestCheckedMap),
		},
	}
	readValue := func(flag string, idx int) (string, error) {
		if idx >= len(argv) || argv[idx] == "" || strings.HasPrefix(argv[idx], "--") {
			return "", fmt.Errorf("Missing value for %s", flag)
		}
		return argv[idx], nil
	}
	for i := 0; i < len(argv); i++ {
		arg := argv[i]
		switch arg {
		case "--help", "-h":
			parsed.Help = true
		case "--plan":
			i++
			val, err := readValue(arg, i)
			if err != nil {
				return parsed, err
			}
			abs, err := filepath.Abs(val)
			if err != nil {
				return parsed, err
			}
			parsed.PlanPath = abs
		case "--report":
			i++
			val, err := readValue(arg, i)
			if err != nil {
				return parsed, err
			}
			abs, err := filepath.Abs(val)
			if err != nil {
				return parsed, err
			}
			parsed.ReportPath = abs
		case "--log":
			i++
			val, err := readValue(arg, i)
			if err != nil {
				return parsed, err
			}
			abs, err := filepath.Abs(val)
			if err != nil {
				return parsed, err
			}
			parsed.LogPath = abs
		case "--workspace":
			i++
			val, err := readValue(arg, i)
			if err != nil {
				return parsed, err
			}
			parsed.Workspace = val
		case "--users-workspace":
			i++
			val, err := readValue(arg, i)
			if err != nil {
				return parsed, err
			}
			parsed.UsersWorkspace = val
		case "--dry-run":
			parsed.DryRun = true
		case "--quiet":
			parsed.Quiet = true
		case "--run-setup":
			parsed.RunSetup = true
		case "--action":
			i++
			val, err := readValue(arg, i)
			if err != nil {
				return parsed, err
			}
			parsed.Actions = append(parsed.Actions, val)
		case "--input":
			i++
			val, err := readValue(arg, i)
			if err != nil {
				return parsed, err
			}
			k, v, err := parseKeyValueArg(val, arg)
			if err != nil {
				return parsed, err
			}
			parsed.Inputs.FieldValues[k] = v
		case "--config":
			i++
			val, err := readValue(arg, i)
			if err != nil {
				return parsed, err
			}
			k, v, err := parseKeyValueArg(val, arg)
			if err != nil {
				return parsed, err
			}
			parsed.Inputs.ConfigValues[k] = v
		case "--checked":
			i++
			val, err := readValue(arg, i)
			if err != nil {
				return parsed, err
			}
			k, v, err := parseKeyValueArg(val, arg)
			if err != nil {
				return parsed, err
			}
			var items []string
			for _, part := range strings.Split(v, ",") {
				if trimmed := strings.TrimSpace(part); trimmed != "" {
					items = append(items, trimmed)
				}
			}
			parsed.Inputs.CheckedOptions[k] = items
		default:
			if !strings.HasPrefix(arg, "--") && parsed.Bundle == "" {
				parsed.Bundle = arg
			} else {
				return parsed, fmt.Errorf("Unknown argument: %s", arg)
			}
		}
	}
	return parsed, nil
}

func parseKeyValueArg(raw, optionName string) (string, string, error) {
	sep := strings.IndexByte(raw, '=')
	if sep < 0 {
		return "", "", fmt.Errorf("%s values must use key=value.", optionName)
	}
	key := strings.TrimSpace(raw[:sep])
	if key == "" {
		return "", "", fmt.Errorf("%s values must include a non-empty key.", optionName)
	}
	return key, raw[sep+1:], nil
}

// RunBundleTestCLI implements the `wgsextractd test-bundle` subcommand. Returns exit code (0 or 1).
func RunBundleTestCLI(ctx context.Context, argv []string, stdout, stderr io.Writer) int {
	if stdout == nil {
		stdout = os.Stdout
	}
	if stderr == nil {
		stderr = os.Stderr
	}
	args, err := ParseBundleTestArgs(argv)
	if err != nil {
		fmt.Fprintf(stderr, "Bundle test failed: %v\n", err)
		return 1
	}
	if args.Help {
		printBundleTestHelp(stdout)
		return 0
	}
	if args.Bundle == "" {
		fmt.Fprintln(stderr, "Bundle test failed: Provide a bundle path.")
		return 1
	}
	plan, err := LoadBundleTestPlan(args.PlanPath)
	if err != nil {
		fmt.Fprintf(stderr, "Bundle test failed: %v\n", err)
		return 1
	}
	plan.Inputs = mergeBundleTestInputs(plan.Inputs, args.Inputs)
	if args.RunSetup {
		plan.Steps = append(plan.Steps, BundleTestStep{Kind: "setup"})
	}
	for _, actionID := range args.Actions {
		plan.Steps = append(plan.Steps, BundleTestStep{Kind: "action", ActionID: actionID})
	}
	if len(plan.Steps) == 0 {
		fmt.Fprintln(stderr, "Bundle test failed: Provide --plan, --run-setup, or at least one --action.")
		return 1
	}

	stamp := bundleTestRunStamp()
	reportPath := args.ReportPath
	if reportPath == "" {
		reportPath = defaultBundleTestReportPath(stamp)
	}
	logPath := args.LogPath
	if logPath == "" {
		logPath = defaultBundleTestLogPath(stamp)
	}
	if err := os.MkdirAll(filepath.Dir(logPath), 0o755); err != nil {
		fmt.Fprintf(stderr, "Bundle test failed: %v\n", err)
		return 1
	}
	logFile, err := os.Create(logPath)
	if err != nil {
		fmt.Fprintf(stderr, "Bundle test failed: %v\n", err)
		return 1
	}
	logWriter := bufio.NewWriter(logFile)
	writeLogLine := func(line string) {
		_, _ = logWriter.WriteString(line + "\n")
		_ = logWriter.Flush()
	}
	writeLogText := func(text string) {
		if text != "" {
			_, _ = logWriter.WriteString(text)
			_ = logWriter.Flush()
		}
	}

	sourceRoot, cleanup, err := ResolveBundleSourceRoot(args.Bundle)
	if err != nil {
		msg := fmt.Sprintf("Bundle test failed: %v", err)
		writeLogLine(msg)
		_ = logFile.Close()
		if !args.Quiet {
			fmt.Fprintln(stderr, msg)
		}
		return 1
	}
	defer cleanup()

	opts := BundleTestOptions{
		DryRun: args.DryRun,
		ProgressHandler: func(ev BundleTestEvent) {
			if ev.Type == "message" {
				writeLogLine(ev.Text)
				if !args.Quiet {
					fmt.Fprintln(stdout, ev.Text)
				}
			} else if ev.Type == "command-output" {
				writeLogText(ev.Text)
				if !args.Quiet {
					_, _ = io.WriteString(stdout, ev.Text)
				}
			}
		},
	}
	if args.Workspace != "" {
		absWS, aerr := filepath.Abs(args.Workspace)
		if aerr != nil {
			msg := fmt.Sprintf("Bundle test failed: %v", aerr)
			writeLogLine(msg)
			_ = logFile.Close()
			if !args.Quiet {
				fmt.Fprintln(stderr, msg)
			}
			return 1
		}
		opts.WorkspaceDir = absWS
	}
	if args.UsersWorkspace != "" {
		absUW, aerr := filepath.Abs(args.UsersWorkspace)
		if aerr != nil {
			msg := fmt.Sprintf("Bundle test failed: %v", aerr)
			writeLogLine(msg)
			_ = logFile.Close()
			if !args.Quiet {
				fmt.Fprintln(stderr, msg)
			}
			return 1
		}
		opts.UsersWorkspaceDir = absUW
	}

	report, err := RunBundleTest(ctx, sourceRoot, plan, opts)
	if err != nil {
		msg := fmt.Sprintf("Bundle test failed: %v", err)
		writeLogLine(msg)
		_ = logFile.Close()
		if !args.Quiet {
			fmt.Fprintln(stderr, msg)
		}
		return 1
	}
	writtenReport, err := WriteBundleTestReport(report, reportPath)
	if err != nil {
		msg := fmt.Sprintf("Bundle test failed: %v", err)
		writeLogLine(msg)
		_ = logFile.Close()
		if !args.Quiet {
			fmt.Fprintln(stderr, msg)
		}
		return 1
	}
	summary := fmt.Sprintf("Bundle test %s: %d passed, %d failed, %d skipped.",
		report.Status, report.Summary.Passed, report.Summary.Failed, report.Summary.Skipped)
	writeLogLine(summary)
	writeLogLine("Report: " + writtenReport)
	writeLogLine("Log: " + logPath)
	_ = logFile.Close()
	if !args.Quiet {
		fmt.Fprintln(stdout, summary)
		fmt.Fprintln(stdout, "Report: "+writtenReport)
		fmt.Fprintln(stdout, "Log: "+logPath)
	}
	if report.Status == "failed" {
		return 1
	}
	return 0
}

func printBundleTestHelp(w io.Writer) {
	fmt.Fprint(w, `Run a WebUI bundle action test plan and write a JSON report.

Usage:
  wgsextractd test-bundle [options] <bundle>

Options:
  --plan <path>            Path to a JSON bundle test plan.
  --report <path>          Write the JSON report to this path.
  --log <path>             Write the live bundle test console log to this path.
  --workspace <path>       Use this bundle workspace directory for the test run.
  --users-workspace <path> Use this users workspace directory (default: the bundle workspace when
                           --workspace is given, else the app's).
  --dry-run                Render setup and action commands without executing them.
  --run-setup              Run bundle setup before any --action steps.
  --action <id>            Action id to run. Repeat for multiple actions.
  --input <key=value>      Set an input field. Repeat for multiple inputs.
  --config <key=value>     Set a config value. Repeat for multiple config values.
  --checked <key=a,b>      Set checkbox selections. Repeat for multiple controls.
  --quiet                  Suppress live progress output.
  -h, --help               Show help information.
`)
}

// RunBundleTest executes a bundle test plan against bundlePath and returns a structured report.
func RunBundleTest(ctx context.Context, bundlePath string, plan BundleTestPlan, opts BundleTestOptions) (BundleTestReport, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	startedAt := bundleTestTimestamp()
	sourceRoot, err := filepath.Abs(bundlePath)
	if err != nil {
		return BundleTestReport{}, err
	}
	sourceManifest, err := LoadManifestFromRoot(sourceRoot)
	if err != nil {
		return BundleTestReport{}, err
	}

	appDataDir := opts.AppDataDir
	if appDataDir == "" {
		appDataDir = AppSupportDirectory()
	}
	workspaceRoot, usersRoot, err := prepareBundleTestWorkspace(sourceManifest, sourceRoot, opts.WorkspaceDir, opts.UsersWorkspaceDir, appDataDir)
	if err != nil {
		return BundleTestReport{}, err
	}

	manifest, err := LoadManifestFromRoot(workspaceRoot)
	if err != nil {
		return BundleTestReport{}, err
	}

	pm := opts.ProcessManager
	if pm == nil {
		maxOut := opts.MaxOutputBytes
		if maxOut <= 0 {
			maxOut = defaultBundleTestMaxOutput
		}
		maxErr := opts.MaxErrorBytes
		if maxErr <= 0 {
			maxErr = defaultBundleTestMaxError
		}
		pm = NewProcessManager(ProcessManagerOptions{
			MaxOutputBytes: maxOut,
			MaxErrorBytes:  maxErr,
		})
	}

	bootstrap := !opts.DryRun
	if opts.BootstrapConfig != nil {
		bootstrap = *opts.BootstrapConfig
	}
	planInputs := BundleTestInputs{}
	if plan.Inputs != nil {
		planInputs = *plan.Inputs
	}
	rt, err := makeBundleTestRuntime(ctx, manifest, workspaceRoot, usersRoot, appDataDir, planInputs, bootstrap, pm)
	if err != nil {
		return BundleTestReport{}, err
	}

	var messages []string
	if opts.WorkspaceDir != "" {
		messages = append(messages, "[bundle] Using test workspace: "+workspaceRoot)
	} else {
		messages = append(messages, "[bundle] Using bundle workspace: "+workspaceRoot)
	}

	emit := opts.ProgressHandler
	if emit == nil {
		emit = func(BundleTestEvent) {}
	}
	planTitle := plan.Name
	if planTitle == "" {
		planTitle = manifest.DisplayName
	}
	emit(BundleTestEvent{
		Type: "message",
		Text: fmt.Sprintf("Bundle test started: %s (%d steps)", planTitle, len(plan.Steps)),
	})
	for _, msg := range messages {
		emit(BundleTestEvent{Type: "message", Text: msg})
	}

	reports := make([]BundleTestStepReport, 0, len(plan.Steps))
	skipRemaining := false
	for idx, step := range plan.Steps {
		stepNum := idx + 1
		if skipRemaining {
			emit(BundleTestEvent{
				Type: "message",
				Text: fmt.Sprintf("Step %d/%d skipped after a previous failure.", stepNum, len(plan.Steps)),
			})
			reports = append(reports, makeSkippedStepReport(step, stepNum, "Skipped after a previous failure."))
			continue
		}
		emit(BundleTestEvent{
			Type: "message",
			Text: fmt.Sprintf("Step %d/%d started: %s", stepNum, len(plan.Steps), bundleTestStepDescription(step)),
		})
		stepReport := runBundleTestStep(ctx, step, stepNum, manifest, workspaceRoot, usersRoot, appDataDir, rt, pm, opts.DryRun, emit)
		reports = append(reports, stepReport)
		emitBundleTestStepFinished(stepReport, len(plan.Steps), emit)
		if stepReport.Status == "failed" && !step.ContinueOnFailure {
			skipRemaining = true
		}
	}

	var summary BundleTestSummary
	summary.Total = len(reports)
	for _, r := range reports {
		switch r.Status {
		case "passed":
			summary.Passed++
		case "failed":
			summary.Failed++
		case "skipped":
			summary.Skipped++
		}
	}
	status := "passed"
	if summary.Failed > 0 {
		status = "failed"
	}

	return BundleTestReport{
		PlanName:      plan.Name,
		BundleID:      manifest.ID,
		BundleName:    manifest.DisplayName,
		BundleVersion: manifest.Version,
		BundleRoot:    workspaceRoot,
		Status:        status,
		StartedAt:     startedAt,
		FinishedAt:    bundleTestTimestamp(),
		Summary:       summary,
		Messages:      messages,
		Steps:         reports,
	}, nil
}

type bundleTestRuntime struct {
	context CommandContext
}

func prepareBundleTestWorkspace(
	manifest *BundleManifest,
	sourceRoot, explicitWorkspace, explicitUsers, appDataDir string,
) (workspaceRoot, usersRoot string, err error) {
	if explicitWorkspace != "" {
		workspaceRoot, err = filepath.Abs(explicitWorkspace)
		if err != nil {
			return "", "", err
		}
		if err := assertSafeExplicitBundleWorkspace(workspaceRoot, sourceRoot); err != nil {
			return "", "", err
		}
	} else {
		workspaceRoot = filepath.Join(appDataDir, "BundleWorkspaces", SafePathComponent(manifest.ID))
	}

	if explicitUsers != "" {
		usersRoot, err = filepath.Abs(explicitUsers)
		if err != nil {
			return "", "", err
		}
	} else if explicitWorkspace != "" {
		usersRoot = workspaceRoot
	} else {
		resolved, rerr := ResolveUsersWorkspaceForUninstall(manifest, appDataDir)
		if rerr == nil && resolved != "" {
			usersRoot = resolved
		} else {
			usersRoot = workspaceRoot
		}
	}

	if err := os.MkdirAll(workspaceRoot, 0o755); err != nil {
		return "", "", err
	}
	if usersRoot != workspaceRoot {
		if err := os.MkdirAll(usersRoot, 0o755); err != nil {
			return "", "", err
		}
	}
	if err := os.WriteFile(filepath.Join(workspaceRoot, workspaceSentinelFileName), []byte(workspaceSentinelContents), 0o644); err != nil {
		return "", "", err
	}

	if filepath.Clean(sourceRoot) != filepath.Clean(workspaceRoot) {
		if err := syncBundleSourceToWorkspace(manifest, sourceRoot, workspaceRoot); err != nil {
			return "", "", err
		}
	}
	markBundleScriptsExecutable(workspaceRoot)
	return workspaceRoot, usersRoot, nil
}

func assertSafeExplicitBundleWorkspace(workspaceRoot, sourceRoot string) error {
	cleanWS := filepath.Clean(workspaceRoot)
	cleanSrc := filepath.Clean(sourceRoot)
	if cleanWS == cleanSrc {
		return nil
	}
	entries, err := os.ReadDir(cleanWS)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil
		}
		return err
	}
	if len(entries) == 0 {
		return nil
	}
	if _, err := os.Stat(filepath.Join(cleanWS, workspaceSentinelFileName)); err == nil {
		return nil
	}
	if _, err := os.Stat(filepath.Join(cleanWS, "manifest.json")); err == nil {
		return nil
	}
	return fmt.Errorf("Refusing to reuse non-empty directory as a bundle workspace: %s", cleanWS)
}

func syncBundleSourceToWorkspace(manifest *BundleManifest, sourceRoot, workspaceRoot string) error {
	preserved := preservedWorkspaceNames(manifest, workspaceRoot)
	entries, err := os.ReadDir(sourceRoot)
	if err != nil {
		return err
	}
	for _, entry := range entries {
		name := entry.Name()
		if strings.HasPrefix(name, ".") {
			continue
		}
		dst := filepath.Join(workspaceRoot, name)
		if _, keep := preserved[name]; keep {
			if _, serr := os.Stat(dst); serr == nil {
				continue
			}
		}
		src := filepath.Join(sourceRoot, name)
		if name == "state.json" {
			if _, serr := os.Stat(dst); serr == nil {
				continue
			}
		}
		if err := os.RemoveAll(dst); err != nil {
			return err
		}
		if err := copyPathRecursive(src, dst); err != nil {
			return err
		}
	}
	return nil
}

func preservedWorkspaceNames(manifest *BundleManifest, workspaceRoot string) map[string]struct{} {
	out := map[string]struct{}{
		"state.json": {},
	}
	for _, ctrl := range manifestConfigEditorControls(manifest) {
		if ctrl.ConfigFile == nil || ctrl.ConfigFile.Path == "" {
			continue
		}
		expanded := ExpandPathTokens(ctrl.ConfigFile.Path, workspaceRoot, workspaceRoot, AppSupportDirectory(), "")
		rel, err := filepath.Rel(workspaceRoot, ResolveUserPath(expanded, workspaceRoot))
		if err != nil || strings.HasPrefix(rel, "..") || filepath.IsAbs(rel) {
			continue
		}
		top := strings.Split(filepath.ToSlash(rel), "/")[0]
		if top != "" && top != "." {
			out[top] = struct{}{}
		}
	}
	return out
}

func copyPathRecursive(src, dst string) error {
	info, err := os.Lstat(src)
	if err != nil {
		return err
	}
	if info.Mode()&os.ModeSymlink != 0 {
		target, err := os.Readlink(src)
		if err != nil {
			return err
		}
		return os.Symlink(target, dst)
	}
	if info.IsDir() {
		if err := os.MkdirAll(dst, info.Mode().Perm()); err != nil {
			return err
		}
		entries, err := os.ReadDir(src)
		if err != nil {
			return err
		}
		for _, entry := range entries {
			if err := copyPathRecursive(filepath.Join(src, entry.Name()), filepath.Join(dst, entry.Name())); err != nil {
				return err
			}
		}
		return nil
	}
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	out, err := os.OpenFile(dst, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, info.Mode().Perm())
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		_ = out.Close()
		return err
	}
	return out.Close()
}

func markBundleScriptsExecutable(workspaceRoot string) {
	if runtime.GOOS == "windows" {
		return
	}
	scriptsDir := filepath.Join(workspaceRoot, "scripts")
	_ = filepath.WalkDir(scriptsDir, func(p string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return nil
		}
		if strings.HasSuffix(strings.ToLower(d.Name()), ".sh") {
			if info, serr := d.Info(); serr == nil {
				_ = os.Chmod(p, info.Mode().Perm()|0o755)
			}
		}
		return nil
	})
}

func manifestAllControls(manifest *BundleManifest) []ControlSpec {
	var out []ControlSpec
	if manifest == nil {
		return out
	}
	for _, page := range manifest.Pages {
		for _, section := range page.Sections {
			out = append(out, section.Controls...)
		}
	}
	return out
}

func manifestConfigEditorControls(manifest *BundleManifest) []ControlSpec {
	var out []ControlSpec
	for _, ctrl := range manifestAllControls(manifest) {
		if ctrl.Kind == "configEditor" {
			out = append(out, ctrl)
		}
	}
	return out
}

func settingKeyOf(s ConfigSetting) string {
	if s.Key != "" {
		return s.Key
	}
	return s.ID
}

func configValueKey(ctrl ControlSpec, setting ConfigSetting) string {
	return ctrl.ID + "." + setting.ID
}

func controlDefaultString(raw json.RawMessage) string {
	return rawJSONScalarToString(raw)
}

func settingDefaultString(v any) string {
	if v == nil {
		return ""
	}
	return scalarString(v)
}

func persistsFieldValue(kind string) bool {
	switch kind {
	case "text", "path", "dropdown", "picker", "toggle", "number", "textarea", "password", "radio":
		return true
	default:
		return false
	}
}

func resolveManifestConfigPath(ctrl ControlSpec, workspaceRoot, usersRoot, appDataDir string) string {
	if ctrl.ConfigFile == nil || ctrl.ConfigFile.Path == "" {
		return ""
	}
	expanded := ExpandPathTokens(ctrl.ConfigFile.Path, workspaceRoot, usersRoot, appDataDir, "")
	return ResolveUserPath(expanded, workspaceRoot)
}

func bootstrapBundleTestConfigFiles(
	ctx context.Context,
	manifest *BundleManifest,
	workspaceRoot, usersRoot, appDataDir string,
	pm *ProcessManager,
) error {
	for _, ctrl := range manifestConfigEditorControls(manifest) {
		if ctrl.ConfigFile == nil || ctrl.ConfigFile.Bootstrap == nil {
			continue
		}
		bs := ctrl.ConfigFile.Bootstrap
		if bs.Mode == "none" {
			continue
		}
		targetPath := resolveManifestConfigPath(ctrl, workspaceRoot, usersRoot, appDataDir)
		if targetPath == "" {
			continue
		}
		if bs.Mode == "" || bs.Mode == "createIfMissing" {
			if _, err := os.Stat(targetPath); err == nil {
				continue
			}
		}
		if bs.Script != nil && bs.Script.Path != "" {
			scriptPath, err := ResolvePlatformScriptPath(bs.Script.Path, workspaceRoot)
			if err != nil {
				return err
			}
			args := make([]string, len(bs.Script.Arguments))
			for i, a := range bs.Script.Arguments {
				args[i] = ExpandPathTokens(a, workspaceRoot, usersRoot, appDataDir, targetPath)
			}
			res, err := pm.Run(ctx, scriptPath, args, RunOptions{
				Cwd:     workspaceRoot,
				Env:     MergeEnvironment(nil, BundleEnvironment(workspaceRoot, usersRoot, appDataDir)),
				Timeout: defaultBootstrapTimeout,
			})
			if err != nil {
				return err
			}
			if res.ExitCode == nil || *res.ExitCode != 0 {
				return fmt.Errorf("Config bootstrap script %s failed: %s", bs.Script.Path, strings.TrimSpace(res.Stderr))
			}
			if strings.TrimSpace(res.Stdout) != "" {
				if err := os.MkdirAll(filepath.Dir(targetPath), 0o755); err != nil {
					return err
				}
				if _, serr := os.Stat(targetPath); errors.Is(serr, os.ErrNotExist) {
					contents, err := bootstrapTOML(res.Stdout)
					if err != nil {
						return fmt.Errorf("config bootstrap script %s: %w", bs.Script.Path, err)
					}
					if err := os.WriteFile(targetPath, contents, 0o644); err != nil {
						return err
					}
				}
			}
		}
	}
	return nil
}

// The desktop scripts return a JSON document containing TOML. Keep the
// manifest's target path and accept scripts that emit TOML directly, too.
func bootstrapTOML(stdout string) ([]byte, error) {
	if strings.HasPrefix(strings.TrimSpace(stdout), "{") {
		var document struct {
			Contents *string `json:"contents"`
		}
		if err := json.Unmarshal([]byte(stdout), &document); err != nil {
			return nil, err
		}
		if document.Contents == nil {
			return nil, errors.New("missing config contents")
		}
		stdout = *document.Contents
	}
	// Don't leave a malformed file that would break every subsequent run.
	contents := []byte(stdout)
	var config map[string]any
	if err := toml.Unmarshal(contents, &config); err != nil {
		return nil, err
	}
	return contents, nil
}

func readFlatTOMLStrings(filePath string) (map[string]string, error) {
	raw, err := os.ReadFile(filePath)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	var doc map[string]any
	if err := toml.Unmarshal(raw, &doc); err != nil {
		return nil, err
	}
	out := make(map[string]string, len(doc))
	for k, v := range doc {
		if v == nil {
			continue
		}
		switch typed := v.(type) {
		case string:
			out[k] = typed
		case bool:
			out[k] = strconv.FormatBool(typed)
		case int64:
			out[k] = strconv.FormatInt(typed, 10)
		case float64:
			out[k] = strconv.FormatFloat(typed, 'f', -1, 64)
		case []any:
			parts := make([]string, 0, len(typed))
			for _, item := range typed {
				parts = append(parts, scalarString(item))
			}
			out[k] = strings.Join(parts, ",")
		}
	}
	return out, nil
}

func makeBundleTestRuntime(
	ctx context.Context,
	manifest *BundleManifest,
	workspaceRoot, usersRoot, appDataDir string,
	planInputs BundleTestInputs,
	bootstrapConfig bool,
	pm *ProcessManager,
) (*bundleTestRuntime, error) {
	if bootstrapConfig {
		if err := bootstrapBundleTestConfigFiles(ctx, manifest, workspaceRoot, usersRoot, appDataDir, pm); err != nil {
			return nil, err
		}
	}

	configVals := make(map[string]string)
	for _, ctrl := range manifestConfigEditorControls(manifest) {
		for _, setting := range ctrl.Settings {
			configVals[configValueKey(ctrl, setting)] = settingDefaultString(setting.Value)
		}
		cfgPath := resolveManifestConfigPath(ctrl, workspaceRoot, usersRoot, appDataDir)
		if cfgPath == "" {
			continue
		}
		fileVals, err := readFlatTOMLStrings(cfgPath)
		if err != nil {
			return nil, err
		}
		for _, setting := range ctrl.Settings {
			if fv, ok := fileVals[settingKeyOf(setting)]; ok {
				configVals[configValueKey(ctrl, setting)] = fv
			}
		}
	}

	fieldVals := make(map[string]string)
	for _, ctrl := range manifestAllControls(manifest) {
		if persistsFieldValue(ctrl.Kind) {
			fieldVals[ctrl.ID] = controlDefaultString(ctrl.Value)
		}
	}
	for _, ctrl := range manifestConfigEditorControls(manifest) {
		for _, setting := range ctrl.Settings {
			val := configVals[configValueKey(ctrl, setting)]
			if _, ok := fieldVals[settingKeyOf(setting)]; ok {
				fieldVals[settingKeyOf(setting)] = val
			}
			if _, ok := fieldVals[setting.ID]; ok {
				fieldVals[setting.ID] = val
			}
		}
	}

	checkedOpts := make(map[string][]string)
	for _, ctrl := range manifestAllControls(manifest) {
		if ctrl.Kind != "checkboxGroup" {
			continue
		}
		var defaults []string
		validIDs := make(map[string]struct{}, len(ctrl.Options))
		for _, opt := range ctrl.Options {
			validIDs[opt.ID] = struct{}{}
			if opt.Selected {
				defaults = append(defaults, opt.ID)
			}
		}
		checkedOpts[ctrl.ID] = defaults
		for _, cfgCtrl := range manifestConfigEditorControls(manifest) {
			for _, setting := range cfgCtrl.Settings {
				if setting.ID == ctrl.ID || setting.Key == ctrl.ID {
					raw := configVals[configValueKey(cfgCtrl, setting)]
					var items []string
					for _, part := range strings.Split(raw, ",") {
						p := strings.TrimSpace(part)
						if p == "" {
							continue
						}
						if len(validIDs) > 0 {
							if _, ok := validIDs[p]; !ok {
								continue
							}
						}
						items = append(items, p)
					}
					if len(items) > 0 {
						checkedOpts[ctrl.ID] = items
					}
				}
			}
		}
	}

	expanded := expandBundleTestInputs(planInputs, workspaceRoot, usersRoot, appDataDir)
	for k, v := range expanded.FieldValues {
		fieldVals[k] = v
	}
	for k, v := range expanded.ConfigValues {
		configVals[k] = v
	}
	for k, v := range expanded.CheckedOptions {
		checkedOpts[k] = v
	}

	homeDir, _ := os.UserHomeDir()
	var setupSteps []SetupStep
	if manifest.Setup != nil {
		setupSteps = SetupStepsForPlatform(manifest.Setup.Steps, runtime.GOOS)
	}

	return &bundleTestRuntime{
		context: CommandContext{
			SetupReady:         len(setupSteps) == 0,
			FieldValues:        stringMapToAnyMap(fieldVals),
			CheckedOptions:     CheckedOptionsForContext(checkedOpts),
			ConfigValues:       stringMapToAnyMap(configVals),
			RowValues:          map[string]any{},
			BundleRootPath:     workspaceRoot,
			UsersWorkspacePath: usersRoot,
			HomePath:           homeDir,
			MultiPathControls:  MultiPathControlsFromManifest(manifest),
		},
	}, nil
}

func stringMapToAnyMap(src map[string]string) map[string]any {
	out := make(map[string]any, len(src))
	for k, v := range src {
		out[k] = v
	}
	return out
}

func mergeAnyMap(base map[string]any, overrides map[string]string) map[string]any {
	out := make(map[string]any, len(base)+len(overrides))
	for k, v := range base {
		out[k] = v
	}
	for k, v := range overrides {
		out[k] = v
	}
	return out
}

func mergeStringMap(base, overrides map[string]string) map[string]string {
	out := make(map[string]string, len(base)+len(overrides))
	for k, v := range base {
		out[k] = v
	}
	for k, v := range overrides {
		out[k] = v
	}
	return out
}

func expandBundleTestInputs(inputs BundleTestInputs, workspaceRoot, usersRoot, appDataDir string) BundleTestInputs {
	out := BundleTestInputs{
		FieldValues:    make(BundleTestStringMap, len(inputs.FieldValues)),
		ConfigValues:   make(BundleTestStringMap, len(inputs.ConfigValues)),
		CheckedOptions: make(BundleTestCheckedMap, len(inputs.CheckedOptions)),
	}
	for k, v := range inputs.FieldValues {
		out.FieldValues[k] = ExpandPathTokens(v, workspaceRoot, usersRoot, appDataDir, "")
	}
	for k, v := range inputs.ConfigValues {
		out.ConfigValues[k] = ExpandPathTokens(v, workspaceRoot, usersRoot, appDataDir, "")
	}
	for k, vals := range inputs.CheckedOptions {
		exp := make([]string, len(vals))
		for i, v := range vals {
			exp[i] = ExpandPathTokens(v, workspaceRoot, usersRoot, appDataDir, "")
		}
		out.CheckedOptions[k] = exp
	}
	return out
}

func mergeBundleTestInputs(base *BundleTestInputs, overrides BundleTestInputs) *BundleTestInputs {
	merged := &BundleTestInputs{
		FieldValues:    make(BundleTestStringMap),
		ConfigValues:   make(BundleTestStringMap),
		CheckedOptions: make(BundleTestCheckedMap),
	}
	if base != nil {
		for k, v := range base.FieldValues {
			merged.FieldValues[k] = v
		}
		for k, v := range base.ConfigValues {
			merged.ConfigValues[k] = v
		}
		for k, v := range base.CheckedOptions {
			merged.CheckedOptions[k] = append([]string(nil), v...)
		}
	}
	for k, v := range overrides.FieldValues {
		merged.FieldValues[k] = v
	}
	for k, v := range overrides.ConfigValues {
		merged.ConfigValues[k] = v
	}
	for k, v := range overrides.CheckedOptions {
		merged.CheckedOptions[k] = append([]string(nil), v...)
	}
	return merged
}

func runBundleTestStep(
	ctx context.Context,
	step BundleTestStep,
	index int,
	manifest *BundleManifest,
	workspaceRoot, usersRoot, appDataDir string,
	rt *bundleTestRuntime,
	pm *ProcessManager,
	dryRun bool,
	emit BundleTestEmit,
) BundleTestStepReport {
	switch step.Kind {
	case "setup":
		return runSetupTestStep(ctx, step, index, manifest, workspaceRoot, usersRoot, appDataDir, rt, pm, dryRun, emit)
	case "dataSource":
		return runDataSourceTestStep(ctx, step, index, manifest, workspaceRoot, usersRoot, appDataDir, rt, pm, dryRun, emit)
	case "action":
		return runActionTestStep(ctx, step, index, manifest, workspaceRoot, usersRoot, appDataDir, rt, pm, dryRun, emit)
	default:
		started := time.Now().UTC()
		msg := fmt.Sprintf("Unsupported bundle test step kind: %s", step.Kind)
		return makeStepReport(step, index, started, "failed", stepReportValues{Error: &msg})
	}
}

func runSetupTestStep(
	ctx context.Context,
	step BundleTestStep,
	index int,
	manifest *BundleManifest,
	workspaceRoot, usersRoot, appDataDir string,
	rt *bundleTestRuntime,
	pm *ProcessManager,
	dryRun bool,
	emit BundleTestEmit,
) BundleTestStepReport {
	started := time.Now().UTC()
	var outputBuf strings.Builder
	var lastExit *int
	var stepErr string

	var setupSteps []SetupStep
	if manifest.Setup != nil {
		setupSteps = SetupStepsForPlatform(manifest.Setup.Steps, runtime.GOOS)
	}
	cmdSummary := setupCommandSummary(len(setupSteps))
	appendOutput := func(text string) {
		outputBuf.WriteString(text)
		emit(BundleTestEvent{Type: "command-output", Text: text})
	}
	appendMessage := func(text string) {
		outputBuf.WriteString(text + "\n")
		emit(BundleTestEvent{Type: "message", Text: text})
	}

	if dryRun {
		for _, ss := range setupSteps {
			sc, err := SetupCommandForStep(ss, workspaceRoot, usersRoot, appDataDir)
			if err != nil {
				msg := err.Error()
				return makeStepReport(step, index, started, "failed", stepReportValues{
					Command: cmdSummary,
					Output:  outputBuf.String(),
					Error:   &msg,
				})
			}
			display, err := PlatformCommand(sc.Executable, sc.Arguments)
			if err != nil {
				msg := err.Error()
				return makeStepReport(step, index, started, "failed", stepReportValues{
					Command: cmdSummary,
					Output:  outputBuf.String(),
					Error:   &msg,
				})
			}
			appendMessage(fmt.Sprintf("==> %s\n$ %s", sc.Label, CommandLine(display.Executable, display.Args)))
		}
		return makeStepReport(step, index, started, "skipped", stepReportValues{
			Command: cmdSummary,
			Output:  outputBuf.String(),
		})
	}

	runCtx := ctx
	var cancel context.CancelFunc
	if step.TimeoutSeconds > 0 {
		runCtx, cancel = context.WithTimeout(ctx, time.Duration(step.TimeoutSeconds*float64(time.Second)))
		defer cancel()
	}

	rt.context.SetupReady = false
	summary, err := RunSetup(runCtx, manifest, workspaceRoot, pm, func(ev SetupEvent) {
		switch ev.Type {
		case "step-start":
			if ev.Step != nil {
				appendMessage(fmt.Sprintf("==> %s\n$ %s", ev.Step.Label, ev.Step.Command))
			}
		case "output":
			appendOutput(ev.Text)
		case "step-complete":
			if ev.StepResult != nil {
				if ev.StepResult.ExitCode != nil {
					code := *ev.StepResult.ExitCode
					lastExit = &code
				}
				appendMessage(setupStepResultLine(*ev.StepResult))
			}
		case "complete":
			if ev.Summary != nil && ev.Summary.Error != "" {
				stepErr = ev.Summary.Error
			}
		}
	}, SetupRunOptions{
		UsersWorkspace: usersRoot,
		AppDataDir:     appDataDir,
	})
	timedOut := step.TimeoutSeconds > 0 && errors.Is(runCtx.Err(), context.DeadlineExceeded)
	if err != nil {
		stepErr = err.Error()
	} else {
		rt.context.SetupReady = summary.Status == "ok" || summary.Status == "warning"
		if summary.Status == "failed" && stepErr == "" {
			stepErr = "Setup failed."
		}
	}
	if stepErr == "" {
		stepErr = outputExpectationFailure(outputBuf.String(), step)
	}
	var errPtr *string
	status := "passed"
	if stepErr != "" {
		status = "failed"
		errPtr = &stepErr
	}
	return makeStepReport(step, index, started, status, stepReportValues{
		Command:  cmdSummary,
		ExitCode: lastExit,
		TimedOut: timedOut,
		Output:   outputBuf.String(),
		Error:    errPtr,
	})
}

func runActionTestStep(
	ctx context.Context,
	step BundleTestStep,
	index int,
	manifest *BundleManifest,
	workspaceRoot, usersRoot, appDataDir string,
	rt *bundleTestRuntime,
	pm *ProcessManager,
	dryRun bool,
	emit BundleTestEmit,
) BundleTestStepReport {
	started := time.Now().UTC()
	var outputBuf strings.Builder

	action, resolvedCtx, missing, err := resolveBundleTestAction(ctx, step, manifest, rt.context, workspaceRoot, usersRoot, appDataDir)
	if err != nil {
		msg := err.Error()
		return makeStepReport(step, index, started, "failed", stepReportValues{
			ActionID: step.ActionID,
			Output:   outputBuf.String(),
			Error:    &msg,
		})
	}
	if len(missing) > 0 {
		msg := "Missing input values: " + strings.Join(missing, ", ")
		return makeStepReport(step, index, started, "failed", stepReportValues{
			ActionID: step.ActionID,
			Error:    &msg,
		})
	}
	if !IsActionVisible(action, resolvedCtx) {
		msg := "Action is not visible for the provided inputs."
		return makeStepReport(step, index, started, "failed", stepReportValues{
			ActionID: step.ActionID,
			Error:    &msg,
		})
	}
	if disabled := DisabledReason(action, resolvedCtx); disabled != "" {
		msg := "Action is disabled: " + disabled
		return makeStepReport(step, index, started, "failed", stepReportValues{
			ActionID: step.ActionID,
			Error:    &msg,
		})
	}

	resultSpec := ResultDocumentSpecFor(manifest, action)
	if dryRun {
		cmdStr, derr := dryRunBundleTestActionCommand(action, resolvedCtx, workspaceRoot, resultSpec)
		if derr != nil {
			msg := derr.Error()
			return makeStepReport(step, index, started, "failed", stepReportValues{
				ActionID: step.ActionID,
				Error:    &msg,
			})
		}
		emit(BundleTestEvent{Type: "message", Text: "$ " + cmdStr})
		return makeStepReport(step, index, started, "skipped", stepReportValues{
			ActionID: step.ActionID,
			Command:  cmdStr,
		})
	}

	var timeout time.Duration
	if step.TimeoutSeconds > 0 {
		timeout = time.Duration(step.TimeoutSeconds * float64(time.Second))
	}
	var startedCmd string
	res, err := RunAction(ctx, action, resolvedCtx, workspaceRoot, pm, func(ev ActionEvent) {
		switch ev.Type {
		case "start":
			startedCmd = ev.Command
			emit(BundleTestEvent{Type: "message", Text: "$ " + ev.Command})
		case "output":
			outputBuf.WriteString(ev.Text)
			emit(BundleTestEvent{Type: "command-output", Text: ev.Text})
		}
	}, ActionOptions{
		UsersWorkspace:       usersRoot,
		AppDataDir:           appDataDir,
		ResultSpec:           resultSpec,
		Manifest:             manifest,
		Timeout:              timeout,
		ValidatePlaceholders: true,
	})
	if err != nil {
		timedOut := errors.Is(err, context.DeadlineExceeded) || strings.Contains(err.Error(), "timed out")
		msg := err.Error()
		return makeStepReport(step, index, started, "failed", stepReportValues{
			ActionID: step.ActionID,
			Command:  startedCmd,
			Output:   outputBuf.String(),
			TimedOut: timedOut,
			Error:    &msg,
		})
	}

	expectedCodes := step.ExpectedExitCodes
	if len(expectedCodes) == 0 {
		zero := 0
		expectedCodes = []*int{&zero}
	}
	var stepErr string
	if !exitCodeMatchesExpected(res.ExitCode, expectedCodes) {
		stepErr = fmt.Sprintf("Expected exit code %s but got %s.", formatExpectedCodes(expectedCodes), formatOptionalExitCode(res.ExitCode))
	}
	if stepErr == "" {
		stepErr = outputExpectationFailure(outputBuf.String(), step)
	}
	if stepErr == "" {
		stepErr = resultExpectationFailure(res.ResultDocument, res.HasResultDocument, step, workspaceRoot)
	}

	var resultJSON json.RawMessage
	if res.ResultDocument != nil && res.ResultDocument.Raw != nil {
		if encoded, merr := json.Marshal(res.ResultDocument.Raw); merr == nil {
			resultJSON = encoded
		}
	}
	cmdStr := startedCmd
	if cmdStr == "" {
		cmdStr = res.Command
	}
	var errPtr *string
	status := "passed"
	if stepErr != "" {
		status = "failed"
		errPtr = &stepErr
	}
	return makeStepReport(step, index, started, status, stepReportValues{
		ActionID: step.ActionID,
		Command:  cmdStr,
		ExitCode: res.ExitCode,
		Output:   outputBuf.String(),
		Result:   resultJSON,
		Error:    errPtr,
	})
}

func dryRunBundleTestActionCommand(action ActionSpec, cmdCtx CommandContext, workspaceRoot string, resultSpec *ResultDocumentSpec) (string, error) {
	if action.Command == nil {
		return "", fmt.Errorf("Action has no command: %s", action.ID)
	}
	withRes := CommandWithResultArguments(*action.Command, resultSpec, "<result document>", action.ResultCard)
	rendered := RenderedCommand(withRes, cmdCtx)
	executable := rendered.Executable
	if IsPlatformScriptReference(executable, workspaceRoot) {
		resolved, err := ResolvePlatformScriptPath(executable, workspaceRoot)
		if err != nil {
			return "", err
		}
		executable = resolved
	}
	display, err := PlatformCommand(executable, rendered.Arguments)
	if err != nil {
		return "", err
	}
	return CommandLine(display.Executable, display.Args), nil
}

type actionCandidate struct {
	action  ActionSpec
	context CommandContext
}

func resolveBundleTestAction(
	ctx context.Context,
	step BundleTestStep,
	manifest *BundleManifest,
	baseCtx CommandContext,
	workspaceRoot, usersRoot, appDataDir string,
) (ActionSpec, CommandContext, []string, error) {
	if step.ActionID == "" {
		return ActionSpec{}, CommandContext{}, nil, errors.New("Action steps must include actionID.")
	}
	var matches []actionCandidate
	for _, page := range manifest.Pages {
		if step.PageID != "" && page.ID != step.PageID {
			continue
		}
		for _, section := range page.Sections {
			if step.SectionID != "" && section.ID != step.SectionID {
				continue
			}
			if step.ControlID == "" {
				for _, act := range section.Actions {
					if act.ID == step.ActionID {
						matches = append(matches, actionCandidate{action: act, context: baseCtx})
					}
				}
			}
			for _, ctrl := range section.Controls {
				if step.ControlID != "" && ctrl.ID != step.ControlID {
					continue
				}
				for _, act := range ctrl.RowActions {
					if act.ID == step.ActionID {
						row := bundleTestStepRow(ctrl, step, workspaceRoot, usersRoot, appDataDir)
						matches = append(matches, actionCandidate{action: act, context: RowContext(baseCtx, row)})
					}
				}
			}
		}
	}
	if len(matches) == 0 {
		return ActionSpec{}, CommandContext{}, nil, errors.New(bundleTestPlanMismatch(manifest, "action", step, ""))
	}
	if len(matches) > 1 {
		return ActionSpec{}, CommandContext{}, nil, fmt.Errorf("Action id is ambiguous, add pageID/sectionID/controlID: %s", step.ActionID)
	}
	match := matches[0]
	if match.action.Command == nil {
		return ActionSpec{}, CommandContext{}, nil, fmt.Errorf("Action has no command: %s", step.ActionID)
	}
	stepInputs := BundleTestInputs{}
	if step.Inputs != nil {
		stepInputs = expandBundleTestInputs(*step.Inputs, workspaceRoot, usersRoot, appDataDir)
	}
	mergedCtx := match.context
	mergedCtx.FieldValues = mergeAnyMap(match.context.FieldValues, stepInputs.FieldValues)
	mergedCtx.ConfigValues = mergeAnyMap(match.context.ConfigValues, stepInputs.ConfigValues)
	mergedCtx.CheckedOptions = mergeStringMap(match.context.CheckedOptions, CheckedOptionsForContext(stepInputs.CheckedOptions))

	resolvedCtx, err := ContextWithFileState(ctx, mergedCtx, workspaceRoot, nil)
	if err != nil {
		return ActionSpec{}, CommandContext{}, nil, err
	}
	missing := MissingPlaceholders(*match.action.Command, resolvedCtx)
	return match.action, resolvedCtx, missing, nil
}

func bundleTestStepRow(ctrl ControlSpec, step BundleTestStep, workspaceRoot, usersRoot, appDataDir string) RowSpec {
	hydrated := HydrateRows(ctrl)
	var existing *RowSpec
	if step.RowID != "" {
		for i := range hydrated {
			if hydrated[i].ID == step.RowID {
				existing = &hydrated[i]
				break
			}
		}
	}
	if existing != nil && len(step.RowValues) == 0 {
		return *existing
	}
	vals := make(map[string]string)
	if existing != nil {
		for k, v := range existing.Values {
			vals[k] = v
		}
	}
	for k, v := range step.RowValues {
		vals[k] = ExpandPathTokens(v, workspaceRoot, usersRoot, appDataDir, "")
	}
	id := step.RowID
	if id == "" {
		id = vals["id"]
	}
	if id == "" && existing != nil {
		id = existing.ID
	}
	if id == "" {
		id = "row"
	}
	title := vals["title"]
	if title == "" && existing != nil {
		title = existing.Title
	}
	if title == "" {
		title = id
	}
	status := vals["status"]
	if status == "" && existing != nil {
		status = existing.Status
	}
	return RowSpec{
		ID:     id,
		Title:  title,
		Values: vals,
		Status: status,
	}
}

type dataSourcePayloadCheck struct {
	Options json.RawMessage `json:"options"`
}

func runDataSourceTestStep(
	ctx context.Context,
	step BundleTestStep,
	index int,
	manifest *BundleManifest,
	workspaceRoot, usersRoot, appDataDir string,
	rt *bundleTestRuntime,
	pm *ProcessManager,
	dryRun bool,
	emit BundleTestEmit,
) BundleTestStepReport {
	started := time.Now().UTC()
	var cmdPath string
	var output string

	if step.PageID == "" || step.SectionID == "" || step.ControlID == "" {
		msg := "Data source steps must include pageID, sectionID and controlID."
		return makeStepReport(step, index, started, "failed", stepReportValues{Error: &msg})
	}
	ds, err := ResolveDataSource(manifest, ManifestLocation{
		PageID:    step.PageID,
		SectionID: step.SectionID,
		ControlID: step.ControlID,
		SettingID: step.SettingID,
	})
	if err != nil {
		msg := err.Error()
		if errors.Is(err, ErrDataSourceNotFound) {
			msg = bundleTestPlanMismatch(manifest, "data source", step, err.Error())
		}
		return makeStepReport(step, index, started, "failed", stepReportValues{Error: &msg})
	}

	cmdPath, err = ResolvePlatformScriptPath(ds.Path, workspaceRoot)
	if err != nil {
		msg := err.Error()
		return makeStepReport(step, index, started, "failed", stepReportValues{Error: &msg})
	}
	emit(BundleTestEvent{Type: "message", Text: fmt.Sprintf("$ %s (data source)", cmdPath)})
	if dryRun {
		return makeStepReport(step, index, started, "skipped", stepReportValues{Command: cmdPath})
	}

	timeout := DefaultDataSourceTimeout()
	if step.TimeoutSeconds > 0 {
		timeout = time.Duration(step.TimeoutSeconds * float64(time.Second))
	}
	dsCtx, err := dataSourceStepContext(step, manifest, rt.context, workspaceRoot, usersRoot, appDataDir)
	if err != nil {
		msg := err.Error()
		return makeStepReport(step, index, started, "failed", stepReportValues{Command: cmdPath, Error: &msg})
	}
	sourcePath, stdout, transform, err := RunDataSourceScript(ctx, ds, dsCtx, workspaceRoot, pm, DataSourceOptions{
		UsersWorkspace: usersRoot,
		AppDataDir:     appDataDir,
		Manifest:       manifest,
		Timeout:        timeout,
	})
	if err != nil {
		timedOut := errors.Is(err, context.DeadlineExceeded) || strings.Contains(err.Error(), "timed out")
		msg := err.Error()
		return makeStepReport(step, index, started, "failed", stepReportValues{
			Command:  cmdPath,
			TimedOut: timedOut,
			Error:    &msg,
		})
	}

	var payloadBytes []byte
	if transform != nil {
		transformed, terr := classic.ApplyTransform(sourcePath, transform.Module, transform.Export, []byte(stdout))
		if terr != nil {
			msg := terr.Error()
			return makeStepReport(step, index, started, "failed", stepReportValues{
				Command: cmdPath,
				Output:  stdout,
				Error:   &msg,
			})
		}
		encoded, merr := json.MarshalIndent(transformed, "", "  ")
		if merr != nil {
			msg := merr.Error()
			return makeStepReport(step, index, started, "failed", stepReportValues{Command: cmdPath, Error: &msg})
		}
		payloadBytes = encoded
		output = string(encoded) + "\n"
	} else {
		output = stdout
		trimmed := bytes.TrimSpace([]byte(stdout))
		if len(trimmed) == 0 || trimmed[0] != '{' {
			msg := fmt.Sprintf("Data source %s did not print a JSON object.", sourcePath)
			return makeStepReport(step, index, started, "failed", stepReportValues{
				Command: cmdPath,
				Output:  output,
				Error:   &msg,
			})
		}
		var objCheck map[string]json.RawMessage
		if uerr := json.Unmarshal(trimmed, &objCheck); uerr != nil {
			msg := fmt.Sprintf("Data source %s did not print valid JSON: %v", sourcePath, uerr)
			return makeStepReport(step, index, started, "failed", stepReportValues{
				Command: cmdPath,
				Output:  output,
				Error:   &msg,
			})
		}
		payloadBytes = trimmed
	}

	emit(BundleTestEvent{Type: "command-output", Text: output})

	offered, err := countOfferedDataSourceOptions(payloadBytes)
	if err != nil {
		msg := err.Error()
		return makeStepReport(step, index, started, "failed", stepReportValues{
			Command: cmdPath,
			Output:  output,
			Error:   &msg,
		})
	}
	minimum := 0
	if step.MinimumOptions != nil {
		minimum = *step.MinimumOptions
	}
	var stepErr string
	if offered < minimum {
		stepErr = fmt.Sprintf("Expected at least %d options but the data source offered %d.", minimum, offered)
	} else {
		stepErr = outputExpectationFailure(output, step)
	}
	zero := 0
	var errPtr *string
	status := "passed"
	if stepErr != "" {
		status = "failed"
		errPtr = &stepErr
	}
	return makeStepReport(step, index, started, status, stepReportValues{
		Command:  cmdPath,
		ExitCode: &zero,
		Output:   output,
		Error:    errPtr,
	})
}

func countOfferedDataSourceOptions(payloadBytes []byte) (int, error) {
	var env dataSourcePayloadCheck
	if err := json.Unmarshal(payloadBytes, &env); err != nil {
		return 0, err
	}
	trimmed := bytes.TrimSpace(env.Options)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return 0, nil
	}
	var items []json.RawMessage
	if err := json.Unmarshal(trimmed, &items); err != nil {
		return 0, errors.New("The data source's options are not a list.")
	}
	return len(items), nil
}

func dataSourceStepContext(
	step BundleTestStep,
	manifest *BundleManifest,
	base CommandContext,
	workspaceRoot, usersRoot, appDataDir string,
) (CommandContext, error) {
	stepInputs := BundleTestInputs{}
	if step.Inputs != nil {
		stepInputs = expandBundleTestInputs(*step.Inputs, workspaceRoot, usersRoot, appDataDir)
	}
	fieldVals := mergeAnyMap(base.FieldValues, stepInputs.FieldValues)
	configVals := mergeAnyMap(base.ConfigValues, stepInputs.ConfigValues)
	checkedOpts := mergeStringMap(base.CheckedOptions, CheckedOptionsForContext(stepInputs.CheckedOptions))

	if step.SettingID == "" || step.ControlID == "" {
		mergedConfig := make(map[string]any, len(configVals)+len(fieldVals))
		for k, v := range configVals {
			mergedConfig[k] = v
		}
		for k, v := range fieldVals {
			mergedConfig[k] = v
		}
		cp := base
		cp.FieldValues = fieldVals
		cp.CheckedOptions = checkedOpts
		cp.ConfigValues = mergedConfig
		return cp, nil
	}

	ctrl, err := FindConfigEditorControl(manifest, step.ControlID)
	if err != nil {
		return CommandContext{}, err
	}
	settingVals := make(map[string]any, len(configVals)+len(ctrl.Settings)*2)
	for k, v := range configVals {
		settingVals[k] = v
	}
	for _, setting := range ctrl.Settings {
		val, ok := configVals[configValueKey(*ctrl, setting)]
		if !ok {
			val = settingDefaultString(setting.Value)
		}
		settingVals[setting.ID] = val
		if setting.Key != "" {
			settingVals[setting.Key] = val
		}
	}
	mergedFields := make(map[string]any, len(fieldVals)+len(settingVals))
	for k, v := range fieldVals {
		mergedFields[k] = v
	}
	for k, v := range settingVals {
		mergedFields[k] = v
	}
	cp := base
	cp.FieldValues = mergedFields
	cp.CheckedOptions = checkedOpts
	cp.ConfigValues = settingVals
	return cp, nil
}

func bundleTestPlanMismatch(manifest *BundleManifest, kind string, step BundleTestStep, detail string) string {
	var parts []string
	for _, p := range []string{step.PageID, step.SectionID, step.ControlID, step.SettingID, step.ActionID} {
		if p != "" {
			parts = append(parts, p)
		}
	}
	location := strings.Join(parts, "/")
	bundleID := manifest.ID
	if bundleID == "" {
		bundleID = "bundle"
	}
	bundleVer := manifest.Version
	if bundleVer == "" {
		bundleVer = "(no version)"
	}
	suffix := ""
	if detail != "" {
		suffix = " (" + detail + ")"
	}
	return fmt.Sprintf("The test plan expects %s %s, which this app version (%s %s) doesn't have%s.",
		kind, location, bundleID, bundleVer, suffix)
}

func outputExpectationFailure(output string, step BundleTestStep) string {
	var failures []string
	for _, req := range step.RequiredOutput {
		if !strings.Contains(output, req) {
			failures = append(failures, "Required output was not found: "+req)
		}
	}
	for _, forb := range step.ForbiddenOutput {
		if strings.Contains(output, forb) {
			failures = append(failures, "Forbidden output was found: "+forb)
		}
	}
	return strings.Join(failures, " ")
}

func resultExpectationFailure(doc *ResultDocument, hasResultSpec bool, step BundleTestStep, cwd string) string {
	expected := step.ExpectedResult
	if expected == nil {
		return ""
	}
	if !hasResultSpec {
		return "expectedResult needs an action covered by the manifest's resultDocument."
	}
	if doc == nil {
		return "The action wrote no result document."
	}
	var failures []string
	if expected.Status != nil && doc.Status != *expected.Status {
		failures = append(failures, fmt.Sprintf("Expected result status %s but got %s.", *expected.Status, doc.Status))
	}
	if expected.ErrorKind != nil {
		actualKind := "none"
		if doc.Error != nil && doc.Error.Kind != "" {
			actualKind = doc.Error.Kind
		}
		if doc.Error == nil || doc.Error.Kind != *expected.ErrorKind {
			failures = append(failures, fmt.Sprintf("Expected result error kind %s but got %s.", *expected.ErrorKind, actualKind))
		}
	}
	for _, role := range expected.Outputs {
		var matched []ResultFile
		for _, out := range doc.Outputs {
			if out.Role == role {
				matched = append(matched, out)
			}
		}
		if len(matched) == 0 {
			failures = append(failures, fmt.Sprintf("Result lists no output with role %s.", role))
			continue
		}
		for _, out := range matched {
			p := out.Path
			if !filepath.IsAbs(p) {
				p = filepath.Join(cwd, p)
			}
			info, err := os.Stat(p)
			if err != nil {
				failures = append(failures, fmt.Sprintf("Output %s is missing on disk: %s", role, out.Path))
			} else if out.SizeBytes != nil && info.Size() != *out.SizeBytes {
				failures = append(failures, fmt.Sprintf("Output %s is %d bytes on disk but the result recorded %d: %s",
					role, info.Size(), *out.SizeBytes, out.Path))
			}
		}
	}
	return strings.Join(failures, " ")
}

func exitCodeMatchesExpected(actual *int, expected []*int) bool {
	for _, exp := range expected {
		if exp == nil && actual == nil {
			return true
		}
		if exp != nil && actual != nil && *exp == *actual {
			return true
		}
	}
	return false
}

func formatExpectedCodes(codes []*int) string {
	parts := make([]string, len(codes))
	for i, c := range codes {
		parts[i] = formatOptionalExitCode(c)
	}
	return strings.Join(parts, ", ")
}

func formatOptionalExitCode(code *int) string {
	if code == nil {
		return "null"
	}
	return strconv.Itoa(*code)
}

type stepReportValues struct {
	ActionID string
	Command  string
	ExitCode *int
	TimedOut bool
	Output   string
	Result   json.RawMessage
	Error    *string
}

func makeStepReport(step BundleTestStep, index int, started time.Time, status string, vals stepReportValues) BundleTestStepReport {
	finished := time.Now().UTC()
	actionID := vals.ActionID
	if actionID == "" {
		actionID = step.ActionID
	}
	return BundleTestStepReport{
		Index:           index,
		ID:              step.ID,
		Kind:            step.Kind,
		ActionID:        actionID,
		Status:          status,
		Command:         vals.Command,
		ExitCode:        vals.ExitCode,
		TimedOut:        vals.TimedOut,
		StartedAt:       started.UTC().Format(time.RFC3339Nano),
		FinishedAt:      finished.Format(time.RFC3339Nano),
		DurationSeconds: finished.Sub(started).Seconds(),
		Output:          vals.Output,
		Result:          vals.Result,
		Error:           vals.Error,
	}
}

func makeSkippedStepReport(step BundleTestStep, index int, reason string) BundleTestStepReport {
	now := bundleTestTimestamp()
	r := reason
	return BundleTestStepReport{
		Index:           index,
		ID:              step.ID,
		Kind:            step.Kind,
		ActionID:        step.ActionID,
		Status:          "skipped",
		StartedAt:       now,
		FinishedAt:      now,
		DurationSeconds: 0,
		Output:          "",
		Error:           &r,
	}
}

func emitBundleTestStepFinished(report BundleTestStepReport, totalSteps int, emit BundleTestEmit) {
	msg := fmt.Sprintf("Step %d/%d %s in %.1fs", report.Index, totalSteps, report.Status, report.DurationSeconds)
	if report.ExitCode != nil {
		msg += fmt.Sprintf(" (exit %d)", *report.ExitCode)
	}
	if report.Error != nil && *report.Error != "" {
		msg += ": " + *report.Error
	}
	emit(BundleTestEvent{Type: "message", Text: msg})
}

func bundleTestStepDescription(step BundleTestStep) string {
	switch step.Kind {
	case "setup":
		if step.ID != "" {
			return "setup " + step.ID
		}
		return "setup"
	case "dataSource":
		suffix := ""
		if step.SettingID != "" {
			suffix = "/" + step.SettingID
		}
		return fmt.Sprintf("data source %s/%s%s", step.PageID, step.ControlID, suffix)
	default:
		ident := step.ActionID
		if ident == "" {
			ident = step.ID
		}
		if ident == "" {
			ident = "action"
		}
		if step.PageID != "" {
			return fmt.Sprintf("action %s on %s", ident, step.PageID)
		}
		return "action " + ident
	}
}

func setupCommandSummary(count int) string {
	plural := "s"
	if count == 1 {
		plural = ""
	}
	return fmt.Sprintf("bundle setup (%d step%s)", count, plural)
}

func setupStepResultLine(res SetupCommandResult) string {
	status := res.Status
	if status == "" {
		if res.ExitCode != nil && *res.ExitCode == 0 {
			status = "ok"
		} else {
			status = "failed"
		}
	}
	label := res.Label
	if label == "" {
		label = res.ID
	}
	return fmt.Sprintf("[%s] %s", status, label)
}

func bundleTestTimestamp() string {
	return time.Now().UTC().Format(time.RFC3339Nano)
}

func bundleTestRunStamp() string {
	return strings.ReplaceAll(time.Now().UTC().Format(time.RFC3339Nano), ":", "-")
}

func defaultBundleTestReportPath(stamp string) string {
	cwd, _ := os.Getwd()
	return filepath.Join(cwd, "bundle-test-report-"+stamp+".json")
}

func defaultBundleTestLogPath(stamp string) string {
	cwd, _ := os.Getwd()
	return filepath.Join(cwd, "bundle-test-log-"+stamp+".log")
}

// SortedBundleTestStepIDs returns step IDs in deterministic order (helper for diagnostics).
func SortedBundleTestStepIDs(steps []BundleTestStep) []string {
	ids := make([]string, 0, len(steps))
	for _, s := range steps {
		if s.ID != "" {
			ids = append(ids, s.ID)
		}
	}
	sort.Strings(ids)
	return ids
}
