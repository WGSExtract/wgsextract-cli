package runner

import (
	"path/filepath"
	"testing"
)

func TestParamsMatchDefaultOnHTMLOption(t *testing.T) {
	t.Parallel()

	defaultInv := parseExistingArgs([]string{"inspect", "--input", "/data/sample.cfa.gz", "--detailed"}, 1, "/bundle")
	noHTMLInv := parseExistingArgs([]string{"inspect", "--input", "/data/sample.cfa.gz", "--detailed", "--no-html"}, 1, "/bundle")
	explicitHTMLInv := parseExistingArgs([]string{"inspect", "--input", "/data/sample.cfa.gz", "--detailed", "--html"}, 1, "/bundle")

	// Recorded html: false must NOT match an invocation omitting --no-html (effective html: true).
	if paramsMatch(defaultInv, map[string]any{"input": "/data/sample.cfa.gz", "detailed": true, "html": false}, "/bundle") {
		t.Fatal("expected default html:true invocation not to match recorded html:false")
	}
	// Recorded html: true (or absent) matches an invocation omitting --html.
	if !paramsMatch(defaultInv, map[string]any{"input": "/data/sample.cfa.gz", "detailed": true, "html": true}, "/bundle") {
		t.Fatal("expected default html:true invocation to match recorded html:true")
	}
	if !paramsMatch(defaultInv, map[string]any{"input": "/data/sample.cfa.gz", "detailed": true}, "/bundle") {
		t.Fatal("expected default html:true invocation to match recorded nil html")
	}
	// Explicit --no-html matches recorded html:false and rejects recorded html:true/absent.
	if !paramsMatch(noHTMLInv, map[string]any{"input": "/data/sample.cfa.gz", "detailed": true, "html": false}, "/bundle") {
		t.Fatal("expected --no-html invocation to match recorded html:false")
	}
	if paramsMatch(noHTMLInv, map[string]any{"input": "/data/sample.cfa.gz", "detailed": true, "html": true}, "/bundle") {
		t.Fatal("expected --no-html invocation not to match recorded html:true")
	}
	if paramsMatch(noHTMLInv, map[string]any{"input": "/data/sample.cfa.gz", "detailed": true}, "/bundle") {
		t.Fatal("expected --no-html invocation not to match recorded nil html")
	}
	// Explicit --html matches recorded nil html and rejects recorded html:false.
	if !paramsMatch(explicitHTMLInv, map[string]any{"input": "/data/sample.cfa.gz", "detailed": true}, "/bundle") {
		t.Fatal("expected --html invocation to match recorded nil html")
	}
	if paramsMatch(explicitHTMLInv, map[string]any{"input": "/data/sample.cfa.gz", "detailed": true, "html": false}, "/bundle") {
		t.Fatal("expected --html invocation not to match recorded html:false")
	}
}

func TestIsStrictlyInsideDirAcceptsTwoDotNames(t *testing.T) {
	root := t.TempDir()
	if !isStrictlyInsideDir(filepath.Join(root, "..results.tsv"), root) {
		t.Fatal("excluded in-directory two-dot filename")
	}
	if isStrictlyInsideDir(filepath.Join(root, "..", "outside"), root) {
		t.Fatal("accepted parent traversal")
	}
}

func TestParsedResultNumericParamsMatch(t *testing.T) {
	doc := ParseResultDocumentText(`{"schema":"wgsextract.result/1","status":"ok","metrics":{"rows":7},"provenance":{"params":{"min_score":20.0,"zero":0}}}`, "")
	if doc == nil {
		t.Fatal("missing document")
	}
	params := provenanceMap(doc.Raw)["params"].(map[string]any)
	current := parseExistingArgs([]string{"annotate", "cadd", "--min-score", "20"}, 2, "")
	if !paramsMatch(current, params, "") {
		t.Fatal("parsed numeric option no longer matches")
	}
	if truthyParam(params["zero"]) {
		t.Fatal("parsed numeric zero became true")
	}
	if rows, ok := doc.Metrics["rows"].(float64); !ok || rows != 7 {
		t.Fatalf("metrics number changed type/value: %#v", doc.Metrics)
	}
}
