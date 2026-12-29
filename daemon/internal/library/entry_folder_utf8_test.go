package library

import (
	"strings"
	"testing"
	"unicode/utf8"
)

func TestSafeEntryFolderNameUTF8Boundary(t *testing.T) {
	got := safeEntryFolderName(strings.Repeat("a", 79)+"é", "genome")
	if !utf8.ValidString(got) || len(got) > 80 {
		t.Fatalf("invalid truncated folder: %q", got)
	}
}
