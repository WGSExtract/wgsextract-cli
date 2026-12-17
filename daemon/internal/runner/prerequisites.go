package runner

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strings"
	"time"
)

const prerequisiteCheckTimeout = 60 * time.Second

// MissingPrerequisite matches MissingPrerequisite in gui/app/shared/types.ts.
type MissingPrerequisite struct {
	ID               string   `json:"id"`
	Kind             string   `json:"kind"`
	Name             string   `json:"name"`
	InstallArguments []string `json:"installArguments"`
}

// PrerequisiteOptions configures MissingPrerequisites and InstallPrerequisite.
type PrerequisiteOptions struct {
	UsersWorkspace   string
	AppDataDir       string
	ExtraEnv         map[string]string
	IsOnlineOnlyPath OnlineOnlyCheckFunc
}

// MissingPrerequisites returns what action needs that isn't installed yet,
// matching missingPrerequisites in gui/app/web/src/server/prerequisites.ts.
// An action the check doesn't cover, or a check that fails, returns an empty slice.
func MissingPrerequisites(
	ctx context.Context,
	manifest *BundleManifest,
	action ActionSpec,
	cmdCtx CommandContext,
	bundleRoot string,
	pm *ProcessManager,
	opts PrerequisiteOptions,
) []MissingPrerequisite {
	missing, err := CheckPrerequisites(ctx, manifest, action, cmdCtx, bundleRoot, pm, opts)
	if err != nil {
		return []MissingPrerequisite{}
	}
	if missing == nil {
		return []MissingPrerequisite{}
	}
	return missing
}

// CheckPrerequisites runs the bundle's prerequisite check and returns an error if the check fails.
func CheckPrerequisites(
	ctx context.Context,
	manifest *BundleManifest,
	action ActionSpec,
	cmdCtx CommandContext,
	bundleRoot string,
	pm *ProcessManager,
	opts PrerequisiteOptions,
) ([]MissingPrerequisite, error) {
	if manifest == nil || manifest.Prerequisites == nil {
		return []MissingPrerequisite{}, nil
	}
	if action.Command == nil && len(action.PrerequisiteArguments) == 0 {
		return []MissingPrerequisite{}, nil
	}
	if pm == nil {
		return nil, errors.New("process manager is nil")
	}
	if ctx == nil {
		ctx = context.Background()
	}

	if cmdCtx.BundleRootPath == "" {
		cmdCtx.BundleRootPath = bundleRoot
	}
	if cmdCtx.UsersWorkspacePath == "" && opts.UsersWorkspace != "" {
		cmdCtx.UsersWorkspacePath = opts.UsersWorkspace
	}
	if cmdCtx.HomePath == "" {
		if home, err := os.UserHomeDir(); err == nil {
			cmdCtx.HomePath = home
		}
	}

	resolvedCtx, err := ContextWithFileState(ctx, cmdCtx, bundleRoot, opts.IsOnlineOnlyPath)
	if err != nil {
		return nil, err
	}
	commandLine := checkedCommandLine(manifest.Prerequisites.Executables, action, resolvedCtx)
	if commandLine == nil {
		return []MissingPrerequisite{}, nil
	}
	check := RenderedCommand(manifest.Prerequisites.Command, resolvedCtx)
	executable, err := ResolveConfinedExecutable(manifest.Prerequisites.Command.Executable, check.Executable, bundleRoot)
	if err != nil {
		return nil, err
	}

	args := make([]string, 0, len(check.Arguments)+len(commandLine))
	args = append(args, check.Arguments...)
	args = append(args, commandLine...)

	res, err := pm.Run(ctx, executable, args, RunOptions{
		Cwd:     bundleRoot,
		Env:     MergeEnvironment(nil, BundleEnvironment(bundleRoot, opts.UsersWorkspace, opts.AppDataDir), opts.ExtraEnv),
		Timeout: prerequisiteCheckTimeout,
	})
	if err != nil {
		return nil, err
	}
	if res.ExitCode == nil || *res.ExitCode != 0 {
		code := "null"
		if res.ExitCode != nil {
			code = fmt.Sprintf("%d", *res.ExitCode)
		}
		stderrTail := strings.TrimSpace(res.Stderr)
		if len(stderrTail) > 500 {
			stderrTail = stderrTail[len(stderrTail)-500:]
		}
		if stderrTail == "" {
			stderrTail = "no stderr"
		}
		return nil, fmt.Errorf("exited %s: %s", code, stderrTail)
	}
	return parseMissingPrerequisites(res.Stdout)
}

