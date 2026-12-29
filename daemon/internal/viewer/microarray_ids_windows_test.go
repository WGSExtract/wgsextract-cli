package viewer

import (
	"errors"
	"os"
	"path/filepath"
	"syscall"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

func TestVendorNonRsCacheRefusesOnlineOnlyTable(t *testing.T) {
	path := filepath.Join(t.TempDir(), "table.gz")
	if err := os.WriteFile(path, vendorTableBytes(t, "chr1\t123\ti12345\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := loadVendorNonRsCache(path); err != nil {
		t.Fatal(err)
	}
	ptr, err := syscall.UTF16PtrFromString(path)
	if err != nil {
		t.Fatal(err)
	}
	attrs, err := syscall.GetFileAttributes(ptr)
	if err != nil {
		t.Fatal(err)
	}
	if err := syscall.SetFileAttributes(ptr, attrs|dataless.WindowsFileAttributeOffline); err != nil {
		t.Fatal(err)
	}
	defer syscall.SetFileAttributes(ptr, attrs)
	if got, err := loadVendorNonRsCache(path); got != nil || !errors.Is(err, confined.ErrOnlineOnly) {
		t.Fatalf("online-only table reused cached coordinates: %v, %v", got, err)
	}
}
