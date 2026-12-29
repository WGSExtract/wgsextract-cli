package library

import (
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sync"
	"syscall"
	"testing"
	"unsafe"
)

var (
	testACLAdvapi  = syscall.NewLazyDLL("advapi32.dll")
	testACLGet     = testACLAdvapi.NewProc("GetKernelObjectSecurity")
	testACLSet     = testACLAdvapi.NewProc("SetKernelObjectSecurity")
	testACLControl = testACLAdvapi.NewProc("GetSecurityDescriptorControl")
)

const (
	testACLReadControl      = 0x00020000
	testACLWriteDACL        = 0x00040000
	testACLOwnerGroupDACL   = 0x00000007
	testACLDACL             = 0x00000004
	testACLProtected        = 0x80000000
	testACLUnprotected      = 0x20000000
	testACLControlProtected = 0x1000
)

type savedTestACL struct {
	path        string
	handle      syscall.Handle
	descriptor  []byte
	information uint32
}

func saveTestACL(t *testing.T, path string) savedTestACL {
	t.Helper()
	name, err := syscall.UTF16PtrFromString(path)
	if err != nil {
		t.Fatal(err)
	}
	handle, err := syscall.CreateFile(name, testACLReadControl|testACLWriteDACL,
		syscall.FILE_SHARE_READ|syscall.FILE_SHARE_WRITE|syscall.FILE_SHARE_DELETE,
		nil, syscall.OPEN_EXISTING, syscall.FILE_FLAG_BACKUP_SEMANTICS, 0)
	if err != nil {
		t.Fatalf("open test ACL before denial: %s: %v", path, err)
	}
	var size uint32
	_, _, err = testACLGet.Call(uintptr(handle), testACLOwnerGroupDACL, 0, 0, uintptr(unsafe.Pointer(&size)))
	if err != syscall.ERROR_INSUFFICIENT_BUFFER || size == 0 {
		_ = syscall.CloseHandle(handle)
		t.Fatalf("size test security descriptor: %s: %v", path, err)
	}
	descriptor := make([]byte, size)
	ok, _, err := testACLGet.Call(uintptr(handle), testACLOwnerGroupDACL,
		uintptr(unsafe.Pointer(&descriptor[0])), uintptr(size), uintptr(unsafe.Pointer(&size)))
	if ok == 0 {
		_ = syscall.CloseHandle(handle)
		t.Fatalf("save test security descriptor: %s: %v", path, err)
	}
	var control uint16
	var revision uint32
	ok, _, err = testACLControl.Call(uintptr(unsafe.Pointer(&descriptor[0])),
		uintptr(unsafe.Pointer(&control)), uintptr(unsafe.Pointer(&revision)))
	runtime.KeepAlive(descriptor)
	if ok == 0 {
		_ = syscall.CloseHandle(handle)
		t.Fatalf("read test ACL protection: %s: %v", path, err)
	}
	information := uint32(testACLDACL | testACLUnprotected)
	if control&testACLControlProtected != 0 {
		information = testACLDACL | testACLProtected
	}
	return savedTestACL{path, handle, descriptor, information}
}

func denyWindowsTestRead(t *testing.T, path string, recursive bool) func() {
	t.Helper()
	var saved []savedTestACL
	// Keep WRITE_DAC handles from before the denial. Reopening by name fails
	// under Python's inherited OWNER RIGHTS ACE once READ_CONTROL is denied.
	// Restore each exact DACL, including inherited ACEs and protection state;
	// do not replace the deny with a new grant. Owner/group remain unchanged.
	restore := sync.OnceFunc(func() {
		for _, acl := range saved {
			ok, _, err := testACLSet.Call(uintptr(acl.handle), uintptr(acl.information), uintptr(unsafe.Pointer(&acl.descriptor[0])))
			runtime.KeepAlive(acl.descriptor)
			if ok == 0 {
				t.Errorf("restore exact test ACL: %s: %v", acl.path, err)
			}
			if err := syscall.CloseHandle(acl.handle); err != nil {
				t.Errorf("close test ACL handle: %s: %v", acl.path, err)
			}
		}
	})
	t.Cleanup(restore)
	if recursive {
		if err := filepath.WalkDir(path, func(name string, _ fs.DirEntry, err error) error {
			if err != nil {
				return err
			}
			saved = append(saved, saveTestACL(t, name))
			return nil
		}); err != nil {
			t.Fatal(err)
		}
	} else {
		saved = append(saved, saveTestACL(t, path))
	}
	rights := ":(RX)"
	if recursive {
		rights = ":(OI)(CI)(RX)"
	}
	if out, err := exec.Command("icacls", path, "/deny", os.Getenv("USERNAME")+rights).CombinedOutput(); err != nil {
		t.Fatalf("deny test read: %s %v", out, err)
	}
	return restore
}

func denySavedFolderRead(t *testing.T, folder string) {
	t.Helper()
	denyWindowsTestRead(t, folder, true)
}

func denyChildStat(t *testing.T, parent, child string) func() {
	t.Helper()
	return denyWindowsTestRead(t, child, false)
}