// InstallPrerequisite installs the missing item id of action as reported by a fresh prerequisite check,
// matching installPrerequisite in gui/app/web/src/server/prerequisites.ts.
func InstallPrerequisite(
	ctx context.Context,
	manifest *BundleManifest,
	action ActionSpec,
	id string,
	cmdCtx CommandContext,
	bundleRoot string,
	pm *ProcessManager,
	emit ActionEmit,
	opts PrerequisiteOptions,
) (ActionRunResult, error) {
	if manifest == nil || manifest.Prerequisites == nil {
		return ActionRunResult{}, errors.New("This bundle declares no prerequisite check.")
	}
	missing, err := CheckPrerequisites(ctx, manifest, action, cmdCtx, bundleRoot, pm, opts)
	if err != nil {
		return ActionRunResult{}, err
	}
	var item *MissingPrerequisite
	for i := range missing {
		if missing[i].ID == id {
			item = &missing[i]
			break
		}
	}
	if item == nil {
		now := time.Now().UTC().Format(time.RFC3339Nano)
		zero := 0
		res := ActionRunResult{
			ProcessResult: ProcessResult{ExitCode: &zero, Stdout: "", Stderr: ""},
			StartedAt:     now,
			FinishedAt:    now,
			Command:       "",
		}
		if emit != nil {
			emit(ActionEvent{Type: "complete", Result: &res})
		}
		return res, nil
	}
	if item.InstallArguments == nil {
		return ActionRunResult{}, fmt.Errorf("The app can't install %s.", item.Name)
	}
	installAction := ActionSpec{
		ID:    "install-" + item.ID,
		Title: item.Name,
		Command: &CommandSpec{
			Executable: manifest.Prerequisites.Command.Executable,
			Arguments:  append([]string{}, item.InstallArguments...),
		},
	}
	return RunAction(ctx, installAction, cmdCtx, bundleRoot, pm, emit, ActionOptions{
		Manifest:         manifest,
		ResultSpec:       ResultDocumentSpecFor(manifest, installAction),
		UsersWorkspace:   opts.UsersWorkspace,
		AppDataDir:       opts.AppDataDir,
		ExtraEnv:         opts.ExtraEnv,
		IsOnlineOnlyPath: opts.IsOnlineOnlyPath,
	})
}

func checkedCommandLine(executables map[string][]string, action ActionSpec, ctx CommandContext) []string {
	if len(action.PrerequisiteArguments) > 0 {
		rendered := RenderedCommand(CommandSpec{Arguments: action.PrerequisiteArguments}, ctx)
		return rendered.Arguments
	}
	if action.Command == nil {
		return nil
	}
	rendered := RenderedCommand(*action.Command, ctx)
	for exe, prefix := range executables {
		if Interpolate(exe, serverOnlyContext(ctx)) == rendered.Executable {
			out := make([]string, 0, len(prefix)+len(rendered.Arguments))
			out = append(out, prefix...)
			out = append(out, rendered.Arguments...)
			return out
		}
	}
	return nil
}

func parseMissingPrerequisites(stdout string) ([]MissingPrerequisite, error) {
	trimmed := strings.TrimSpace(stdout)
	line := ""
	if trimmed != "" {
		lines := strings.Split(strings.ReplaceAll(trimmed, "\r\n", "\n"), "\n")
		line = lines[len(lines)-1]
	}
	if line == "" {
		line = "{}"
	}
	var report map[string]any
	if err := json.Unmarshal([]byte(line), &report); err != nil {
		return nil, err
	}
	rawItems, ok := report["missing"].([]any)
	if !ok {
		return nil, errors.New(`printed no {"missing": [...]} report`)
	}
	out := make([]MissingPrerequisite, 0, len(rawItems))
	for _, raw := range rawItems {
		rec, ok := raw.(map[string]any)
		if !ok {
			return nil, fmt.Errorf("reported an item without id, kind and name: %v", raw)
		}
		id, okID := rec["id"].(string)
		kind, okKind := rec["kind"].(string)
		name, okName := rec["name"].(string)
		if !okID || id == "" || !okKind || !okName {
			return nil, fmt.Errorf("reported an item without id, kind and name: %v", raw)
		}
		var installArgs []string
		if rawInstall, ok := rec["installArguments"].([]any); ok {
			allStrings := true
			parsed := make([]string, 0, len(rawInstall))
			for _, v := range rawInstall {
				s, ok := v.(string)
				if !ok {
					allStrings = false
					break
				}
				parsed = append(parsed, s)
			}
			if allStrings {
				installArgs = parsed
			}
		}
		out = append(out, MissingPrerequisite{
			ID:               id,
			Kind:             kind,
			Name:             name,
			InstallArguments: installArgs,
		})
	}
	return out, nil
}
