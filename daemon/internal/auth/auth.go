package auth

import (
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"regexp"
	"strconv"
	"strings"

	"golang.org/x/crypto/scrypt"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

var (
	defaultAuthLimits = policy.Default().Limits.Auth

	// MinRemotePasswordLength matches policy/defaults/limits.json.
	MinRemotePasswordLength = defaultAuthLimits.MinRemotePasswordLength
	// MaxRemotePasswordLength matches policy/defaults/limits.json.
	MaxRemotePasswordLength = defaultAuthLimits.MaxRemotePasswordLength

	defaultScryptLN = defaultAuthLimits.ScryptLN // N = 32768 (OWASP-recommended interactive cost)
	defaultScryptR  = defaultAuthLimits.ScryptR
	defaultScryptP  = defaultAuthLimits.ScryptP
	scryptKeyLen    = defaultAuthLimits.ScryptKeyLen
	scryptSaltLen   = defaultAuthLimits.ScryptSaltLen
)

var (
	// Matches Node's remote-access-config.ts format:
	// scrypt$ln=15,r=8,p=1$<base64url-salt>$<base64url-digest>
	scryptHashPattern = regexp.MustCompile(`^scrypt\$ln=(\d{2}),r=(\d{1,2}),p=(\d)\$([A-Za-z0-9_-]{22,44})\$([A-Za-z0-9_-]{43,86})$`)

	// ErrInvalidPassword indicates a password failed length or character checks.
	ErrInvalidPassword = errors.New("invalid password")
)

// HTTPError carries an HTTP status code, user-facing message, and stable machine error code.
type HTTPError struct {
	Status  int
	Message string
	Code    string
	Cause   error
}

func (e *HTTPError) Error() string {
	if e == nil {
		return ""
	}
	return e.Message
}

func (e *HTTPError) Unwrap() error {
	if e == nil {
		return nil
	}
	return e.Cause
}

// PasswordCrypto allows injecting fast deterministic password hashing/verification in
// non-crypto tests under -race while defaulting to real Node-compatible scrypt (N=32768).
type PasswordCrypto struct {
	Hash   func(password string) (string, error)
	Verify func(password, storedHash string) bool
}

// DefaultPasswordCrypto returns the production Node-compatible scrypt implementation.
func DefaultPasswordCrypto() PasswordCrypto {
	return PasswordCrypto{
		Hash:   HashRemotePassword,
		Verify: VerifyRemotePassword,
	}
}

// HashPassword hashes password using the configured implementation (or real scrypt if unset).
func (c PasswordCrypto) HashPassword(password string) (string, error) {
	if c.Hash != nil {
		return c.Hash(password)
	}
	return HashRemotePassword(password)
}

// VerifyPassword verifies password against storedHash using the configured implementation (or real scrypt if unset).
func (c PasswordCrypto) VerifyPassword(password, storedHash string) bool {
	if c.Verify != nil {
		return c.Verify(password, storedHash)
	}
	return VerifyRemotePassword(password, storedHash)
}

// utf16CodeUnitLen counts UTF-16 code units, matching JavaScript String.prototype.length
// in gui/app/web/src/server/remote-access-config.ts.
func utf16CodeUnitLen(s string) int {
	n := 0
	for _, r := range s {
		if r > 0xFFFF {
			n += 2
		} else {
			n++
		}
	}
	return n
}

// ValidateRemotePassword enforces the same bounds as Node's remote-access-config.ts.
func ValidateRemotePassword(password string) error {
	if strings.ContainsRune(password, 0) {
		return &HTTPError{
			Status:  400,
			Message: "Password must be a valid string.",
			Code:    "invalid_password_format",
			Cause:   ErrInvalidPassword,
		}
	}
	length := utf16CodeUnitLen(password)
	if length < MinRemotePasswordLength {
		return &HTTPError{
			Status:  400,
			Message: fmt.Sprintf("Password must be at least %d characters.", MinRemotePasswordLength),
			Code:    "password_too_short",
			Cause:   ErrInvalidPassword,
		}
	}
	if length > MaxRemotePasswordLength {
		return &HTTPError{
			Status:  400,
			Message: fmt.Sprintf("Password must be at most %d characters.", MaxRemotePasswordLength),
			Code:    "password_too_long",
			Cause:   ErrInvalidPassword,
		}
	}
	return nil
}

// HashRemotePassword derives a Node-compatible scrypt hash string.
func HashRemotePassword(password string) (string, error) {
	if err := ValidateRemotePassword(password); err != nil {
		return "", err
	}
	salt := make([]byte, scryptSaltLen)
	if _, err := rand.Read(salt); err != nil {
		return "", fmt.Errorf("generate salt: %w", err)
	}
	derived, err := scrypt.Key([]byte(password), salt, 1<<defaultScryptLN, defaultScryptR, defaultScryptP, scryptKeyLen)
	if err != nil {
		return "", fmt.Errorf("derive scrypt key: %w", err)
	}
	return fmt.Sprintf(
		"scrypt$ln=%d,r=%d,p=%d$%s$%s",
		defaultScryptLN,
		defaultScryptR,
		defaultScryptP,
		base64.RawURLEncoding.EncodeToString(salt),
		base64.RawURLEncoding.EncodeToString(derived),
	), nil
}

type parsedScryptHash struct {
	n      int
	r      int
	p      int
	salt   []byte
	digest []byte
}

func parseScryptHash(stored string) (parsedScryptHash, bool) {
	m := scryptHashPattern.FindStringSubmatch(stored)
	if m == nil {
		return parsedScryptHash{}, false
	}
	ln, err := strconv.Atoi(m[1])
	if err != nil || ln < 14 || ln > 18 {
		return parsedScryptHash{}, false
	}
	r, err := strconv.Atoi(m[2])
	if err != nil || r < 8 || r > 16 {
		return parsedScryptHash{}, false
	}
	p, err := strconv.Atoi(m[3])
	if err != nil || p < 1 || p > 4 {
		return parsedScryptHash{}, false
	}
	salt, err := base64.RawURLEncoding.DecodeString(m[4])
	if err != nil || len(salt) < 16 || len(salt) > 32 {
		return parsedScryptHash{}, false
	}
	digest, err := base64.RawURLEncoding.DecodeString(m[5])
	if err != nil || len(digest) < 32 || len(digest) > 64 {
		return parsedScryptHash{}, false
	}
	return parsedScryptHash{
		n:      1 << ln,
		r:      r,
		p:      p,
		salt:   salt,
		digest: digest,
	}, true
}

// IsValidPasswordHash reports whether storedHash matches the supported Node scrypt format.
func IsValidPasswordHash(storedHash string) bool {
	_, ok := parseScryptHash(storedHash)
	return ok
}

// VerifyRemotePassword verifies a password against a Node-compatible scrypt hash in constant time.
func VerifyRemotePassword(password, storedHash string) bool {
	length := utf16CodeUnitLen(password)
	if length == 0 || length > MaxRemotePasswordLength || strings.ContainsRune(password, 0) {
		return false
	}
	parsed, ok := parseScryptHash(storedHash)
	if !ok {
		return false
	}
	derived, err := scrypt.Key([]byte(password), parsed.salt, parsed.n, parsed.r, parsed.p, len(parsed.digest))
	if err != nil {
		return false
	}
	return subtle.ConstantTimeCompare(derived, parsed.digest) == 1
}

// PasswordFingerprint returns the lowercase SHA-256 hex digest of passwordHash,
// matching passwordFingerprint() in remote-access-config.ts.
func PasswordFingerprint(passwordHash string) string {
	sum := sha256.Sum256([]byte(passwordHash))
	return hex.EncodeToString(sum[:])
}
