//go:build !linux && !darwin && !windows

package library

import (
	"errors"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

type platformVolumeLookup struct{}

func newPlatformVolumeLookup() *platformVolumeLookup {
	return &platformVolumeLookup{}
}

func (l *platformVolumeLookup) usage(_ string, _ confined.FileMeta) (volumeUsage, error) {
	return volumeUsage{}, errors.New("disk usage unavailable on this platform")
}
