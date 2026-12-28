package runner

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"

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
// users is the users workspace, whose reference-genomes/ folder is the
// fallback for reference genomes.
func applyBootstrapConfig(path, mode string, defaults []byte, users, workspace string) error {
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
			contents, err = mergeMissingConfig(raw, defaults, users, workspace)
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

func mergeMissingConfig(raw, defaults []byte, users, workspace string) ([]byte, error) {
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
	if proposed, ok := missing["reference_genome_library"].(string); ok {
		if folder, ok := referenceGenomeLibrary(existing, proposed, users, workspace); ok {
			missing["reference_genome_library"] = folder
		} else {
			delete(missing, "reference_genome_library")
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

// referenceGenomeLibrary picks reference_genome_library for an existing config
// without one, from its settings parsed as TOML: the bootstrap scripts only read
// `key = "value"` lines, so they miss literal strings, compact lines and
// aliases. A reference library still holding genomes in <library>/genomes keeps
// them there, as default_genomes_dir does. If a candidate is already used for
// My Genomes, try the users workspace's reference-genomes/ instead.
func referenceGenomeLibrary(existing map[string]any, proposed, users, workspace string) (string, bool) {
	home, _ := os.UserHomeDir()
	resolve := func(folder string) string {
		folder = expandHomePrefix(folder, home)
		if folder != "" && !filepath.IsAbs(folder) {
			return filepath.Join(workspace, folder)
		}
		return folder
	}
	var mygenomes []string
	for _, key := range []string{"mygenomes_library", "dataset_library", "genome_library", "genomes"} {
		if folder, ok := existing[key].(string); ok && folder != "" {
			mygenomes = append(mygenomes, resolve(folder))
		}
	}
	library, configured := existing["reference_library"]
	if !configured {
		library = existing["reflib"]
	}
	var candidates []string
	root, _ := library.(string)
	root = resolve(root)
	if filepath.IsAbs(root) {
		if nested := filepath.Join(root, "genomes"); hasEntries(nested) {
			candidates = append(candidates, nested)
		}
	}
	candidates = append(candidates, proposed)
	if users != "" {
		candidates = append(candidates, filepath.Join(users, "reference-genomes"))
	}
	for _, candidate := range candidates {
		if !slices.ContainsFunc(mygenomes, func(folder string) bool { return sameFolder(candidate, folder) }) {
			return candidate, true
		}
	}
	return "", false
}

func hasEntries(folder string) bool {
	dir, err := os.Open(folder)
	if err != nil {
		return false
	}
	defer dir.Close()
	names, _ := dir.Readdirnames(1)
	return len(names) > 0
}

// sameFolder compares existing folders by identity, others by cleaned path.
func sameFolder(left, right string) bool {
	if leftID, err := confined.PathIdentity(left, true); err == nil {
		if rightID, err := confined.PathIdentity(right, true); err == nil {
			return leftID == rightID
		}
	}
	left, right = filepath.Clean(left), filepath.Clean(right)
	if runtime.GOOS == "windows" {
		return strings.EqualFold(left, right)
	}
	return left == right
}
