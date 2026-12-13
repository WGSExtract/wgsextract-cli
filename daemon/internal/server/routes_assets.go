package server

import (
	"errors"
	"net/http"
	"os"
	"path"
	"regexp"
	"strconv"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

const (
	apiTokenMetaPlaceholder = `<meta name="gfc-api-token" content="">`
	maxIndexHTMLBytes       = 2 << 20  // 2 MiB
	maxBundleAssetBytes     = 16 << 20 // 16 MiB

	// viewerContentSecurityPolicy matches gui/app/web/src/server/routes/assets.ts:
	// CRAM's bundled decoder uses WASM; network access stays same-origin only.
	viewerContentSecurityPolicy = "default-src 'none'; " +
		"script-src 'self' 'wasm-unsafe-eval'; " +
		"style-src 'self' 'unsafe-inline'; " +
		"img-src 'self' data: blob:; " +
		"font-src 'self'; " +
		"frame-src 'self'; " +
		"connect-src 'self'; " +
		"base-uri 'none'; " +
		"form-action 'none'; " +
		"frame-ancestors 'self'; " +
		"object-src 'none'"
)

var (
	nextAssetFileRe         = regexp.MustCompile(`^/next/assets/([A-Za-z0-9._-]+\.(?:js|css|svg))$`)
	distModuleRe            = regexp.MustCompile(`^/(client|shared)/([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.js)$`)
	bundleFaviconCandidates = []string{"Assets/favicon.ico", "favicon.ico", "Assets/icon.png"}
)

func (s *Server) indexToken() string {
	if s.cfg.APITokenInjectedByLauncher {
		return ""
	}
	return s.cfg.APIToken
}

func (s *Server) hasNextIndex() bool {
	if s.nextRoot == nil {
		return false
	}
	f, err := s.nextRoot.Open("index.html")
	if err != nil {
		return false
	}
	info, statErr := f.Stat()
	_ = f.Close()
	return statErr == nil && !info.IsDir()
}

func (s *Server) hasClassicIndex() bool {
	if s.classicWebRoot == nil {
		return false
	}
	f, err := s.classicWebRoot.Open("index.html")
	if err != nil {
		return false
	}
	info, statErr := f.Stat()
	_ = f.Close()
	return statErr == nil && !info.IsDir()
}

func (s *Server) preferNextUI() bool {
	if !s.hasNextIndex() {
		return false
	}
	switch strings.ToLower(s.cfg.UIOverride) {
	case "classic":
		return false
	case "next":
		return true
	default:
		if !s.hasClassicIndex() {
			return true
		}
		if savedUI, _ := s.readAppSettingsMap()["ui"].(string); savedUI == "classic" {
			return false
		}
		return true
	}
}

func (s *Server) serveConfinedIndex(w http.ResponseWriter, reader *confined.Reader, relPath, apiToken string, headOnly, remoteAccess bool) {
	raw, err := reader.ReadFile(relPath, maxIndexHTMLBytes)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			writeNotFound(w)
			return
		}
		writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read index page."}, false)
		return
	}
	html := string(raw)
	if strings.Contains(html, apiTokenMetaPlaceholder) {
		tokenVal := apiToken
		remoteMeta := ""
		if remoteAccess {
			// Never embed the desktop API token on a remote-access page.
			tokenVal = ""
			remoteMeta = `<meta name="wgse-remote-access" content="1">`
		}
		replacement := `<meta name="gfc-api-token" content="` + tokenVal + `">` + remoteMeta
		html = strings.Replace(html, apiTokenMetaPlaceholder, replacement, 1)
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Content-Length", strconv.Itoa(len(html)))
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusOK)
	if !headOnly {
		_, _ = w.Write([]byte(html))
	}
}

func staticContentType(filename string) string {
	switch strings.ToLower(path.Ext(filename)) {
	case ".js", ".mjs":
		return "text/javascript; charset=utf-8"
	case ".css":
		return "text/css; charset=utf-8"
	case ".svg":
		return "image/svg+xml"
	case ".png":
		return "image/png"
	case ".jpg", ".jpeg":
		return "image/jpeg"
	case ".gif":
		return "image/gif"
	case ".webp":
		return "image/webp"
	case ".ico":
		return "image/x-icon"
	case ".woff":
		return "font/woff"
	case ".woff2":
		return "font/woff2"
	case ".json":
		return "application/json; charset=utf-8"
	default:
		return "application/octet-stream"
	}
}

