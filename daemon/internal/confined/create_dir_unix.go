//go:build linux || darwin

package confined

import "os"

// CreateDirChildNoFollow pins a newly created directory. POSIX mkdirat does
// not return a handle, so the open follows immediately under the same parent.
func CreateDirChildNoFollow(parent *os.File, name string, mode os.FileMode) (*os.File, error) {
	if err := MkdirChildNoFollow(parent, name, mode); err != nil {
		return nil, err
	}
	return OpenChildDirNoFollow(parent, name)
}
