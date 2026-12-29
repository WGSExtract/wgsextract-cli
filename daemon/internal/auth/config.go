package auth

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"

	toml "github.com/pelletier/go-toml/v2"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/atomicfile"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

func parsePolicyFileMode(octal string) os.FileMode {
	parsed, err := strconv.ParseUint(octal, 8, 32)
	if err != nil {
		panic(fmt.Sprintf("invalid policy credential_file_mode_octal %q: %v", octal, err))
	}
	return os.FileMode(parsed)
}

var credentialFileMode = parsePolicyFileMode(policy.Default().Limits.Auth.CredentialFileModeOctal)

// syncDirectoryFn is a package-internal hook so tests can deterministically
// simulate directory fsync failures during durable revocation and marker writes.
var syncDirectoryFn = syncDirectory

// RemoteTLSPaths distinguishes omitted settings (HTTP) from malformed TLS opt-ins.
type RemoteTLSPaths struct {
	Cert, Key string
	Invalid   bool
}

// RemoteAccessConfig stores persisted [remote_access] settings from config.toml.
type RemoteAccessConfig struct {
	Enabled      bool
	PasswordHash string
	RemotePort   int
	RemoteTLS    RemoteTLSPaths
	AllowedHosts []string
}

// ReadRemoteAccessConfig reads [remote_access] and [server] settings from a config.toml file.
// Missing files return a disabled config with nil error; malformed TOML returns an error
// (refusing to enable remote access or rewrite corrupt config); invalid password hashes disable remote access.
func ReadRemoteAccessConfig(configFilePath string) (RemoteAccessConfig, error) {
	if configFilePath == "" {
		return RemoteAccessConfig{}, nil
	}
	raw, err := os.ReadFile(configFilePath)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return RemoteAccessConfig{}, nil
		}
		return RemoteAccessConfig{}, err
	}
	return ParseRemoteAccessConfigTOML(string(raw))
}

// ParseRemoteAccessConfigTOML parses [remote_access] and [server] keys using a TOML v1.0 parser.
// Malformed TOML is rejected with an error rather than partially interpreted.
func ParseRemoteAccessConfigTOML(text string) (RemoteAccessConfig, error) {
	doc := make(map[string]any)
	if strings.TrimSpace(text) != "" {
		if err := toml.Unmarshal([]byte(text), &doc); err != nil {
			return RemoteAccessConfig{}, fmt.Errorf("parse config.toml: %w", err)
		}
	}
	return RemoteAccessConfigFromDoc(doc), nil
}

// RemoteAccessConfigFromDoc extracts [remote_access] and [server] settings from an already-parsed TOML document.
func RemoteAccessConfigFromDoc(doc map[string]any) RemoteAccessConfig {
	var cfg RemoteAccessConfig
	if len(doc) == 0 {
		return cfg
	}
	if serverTable, ok := doc["server"].(map[string]any); ok {
		if port, ok := extractPort(serverTable["remote_port"]); ok {
			cfg.RemotePort = port
		}
		for name, dest := range map[string]*string{"remote_tls_cert": &cfg.RemoteTLS.Cert, "remote_tls_key": &cfg.RemoteTLS.Key} {
			if raw, present := serverTable[name]; present {
				path, ok := raw.(string)
				if !ok || strings.TrimSpace(path) == "" {
					cfg.RemoteTLS.Invalid = true
				}
				*dest = path
			}
		}
		cfg.AllowedHosts = sanitizeAllowedHosts(extractStringList(serverTable["allowed_hosts"]))
	}

	if remoteTable, ok := doc["remote_access"].(map[string]any); ok {
		enabled, _ := remoteTable["enabled"].(bool)
		passwordHash, _ := remoteTable["password_hash"].(string)
		if enabled && IsValidPasswordHash(passwordHash) {
			cfg.Enabled = true
			cfg.PasswordHash = passwordHash
		}
	}

	return cfg
}

func extractPort(raw any) (int, bool) {
	switch v := raw.(type) {
	case int64:
		if v >= 1 && v <= 65535 {
			return int(v), true
		}
	case int:
		if v >= 1 && v <= 65535 {
			return v, true
		}
	}
	return 0, false
}

