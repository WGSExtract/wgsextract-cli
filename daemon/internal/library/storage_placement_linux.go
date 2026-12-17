//go:build linux

package library

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path"
	"regexp"
	"strconv"
	"strings"
)

var (
	octalEscapeRe      = regexp.MustCompile(`\\([0-7]{3})`)
	readLinuxMountinfo = func() ([]byte, error) {
		return os.ReadFile("/proc/self/mountinfo")
	}
)

func unescapeMountPath(raw string) string {
	return octalEscapeRe.ReplaceAllStringFunc(raw, func(m string) string {
		n, err := strconv.ParseUint(m[1:], 8, 8)
		if err != nil {
			return m
		}
		return string([]byte{byte(n)})
	})
}

func readLinuxMountTypes() (map[string]string, error) {
	data, err := readLinuxMountinfo()
	if err != nil {
		return nil, fmt.Errorf("read /proc/self/mountinfo: %w", err)
	}
	mounts := make(map[string]string)
	for _, line := range strings.Split(string(data), "\n") {
		prefix, suffix, ok := strings.Cut(line, " - ")
		if !ok {
			continue
		}
		fields := strings.Fields(prefix)
		fsFields := strings.SplitN(suffix, " ", 3)
		if len(fields) < 6 || len(fsFields) < 3 {
			continue
		}
		fstype := fsFields[0]
		options := fsFields[2]
		target := unescapeMountPath(fields[4])
		if strings.HasPrefix(target, "/") && fstype != "" && options != "" {
			mounts[path.Clean(target)] = fstype
		}
	}
	if len(mounts) == 0 {
		return nil, errors.New("parse /proc/self/mountinfo: no mount entries found")
	}
	return mounts, nil
}

func mountFSTypeForPosixPath(cleanPath string, mounts map[string]string) string {
	cur := path.Clean("/" + strings.TrimLeft(cleanPath, "/"))
	for {
		if fs, ok := mounts[cur]; ok {
			return fs
		}
		parent := path.Dir(cur)
		if parent == cur {
			break
		}
		cur = parent
	}
	return ""
}

func newStorageClassifierPlatform(_ context.Context) (*StorageClassifier, error) {
	mounts, err := readLinuxMountTypes()
	if err != nil {
		return nil, err
	}
	return &StorageClassifier{mounts: mounts}, nil
}

func (c *StorageClassifier) classifyPlatform(raw string) (string, error) {
	expanded := ExpandHomePath(raw)
	clean := path.Clean("/" + strings.TrimLeft(expanded, "/"))
	parts := strings.Split(strings.TrimPrefix(clean, "/"), "/")
	if isCloudPathParts(parts) {
		return "cloud", nil
	}
	fs := mountFSTypeForPosixPath(clean, c.mounts)
	if fs == "" {
		return "", errors.New("storage mount table missing filesystem type for path")
	}
	if _, ok := storageNetworkFS[fs]; ok {
		return "network", nil
	}
	if _, ok := storageCloudFS[fs]; ok {
		return "cloud", nil
	}
	return "", nil
}
