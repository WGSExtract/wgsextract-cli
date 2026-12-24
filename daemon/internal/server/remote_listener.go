package server

import (
	"bytes"
	"context"
	"fmt"
	"log"
	"net"
	"net/http"
	"slices"
	"strconv"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

const (
	autoPortSearchLimit = 32
	addressRefreshTTL   = 10 * time.Second
)

// net/http logs every rejected TLS handshake, including plaintext requests.
// Keep other server diagnostics on the default logger, as with a nil ErrorLog.
type remoteServerLog struct{}

func (remoteServerLog) Write(line []byte) (int, error) {
	if bytes.HasPrefix(line, []byte("http: TLS handshake error from ")) {
		return len(line), nil
	}
	if err := log.Output(2, string(line)); err != nil {
		return 0, err
	}
	return len(line), nil
}

// RemoteListenerStatus reports the active remote listener state and URLs.
type RemoteListenerStatus struct {
	TLS       bool              `json:"tls,omitempty"`
	ErrorCode string            `json:"errorCode,omitempty"`
	Listening bool              `json:"listening"`
	Port      int               `json:"port,omitempty"`
	URLs      []RemoteAccessURL `json:"urls"`
	Error     string            `json:"error,omitempty"`
}

// RemoteListenerSyncOptions controls starting, reconfiguring, or stopping the remote listener.
type RemoteListenerSyncOptions struct {
	Enabled           bool
	ConfiguredPort    int
	TLS               auth.RemoteTLSPaths
	ExtraAllowedHosts []string
}

// RemoteListenerOptions configures a RemoteListener instance.
type RemoteListenerOptions struct {
	GetDesktopPort    func() int
	Handler           http.Handler
	BindHosts         []string
	DiscoverAddresses func(extraAllowedHosts []string) (DiscoveredRemoteAddresses, error)
	Now               func() time.Time
	ReadHeaderTimeout time.Duration
	IdleTimeout       time.Duration
	MaxHeaderBytes    int
	MaxConnections    int
}

// RemoteListener manages the lifecycle of the optional dedicated remote-access HTTP or HTTPS listener.
type RemoteListener struct {
	getDesktopPort    func() int
	handler           http.Handler
	bindHosts         []string
	discover          func(extraAllowedHosts []string) (DiscoveredRemoteAddresses, error)
	now               func() time.Time
	readHeaderTimeout time.Duration
	idleTimeout       time.Duration
	maxHeaderBytes    int
	maxConnections    int

	mu               sync.Mutex
	activeServer     *http.Server
	activeListener   *remoteTransport
	boundPort        int
	discovered       DiscoveredRemoteAddresses
	discoveredAt     time.Time
	lastExtraAllowed []string
	lastError        string
	lastErrorCode    string
	serveDone        chan struct{}
}

// NewRemoteListener constructs a RemoteListener bound on demand via Sync.
func NewRemoteListener(opts RemoteListenerOptions) *RemoteListener {
	bindHosts := opts.BindHosts
	if len(bindHosts) == 0 {
		bindHosts = []string{"::", "0.0.0.0"}
	}
	discover := opts.DiscoverAddresses
	if discover == nil {
		discover = DiscoverMachineRemoteAddresses
	}
	now := opts.Now
	if now == nil {
		now = time.Now
	}
	readHeaderTimeout := opts.ReadHeaderTimeout
	if readHeaderTimeout <= 0 {
		readHeaderTimeout = DefaultHTTPReadHeaderTimeout()
	}
	idleTimeout := opts.IdleTimeout
	if idleTimeout <= 0 {
		idleTimeout = DefaultHTTPIdleTimeout
	}
	maxHeaderBytes := opts.MaxHeaderBytes
	if maxHeaderBytes <= 0 {
		maxHeaderBytes = DefaultHTTPMaxHeaderBytes
	}
	maxConnections := opts.MaxConnections
	if maxConnections <= 0 {
		maxConnections = DefaultRemoteMaxConnections()
	}
	if ceiling := policy.Default().Limits.HTTP.MaxConnectionsMax; ceiling > 0 && maxConnections > ceiling {
		maxConnections = ceiling
	}
	return &RemoteListener{
		getDesktopPort:    opts.GetDesktopPort,
		handler:           opts.Handler,
		bindHosts:         append([]string(nil), bindHosts...),
		discover:          discover,
		now:               now,
		readHeaderTimeout: readHeaderTimeout,
		idleTimeout:       idleTimeout,
		maxHeaderBytes:    maxHeaderBytes,
		maxConnections:    maxConnections,
	}
}

func (rl *RemoteListener) taggedHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rl.handler.ServeHTTP(w, auth.WithRemoteListener(r))
	})
}

