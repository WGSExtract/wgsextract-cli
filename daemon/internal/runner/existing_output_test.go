package runner

import "testing"

func TestParamsMatchDefaultOnHTMLOption(t *testing.T) {
	t.Parallel()

	defaultInv := parseExistingArgs([]string{"inspect", "--input", "/data/sample.dfna.gz", "--detailed"}, 1, "/bundle")
	noHTMLInv := parseExistingArgs([]string{"inspect", "--input", "/data/sample.dfna.gz", "--detailed", "--no-html"}, 1, "/bundle")
	explicitHTMLInv := parseExistingArgs([]string{"inspect", "--input", "/data/sample.dfna.gz", "--detailed", "--html"}, 1, "/bundle")

	// Recorded html: false must NOT match an invocation omitting --no-html (effective html: true).
	if paramsMatch(defaultInv, map[string]any{"input": "/data/sample.dfna.gz", "detailed": true, "html": false}, "/bundle") {
		t.Fatal("expected default html:true invocation not to match recorded html:false")
	}
	// Recorded html: true (or absent) matches an invocation omitting --html.
	if !paramsMatch(defaultInv, map[string]any{"input": "/data/sample.dfna.gz", "detailed": true, "html": true}, "/bundle") {
		t.Fatal("expected default html:true invocation to match recorded html:true")
	}
	if !paramsMatch(defaultInv, map[string]any{"input": "/data/sample.dfna.gz", "detailed": true}, "/bundle") {
		t.Fatal("expected default html:true invocation to match recorded nil html")
	}
	// Explicit --no-html matches recorded html:false and rejects recorded html:true/absent.
	if !paramsMatch(noHTMLInv, map[string]any{"input": "/data/sample.dfna.gz", "detailed": true, "html": false}, "/bundle") {
		t.Fatal("expected --no-html invocation to match recorded html:false")
	}
	if paramsMatch(noHTMLInv, map[string]any{"input": "/data/sample.dfna.gz", "detailed": true, "html": true}, "/bundle") {
		t.Fatal("expected --no-html invocation not to match recorded html:true")
	}
	if paramsMatch(noHTMLInv, map[string]any{"input": "/data/sample.dfna.gz", "detailed": true}, "/bundle") {
		t.Fatal("expected --no-html invocation not to match recorded nil html")
	}
	// Explicit --html matches recorded nil html and rejects recorded html:false.
	if !paramsMatch(explicitHTMLInv, map[string]any{"input": "/data/sample.dfna.gz", "detailed": true}, "/bundle") {
		t.Fatal("expected --html invocation to match recorded nil html")
	}
	if paramsMatch(explicitHTMLInv, map[string]any{"input": "/data/sample.dfna.gz", "detailed": true, "html": false}, "/bundle") {
		t.Fatal("expected --html invocation not to match recorded html:false")
	}
}
