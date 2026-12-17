package server

import (
	"net"
	"sync"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

const (
	// DefaultHTTPIdleTimeout bounds keep-alive idle connections so idle peers
	// cannot pin remote connection slots indefinitely.
	DefaultHTTPIdleTimeout = 60 * time.Second
	// DefaultHTTPMaxHeaderBytes bounds per-request header memory (64 KiB).
	DefaultHTTPMaxHeaderBytes = 64 << 10
)

// DefaultHTTPReadHeaderTimeout returns the central policy request-header timeout.
func DefaultHTTPReadHeaderTimeout() time.Duration {
	sec := policy.Default().Limits.HTTP.HeaderTimeoutSeconds
	if sec <= 0 {
		sec = 10
	}
	return time.Duration(sec) * time.Second
}

// DefaultRemoteMaxConnections returns the central policy default concurrent
// connection cap for the remote HTTP listener.
func DefaultRemoteMaxConnections() int {
	n := policy.Default().Limits.HTTP.MaxConnectionsDefault
	if n <= 0 {
		return 32
	}
	return n
}

// LimitListener returns a net.Listener that accepts at most n simultaneous
// connections from l. Closing the listener immediately unblocks any Accept
// waiting for a free slot. If n <= 0, l is returned unchanged.
func LimitListener(l net.Listener, n int) net.Listener {
	if n <= 0 || l == nil {
		return l
	}
	return &limitListener{
		Listener: l,
		sem:      make(chan struct{}, n),
		done:     make(chan struct{}),
	}
}

type limitListener struct {
	net.Listener
	sem       chan struct{}
	closeOnce sync.Once
	done      chan struct{}
}

func (l *limitListener) acquire() bool {
	select {
	case <-l.done:
		return false
	case l.sem <- struct{}{}:
		select {
		case <-l.done:
			<-l.sem
			return false
		default:
			return true
		}
	}
}

func (l *limitListener) release() { <-l.sem }

func (l *limitListener) Accept() (net.Conn, error) {
	if !l.acquire() {
		return nil, net.ErrClosed
	}
	c, err := l.Listener.Accept()
	if err != nil {
		l.release()
		return nil, err
	}
	return &limitListenerConn{Conn: c, release: l.release}, nil
}

func (l *limitListener) Close() error {
	l.closeOnce.Do(func() { close(l.done) })
	return l.Listener.Close()
}

type limitListenerConn struct {
	net.Conn
	releaseOnce sync.Once
	release     func()
}

func (c *limitListenerConn) Close() error {
	err := c.Conn.Close()
	c.releaseOnce.Do(c.release)
	return err
}
