package opener

import (
	"context"
	"errors"
	"fmt"
	"net/url"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

const (
	// DefaultImmediateFailureWindow matches system-browser.ts's 500ms grace window
	// for catching immediate launcher spawn/exit errors without waiting for long-lived apps.
	DefaultImmediateFailureWindow = 500 * time.Millisecond
)

var maxRememberedPaths = policy.Default().Limits.Library.MaxRememberedPaths

var (
	// ErrInvalidPath indicates a path failed safety validation (empty, control chars, or forbidden characters).
	ErrInvalidPath = errors.New("invalid path for external opener")
	// ErrInvalidURL indicates a URL is not a safe http/https URL.
	ErrInvalidURL = errors.New("invalid URL for external browser")
	// ErrPathNotAuthorized indicates a path is not in the authorized ResultPaths set.
	ErrPathNotAuthorized = errors.New("path is not authorized for external open")
)

// Command describes a platform-specific detached external launcher invocation.
type Command struct {
	Executable      string
	Args            []string
	Explorer        bool
	WindowsVerbatim bool
}

// LaunchFunc allows tests to inject a deterministic launcher instead of spawning OS processes.
type LaunchFunc func(ctx context.Context, cmd Command, opts Options) error

// Options configures detached external command execution.
type Options struct {
	Dir                    string
	Env                    []string
	ImmediateFailureWindow time.Duration
	Launcher               LaunchFunc
}

// SystemOpener returns the OS default file/URL opener executable name.
func SystemOpener(goos string) string {
	switch goos {
	case "windows":
		return "explorer.exe"
	case "darwin":
		return "/usr/bin/open"
	default:
		return "xdg-open"
	}
}

// ValidatePath rejects empty paths, NUL bytes, and ASCII control characters.
func ValidatePath(filePath string) error {
	if filePath == "" {
		return fmt.Errorf("%w: empty path", ErrInvalidPath)
	}
	for i := 0; i < len(filePath); i++ {
		b := filePath[i]
		if b < 0x20 || b == 0x7f {
			return fmt.Errorf("%w: contains control character", ErrInvalidPath)
		}
	}
	return nil
}

// ValidatePathForOS enforces ValidatePath plus OS-specific safety rules.
// On Windows, UNC network shares (\\server\share, //server/share) and Win32 device
// namespaces (\\?\..., \\.\...) are rejected before any os.Stat or launcher call so
// opening/revealing a path cannot trigger unintended SMB network access.
func ValidatePathForOS(filePath, goos string) error {
	if err := ValidatePath(filePath); err != nil {
		return err
	}
	if goos == "windows" {
		if isWindowsUNCOrDevicePath(filePath) {
			return fmt.Errorf("%w: Windows UNC and device paths are not allowed", ErrInvalidPath)
		}
	}
	return nil
}

func isWindowsUNCOrDevicePath(p string) bool {
	if len(p) < 2 {
		return false
	}
	return (p[0] == '\\' || p[0] == '/') && (p[1] == '\\' || p[1] == '/')
}

// OpenFileCommand constructs the platform command to open a file or folder with the default app.
func OpenFileCommand(filePath, goos string) (Command, error) {
	if err := ValidatePathForOS(filePath, goos); err != nil {
		return Command{}, err
	}
	return Command{
		Executable: SystemOpener(goos),
		Args:       []string{filePath},
		Explorer:   goos == "windows",
	}, nil
}

// RevealCommand constructs the platform command to reveal a file in the system file manager.
func RevealCommand(filePath, goos string) (Command, error) {
	if err := ValidatePathForOS(filePath, goos); err != nil {
		return Command{}, err
	}
	switch goos {
	case "darwin":
		return Command{
			Executable: "/usr/bin/open",
			Args:       []string{"-R", filePath},
		}, nil
	case "windows":
		// Explorer expects /select,"C:\path with spaces" verbatim rather than quoting the whole argument.
		if strings.ContainsRune(filePath, '"') {
			return Command{}, fmt.Errorf("%w: path contains quote character", ErrInvalidPath)
		}
		return Command{
			Executable:      "explorer.exe",
			Args:            []string{fmt.Sprintf(`/select,"%s"`, filePath)},
			Explorer:        true,
			WindowsVerbatim: true,
		}, nil
	default:
		// Linux file managers have no common "select this file" request; open its parent folder.
		dir := parentDir(filePath, goos)
		return Command{
			Executable: "xdg-open",
			Args:       []string{dir},
		}, nil
	}
}

func parentDir(filePath, goos string) string {
	if goos == runtime.GOOS {
		return filepath.Dir(filePath)
	}
	return path.Dir(strings.ReplaceAll(filePath, "\\", "/"))
}

// OpenURLCommand validates an http/https URL and builds the platform browser command.
func OpenURLCommand(rawURL, goos string) (Command, error) {
	if err := ValidatePath(rawURL); err != nil {
		return Command{}, fmt.Errorf("%w: %v", ErrInvalidURL, err)
	}
	u, err := url.Parse(rawURL)
	if err != nil {
		return Command{}, fmt.Errorf("%w: %v", ErrInvalidURL, err)
	}
	scheme := strings.ToLower(u.Scheme)
	if (scheme != "http" && scheme != "https") || u.Host == "" {
		return Command{}, fmt.Errorf("%w: only http/https URLs with a host are allowed", ErrInvalidURL)
	}
	return Command{
		Executable: SystemOpener(goos),
		Args:       []string{u.String()},
		Explorer:   goos == "windows",
	}, nil
}

// Launch starts a detached external command with ignored stdio and no teardown kill (#2647).
// It catches immediate spawn failures or non-zero exits within ImmediateFailureWindow (default 500ms)
// while returning without waiting for or terminating long-lived external apps (such as xdg-open).
func Launch(ctx context.Context, c Command, opts Options) error {
	if ctx == nil {
		ctx = context.Background()
	}
	if opts.Launcher != nil {
		return opts.Launcher(ctx, c, opts)
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if c.Executable == "" {
		return fmt.Errorf("%w: empty executable", ErrInvalidPath)
	}

	window := opts.ImmediateFailureWindow
	if window <= 0 {
		window = DefaultImmediateFailureWindow
	}

	// Deliberately use exec.Command (not CommandContext) so request cancellation or daemon
	// shutdown never kills an already-launched external browser or file manager (#2647).
	proc := exec.Command(c.Executable, c.Args...)
	proc.Stdin = nil
	proc.Stdout = nil
	proc.Stderr = nil
	if opts.Dir != "" {
		proc.Dir = opts.Dir
	}
	if len(opts.Env) > 0 {
		proc.Env = opts.Env
	}
	configureDetached(proc, c)

	if err := proc.Start(); err != nil {
		return fmt.Errorf("launch %s: %w", c.Executable, err)
	}

	// Always reap the child in the background so fast-exiting launchers never become zombies.
	waitCh := make(chan error, 1)
	go func() {
		waitCh <- proc.Wait()
	}()

	timer := time.NewTimer(window)
	defer timer.Stop()

	select {
	case err := <-waitCh:
		if err == nil {
			return nil
		}
		var exitErr *exec.ExitError
		if errors.As(err, &exitErr) {
			if c.Explorer && exitErr.ExitCode() == 1 {
				// Windows explorer.exe frequently exits 1 even when opening/revealing succeeded.
				return nil
			}
			return fmt.Errorf("%s exited with code %d", c.Executable, exitErr.ExitCode())
		}
		return fmt.Errorf("%s failed: %w", c.Executable, err)
	case <-timer.C:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

// OpenPath validates that filePath is safe (including Windows UNC/device rejection before stat)
// and exists on disk, then launches the platform opener or file manager.
func OpenPath(ctx context.Context, filePath string, reveal bool, opts Options) error {
	if err := ValidatePathForOS(filePath, runtime.GOOS); err != nil {
		return err
	}
	if _, err := os.Stat(filePath); err != nil {
		return err
	}
	var (
		cmd Command
		err error
	)
	if reveal {
		cmd, err = RevealCommand(filePath, runtime.GOOS)
	} else {
		cmd, err = OpenFileCommand(filePath, runtime.GOOS)
	}
	if err != nil {
		return err
	}
	return Launch(ctx, cmd, opts)
}

// OpenURL validates rawURL and opens it in the user's detached system browser.
func OpenURL(ctx context.Context, rawURL string, opts Options) error {
	cmd, err := OpenURLCommand(rawURL, runtime.GOOS)
	if err != nil {
		return err
	}
	return Launch(ctx, cmd, opts)
}

// ResultPaths tracks a bounded FIFO set of absolute file paths authorized for open/reveal,
// mirroring ResultPaths in gui/app/web/src/server/result-paths.ts.
type ResultPaths struct {
	mu    sync.Mutex
	order []string
	set   map[string]struct{}
	limit int
}

// NewResultPaths constructs a ResultPaths set capped at maxRememberedPaths (1000).
func NewResultPaths() *ResultPaths {
	return &ResultPaths{
		set:   make(map[string]struct{}),
		limit: maxRememberedPaths,
	}
}

func resolveAbsolutePath(baseDir, filePath string) (string, error) {
	if err := ValidatePathForOS(filePath, runtime.GOOS); err != nil {
		return "", err
	}
	target := filePath
	if !filepath.IsAbs(target) {
		target = filepath.Join(baseDir, target)
	}
	abs, err := filepath.Abs(target)
	if err != nil {
		return "", err
	}
	if err := ValidatePathForOS(abs, runtime.GOOS); err != nil {
		return "", err
	}
	return abs, nil
}

// Remember resolves each path once to an absolute path against baseDir and adds it to the authorized set.
func (r *ResultPaths) Remember(baseDir string, paths ...string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	for _, p := range paths {
		abs, err := resolveAbsolutePath(baseDir, p)
		if err != nil {
			continue
		}
		if _, exists := r.set[abs]; exists {
			// Move to newest position.
			for i, existing := range r.order {
				if existing == abs {
					r.order = append(r.order[:i], r.order[i+1:]...)
					break
				}
			}
		} else {
			r.set[abs] = struct{}{}
		}
		r.order = append(r.order, abs)
	}
	for len(r.order) > r.limit {
		oldest := r.order[0]
		r.order = r.order[1:]
		delete(r.set, oldest)
	}
}

// Has reports whether absPath is currently authorized.
func (r *ResultPaths) Has(absPath string) bool {
	abs, err := filepath.Abs(absPath)
	if err != nil {
		return false
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	_, ok := r.set[abs]
	return ok
}

// OpenAuthorized resolves filePath once to an absolute path relative to baseDir, checks membership
// in r, verifies existence, and launches the detached system opener or file manager.
func (r *ResultPaths) OpenAuthorized(ctx context.Context, filePath string, reveal bool, baseDir string, opts Options) error {
	abs, err := resolveAbsolutePath(baseDir, filePath)
	if err != nil {
		return err
	}
	if !r.Has(abs) {
		return ErrPathNotAuthorized
	}
	if opts.Dir == "" && baseDir != "" {
		if absDir, err := filepath.Abs(baseDir); err == nil {
			opts.Dir = absDir
		}
	}
	return OpenPath(ctx, abs, reveal, opts)
}
