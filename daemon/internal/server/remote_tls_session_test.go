package server

import (
	"fmt"
	"net/http"
	"net/http/cookiejar"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

// Restart with the same password and session file. No desktop password action
// (which would revoke all sessions) occurs on a config-only transport change.
func TestRemoteTLSSessionsAcrossRestart(t *testing.T) {
	dir := t.TempDir()
	cfg := filepath.Join(dir, "config.toml")
	sessions := filepath.Join(dir, "sessions.json")
	crypto := fastTestPasswordCrypto()
	const password = "test-password"
	hash, err := crypto.HashPassword(password)
	if err != nil {
		t.Fatal(err)
	}
	client, _ := writeRemoteTLSFixture(t, dir, time.Now().Add(time.Hour))
	var srv *Server
	var base string
	restart := func(secure bool) {
		t.Helper()
		if srv != nil {
			srv.Close()
		}
		scheme, settings := "http", ""
		if secure {
			scheme, settings = "https", remoteTLSSettings
		}
		text := fmt.Sprintf("[server]\n%s[remote_access]\nenabled = true\npassword_hash = %q\n", settings, hash)
		if err := os.WriteFile(cfg, []byte(text), 0o600); err != nil {
			t.Fatal(err)
		}
		srv, err = New(Config{
			APIToken:           testDesktopToken,
			ConfigFilePath:     cfg,
			ExplicitConfigFile: true,
			SessionsFilePath:   sessions,
			RemoteBindHosts:    []string{"127.0.0.1"},
			PasswordCrypto:     &crypto,
		})
		if err != nil {
			t.Fatal(err)
		}
		status, err := srv.SyncRemoteListenerFromConfig()
		if err != nil || !status.Listening || status.TLS != secure {
			t.Fatalf("%s listener: %+v %v", scheme, status, err)
		}
		base = fmt.Sprintf("%s://127.0.0.1:%d", scheme, status.Port)
	}
	defer func() {
		if srv != nil {
			srv.Close()
		}
	}()
	login := func() *http.Cookie {
		t.Helper()
		resp, _ := doJSON(t, client, http.MethodPost, base+"/api/remote-access/login", map[string]string{"password": password}, map[string]string{"Origin": base})
		if resp.StatusCode != http.StatusOK || len(resp.Cookies()) != 1 {
			t.Fatalf("%s login: %d", base, resp.StatusCode)
		}
		return resp.Cookies()[0]
	}
	check := func(cookie string, want bool) {
		t.Helper()
		resp, data := doJSON(t, client, http.MethodGet, base+"/api/remote-access/status", nil, map[string]string{"Cookie": cookie})
		if resp.StatusCode != http.StatusOK || data["authenticated"] != want {
			t.Errorf("%s authenticated=%v, want %v", base, data["authenticated"], want)
		}
	}
	restart(false)
	plain := login()
	if plain.Name != auth.RemoteSessionCookie || plain.Secure {
		t.Fatal("legacy HTTP cookie changed")
	}
	raw, err := os.ReadFile(sessions)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), `"https"`) {
		t.Fatal("HTTP record should retain the legacy format without https")
	}
	restart(false)
	check(plain.Name+"="+plain.Value, true)
	restart(true)
	check(plain.Name+"="+plain.Value, false)
	jar, err := cookiejar.New(nil)
	if err != nil {
		t.Fatal(err)
	}
	client.Jar = jar
	secure := login()
	if !secure.Secure || secure.Name == plain.Name {
		t.Error("HTTPS must use a distinct Secure cookie")
	}
	restart(true)
	check("", true)
	client.Jar = nil
	check(secure.Name+"="+plain.Value, false)
	check(plain.Name+"="+plain.Value+"; "+secure.Name+"="+secure.Value, true)
	restart(false)
	check(plain.Name+"="+secure.Value, false)
	client.Jar = jar
	check("", false)
	secondPlain := login()
	check("", true)

	// HTTPS receives both names. Sign-out must expire both cookies and revoke
	// both sessions, while leaving the first (unpresented) HTTP session alone.
	restart(true)
	check("", true)
	resp, _ := doJSON(t, client, http.MethodPost, base+"/api/remote-access/logout", map[string]any{}, map[string]string{"Origin": base})
	if resp.StatusCode != http.StatusOK || len(jar.Cookies(resp.Request.URL)) != 0 {
		t.Errorf("HTTPS logout: status %d, %d cookies remain", resp.StatusCode, len(jar.Cookies(resp.Request.URL)))
	}
	client.Jar = nil
	check(secure.Name+"="+secure.Value, false)
	restart(false)
	check(secondPlain.Name+"="+secondPlain.Value, false)
	check(plain.Name+"="+plain.Value, true)

	// The desktop port never authenticates a remote session, but logout
	// there must still revoke a presented HTTPS cookie (#2647).
	restart(true)
	secure = login()
	desktop, _ := startDesktopTestServer(t, srv)
	resp, _ = doJSON(t, client, http.MethodPost, desktop.URL+"/api/remote-access/logout", map[string]any{}, map[string]string{
		"Origin": desktop.URL, "Cookie": secure.Name + "=" + secure.Value,
	})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("desktop logout: status %d", resp.StatusCode)
	}
	check(secure.Name+"="+secure.Value, false)
}
