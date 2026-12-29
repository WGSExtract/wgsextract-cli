package server

import (
	"bytes"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"log"
	"math/big"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func writeRemoteTLSFixture(t *testing.T, dir string, expires time.Time) (*http.Client, string) {
	t.Helper()
	pub, key, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	tmpl := &x509.Certificate{
		SerialNumber: big.NewInt(1),
		NotBefore:    expires.Add(-2 * time.Hour),
		NotAfter:     expires,
		IPAddresses:  []net.IP{net.ParseIP("127.0.0.1")},
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, pub, key)
	if err != nil {
		t.Fatal(err)
	}
	pk, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		t.Fatal(err)
	}
	certPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
	keyPEM := pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: pk})
	for name, data := range map[string][]byte{"cert.pem": certPEM, "key.pem": keyPEM} {
		if err := os.WriteFile(filepath.Join(dir, name), data, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	roots := x509.NewCertPool()
	roots.AppendCertsFromPEM(certPEM)
	client := &http.Client{
		Timeout: 5 * time.Second,
		Transport: &http.Transport{
			DisableKeepAlives: true,
			TLSClientConfig:   &tls.Config{RootCAs: roots},
		},
	}
	return client, strings.Split(string(keyPEM), "\n")[1]
}

const remoteTLSSettings = "remote_tls_cert = 'cert.pem'\nremote_tls_key = 'key.pem'\n"

func TestRemoteTLSLiveApplyAndRollback(t *testing.T) {
	dir := t.TempDir()
	cfg := filepath.Join(dir, "config.toml")
	sessions := filepath.Join(dir, "sessions", "store.json")
	crypto := fastTestPasswordCrypto()
	srv, err := New(Config{
		APIToken:           testDesktopToken,
		ConfigFilePath:     cfg,
		ExplicitConfigFile: true,
		SessionsFilePath:   sessions,
		RemoteBindHosts:    []string{"127.0.0.1"},
		PasswordCrypto:     &crypto,
		DiscoverAddresses: func([]string) (DiscoveredRemoteAddresses, error) {
			return DiscoveredRemoteAddresses{Targets: []AddressTarget{{Host: "::1", Kind: "lan"}}}, nil
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	desktop, _ := startDesktopTestServer(t, srv)
	client, secret := writeRemoteTLSFixture(t, dir, time.Now().Add(time.Hour))
	var logs bytes.Buffer
	previousOutput := log.Writer()
	log.SetOutput(&logs)
	defer func() {
		log.SetOutput(previousOutput)
		if !strings.Contains(logs.String(), "server diagnostic") {
			t.Error("missing non-handshake server diagnostic")
		}
		if strings.Contains(logs.String(), "http: TLS handshake error from ") {
			t.Error("plaintext probe generated a TLS handshake log entry")
		}
		if strings.Contains(logs.String(), secret) || strings.Contains(logs.String(), "PRIVATE KEY") {
			t.Error("private key logged")
		}
		if runtime.GOOS != "windows" && !strings.Contains(logs.String(), "chmod 600") {
			t.Error("no key permission warning")
		}
	}()
	if runtime.GOOS != "windows" {
		if err := os.Chmod(filepath.Join(dir, "key.pem"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	desktopAPI := func(action, password string, want int) map[string]any {
		t.Helper()
		method, path := http.MethodPost, "config"
		var body any = map[string]string{"action": action, "password": password}
		if action == "status" {
			method, path, body = http.MethodGet, "status", nil
		}
		resp, data := doJSON(t, desktop.Client(), method, desktop.URL+"/api/remote-access/"+path, body, map[string]string{auth.APITokenHeader: testDesktopToken})
		raw, _ := json.Marshal(data)
		if bytes.Contains(raw, []byte(secret)) || bytes.Contains(raw, []byte("PRIVATE KEY")) {
			t.Fatal("private key exposed")
		}
		if resp.StatusCode != want || resp.TLS != nil {
			t.Fatalf("%s: got %d %s", action, resp.StatusCode, raw)
		}
		return data
	}
	settings := func(server, password string) {
		t.Helper()
		text := "[server]\n" + server
		if password != "" {
			hash, err := crypto.HashPassword(password)
			if err != nil {
				t.Fatal(err)
			}
			text += fmt.Sprintf("[remote_access]\nenabled = true\npassword_hash = %q\n", hash)
		}
		if err := os.WriteFile(cfg, []byte(text), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	login := func(port int, password string, secure bool) {
		t.Helper()
		scheme := "http"
		if secure {
			scheme = "https"
		}
		base := fmt.Sprintf("%s://127.0.0.1:%d", scheme, port)
		resp, data := doJSON(t, client, http.MethodPost, base+"/api/remote-access/login", map[string]string{"password": password}, map[string]string{"Origin": base})
		cookies := resp.Cookies()
		if resp.StatusCode != 200 || data["authenticated"] != true || len(cookies) != 1 || cookies[0].Secure != secure || (resp.TLS != nil) != secure {
			t.Fatalf("login via %s: %d %+v", scheme, resp.StatusCode, data)
		}
	}
	const pw = "first-password"
	settings(remoteTLSSettings, pw)
	if err := os.Rename(filepath.Join(dir, "key.pem"), filepath.Join(dir, "other.pem")); err != nil {
		t.Fatal(err)
	}
	if status, err := srv.SyncRemoteListenerFromConfig(); err == nil || status.Listening {
		t.Fatalf("invalid TLS started: %+v, %v", status, err)
	}
	if data := desktopAPI("status", "", 200); data["remoteErrorCode"] != "remote_tls_invalid" || data["remoteListening"] != false {
		t.Fatalf("missing TLS setup error: %+v", data)
	}
	desktopAPI("disable", "", 200)
	desktopAPI("enable", pw, 400)
	if err := os.Rename(filepath.Join(dir, "other.pem"), filepath.Join(dir, "key.pem")); err != nil {
		t.Fatal(err)
	}
	data := desktopAPI("enable", pw, 200)
	port := int(data["remotePort"].(float64))
	if data["remoteTLS"] != true || !strings.Contains(fmt.Sprint(data["remoteUrls"]), fmt.Sprintf("https://[::1]:%d/", port)) {
		t.Fatalf("bad TLS status: %+v", data)
	}
	log.New(remoteServerLog{}, "", 0).Println("server diagnostic")
	// A TLS listener must not dispatch plaintext requests to the application.
	response, err := client.Get(fmt.Sprintf("http://127.0.0.1:%d/api/remote-access/status", port))
	if err == nil {
		response.Body.Close()
		if response.StatusCode != http.StatusBadRequest {
			t.Fatalf("plaintext status over TLS: %d", response.StatusCode)
		}
	}
	login(port, pw, true)
	// Invalid replacement and an occupied new port must not interrupt the active pair.
	if err := os.WriteFile(filepath.Join(dir, "key.pem"), []byte(secret), 0o600); err != nil {
		t.Fatal(err)
	}
	desktopAPI("change_password", "second-password", 400)
	login(port, pw, true)
	rotated, _ := writeRemoteTLSFixture(t, dir, time.Now().Add(time.Hour))
	occupied, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer occupied.Close()
	nextPort := occupied.Addr().(*net.TCPAddr).Port
	settings(remoteTLSSettings+fmt.Sprintf("remote_port = %d\n", nextPort), pw)
	desktopAPI("change_password", "second-password", 409)
	login(port, pw, true)
	// A real session-store write failure must not switch to HTTP or lose the old password.
	settings("", pw)
	if err := os.Rename(filepath.Dir(sessions), filepath.Join(dir, "saved")); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Dir(sessions), []byte("not a directory"), 0o600); err != nil {
		t.Fatal(err)
	}
	desktopAPI("change_password", "second-password", 500)
	if err := os.Remove(filepath.Dir(sessions)); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(filepath.Join(dir, "saved"), filepath.Dir(sessions)); err != nil {
		t.Fatal(err)
	}
	// Repairing the store still requires completing the pending sign-out.
	if err := srv.sessions.RevokeAll(); err != nil {
		t.Fatal(err)
	}
	login(port, pw, true)
	settings(remoteTLSSettings, pw)
	desktopAPI("change_password", "second-password", 200)
	client = rotated
	login(port, "second-password", true)
	occupied.Close()
	settings(remoteTLSSettings+fmt.Sprintf("remote_port = %d\n", nextPort), "second-password")
	if status, err := srv.SyncRemoteListenerFromConfig(); err != nil || status.Port != nextPort || !status.TLS {
		t.Fatalf("TLS rebind: %+v, %v", status, err)
	}
	login(nextPort, "second-password", true)
	settings("", "second-password")
	status, err := srv.SyncRemoteListenerFromConfig()
	if err != nil || status.TLS || status.Port != nextPort {
		t.Fatalf("HTTP switch: %+v, %v", status, err)
	}
	raw, _ := json.Marshal(listenerResponseFields(status))
	want := fmt.Sprintf(`{"remoteListening":true,"remotePort":%d,"remoteUrls":[{"url":"http://[::1]:%d/","kind":"lan"}]}`, nextPort, nextPort)
	if string(raw) != want {
		t.Fatalf("default response changed: %s", raw)
	}
	login(nextPort, "second-password", false)
	settings(remoteTLSSettings, "second-password")
	if _, err := srv.SyncRemoteListenerFromConfig(); err != nil {
		t.Fatal(err)
	}
	login(nextPort, "second-password", true)
	desktopAPI("disable", "", 200)
	if srv.RemoteListenerStatus().Listening {
		t.Fatal("TLS listener still active")
	}
}

func TestRemoteTLSRejectsInvalidPair(t *testing.T) {
	dir, other, expired := t.TempDir(), t.TempDir(), t.TempDir()
	writeRemoteTLSFixture(t, dir, time.Now().Add(time.Hour))
	writeRemoteTLSFixture(t, other, time.Now().Add(time.Hour))
	writeRemoteTLSFixture(t, expired, time.Now().Add(-time.Hour))
	cert, key := filepath.Join(dir, "cert.pem"), filepath.Join(dir, "key.pem")
	if runtime.GOOS != "windows" {
		if err := os.Chmod(key, 0); err != nil {
			t.Fatal(err)
		}
		if _, err := os.ReadFile(key); err != nil {
			if _, err := loadRemoteTLS(auth.RemoteTLSPaths{Cert: cert, Key: key}, time.Now()); err == nil {
				t.Fatal("unreadable private key accepted")
			}
		}
		if err := os.Chmod(key, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	for name, paths := range map[string]auth.RemoteTLSPaths{
		"missing key":         {Cert: cert},
		"missing certificate": {Key: key},
		"unreadable":          {Cert: cert, Key: dir},
		"mismatch":            {Cert: cert, Key: filepath.Join(other, "key.pem")},
		"expired":             {Cert: filepath.Join(expired, "cert.pem"), Key: filepath.Join(expired, "key.pem")},
	} {
		t.Run(name, func(t *testing.T) {
			if config, err := loadRemoteTLS(paths, time.Now()); config != nil || err == nil || err.Code != "remote_tls_invalid" {
				t.Fatalf("invalid TLS accepted: %v", err)
			}
		})
	}
	for _, setting := range []string{"remote_tls_cert = false", "remote_tls_key = ''"} {
		cfg, err := auth.ParseRemoteAccessConfigTOML("[server]\n" + setting)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := loadRemoteTLS(cfg.RemoteTLS, time.Now()); err == nil {
			t.Fatalf("%s silently selected HTTP", setting)
		}
	}
}
