package server

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

var windowsReservedNameRe = regexp.MustCompile(`(?i)^(?:CON|PRN|AUX|NUL|COM[1-9\x{00B9}\x{00B2}\x{00B3}]|LPT[1-9\x{00B9}\x{00B2}\x{00B3}])(?:[ .]|$)`)

func isValidBrowserSaveFilename(name string) bool {
	if name == "" || artifactFilename(name) != name {
		return false
	}
	if strings.HasSuffix(name, ".") || strings.HasSuffix(name, " ") {
		return false
	}
	if windowsReservedNameRe.MatchString(name) {
		return false
	}
	return true
}

func isValidNativeSavePath(p string) bool {
	if !isLocalAbsolutePath(p) {
		return false
	}
	if runtime.GOOS == "windows" {
		if len(p) < 3 || strings.ContainsRune(p[2:], ':') {
			return false
		}
	}
	return true
}

func (s *Server) pickSavePath(ctx context.Context, filename string) (dest string, cancelled bool, herr *auth.HTTPError) {
	if s.cfg.NativePickerPort <= 0 {
		return "", false, &auth.HTTPError{Status: http.StatusServiceUnavailable, Message: "Native picker not configured.", Code: "picker_unavailable"}
	}
	q := url.Values{
		"kind":        {"save"},
		"title":       {""},
		"defaultPath": {""},
		"filename":    {artifactFilename(filename)},
	}
	pickerURL := fmt.Sprintf("http://127.0.0.1:%d/pick?%s", s.cfg.NativePickerPort, q.Encode())
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, pickerURL, nil)
	if err != nil {
		return "", false, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Failed to construct save dialog request."}
	}
	req.Header.Set(auth.APITokenHeader, s.cfg.APIToken)

	resp, err := s.pickerClient.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return "", true, nil
		}
		return "", false, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Native picker unavailable.", Code: "picker_unavailable"}
	}
	defer resp.Body.Close()

	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return "", false, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Failed to read native picker response."}
	}
	var payload struct {
		Cancelled bool   `json:"cancelled"`
		Path      string `json:"path"`
		Error     string `json:"error"`
	}
	if err := json.Unmarshal(body, &payload); err != nil {
		return "", false, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Invalid native picker response."}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		msg := payload.Error
		if msg == "" {
			msg = fmt.Sprintf("Native picker failed with HTTP %d", resp.StatusCode)
		}
		return "", false, &auth.HTTPError{Status: http.StatusBadGateway, Message: msg}
	}
	if payload.Cancelled {
		return "", true, nil
	}
	if !isValidNativeSavePath(payload.Path) {
		return "", false, &auth.HTTPError{Status: http.StatusBadGateway, Message: "Native picker did not return an absolute save path."}
	}
	return payload.Path, false, nil
}

func (s *Server) resolveBrowseSaveFolder(ctx context.Context, ws workspaceSnapshot, rawFolder any) (string, *auth.HTTPError) {
	sel, ok := rawFolder.(map[string]any)
	if !ok || sel == nil {
		return "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid picker selection.", Code: "usage"}
	}
	rootID, okR := sel["root"].(string)
	relPath, okP := sel["path"].(string)
	if !okR || !okP || !sha256LowerHexRe.MatchString(rootID) {
		return "", &auth.HTTPError{Status: http.StatusBadRequest, Message: "Invalid picker selection.", Code: "usage"}
	}

	var allowedRoots []string
	if ws.nativeLibrary != nil {
		if _, err := ws.nativeLibrary.Browse(ctx, rootID, relPath, true); err != nil {
			return "", &auth.HTTPError{Status: http.StatusForbidden, Message: "This selection is not available in the allowed folders.", Code: "path_not_allowed"}
		}
		var herr *auth.HTTPError
		allowedRoots, herr = s.allowedPathsWithSnapshot(ctx, ws)
		if herr != nil {
			return "", herr
		}
	} else {
		browseQ := url.Values{
			"root":  {rootID},
			"path":  {relPath},
			"files": {"all"},
		}
		var listing struct {
			Entries   []browseEntry `json:"entries"`
			Truncated bool          `json:"truncated"`
		}
		if herr := s.readUpstreamJSONWithSnapshot(ctx, ws, "/v1/browse", browseQ.Encode(), &listing); herr != nil {
			return "", herr
		}
		var herr *auth.HTTPError
		allowedRoots, herr = s.fetchUpstreamAllowedPathsWithSnapshot(ctx, ws)
		if herr != nil {
			return "", herr
		}
	}

	resolved, ok := resolveBrowsePathFromRoots(allowedRoots, rootID, relPath)
	if !ok {
		return "", &auth.HTTPError{Status: http.StatusForbidden, Message: "This selection is not available in the allowed folders.", Code: "path_not_allowed"}
	}

	// Verify folder exists and has no symlinks along its path (matching resolveBrowseSelection).
	var verified bool
	scopeErr := dataless.WithoutRecall(func() error {
		dir, err := confined.OpenDirNoFollow(resolved)
		if err == nil {
			_ = dir.Close()
			verified = true
		}
		return nil
	})
	if scopeErr != nil || !verified {
		return "", &auth.HTTPError{Status: http.StatusForbidden, Message: "This selection is not available in the allowed folders.", Code: "path_not_allowed"}
	}
	return resolved, nil
}

