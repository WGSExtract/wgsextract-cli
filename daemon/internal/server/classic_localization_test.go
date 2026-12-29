package server

import (
	"os"
	"path/filepath"
	"testing"
)

func TestLocaleDisplayNameTiesUseStableCodeOrder(t *testing.T) {
	root := t.TempDir()
	if err := os.Mkdir(filepath.Join(root, "strings"), 0700); err != nil {
		t.Fatal(err)
	}
	for _, code := range []string{"pt-PT", "pt-BR"} {
		if err := os.WriteFile(filepath.Join(root, "strings", "strings."+code+".toml"), []byte("[language]\nname = \"Portuguese\"\n"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	s := &Server{}
	for range 100 {
		_, options := s.collectLocaleOptions(t.Context(), nil, root)
		if len(options) != 3 || options[0].Code != "en" || options[1].Code != "pt-BR" || options[2].Code != "pt-PT" {
			t.Fatalf("locale order = %+v", options)
		}
		if got := matchLocalizationCode([]string{"pt"}, options); got != "pt-BR" {
			t.Fatalf("preferred = %s", got)
		}
	}
}
