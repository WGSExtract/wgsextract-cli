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
)

const credentialFileMode os.FileMode = 0o600

// RemoteAccessConfig mirrors RemoteAccessConfig in gui/app/web/src/server/remote-access-config.ts.
type RemoteAccessConfig struct {
	Enabled      bool
	PasswordHash string
	RemotePort   int
	AllowedHosts []string
}

// ReadRemoteAccessConfig reads [remote_access] and [server] settings from a config.toml file.
// Missing files return a disabled config with nil error; invalid password hashes disable remote access.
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
	return ParseRemoteAccessConfigTOML(string(raw)), nil
}

// ParseRemoteAccessConfigTOML parses [remote_access] and [server] keys from flat config.toml text.
func ParseRemoteAccessConfigTOML(text string) RemoteAccessConfig {
	var cfg RemoteAccessConfig
	var enabled bool
	var passwordHash string

	section := ""
	lines := strings.Split(text, "\n")
	for _, rawLine := range lines {
		line := strings.TrimSpace(stripTOMLComment(rawLine))
		if line == "" {
			continue
		}
		if strings.HasPrefix(line, "[") && strings.HasSuffix(line, "]") && !strings.HasPrefix(line, "[[") {
			section = strings.TrimSpace(line[1 : len(line)-1])
			continue
		}
		eq := strings.IndexByte(line, '=')
		if eq <= 0 {
			continue
		}
		key := strings.TrimSpace(line[:eq])
		val := strings.TrimSpace(line[eq+1:])
		switch section {
		case "server":
			switch key {
			case "remote_port":
				if port, err := strconv.Atoi(val); err == nil && port >= 1 && port <= 65535 {
					cfg.RemotePort = port
				}
			case "allowed_hosts":
				cfg.AllowedHosts = sanitizeAllowedHosts(parseTOMLStringOrList(val))
			}
		case "remote_access":
			switch key {
			case "enabled":
				if val == "true" {
					enabled = true
				} else if val == "false" {
					enabled = false
				}
			case "password_hash":
				if s, ok := parseTOMLString(val); ok {
					passwordHash = s
				}
			}
		}
	}

	if enabled && IsValidPasswordHash(passwordHash) {
		cfg.Enabled = true
		cfg.PasswordHash = passwordHash
	}
	return cfg
}

// WriteRemoteAccessConfig atomically updates the [remote_access] section in configFilePath
// while preserving unrelated sections and keys. When enabled is true, the file mode is
// enforced to 0600 on non-Windows systems.
func WriteRemoteAccessConfig(configFilePath string, enabled bool, passwordHash string) error {
	if configFilePath == "" {
		return errors.New("config file path is empty")
	}
	if enabled && !IsValidPasswordHash(passwordHash) {
		return errors.New("invalid password hash for enabled remote access")
	}

	var existing string
	var existingMode os.FileMode = 0o644
	if info, err := os.Stat(configFilePath); err == nil {
		existingMode = info.Mode().Perm()
		if enabled && runtime.GOOS != "windows" && (existingMode&0o077) != 0 {
			if cerr := os.Chmod(configFilePath, credentialFileMode); cerr != nil {
				return cerr
			}
		}
		data, rerr := os.ReadFile(configFilePath)
		if rerr != nil {
			return rerr
		}
		existing = string(data)
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}

	updated := upsertRemoteAccessTOML(existing, enabled, passwordHash)
	mode := existingMode
	if enabled {
		mode = credentialFileMode
	}
	if mode == 0 {
		mode = 0o600
	}
	return writeFileAtomically(configFilePath, []byte(updated), mode)
}

