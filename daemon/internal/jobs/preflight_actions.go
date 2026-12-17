package jobs

// Canonical preflight bridge action names shared with src/wgsextract_cli/server/plan_helper.py.
// Every action MUST be registered in preflightActionIdempotent below with its explicit
// retry-safety classification so new actions never silently lose warm-worker retry.
const (
	preflightActionListOps                = "list_ops"
	preflightActionOpenAPI                = "openapi"
	preflightActionDescribeOp             = "describe_op"
	preflightActionEstimate               = "estimate"
	preflightActionPrepare                = "prepare"
	preflightActionListLookups            = "list_lookups"
	preflightActionLookup                 = "lookup"
	preflightActionCapabilities           = "capabilities"
	preflightActionListWorkingCopies      = "list_working_copies"
	preflightActionRemoveWorkingCopy      = "remove_working_copy"
	preflightActionJobCoverage            = "job_coverage"
	preflightActionPrepareAnalysisBatch   = "prepare_analysis_batch"
	preflightActionDescribeRerun          = "describe_rerun"
	preflightActionPrepareRerun           = "prepare_rerun"
	preflightActionPrepareAlternateOutput = "prepare_alternate_output"
	preflightActionPreparePublicDownload  = "prepare_public_download"
	preflightActionLibraryScan            = "library_scan"
	preflightActionLibraryScanValidate    = "library_scan_validate"
	preflightActionLibraryImport          = "library_import"
)

// preflightActionIdempotent maps every canonical preflight bridge action to whether
// a warm worker may safely retry the request after a transport EOF on a reused worker.
var preflightActionIdempotent = map[string]bool{
	preflightActionListOps:                true,
	preflightActionOpenAPI:                true,
	preflightActionDescribeOp:             true,
	preflightActionEstimate:               true,
	preflightActionPrepare:                true,
	preflightActionListLookups:            true,
	preflightActionLookup:                 true,
	preflightActionCapabilities:           true,
	preflightActionListWorkingCopies:      true,
	preflightActionRemoveWorkingCopy:      false,
	preflightActionJobCoverage:            true,
	preflightActionPrepareAnalysisBatch:   true,
	preflightActionDescribeRerun:          true,
	preflightActionPrepareRerun:           true,
	preflightActionPrepareAlternateOutput: true,
	preflightActionPreparePublicDownload:  true,
	preflightActionLibraryScan:            true,
	preflightActionLibraryScanValidate:    true,
	preflightActionLibraryImport:          false,
}

func isIdempotentPreflightAction(action string) bool {
	return preflightActionIdempotent[action]
}
