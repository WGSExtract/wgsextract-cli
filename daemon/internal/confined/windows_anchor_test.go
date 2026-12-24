package confined

import (
	"errors"
	"slices"
	"testing"
)

func TestOpenWindowsDriveAnchor(t *testing.T) {
	const drive, device = `\??\C:\`, `\Device\HarddiskVolume2\`
	// Raw NTSTATUS values, written out so a wrong constant or comparison fails.
	const reparseEncountered, accessDenied uint32 = 0xC000050B, 0xC0000022
	denied := errors.New("access denied")

	tests := []struct {
		name      string
		refused   []string // Opens stopped with STATUS_REPARSE_POINT_ENCOUNTERED.
		denied    bool
		target    string
		queryErr  error
		wantOpens []string
		wantErr   error
	}{
		{"drive letter opens directly", nil, false, "", nil, []string{drive}, nil},
		{"Server 2019 refuses the drive letter", []string{drive}, false, `\Device\HarddiskVolume2`, nil, []string{drive, device}, nil},
		{"device root is refused too", []string{drive, device}, false, `\Device\HarddiskVolume2`, nil, []string{drive, device}, ErrSymlink},
		{"other errors are not retried", nil, true, `\Device\HarddiskVolume2`, nil, []string{drive}, denied},
		{"device lookup fails", []string{drive}, false, "", denied, []string{drive}, ErrSymlink},
		{"SUBST drive", []string{drive}, false, `\??\D:\folder`, nil, []string{drive}, ErrSymlink},
		{"network drive", []string{drive}, false, `\Device\LanmanRedirector\;C:0\server\share`, nil, []string{drive}, ErrSymlink},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			var opens []string
			got, err := openWindowsDriveAnchor(`C:\`,
				func(ntPath string) (string, uint32, error) {
					opens = append(opens, ntPath)
					switch {
					case tc.denied:
						return "", accessDenied, denied
					case slices.Contains(tc.refused, ntPath):
						return "", reparseEncountered, ErrSymlink
					}
					return ntPath, 0, nil
				},
				func(name string) (string, error) {
					if name != "C:" {
						t.Errorf("queried device %q, want C:", name)
					}
					return tc.target, tc.queryErr
				},
			)
			if !errors.Is(err, tc.wantErr) {
				t.Errorf("error = %v, want %v", err, tc.wantErr)
			}
			if !slices.Equal(opens, tc.wantOpens) {
				t.Errorf("opens = %q, want %q", opens, tc.wantOpens)
			}
			if err == nil && got != tc.wantOpens[len(tc.wantOpens)-1] {
				t.Errorf("handle came from %q", got)
			}
		})
	}
}