func (s *Server) handleAssets(w http.ResponseWriter, r *http.Request, info requestAuthInfo, headOnly bool) bool {
	pathname := r.URL.Path
	trustedDesktop := auth.IsTrustedDesktopRequest(r, info.listenPort)
	remoteEnabled := info.config.Enabled

	// 1. /next/assets/<name> (strict filename allow-list, served via os.OpenRoot).
	if s.nextRoot != nil && strings.HasPrefix(pathname, "/next/assets/") {
		if !trustedDesktop && !remoteEnabled {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Remote access is turned off.", Code: "remote_access_disabled"}, false)
			return true
		}
		m := nextAssetFileRe.FindStringSubmatch(pathname)
		if m == nil {
			return false
		}
		rel := "assets/" + m[1]
		if err := s.nextRoot.ServeFileWithHeaders(w, r, rel, staticContentType(rel), "no-cache"); err != nil {
			if errors.Is(err, os.ErrNotExist) || errors.Is(err, confined.ErrOutsideRoot) {
				writeNotFound(w)
				return true
			}
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read asset."}, false)
		}
		return true
	}

	// 2. /next and /next/* (SPA index with desktop token ONLY for trusted desktop requests).
	if (pathname == "/next" || strings.HasPrefix(pathname, "/next/")) && s.hasNextIndex() {
		// Explicit traversal/dot-segment rejection before SPA fallback.
		if strings.Contains(pathname, "..") || strings.ContainsRune(pathname, '\\') {
			writeNotFound(w)
			return true
		}
		// If the path has a file extension under /next/ (other than /next/assets/* already handled),
		// attempt confined static serving and return 404 if missing or outside root (never leak symlinks via SPA fallback).
		rel := strings.TrimPrefix(pathname, "/next/")
		if rel != "" && rel != "index.html" && strings.Contains(path.Base(rel), ".") {
			if !trustedDesktop && !remoteEnabled {
				writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Remote access is turned off.", Code: "remote_access_disabled"}, false)
				return true
			}
			if err := s.nextRoot.ServeFileWithHeaders(w, r, rel, staticContentType(rel), "no-cache"); err != nil {
				writeNotFound(w)
			}
			return true
		}

		if trustedDesktop {
			s.serveConfinedIndex(w, s.nextRoot, "index.html", s.indexToken(), headOnly, false)
			return true
		}
		if !remoteEnabled {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Remote access is turned off.", Code: "remote_access_disabled"}, false)
			return true
		}
		s.serveConfinedIndex(w, s.nextRoot, "index.html", "", headOnly, true)
		return true
	}

	// 3. /sign-in
	if pathname == "/sign-in" {
		if trustedDesktop {
			w.Header().Set("Location", "/")
			w.Header().Set("Cache-Control", "no-store")
			w.WriteHeader(http.StatusFound)
			return true
		}
		if !remoteEnabled {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Remote access is turned off.", Code: "remote_access_disabled"}, false)
			return true
		}
		if s.hasNextIndex() {
			s.serveConfinedIndex(w, s.nextRoot, "index.html", "", headOnly, true)
			return true
		}
		return false
	}

	// 3b. /favicon.ico (allowed for trusted desktop and remote sessions when remote access is enabled).
	if pathname == "/favicon.ico" {
		if !trustedDesktop && !remoteEnabled {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Remote access is turned off.", Code: "remote_access_disabled"}, false)
			return true
		}
		s.serveBundleFavicon(w, r, headOnly)
		return true
	}

	// 4. Non-desktop clients are refused Classic UI and desktop-only assets.
	if !trustedDesktop {
		if pathname == "/" {
			if remoteEnabled && s.hasNextIndex() {
				w.Header().Set("Location", "/next/")
				w.Header().Set("Cache-Control", "no-store")
				w.WriteHeader(http.StatusFound)
				return true
			}
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "Remote access is turned off.", Code: "remote_access_disabled"}, false)
			return true
		}
		if isClassicDesktopRoute(pathname) {
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusForbidden, Message: "This page is only available on this computer.", Code: "desktop_only"}, false)
			return true
		}
		return false
	}

	// 5. Trusted desktop Classic UI & root routing.
	switch pathname {
	case "/":
		if s.preferNextUI() {
			w.Header().Set("Location", "/next/")
			w.Header().Set("Cache-Control", "no-store")
			w.WriteHeader(http.StatusFound)
			return true
		}
		if s.hasClassicIndex() {
			s.serveConfinedIndex(w, s.classicWebRoot, "index.html", s.indexToken(), headOnly, false)
			return true
		}
		return false
	case "/classic/", "/index.html":
		if !s.hasClassicIndex() {
			return false
		}
		s.serveConfinedIndex(w, s.classicWebRoot, "index.html", s.indexToken(), headOnly, false)
		return true
	case "/styles.css":
		if s.classicWebRoot == nil {
			return false
		}
		if err := s.classicWebRoot.ServeFileWithHeaders(w, r, "styles.css", "text/css; charset=utf-8", "no-cache"); err != nil {
			writeNotFound(w)
		}
		return true
	case "/client/app.js":
		if s.classicDist == nil {
			return false
		}
		if err := s.classicDist.ServeFileWithHeaders(w, r, "web/src/client/app.js", "text/javascript; charset=utf-8", "no-cache"); err != nil {
			writeNotFound(w)
		}
		return true
	case "/bundle-file":
		s.serveBundleFile(w, r, headOnly)
		return true
	case "/viewer":
		return s.serveViewerIndex(w, s.indexToken(), headOnly)
	case "/viewer/context":
		return s.serveViewerIndex(w, "", headOnly)
	case "/viewer.css":
		return s.serveViewerCSS(w, r)
	}

	if strings.HasPrefix(pathname, "/vendor/igv/") || strings.HasPrefix(pathname, "/vendor/bootstrap-icons/") {
		if s.classicWebRoot == nil {
			return false
		}
		rel := strings.TrimPrefix(pathname, "/")
		if err := s.classicWebRoot.ServeFileWithHeaders(w, r, rel, staticContentType(rel), "no-cache"); err != nil {
			if errors.Is(err, os.ErrNotExist) || errors.Is(err, confined.ErrOutsideRoot) {
				writeNotFound(w)
				return true
			}
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read asset."}, false)
		}
		return true
	}

	if rel, ok := resolveDistModuleRelPath(pathname); ok {
		if s.classicDist == nil {
			return false
		}
		if err := s.classicDist.ServeFileWithHeaders(w, r, rel, "text/javascript; charset=utf-8", "no-cache"); err != nil {
			if errors.Is(err, os.ErrNotExist) || errors.Is(err, confined.ErrOutsideRoot) {
				writeNotFound(w)
				return true
			}
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read asset."}, false)
		}
		return true
	}

	return false
}

