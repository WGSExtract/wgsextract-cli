package viewer

import (
	"errors"
	"os"
	"syscall"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

func TestVendorNonRsCacheRefusesOnlineOnlyTable(t *testing.T) {
	root, path := microarrayLookupTable(t)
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
	if got := LookupMicroarrayID("hg19", map[string]int64{"chr1": 1000}, "i12345", []string{root}); got.Problem != "rsidSearchUnavailable" || got.Locus != "" {
		t.Fatalf("online-only table reported as marker absence: %+v", got)
	}
}

func TestLookupMicroarrayIDBusyTable(t *testing.T) {
	root, path := microarrayLookupTable(t)
	if _, err := loadVendorNonRsCache(path); err != nil {
		t.Fatal(err)
	}
	writer, err := os.OpenFile(path, os.O_WRONLY, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	if _, err := loadVendorNonRsCache(path); !errors.Is(err, confined.ErrFileBusy) {
		t.Fatalf("writer must prevent strict-share read: %v", err)
	}
	if got := LookupMicroarrayID("hg19", map[string]int64{"chr1": 1000}, "i12345", []string{root}); got.Problem != "rsidSearchUnavailable" || got.Locus != "" {
		t.Fatalf("busy table reported as marker absence: %+v", got)
	}
}

func TestLookupMicroarrayRsIDRefusesOnlineOnlyTable(t *testing.T) {
	root, path := microarrayLookupTable(t)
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
	// The table contains a matching rsID: returning it would prove a data read
	// occurred despite the offline attribute.
	if got := LookupMicroarrayID("hg19", map[string]int64{"chr1": 1000}, "rs12345", []string{root}); got.Problem != "rsidSearchUnavailable" || got.Locus != "" {
		t.Fatalf("online-only table was read or reported as rsID absence: %+v", got)
	}
}

func TestLookupMicroarrayRsIDBusyTable(t *testing.T) {
	root, path := microarrayLookupTable(t)
	writer, err := os.OpenFile(path, os.O_WRONLY, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	if got := LookupMicroarrayID("hg19", map[string]int64{"chr1": 1000}, "rs12345", []string{root}); got.Problem != "rsidSearchUnavailable" || got.Locus != "" {
		t.Fatalf("busy table was read or reported as rsID absence: %+v", got)
	}
}
