// Package netcost detects local OS network metering / connection cost signals
// strictly offline (reading local OS state, never making network requests).
package netcost

import "sync"

const (
	// Unconstrained indicates a connection with no metering / low-data restriction.
	Unconstrained = "unconstrained"
	// Constrained indicates a metered, cellular, or tethered connection.
	Constrained = "constrained"
	// Unknown indicates the connection cost could not be determined.
	Unknown = "unknown"
)

var (
	inflightMu sync.Mutex
	inflight   *inflightCall
)

type inflightCall struct {
	done chan struct{}
	val  string
}

// Detect probes the local OS network cost, coalescing simultaneous callers
// without caching completed snapshots so network changes take effect immediately.
func Detect() string {
	return detect(detectOS)
}

func detect(probe func() string) string {
	inflightMu.Lock()
	if call := inflight; call != nil {
		inflightMu.Unlock()
		<-call.done
		return call.val
	}
	call := &inflightCall{done: make(chan struct{})}
	inflight = call
	inflightMu.Unlock()

	val := probe()
	switch val {
	case Unconstrained, Constrained:
	default:
		val = Unknown
	}
	inflightMu.Lock()
	call.val = val
	if inflight == call {
		inflight = nil
	}
	close(call.done)
	inflightMu.Unlock()
	return val
}