func (s *Server) serveViewerIndex(w http.ResponseWriter, apiToken string, headOnly bool) bool {
	var reader *confined.Reader
	var relPath string
	if s.classicDist != nil {
		if f, err := s.classicDist.Open("web/viewer.html"); err == nil {
			info, serr := f.Stat()
			_ = f.Close()
			if serr == nil && !info.IsDir() {
				reader = s.classicDist
				relPath = "web/viewer.html"
			}
		}
	}
	if reader == nil && s.classicWebRoot != nil {
		if f, err := s.classicWebRoot.Open("viewer.html"); err == nil {
			info, serr := f.Stat()
			_ = f.Close()
			if serr == nil && !info.IsDir() {
				reader = s.classicWebRoot
				relPath = "viewer.html"
			}
		}
	}
	if reader == nil {
		return false
	}
	w.Header().Set("Content-Security-Policy", viewerContentSecurityPolicy)
	s.serveConfinedIndex(w, reader, relPath, apiToken, headOnly, false)
	return true
}

func (s *Server) serveViewerCSS(w http.ResponseWriter, r *http.Request) bool {
	if s.classicDist != nil {
		if err := s.classicDist.ServeFileWithHeaders(w, r, "web/viewer.css", "text/css; charset=utf-8", "no-cache"); err == nil {
			return true
		}
	}
	if s.classicWebRoot != nil {
		if err := s.classicWebRoot.ServeFileWithHeaders(w, r, "viewer.css", "text/css; charset=utf-8", "no-cache"); err == nil {
			return true
		}
		writeNotFound(w)
		return true
	}
	return false
}

