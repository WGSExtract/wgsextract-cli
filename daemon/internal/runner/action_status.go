package runner

import (
	"context"
	"strings"
)

// ActionStatus reports live run-state and data-availability status for one Classic UI action.
type ActionStatus struct {
	AlreadyRun        bool   `json:"alreadyRun"`
	FinishedAt        string `json:"finishedAt,omitempty"`
	UnavailableReason string `json:"unavailableReason,omitempty"`
}

// ActionStatusKey returns the canonical map key for an ActionReference in batch status responses.
func ActionStatusKey(ref ActionReference) string {
	if ref.ControlID != "" {
		return ref.PageID + "/" + ref.SectionID + "/" + ref.ControlID + "/" + ref.ActionID
	}
	return ref.PageID + "/" + ref.SectionID + "/" + ref.ActionID
}

// EvaluateActionStatuses computes live already-run and contig/data-availability status
// for a batch of Classic UI actions in a single pass. Auto-downloadable resources (such as
// reference genomes or reference data) never mark an action unavailable.
func EvaluateActionStatuses(
	ctx context.Context,
	manifest *BundleManifest,
	dynamicActions map[string][]ActionSpec,
	refs []ActionReference,
	cmdCtx CommandContext,
	bundleRoot string,
	opts ExistingOutputOptions,
) (map[string]ActionStatus, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	result := make(map[string]ActionStatus, len(refs))
	if len(refs) == 0 || manifest == nil {
		return result, nil
	}
	resolvedCtx, err := ContextWithFileState(ctx, cmdCtx, bundleRoot, opts.IsOnlineOnlyPath)
	if err != nil {
		return nil, err
	}

	contigMemo := make(map[string]ContigPresence)
	getContigs := func(path string) ContigPresence {
		if path == "" {
			return ContigPresence{}
		}
		if p, ok := contigMemo[path]; ok {
			return p
		}
		p := InspectContigPresence(ctx, path, opts.IsOnlineOnlyPath)
		contigMemo[path] = p
		return p
	}

	for _, ref := range refs {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		key := ActionStatusKey(ref)
		action, err := ResolveActionReference(manifest, ref, dynamicActions)
		if err != nil {
			continue
		}
		if action.Command == nil || action.ViewerInput != "" || action.Role == "destructive" {
			continue
		}
		// Skip actions whose required placeholders are still missing; the UI already marks them disabled.
		if len(MissingPlaceholders(*action.Command, resolvedCtx)) > 0 {
			continue
		}
		rendered := RenderedCommand(*action.Command, resolvedCtx)
		args := rendered.Arguments
		if len(args) == 0 {
			continue
		}

		var status ActionStatus
		if req := requiredContigsForArgs(args); req != contigReqNone {
			parsed := parseExistingArgs(args, 0, bundleRoot)
			if len(parsed.inputPaths) > 0 {
				presence := getContigs(parsed.inputPaths[0])
				if presence.Known {
					status.UnavailableReason = contigUnavailableReason(req, presence)
				}
			}
		}

		// Only check already-run manifests if the action is actually available for this input.
		if status.UnavailableReason == "" {
			existing, _, ferr := findExistingOutputResolved(ctx, manifest, action, resolvedCtx, bundleRoot, opts)
			if ferr == nil && existing.Kind != "" && existing.Kind != "none" {
				status.AlreadyRun = true
				status.FinishedAt = existing.FinishedAt
			}
		}

		if status.AlreadyRun || status.UnavailableReason != "" {
			result[key] = status
		}
	}
	return result, nil
}

type contigRequirement int

const (
	contigReqNone contigRequirement = iota
	contigReqAutosomes
	contigReqChrY
	contigReqChrM
	contigReqYOrM
)

func requiredContigsForArgs(args []string) contigRequirement {
	if len(args) < 2 {
		return contigReqNone
	}
	two := args[0] + " " + args[1]
	switch two {
	case "ancestry admixture", "health hla", "health cyp2d6", "health pgx", "health acmg":
		return contigReqAutosomes
	case "lineage y", "lineage y-str":
		return contigReqChrY
	case "lineage mt":
		return contigReqChrM
	case "reads region":
		for i := 2; i+1 < len(args); i++ {
			if args[i] == "--target" {
				switch strings.ToLower(args[i+1]) {
				case "y":
					return contigReqChrY
				case "mt", "m", "chrm":
					return contigReqChrM
				case "ymt":
					return contigReqYOrM
				}
			}
		}
	case "reads extract":
		for i := 2; i+1 < len(args); i++ {
			if args[i] == "--region" {
				switch strings.ToLower(args[i+1]) {
				case "y", "chry":
					return contigReqChrY
				case "mt", "m", "chrm":
					return contigReqChrM
				case "ymt":
					return contigReqYOrM
				}
			}
		}
	}
	return contigReqNone
}

func contigUnavailableReason(req contigRequirement, p ContigPresence) string {
	switch req {
	case contigReqAutosomes:
		if !p.HasAutosomes {
			return "Selected file does not contain autosomal chromosomes (chr1–chr22)."
		}
	case contigReqChrY:
		if !p.HasChrY {
			return "Selected file does not contain chromosome Y (chrY)."
		}
	case contigReqChrM:
		if !p.HasChrM {
			return "Selected file does not contain mitochondrial DNA (chrM/MT)."
		}
	case contigReqYOrM:
		if !p.HasChrY && !p.HasChrM {
			return "Selected file does not contain chromosome Y (chrY) or mitochondrial DNA (chrM/MT)."
		}
	}
	return ""
}
