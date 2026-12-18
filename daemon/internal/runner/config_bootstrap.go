package runner

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"

	"github.com/pelletier/go-toml/v2"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// ConfigAliases mirrors CONFIG_ALIASES in core/config.py, in precedence order.
// Setup and the settings editor must agree which keys a user already set.
var ConfigAliases = []struct{ Alias, Canonical string }{
	{"input", "input_path"},
	{"outdir", "output_directory"},
	{"ref", "reference_fasta"},
	{"reflib", "reference_library"},
	{"dataset_library", "mygenomes_library"},
	{"genome_library", "mygenomes_library"},
	{"genomes", "mygenomes_library"},
	{"threads", "cpu_threads"},
	{"memory", "memory_limit"},
	{"haplogrep_path", "haplogrep_executable"},
	{"haplocheck_path", "haplocheck_executable"},
	{"jar_dir", "jar_directory"},
	{"vep_cache", "vep_cache_directory"},
	{"input_vcf", "default_input_vcf"},
	{"mother_vcf", "mother_vcf_path"},
	{"father_vcf", "father_vcf_path"},
}

// applyBootstrapConfig reads the latest settings under the editor's lock.
// A user can save preferences before running setup for the first time.
func applyBootstrapConfig(path, mode string, defaults []byte) error {
	return auth.WithSettingsFileLock(path, func(target string) error {
		raw, err := os.ReadFile(target)
		if err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
		exists := err == nil
		contents := defaults
		if exists {
			if mode != "mergeMissing" {
				return nil
			}
			contents, err = mergeMissingConfig(raw, defaults)
			if err != nil || contents == nil {
				return err
			}
		}
		dir, err := confined.OpenDirNoFollow(filepath.Dir(target))
		if err != nil {
			return err
		}
		defer dir.Close()
		if exists {
			return confined.WriteFileAtomicInDirPreserveMode(dir, filepath.Base(target), contents)
		}
		return confined.WriteFileAtomicInDir(dir, filepath.Base(target), contents, 0o600)
	})
}

func mergeMissingConfig(raw, defaults []byte) ([]byte, error) {
	var existing, missing map[string]any
	bom := []byte("\uFEFF")
	body := bytes.TrimPrefix(raw, bom)
	if err := toml.Unmarshal(body, &existing); err != nil {
		return nil, err
	}
	if err := toml.Unmarshal(defaults, &missing); err != nil {
		return nil, err
	}
	for key := range existing {
		delete(missing, key)
	}
	for _, pair := range ConfigAliases {
		if _, ok := existing[pair.Alias]; ok {
			delete(missing, pair.Canonical)
		}
	}
	if len(missing) == 0 {
		return nil, nil
	}
	// Prepend the flat defaults so they don't land in the user's last TOML
	// table. Keep comments, blank values and the user's formatting intact.
	prefix, err := toml.Marshal(missing)
	if err != nil {
		return nil, err
	}
	if bytes.HasPrefix(raw, bom) {
		prefix = append(bom, prefix...)
	}
	merged := append(prefix, body...)
	var check map[string]any
	if err := toml.Unmarshal(bytes.TrimPrefix(merged, bom), &check); err != nil {
		return nil, err
	}
	return merged, nil
}
