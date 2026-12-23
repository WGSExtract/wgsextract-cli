package server

import "github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"

// A supplied manager keeps its external owner. Only managers created when the
// server reopens a moved workspace belong to the server's shutdown lifecycle.
func (s *Server) takeOwnedNativeJobsForClose() []*jobs.Manager {
	s.workspaceMu.Lock()
	defer s.workspaceMu.Unlock()
	s.nativeJobsClosing = true
	managers := make([]*jobs.Manager, 0, len(s.ownedNativeJobs))
	for manager := range s.ownedNativeJobs {
		managers = append(managers, manager)
	}
	s.ownedNativeJobs = nil
	return managers
}

func (s *Server) releaseOwnedNativeJobManager(manager *jobs.Manager) {
	s.workspaceMu.Lock()
	delete(s.ownedNativeJobs, manager)
	s.workspaceMu.Unlock()
}