func (rl *RemoteListener) refreshAddressesLocked(extra []string, force bool) {
	if !force && slices.Equal(extra, rl.lastExtraAllowed) && !rl.discoveredAt.IsZero() && rl.now().Sub(rl.discoveredAt) < addressRefreshTTL {
		return
	}
	disc, err := rl.discover(extra)
	if err == nil {
		rl.discovered = disc
	}
	rl.lastExtraAllowed = append([]string(nil), extra...)
	rl.discoveredAt = rl.now()
}

func (rl *RemoteListener) stopActiveLocked() {
	srv := rl.activeServer
	ln := rl.activeListener
	done := rl.serveDone

	rl.activeServer = nil
	rl.activeListener = nil
	rl.boundPort = 0
	rl.discovered = DiscoveredRemoteAddresses{}
	rl.discoveredAt = time.Time{}
	rl.lastExtraAllowed = nil
	rl.serveDone = nil

	if srv != nil {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		_ = srv.Shutdown(ctx)
		cancel()
		_ = srv.Close()
	} else if ln != nil {
		_ = ln.Close()
	}
	if done != nil {
		<-done
	}
}

func (rl *RemoteListener) currentStatusLocked() RemoteListenerStatus {
	if rl.activeServer != nil && rl.boundPort > 0 {
		secure := rl.activeListener.config != nil
		return RemoteListenerStatus{
			Listening: true,
			TLS:       secure,
			Port:      rl.boundPort,
			URLs:      FormatRemoteAccessURLs(rl.discovered.Targets, rl.boundPort, secure),
		}
	}
	return RemoteListenerStatus{
		Listening: false,
		URLs:      []RemoteAccessURL{},
		Error:     rl.lastError,
		ErrorCode: rl.lastErrorCode,
	}
}

func (rl *RemoteListener) bindOnPort(port int) (net.Listener, int, error) {
	var lastErr error
	for i, host := range rl.bindHosts {
		network := "tcp"
		if host == "0.0.0.0" || host == "127.0.0.1" {
			network = "tcp4"
		}
		addr := net.JoinHostPort(host, strconv.Itoa(port))
		ln, err := net.Listen(network, addr)
		if err == nil {
			boundPort := ln.Addr().(*net.TCPAddr).Port
			return ln, boundPort, nil
		}
		lastErr = err
		if i+1 < len(rl.bindHosts) && isAddressFallbackErr(err) {
			continue
		}
		return nil, 0, err
	}
	return nil, 0, lastErr
}

func (rl *RemoteListener) bindFirstAvailable(desktopPort int) (net.Listener, int, error) {
	candidates := make([]int, 0, autoPortSearchLimit+1)
	if desktopPort > 0 {
		for offset := 1; offset <= autoPortSearchLimit; offset++ {
			c := desktopPort + offset
			if c <= 65535 {
				candidates = append(candidates, c)
			}
		}
	}
	candidates = append(candidates, 0)

	var lastErr error
	for _, candidate := range candidates {
		ln, boundPort, err := rl.bindOnPort(candidate)
		if err == nil {
			return ln, boundPort, nil
		}
		lastErr = err
		if candidate != 0 && isPortRetryErr(err) {
			continue
		}
		return nil, 0, err
	}
	return nil, 0, lastErr
}

// Sync starts, rebinds, or stops the remote listener to match opts.
func (rl *RemoteListener) Sync(opts RemoteListenerSyncOptions) (RemoteListenerStatus, error) {
	return rl.syncBeforeSwitch(opts, nil)
}

