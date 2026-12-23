package server

import (
	"os"
	"path/filepath"
	"slices"
	"testing"
)

func TestConfiguredDataRootsFromConfigIncludesReflibAndRejectsInvalid(t *testing.T) {
	base := realServerTempDir(t)
	reflib := filepath.Join(base, "reflib")
	genomes := filepath.Join(reflib, "genomes")
	outdir := filepath.Join(base, "output")
	workspace := filepath.Join(base, "ws")
	if err := os.MkdirAll(genomes, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(outdir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(workspace, 0o755); err != nil {
		t.Fatal(err)
	}
	uncreatedMG := filepath.Join(workspace, "mygenomes")

	cfgPath := filepath.Join(base, "config.toml")
	cfg := "reference_library = " + quoteTOML(reflib) + "\n" +
		"reference_genome_library = " + quoteTOML(genomes) + "\n" +
		"output_directory = " + quoteTOML(outdir) + "\n" +
		"mygenomes_library = " + quoteTOML(uncreatedMG) + "\n"
	if err := os.WriteFile(cfgPath, []byte(cfg), 0o600); err != nil {
		t.Fatal(err)
	}

	got := ConfiguredDataRootsFromConfig(cfgPath, workspace)
	for _, want := range []string{uncreatedMG, reflib, genomes, outdir} {
		if !slices.Contains(got, filepath.Clean(want)) {
			t.Fatalf("expected %q in configured data roots, got %v", want, got)
		}
	}

	merged := MergeAllowedRoots([]string{filepath.Join(base, "people")}, got)
	if len(merged) != 5 {
		t.Fatalf("expected 5 merged roots, got %v", merged)
	}
}

func quoteTOML(s string) string {
	return "'" + s + "'"
}