func upsertRemoteAccessTOML(existing string, enabled bool, passwordHash string) string {
	var newSection strings.Builder
	newSection.WriteString("[remote_access]\n")
	if enabled {
		newSection.WriteString("enabled = true\n")
		newSection.WriteString("password_hash = ")
		newSection.WriteString(strconv.Quote(passwordHash))
		newSection.WriteByte('\n')
	} else {
		newSection.WriteString("enabled = false\n")
	}

	if strings.TrimSpace(existing) == "" {
		return newSection.String()
	}

	lines := strings.Split(strings.ReplaceAll(existing, "\r\n", "\n"), "\n")
	var kept []string
	inRemote := false
	for _, line := range lines {
		trimmed := strings.TrimSpace(stripTOMLComment(line))
		if strings.HasPrefix(trimmed, "[") && strings.HasSuffix(trimmed, "]") && !strings.HasPrefix(trimmed, "[[") {
			sec := strings.TrimSpace(trimmed[1 : len(trimmed)-1])
			if sec == "remote_access" {
				inRemote = true
				continue
			}
			inRemote = false
		}
		if inRemote {
			continue
		}
		kept = append(kept, line)
	}

	// Trim trailing blank lines before appending the updated [remote_access] section.
	for len(kept) > 0 && strings.TrimSpace(kept[len(kept)-1]) == "" {
		kept = kept[:len(kept)-1]
	}

	if len(kept) == 0 {
		return newSection.String()
	}
	return strings.Join(kept, "\n") + "\n\n" + newSection.String()
}

func stripTOMLComment(line string) string {
	inDouble := false
	inSingle := false
	escaped := false
	for i := 0; i < len(line); i++ {
		c := line[i]
		if escaped {
			escaped = false
			continue
		}
		if inDouble {
			if c == '\\' {
				escaped = true
			} else if c == '"' {
				inDouble = false
			}
			continue
		}
		if inSingle {
			if c == '\'' {
				inSingle = false
			}
			continue
		}
		switch c {
		case '"':
			inDouble = true
		case '\'':
			inSingle = true
		case '#':
			return line[:i]
		}
	}
	return line
}

func parseTOMLString(val string) (string, bool) {
	val = strings.TrimSpace(val)
	if len(val) >= 2 && val[0] == '"' && val[len(val)-1] == '"' {
		s, err := strconv.Unquote(val)
		return s, err == nil
	}
	if len(val) >= 2 && val[0] == '\'' && val[len(val)-1] == '\'' {
		return val[1 : len(val)-1], true
	}
	return "", false
}

func parseTOMLStringOrList(val string) []string {
	val = strings.TrimSpace(val)
	if s, ok := parseTOMLString(val); ok {
		return []string{s}
	}
	if !strings.HasPrefix(val, "[") || !strings.HasSuffix(val, "]") {
		return nil
	}
	inner := strings.TrimSpace(val[1 : len(val)-1])
	if inner == "" {
		return nil
	}
	var out []string
	var cur strings.Builder
	inDouble := false
	inSingle := false
	escaped := false
	flush := func() {
		if s, ok := parseTOMLString(cur.String()); ok {
			out = append(out, s)
		}
		cur.Reset()
	}
	for i := 0; i < len(inner); i++ {
		c := inner[i]
		if escaped {
			cur.WriteByte(c)
			escaped = false
			continue
		}
		if inDouble {
			cur.WriteByte(c)
			if c == '\\' {
				escaped = true
			} else if c == '"' {
				inDouble = false
			}
			continue
		}
		if inSingle {
			cur.WriteByte(c)
			if c == '\'' {
				inSingle = false
			}
			continue
		}
		switch c {
		case '"':
			inDouble = true
			cur.WriteByte(c)
		case '\'':
			inSingle = true
			cur.WriteByte(c)
		case ',':
			flush()
		default:
			cur.WriteByte(c)
		}
	}
	flush()
	return out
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

// writeFileAtomically writes data to a temporary file beside target with mode, fsyncs, and renames.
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
		_ = os.Chmod(tmp, mode)
	}
	if err := os.Rename(tmp, target); err != nil {
		cleanup()
		return err
	}
	return nil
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
