//go:build !windows

package server

func (s *Server) repairStartupConfigReadOnly() {}

func configSaveError(err error) error { return err }