func refuseUnsafeDestination(destination string, browser bool) *auth.HTTPError {
	info, err := os.Lstat(destination)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil
		}
		return &auth.HTTPError{Status: http.StatusBadRequest, Message: "The selected file could not be created.", Code: "bad_destination"}
	}
	if browser {
		return &auth.HTTPError{Status: http.StatusConflict, Message: "Choose a new file name; that path already exists.", Code: "save_destination_exists"}
	}
	if !info.Mode().IsRegular() {
		return &auth.HTTPError{Status: http.StatusConflict, Message: "Choose a regular file; that path is a folder or link.", Code: "save_destination_not_file"}
	}
	return nil
}

func verifyBrowserFolderCanonical(folder string) *auth.HTTPError {
	var ok bool
	scopeErr := dataless.WithoutRecall(func() error {
		dir, err := confined.OpenDirNoFollow(folder)
		if err == nil {
			_ = dir.Close()
			ok = true
		}
		return nil
	})
	if scopeErr != nil || !ok {
		return &auth.HTTPError{Status: http.StatusForbidden, Message: "This destination changed or is no longer available in the allowed folders.", Code: "path_not_allowed"}
	}
	return nil
}

// isSavedPartial reports whether meta is certainly the file this save created.
func isSavedPartial(meta confined.FileMeta, partial FileIdentity) bool {
	return meta.IsRegular && meta.SameObject(partial.meta())
}

// saveArtifactStream stages src in the destination directory. Browser saves
// publish by hard link or, where unavailable, an exclusive but visible copy.
func saveArtifactStream(ctx context.Context, destination string, src io.Reader, browser bool) *auth.HTTPError {
	return saveArtifactStreamWithLink(ctx, destination, src, browser, os.Link)
}

func saveArtifactStreamWithLink(ctx context.Context, destination string, src io.Reader, browser bool, link func(string, string) error) *auth.HTTPError {
	folder := filepath.Dir(destination)
	if browser {
		if herr := verifyBrowserFolderCanonical(folder); herr != nil {
			return herr
		}
	}
	if herr := refuseUnsafeDestination(destination, browser); herr != nil {
		return herr
	}

	var rnd [6]byte
	if _, err := rand.Read(rnd[:]); err != nil {
		return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "The file could not be saved."}
	}
	partial := filepath.Join(folder, fmt.Sprintf(".%s.%s.partial", filepath.Base(destination), hex.EncodeToString(rnd[:])))
	out, err := openPartialSaveFile(partial, browser)
	if err != nil {
		return &auth.HTTPError{Status: http.StatusBadRequest, Message: "The selected file could not be created.", Code: "bad_destination"}
	}
	partialID, idErr := fileHandleIdentity(out)
	if idErr != nil {
		_ = out.Close()
		_ = os.Remove(partial)
		return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "The file could not be saved."}
	}

	isOwnPartial := func() bool {
		parentDir, perr := confined.OpenDirNoFollow(folder)
		if perr != nil {
			return false
		}
		defer parentDir.Close()
		meta, merr := confined.StatChildNoFollow(parentDir, filepath.Base(partial))
		if merr != nil {
			return false
		}
		return isSavedPartial(meta, partialID)
	}

	cleanupPartial := func() {
		if !browser || isOwnPartial() {
			_ = os.Remove(partial)
		}
	}

	closed := false
	closeOut := func() error {
		if closed {
			return nil
		}
		closed = true
		return out.Close()
	}

	if browser {
		if herr := verifyBrowserFolderCanonical(folder); herr != nil {
			_ = closeOut()
			cleanupPartial()
			return herr
		}
		if !isOwnPartial() {
			_ = closeOut()
			return &auth.HTTPError{Status: http.StatusForbidden, Message: "This destination changed or is no longer available in the allowed folders.", Code: "path_not_allowed"}
		}
	}

	// Copy stream in chunks honoring ctx cancellation.
	buf := make([]byte, viewerChunkBytes)
	for {
		if ctx != nil && ctx.Err() != nil {
			_ = closeOut()
			cleanupPartial()
			return &auth.HTTPError{Status: http.StatusRequestTimeout, Message: "The file save was cancelled."}
		}
		n, rerr := src.Read(buf)
		if n > 0 {
			if _, werr := out.Write(buf[:n]); werr != nil {
				_ = closeOut()
				cleanupPartial()
				return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "The file could not be saved."}
			}
		}
		if rerr != nil {
			if errors.Is(rerr, io.EOF) {
				break
			}
			_ = closeOut()
			cleanupPartial()
			if errors.Is(rerr, errFileChanged) {
				return &auth.HTTPError{Status: http.StatusConflict, Message: "The file changed. Refresh and try again.", Code: "file_changed"}
			}
			return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "The file could not be saved."}
		}
	}

	if err := out.Sync(); err != nil {
		_ = closeOut()
		cleanupPartial()
		return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "The file could not be saved."}
	}
	if err := closeOut(); err != nil {
		cleanupPartial()
		return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "The file could not be saved."}
	}

	if browser {
		defer cleanupPartial()

		if ctx != nil && ctx.Err() != nil {
			return &auth.HTTPError{Status: http.StatusRequestTimeout, Message: "The file save was cancelled."}
		}
		if herr := verifyBrowserFolderCanonical(folder); herr != nil {
			return herr
		}
		if !isOwnPartial() {
			return &auth.HTTPError{Status: http.StatusForbidden, Message: "This destination changed or is no longer available in the allowed folders.", Code: "path_not_allowed"}
		}
		err := link(partial, destination)
		if isLinkUnsupportedErr(err) {
			// A checked rename could replace a file created by another application.
			err = copyBrowserSave(ctx, partial, partialID, destination)
		}
		if err != nil {
			if errors.Is(err, os.ErrExist) {
				return &auth.HTTPError{Status: http.StatusConflict, Message: "Choose a new file name; that path already exists.", Code: "save_destination_exists"}
			}
			if ctx != nil && ctx.Err() != nil {
				return &auth.HTTPError{Status: http.StatusRequestTimeout, Message: "The file save was cancelled."}
			}
			return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "The file could not be saved."}
		}
		return nil
	}

	// Native picker save: user already confirmed replacement in OS dialog; still refuse dirs/symlinks.
	if herr := refuseUnsafeDestination(destination, false); herr != nil {
		cleanupPartial()
		return herr
	}
	if ctx != nil && ctx.Err() != nil {
		cleanupPartial()
		return &auth.HTTPError{Status: http.StatusRequestTimeout, Message: "The file save was cancelled."}
	}
	if err := os.Rename(partial, destination); err != nil {
		cleanupPartial()
		return &auth.HTTPError{Status: http.StatusInternalServerError, Message: "The file could not be saved."}
	}
	return nil
}

