package library

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"testing"
	"time"
)

// BenchmarkLibraryScanScale overrides only test budgets, retaining all production
// confinement, identity and placeholder checks. Cold means a new Service, not an
// emptied operating-system filesystem cache; warm revalidates the same Service.
func BenchmarkLibraryScanScale(b *testing.B) {
	for _, count := range []int{1000, 2000, 5000, 10000} {
		for _, manyFolders := range []bool{false, true} {
			folders := 20
			if manyFolders {
				folders = count / 2
			}
			b.Run(fmt.Sprintf("files=%d/folders=%d", count, folders), func(b *testing.B) {
				root, err := filepath.EvalSymlinks(b.TempDir())
				if err != nil {
					b.Fatal(err)
				}
				for i := 0; i < folders; i++ {
					if err := os.Mkdir(filepath.Join(root, fmt.Sprintf("Person-%05d", i)), 0700); err != nil {
						b.Fatal(err)
					}
				}
				for i := 0; i < count; i++ {
					path := filepath.Join(root, fmt.Sprintf("Person-%05d", i%folders), fmt.Sprintf("reads-%05d.fastq", i))
					if err := os.WriteFile(path, []byte("@synthetic\nACGT\n+\nIIII\n"), 0600); err != nil {
						b.Fatal(err)
					}
				}
				for _, warm := range []bool{false, true} {
					label := "cold"
					if warm {
						label = "warm"
					}
					b.Run(label, func(b *testing.B) {
						b.StopTimer()
						var elapsed time.Duration
						var allocated uint64
						var responseBytes int
						var liveHeap uint64
						for i := 0; i < b.N; i++ {
							svc := NewService(Options{AllowedRoots: []string{root}, MaxFiles: count + 1, MaxEntries: count*4 + 100})
							options := SnapshotOptions{IncludeUnlisted: true}
							if warm {
								if _, err := svc.Snapshot(context.Background(), options); err != nil {
									b.Fatal(err)
								}
							}
							runtime.GC()
							var before, after runtime.MemStats
							runtime.ReadMemStats(&before)
							b.StartTimer()
							start := time.Now()
							lib, err := svc.Snapshot(context.Background(), options)
							elapsed += time.Since(start)
							b.StopTimer()
							runtime.ReadMemStats(&after)
							allocated += after.TotalAlloc - before.TotalAlloc
							if err != nil {
								b.Fatal(err)
							}
							found := len(lib.Unassigned)
							for _, person := range lib.People {
								found += len(person.Files)
							}
							if found != count || lib.Truncated {
								b.Fatalf("got %d files, truncated=%v", found, lib.Truncated)
							}
							runtime.GC()
							runtime.ReadMemStats(&after)
							liveHeap += after.HeapAlloc
							response, err := json.Marshal(lib)
							if err != nil {
								b.Fatal(err)
							}
							responseBytes = len(response)
							if err := svc.Close(); err != nil {
								b.Fatal(err)
							}
						}
						b.ReportMetric(float64(elapsed.Nanoseconds())/float64(b.N), "scan-ns/op")
						b.ReportMetric(float64(allocated)/float64(b.N), "scan-B/op")
						b.ReportMetric(float64(responseBytes), "response-B")
						b.ReportMetric(float64(liveHeap)/float64(b.N), "live-heap-B")
					})
				}
			})
		}
	}
}
