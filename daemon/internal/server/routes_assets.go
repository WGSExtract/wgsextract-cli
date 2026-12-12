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
	maxIndexHTMLBytes       = 2 << 20 // 2 MiB
)

var nextAssetFileRe = regexp.MustCompile(`^/next/assets/([A-Za-z0-9._-]+\.(?:js|css|svg))$`)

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
	}

	return false
}

func isClassicDesktopRoute(pathname string) bool {
	switch pathname {
	case "/classic/", "/index.html", "/styles.css", "/client/app.js", "/viewer", "/viewer/context", "/viewer.css":
		return true
	default:
		return strings.HasPrefix(pathname, "/vendor/igv/") || strings.HasPrefix(pathname, "/vendor/bootstrap-icons/")
	}
}
