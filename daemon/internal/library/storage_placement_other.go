//go:build !linux && !darwin && !windows

package library

import (
	"context"
	"path"
	"strings"
)

func newStorageClassifierPlatform(_ context.Context) (*StorageClassifier, error) {
	return &StorageClassifier{}, nil
}

func (c *StorageClassifier) classifyPlatform(raw string) (string, error) {
	expanded := ExpandHomePath(raw)
	clean := path.Clean("/" + strings.TrimLeft(expanded, "/"))
	parts := strings.Split(strings.TrimPrefix(clean, "/"), "/")
	if isCloudPathParts(parts) {
		return "cloud", nil
	}
	return "", nil
}
