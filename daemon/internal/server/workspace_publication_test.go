package server

import (
	"context"
	"net/url"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobserver"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

func TestWorkspacePublication(t *testing.T) {
	for _, tc := range []struct {
		name                string
		force, preserveGate bool
	}{
		{"upstream", false, false}, {"managed", true, false},
		{"job manager", false, false}, {"forced job manager", true, false},
		{"conditional", false, false}, {"forced conditional", true, false},
		{"managed exit", true, false}, {"library", true, true},
		{"move", true, false}, {"rebind", true, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			mgr, _ := ownershipManager(t, nil)
			lib := library.NewService(library.Options{})
			t.Cleanup(func() { _ = lib.Close() })
			u := &url.URL{Scheme: "http", Host: "127.0.0.1:9001"}
			s, err := New(Config{APIToken: testDesktopToken, NativeJobManager: mgr, NativeLibrary: lib, UpstreamURL: u, UpstreamToken: "old"})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = s.Close() })
			owner := acquireTestWorkspace(t, s)
			before := owner.mustSnapshot()
			// Keep a pointer into the published generation, not a snapshot copy.
			oldID := &s.workspace.generation
			wantJobs, wantLib := mgr, lib
			wantToken, wantManaged := "old", false
			switch tc.name {
			case "upstream", "managed":
				wantToken, wantManaged = "new", tc.name == "managed"
				_, err = s.updateWorkspaceManaged(u, wantToken, wantManaged, tc.force)
			case "job manager", "forced job manager":
				wantJobs = nil
				s.UpdateNativeJobManager(nil, tc.force)
			case "conditional", "forced conditional":
				wantToken = "new"
				var ok bool
				_, ok, err = s.swapWorkspaceIfGeneration(before.generation, u, wantToken, tc.force)
				if !ok {
					t.Fatal("conditional swap rejected")
				}
			case "managed exit":
				wantToken = ""
				s.onManagedJobServerExit(&jobserver.Address{BaseURL: u, Token: "old"})
			case "library":
				wantLib = nil
				s.UpdateNativeLibrary(nil)
			case "move":
				wantJobs, wantLib, wantToken = nil, nil, ""
				s.detachWorkspaceForMove()
			case "rebind":
				wantJobs, _ = ownershipManager(t, nil)
				wantLib = nil
				err = s.rebindNativeServices(wantJobs, nil)
			}
			if err != nil {
				t.Fatal(err)
			}
			after := acquireTestWorkspace(t, s).mustSnapshot()
			if *oldID != before.generation {
				t.Errorf("publisher changed old generation in place: %d -> %d", before.generation, *oldID)
			}
			if after.generation != before.generation+1 || after.ctx == before.ctx || after.ctx.Err() != nil {
				t.Error("expected one fresh, live generation")
			}
			if (before.ctx.Err() == context.Canceled) != tc.force {
				t.Errorf("old context error = %v, forced = %t", before.ctx.Err(), tc.force)
			}
			if after.admissionGate == nil || (after.admissionGate == before.admissionGate) != tc.preserveGate {
				t.Error("wrong admission gate after publication")
			}
			if after.nativeJobs != wantJobs || after.nativeLibrary != wantLib || after.managed != wantManaged || after.upstreamToken != wantToken || (after.upstream == nil) != (wantToken == "") {
				t.Error("incorrect workspace bindings")
			}
			owner.Release()
			if owner.generation.ctx.Err() != context.Canceled || after.ctx.Err() != nil {
				t.Error("draining the old generation must cancel only its context")
			}
		})
	}
}
