package library

import (
	"os"
	"testing"
)

func TestMacOSSystemFolderLinkDiagnostics(t *testing.T) {
	for _, root := range []string{"/tmp", "/var"} {
		t.Run(root, func(t *testing.T) {
			d := diagnoseRootFailure(root, os.ErrNotExist)
			if d.Reason != "link" || d.Root != root || d.SuggestedFolder != "/private"+root {
				t.Fatalf("expected the real folder for the system link, got %+v", d)
			}
		})
	}
}