// Reserve the new socket and validate TLS before committing settings or
// revocations. A failed commit leaves the old port and credentials in service.
func (rl *RemoteListener) syncBeforeSwitch(opts RemoteListenerSyncOptions, commit func() error) (RemoteListenerStatus, error) {
	rl.mu.Lock()
	defer rl.mu.Unlock()
	rl.lastErrorCode = ""
	if !opts.Enabled {
		rl.lastError = ""
		rl.stopActiveLocked()
		return rl.currentStatusLocked(), nil
	}

	desktopPort := 0
	if rl.getDesktopPort != nil {
		desktopPort = rl.getDesktopPort()
	}
	if opts.ConfiguredPort > 0 && opts.ConfiguredPort == desktopPort {
		msg := fmt.Sprintf("Configured server.remote_port (%d) matches the desktop port.", opts.ConfiguredPort)
		rl.lastError = msg
		return rl.currentStatusLocked(), &auth.HTTPError{
			Status:  http.StatusConflict,
			Message: msg,
			Code:    "remote_port_conflict",
		}
	}

	config, tlsErr := loadRemoteTLS(opts.TLS, rl.now())
	if tlsErr != nil {
		rl.lastError, rl.lastErrorCode = tlsErr.Message, tlsErr.Code
		return rl.currentStatusLocked(), tlsErr
	}
	samePort := rl.activeServer != nil && rl.boundPort != desktopPort && (opts.ConfiguredPort <= 0 || rl.boundPort == opts.ConfiguredPort)
	var ln net.Listener
	var boundPort int
	if !samePort {
		var err error
		if opts.ConfiguredPort > 0 {
			ln, boundPort, err = rl.bindOnPort(opts.ConfiguredPort)
		} else {
			ln, boundPort, err = rl.bindFirstAvailable(desktopPort)
		}
		if err != nil {
			rl.lastError = err.Error()
			return rl.currentStatusLocked(), &auth.HTTPError{
				Status:  http.StatusConflict,
				Message: fmt.Sprintf("Could not start remote access listener: %v", err),
				Code:    "remote_listener_failed",
				Cause:   err,
			}
		}
	}
	if commit != nil {
		if err := commit(); err != nil {
			if ln != nil {
				_ = ln.Close()
			}
			return rl.currentStatusLocked(), err
		}
	}
	rl.lastError = ""
	if samePort {
		rl.activeListener.apply(config)
		rl.refreshAddressesLocked(opts.ExtraAllowedHosts, true)
		return rl.currentStatusLocked(), nil
	}
	rl.stopActiveLocked()
	rl.refreshAddressesLocked(opts.ExtraAllowedHosts, true)
	transport := &remoteTransport{
		Listener:    LimitListener(ln, rl.maxConnections),
		config:      config,
		connections: make(map[*remoteConn]struct{}),
	}
	// Do not set WriteTimeout or ReadTimeout here: they would terminate
	// long-lived SSE event streams and large viewer byte-range downloads.
	srv := &http.Server{
		Handler:           rl.taggedHandler(),
		ErrorLog:          log.New(remoteServerLog{}, "", 0),
		ReadHeaderTimeout: rl.readHeaderTimeout,
		IdleTimeout:       rl.idleTimeout,
		MaxHeaderBytes:    rl.maxHeaderBytes,
	}
	done := make(chan struct{})
	rl.activeServer = srv
	rl.activeListener = transport
	rl.boundPort = boundPort
	rl.serveDone = done

	go func() {
		defer close(done)
		_ = srv.Serve(transport)
	}()

	return rl.currentStatusLocked(), nil
}

// Status returns the current listener state and refreshed display URLs.
func (rl *RemoteListener) Status(extraAllowedHosts []string) RemoteListenerStatus {
	rl.mu.Lock()
	defer rl.mu.Unlock()
	if rl.activeServer != nil && rl.boundPort > 0 {
		extra := extraAllowedHosts
		if extra == nil {
			extra = rl.lastExtraAllowed
		}
		rl.refreshAddressesLocked(extra, false)
	}
	return rl.currentStatusLocked()
}

// AllowedHostnames returns a copy of the currently discovered remote-listener host allow-list.
func (rl *RemoteListener) AllowedHostnames() []string {
	rl.mu.Lock()
	defer rl.mu.Unlock()
	return append([]string(nil), rl.discovered.Hostnames...)
}

// Stop shuts down the remote listener if active.
func (rl *RemoteListener) Stop() {
	rl.mu.Lock()
	defer rl.mu.Unlock()
	rl.lastError = ""
	rl.lastErrorCode = ""
	rl.stopActiveLocked()
}
