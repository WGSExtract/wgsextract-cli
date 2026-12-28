package jobs

import (
	"bytes"
	"errors"
	"io"
	"strings"
	"testing"
)

func TestCanReviewCustomMitoTree(t *testing.T) {
	if CanReview("lineage/mt", map[string]any{"tree_file": "custom.xml"}) {
		t.Fatal("custom tree advertises review")
	}
	if !CanReview("lineage/mt", map[string]any{"tree_file": "custom.xml", "closest": 0}) {
		t.Fatal("closest review missing")
	}
}

func TestStreamNormalizedLogRejectsPrematureEOF(t *testing.T) {
	var out bytes.Buffer
	err := streamNormalizedLog(strings.NewReader("short"), 10, &out, false)
	if !errors.Is(err, io.ErrUnexpectedEOF) {
		t.Fatalf("got %v, want unexpected EOF", err)
	}
}
