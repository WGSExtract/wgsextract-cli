package jobs

import "testing"

// Data prerequisites fail with kind missing_dependency (results.fail_from_exception), so their
// specific codes must win over the generic missing-program advice, as in job_failure.advice_for.
func TestAdviceForPrefersMissingDataCodesOverMissingDependencyKind(t *testing.T) {
	t.Parallel()
	cases := []struct {
		code   string
		reason string
	}{
		{code: "reference_missing", reason: "reference_missing"},
		{code: defaultJobsPolicy.ReferenceUnconfirmedCode(), reason: "reference_missing"},
		{code: "reference_metadata_unavailable", reason: "reference_missing"},
		{code: "vep_cache_missing", reason: "reference_missing"},
		{code: "public_data_missing", reason: "public_data"},
		{code: "tool_missing", reason: "missing_tool"},
		{code: "", reason: "missing_tool"},
	}
	exitCode := 3
	for _, tc := range cases {
		code := tc.code
		jobErr := &JobError{Kind: "missing_dependency", Message: "A prerequisite is missing."}
		if code != "" {
			jobErr.Code = &code
		}
		advice := AdviceFor(StatusFailed, jobErr, &exitCode, "call/small")
		if advice == nil || advice.Reason != tc.reason {
			t.Errorf("AdviceFor(kind=missing_dependency, code=%q) = %+v, want reason %q", tc.code, advice, tc.reason)
		}
	}
}