func extractStringList(raw any) []string {
	switch v := raw.(type) {
	case string:
		return []string{v}
	case []any:
		out := make([]string, 0, len(v))
		for _, item := range v {
			if s, ok := item.(string); ok {
				out = append(out, s)
			}
		}
		return out
	case []string:
		return v
	default:
		return nil
	}
}

// WriteRemoteAccessConfig atomically updates the [remote_access] section in configFilePath
// while holding the shared canonical-target settings lock (shared with src/wgsextract_cli/core/file_lock.py),
// preserving symlinks, unrelated tables, and arrays-of-tables. Refuses to overwrite malformed TOML.
// When enabled is true, the file mode is enforced to 0600 on non-Windows systems.
func WriteRemoteAccessConfig(configFilePath string, enabled bool, passwordHash string) error {
	if configFilePath == "" {
		return errors.New("config file path is empty")
	}
	if enabled && !IsValidPasswordHash(passwordHash) {
		return errors.New("invalid password hash for enabled remote access")
	}

	return WithSettingsFileLock(configFilePath, func(target string) error {
		doc := make(map[string]any)
		var existingMode os.FileMode = 0o644

		info, err := os.Stat(target)
		if err == nil {
			existingMode = info.Mode().Perm()
			data, rerr := os.ReadFile(target)
			if rerr != nil {
				return rerr
			}
			if strings.TrimSpace(string(data)) != "" {
				if uerr := toml.Unmarshal(data, &doc); uerr != nil {
					return fmt.Errorf("refusing to update malformed config.toml: %w", uerr)
				}
			}
			if enabled && runtime.GOOS != "windows" && (existingMode&0o077) != 0 {
				if cerr := os.Chmod(target, credentialFileMode); cerr != nil {
					return cerr
				}
			}
		} else if !errors.Is(err, os.ErrNotExist) {
			return err
		}

		if enabled {
			doc["remote_access"] = map[string]any{
				"enabled":       true,
				"password_hash": passwordHash,
			}
		} else {
			doc["remote_access"] = map[string]any{
				"enabled": false,
			}
		}

		encoded, err := toml.Marshal(doc)
		if err != nil {
			return fmt.Errorf("encode config.toml: %w", err)
		}

		mode := existingMode
		if enabled {
			mode = credentialFileMode
		}
		if mode == 0 {
			mode = credentialFileMode
		}
		return writeFileAtomically(target, encoded, mode)
	})
}

func sanitizeAllowedHosts(items []string) []string {
	var cleaned []string
	for _, item := range items {
		trimmed := strings.TrimSpace(item)
		if trimmed == "" || strings.ContainsRune(trimmed, '*') || strings.ContainsAny(trimmed, " \t\r\n/") {
			continue
		}
		cleaned = append(cleaned, trimmed)
	}
	if len(cleaned) == 0 {
		return nil
	}
	return cleaned
}

// writeFileAtomically writes data to a temporary file beside target with mode, fsyncs the file,
// renames it into place, and fsyncs the parent directory so replacements are crash-durable.
func writeFileAtomically(target string, data []byte, mode os.FileMode) error {
	dir := filepath.Dir(target)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	var suffix [6]byte
	if _, err := rand.Read(suffix[:]); err != nil {
		return err
	}
	tmp := fmt.Sprintf("%s.%d.%s.tmp", target, os.Getpid(), hex.EncodeToString(suffix[:]))
	f, err := os.OpenFile(tmp, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, mode)
	if err != nil {
		return err
	}
	cleanup := func() {
		_ = os.Remove(tmp)
	}
	if _, err := f.Write(data); err != nil {
		_ = f.Close()
		cleanup()
		return err
	}
	if err := f.Sync(); err != nil {
		_ = f.Close()
		cleanup()
		return err
	}
	if err := f.Close(); err != nil {
		cleanup()
		return err
	}
	if runtime.GOOS != "windows" {
		if err := os.Chmod(tmp, mode); err != nil {
			cleanup()
			return err
		}
	}
	if err := atomicfile.Replace(tmp, target); err != nil {
		cleanup()
		return err
	}
	return syncDirectoryFn(dir)
}

func syncDirectory(dir string) error {
	if runtime.GOOS == "windows" {
		return nil
	}
	f, err := os.Open(dir)
	if err != nil {
		return err
	}
	defer f.Close()
	return f.Sync()
}