func resolveDistModuleRelPath(pathname string) (string, bool) {
	m := distModuleRe.FindStringSubmatch(pathname)
	if m == nil {
		return "", false
	}
	for _, seg := range strings.Split(m[2], "/") {
		if seg == "" || seg == "." || seg == ".." {
			return "", false
		}
	}
	if m[1] == "client" {
		return "web/src/client/" + m[2], true
	}
	return "shared/" + m[2], true
}

func writeConfinedAssetBytes(w http.ResponseWriter, rel string, data []byte, headOnly bool) {
	w.Header().Set("Content-Type", staticContentType(rel))
	w.Header().Set("Content-Length", strconv.Itoa(len(data)))
	w.Header().Set("Cache-Control", "no-cache")
	w.WriteHeader(http.StatusOK)
	if !headOnly {
		_, _ = w.Write(data)
	}
}

func isAllowedBundleImageExt(rel string) bool {
	switch strings.ToLower(path.Ext(rel)) {
	case ".png", ".ico", ".jpg", ".jpeg", ".gif", ".webp":
		return true
	default:
		return false
	}
}

func (s *Server) serveBundleFile(w http.ResponseWriter, r *http.Request, headOnly bool) {
	rel := r.URL.Query().Get("path")
	if rel == "" {
		writeNotFound(w)
		return
	}
	snap, herr := s.snapshotBundleForRequest(r.Context(), nil)
	if herr != nil || snap.bundleRoot == "" || snap.manifest == nil {
		writeNotFound(w)
		return
	}
	declaredIcon := strings.TrimSpace(snap.manifest.IconPath)
	if declaredIcon == "" || rel != declaredIcon || !isAllowedBundleImageExt(declaredIcon) {
		writeNotFound(w)
		return
	}
	data, err := confined.ReadRegularInRootNoFollow(r.Context(), snap.bundleRoot, declaredIcon, maxBundleAssetBytes, s.cfg.IsOnlineOnlyPath)
	if err != nil {
		switch {
		case errors.Is(err, os.ErrNotExist),
			errors.Is(err, confined.ErrOutsideRoot),
			errors.Is(err, confined.ErrSymlink),
			errors.Is(err, confined.ErrNotRegular):
			writeNotFound(w)
		case errors.Is(err, confined.ErrOnlineOnly):
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusConflict, Message: "Bundle file is online-only and has not been downloaded locally.", Code: "online_only"}, false)
		case errors.Is(err, confined.ErrTooLarge):
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusRequestEntityTooLarge, Message: "Bundle file is too large."}, false)
		default:
			writeHTTPError(w, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Could not read bundle file."}, false)
		}
		return
	}
	writeConfinedAssetBytes(w, declaredIcon, data, headOnly)
}

func (s *Server) serveBundleFavicon(w http.ResponseWriter, r *http.Request, headOnly bool) {
	bundleRoot := s.activeBundleRoot()
	if bundleRoot == "" {
		writeNotFound(w)
		return
	}
	for _, rel := range bundleFaviconCandidates {
		data, err := confined.ReadRegularInRootNoFollow(r.Context(), bundleRoot, rel, maxBundleAssetBytes, s.cfg.IsOnlineOnlyPath)
		if err == nil {
			writeConfinedAssetBytes(w, rel, data, headOnly)
			return
		}
	}
	writeNotFound(w)
}

func isClassicDesktopRoute(pathname string) bool {
	switch pathname {
	case "/classic/", "/index.html", "/styles.css", "/client/app.js", "/bundle-file", "/viewer", "/viewer/context", "/viewer.css":
		return true
	default:
		if strings.HasPrefix(pathname, "/vendor/igv/") || strings.HasPrefix(pathname, "/vendor/bootstrap-icons/") {
			return true
		}
		_, ok := resolveDistModuleRelPath(pathname)
		return ok
	}
}