func copyBrowserSave(ctx context.Context, partial string, partialID FileIdentity, destination string) error {
	dir, err := confined.OpenDirNoFollow(filepath.Dir(destination))
	if err != nil {
		return err
	}
	defer dir.Close()
	src, err := confined.OpenChildFileNoFollow(dir, filepath.Base(partial), true)
	if err != nil {
		return err
	}
	defer src.Close()
	meta, err := confined.FileHandleMeta(src)
	if err != nil || !isSavedPartial(meta, partialID) {
		return errFileChanged
	}
	reader := &checkedFileReader{ctx: ctx, f: src, expected: metaToIdentity(meta)}
	return copyExclusiveBrowserFile(dir, filepath.Base(destination), reader, meta.Size)
}

func copyExclusiveBrowserFile(dir *os.File, name string, src io.Reader, size int64) error {
	out, err := confined.CreateChildFileExclusiveNoFollow(dir, name, 0o600)
	if err != nil {
		return err
	}
	id, err := fileHandleIdentity(out)
	if err == nil {
		_, err = io.CopyN(out, src, size)
	}
	if err == nil {
		err = out.Sync()
	}
	if closeErr := out.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		// Another application may have replaced the visible file during the copy.
		if meta, statErr := confined.StatChildNoFollow(dir, name); statErr == nil && isSavedPartial(meta, id) {
			_ = confined.UnlinkChildNoFollow(dir, name)
		}
	}
	return err
}

// checkedFileReader wraps an open regular file and validates its kernel identity on every read.
type checkedFileReader struct {
	ctx      context.Context
	f        *os.File
	expected FileIdentity
}

func (r *checkedFileReader) Read(p []byte) (int, error) {
	if r.ctx != nil && r.ctx.Err() != nil {
		return 0, r.ctx.Err()
	}
	var (
		n       int
		readErr error
		changed bool
	)
	scopeErr := dataless.WithoutRecall(func() error {
		n, readErr = r.f.Read(p)
		if n > 0 {
			if cur, serr := fileHandleIdentity(r.f); serr != nil || !fileIdentityEqual(cur, r.expected) {
				changed = true
			}
		}
		return nil
	})
	if scopeErr != nil {
		return 0, scopeErr
	}
	if changed {
		return 0, errFileChanged
	}
	return n, readErr
}
