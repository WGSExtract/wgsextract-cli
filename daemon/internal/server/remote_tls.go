package server

import (
	"bytes"
	"crypto/tls"
	"crypto/x509"
	"log"
	"net"
	"net/http"
	"os"
	"runtime"
	"slices"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

// Only fixed diagnostics can reach status, HTTP errors and startup logs. In
// particular, don't forward PEM parser errors or an accidentally pasted key.
func loadRemoteTLS(paths auth.RemoteTLSPaths, now time.Time) (*tls.Config, *auth.HTTPError) {
	invalid := func(message string) (*tls.Config, *auth.HTTPError) {
		return nil, &auth.HTTPError{Status: http.StatusBadRequest, Code: "remote_tls_invalid", Message: message}
	}
	if paths == (auth.RemoteTLSPaths{}) {
		return nil, nil
	}
	if paths.Invalid || paths.Cert == "" || paths.Key == "" {
		return invalid("Set both server.remote_tls_cert and server.remote_tls_key to file paths, or omit both.")
	}
	certInfo, err := os.Stat(paths.Cert)
	if err != nil || !certInfo.Mode().IsRegular() {
		return invalid("Cannot read the server.remote_tls_cert certificate file.")
	}
	keyInfo, err := os.Stat(paths.Key)
	if err != nil || !keyInfo.Mode().IsRegular() {
		return invalid("Cannot read the server.remote_tls_key private key file.")
	}
	if runtime.GOOS != "windows" && keyInfo.Mode().Perm()&0o077 != 0 {
		log.Print("wgsextractd: server.remote_tls_key permissions allow group or other access. Restrict the private key to its owner (chmod 600).")
	}
	pair, err := tls.LoadX509KeyPair(paths.Cert, paths.Key)
	if err != nil {
		return invalid("Cannot load remote TLS. Check that the PEM certificate and unencrypted private key are readable and match.")
	}
	for _, raw := range pair.Certificate {
		cert, err := x509.ParseCertificate(raw)
		if err != nil {
			return invalid("Invalid remote TLS certificate chain.")
		}
		if now.Before(cert.NotBefore) {
			return invalid("The remote TLS certificate is not yet valid.")
		}
		if !now.Before(cert.NotAfter) {
			return invalid("The remote TLS certificate has expired.")
		}
	}
	return &tls.Config{MinVersion: tls.VersionTLS12, Certificates: []tls.Certificate{pair}}, nil
}

// Keep the bound socket across HTTP/HTTPS changes. Swapping after validation
// cannot lose the port to another process or leave plaintext keep-alives open.
type remoteTransport struct {
	net.Listener
	mu          sync.Mutex
	config      *tls.Config
	connections map[*remoteConn]struct{}
}

type remoteConn struct {
	net.Conn
	owner *remoteTransport
}

func (c *remoteConn) Close() error {
	c.owner.mu.Lock()
	delete(c.owner.connections, c)
	c.owner.mu.Unlock()
	return c.Conn.Close()
}

func (l *remoteTransport) Accept() (net.Conn, error) {
	raw, err := l.Listener.Accept()
	if err != nil {
		return nil, err
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	c := &remoteConn{Conn: raw, owner: l}
	l.connections[c] = struct{}{}
	if l.config != nil {
		return tls.Server(c, l.config), nil
	}
	return c, nil
}

func (l *remoteTransport) apply(config *tls.Config) {
	l.mu.Lock()
	defer l.mu.Unlock()
	// The matching key is already verified. Compare the entire public chain so
	// replacing files in place takes effect without interrupting unchanged peers.
	if l.config == config {
		return
	}
	if l.config != nil && config != nil && slices.EqualFunc(
		l.config.Certificates[0].Certificate, config.Certificates[0].Certificate, bytes.Equal,
	) {
		return
	}
	l.config = config
	for c := range l.connections {
		_ = c.Conn.Close()
	}
	clear(l.connections)
}
