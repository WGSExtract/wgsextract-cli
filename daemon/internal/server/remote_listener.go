package server

import (
	"context"
	"fmt"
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

// RemoteListenerStatus mirrors RemoteListenerStatus in gui/app/web/src/server/remote-listener.ts.
type RemoteListenerStatus struct {
	Listening bool              `json:"listening"`
	Port      int               `json:"port,omitempty"`
	URLs      []RemoteAccessURL `json:"urls"`
	Error     string            `json:"error,omitempty"`
}

// RemoteListenerSyncOptions controls starting, reconfiguring, or stopping the remote listener.
type RemoteListenerSyncOptions struct {
	Enabled           bool
	ConfiguredPort    int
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

// RemoteListener manages the lifecycle of the optional dedicated remote-access HTTP listener.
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
	activeListener   net.Listener
	boundPort        int
	discovered       DiscoveredRemoteAddresses
	discoveredAt     time.Time
	lastExtraAllowed []string
	lastError        string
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
		return RemoteListenerStatus{
			Listening: true,
			Port:      rl.boundPort,
			URLs:      FormatRemoteAccessURLs(rl.discovered.Targets, rl.boundPort),
		}
	}
	return RemoteListenerStatus{
		Listening: false,
		URLs:      []RemoteAccessURL{},
		Error:     rl.lastError,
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
	rl.mu.Lock()
	defer rl.mu.Unlock()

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

	rl.refreshAddressesLocked(opts.ExtraAllowedHosts, true)

	alreadyMatching := rl.activeServer != nil && rl.boundPort > 0 &&
		rl.boundPort != desktopPort &&
		(opts.ConfiguredPort <= 0 || rl.boundPort == opts.ConfiguredPort)
	if alreadyMatching {
		rl.lastError = ""
		return rl.currentStatusLocked(), nil
	}

	// Preserve discovered addresses when rebinding.
	savedDiscovered := rl.discovered
	savedDiscoveredAt := rl.discoveredAt
	savedExtra := rl.lastExtraAllowed
	rl.stopActiveLocked()
	rl.discovered = savedDiscovered
	rl.discoveredAt = savedDiscoveredAt
	rl.lastExtraAllowed = savedExtra

	var (
		ln        net.Listener
		boundPort int
		err       error
	)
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

	limitedLn := LimitListener(ln, rl.maxConnections)
	// Do not set WriteTimeout or ReadTimeout here: they would terminate
	// long-lived SSE event streams and large viewer byte-range downloads.
	srv := &http.Server{
		Handler:           rl.taggedHandler(),
		ReadHeaderTimeout: rl.readHeaderTimeout,
		IdleTimeout:       rl.idleTimeout,
		MaxHeaderBytes:    rl.maxHeaderBytes,
	}
	done := make(chan struct{})
	rl.activeServer = srv
	rl.activeListener = limitedLn
	rl.boundPort = boundPort
	rl.lastError = ""
	rl.serveDone = done

	go func() {
		defer close(done)
		_ = srv.Serve(limitedLn)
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
	rl.stopActiveLocked()
}
