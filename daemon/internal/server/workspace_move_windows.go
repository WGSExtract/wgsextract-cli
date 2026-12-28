package server

import "syscall"

// os.Rename on Windows can replace a file with a directory. MoveFile refuses
// to overwrite a new occupant of the previous settings folder's path.
func restoreSettingFolder(from, to string) error {
	src, err := syscall.UTF16PtrFromString(from)
	if err != nil {
		return err
	}
	dst, err := syscall.UTF16PtrFromString(to)
	if err != nil {
		return err
	}
	return syscall.MoveFile(src, dst)
}
