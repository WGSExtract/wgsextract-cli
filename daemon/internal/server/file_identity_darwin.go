//go:build darwin

package server

import "syscall"

func statMtimeNs(st *syscall.Stat_t) int64 {
	return st.Mtimespec.Nano()
}

func statCtimeNs(st *syscall.Stat_t) int64 {
	return st.Ctimespec.Nano()
}
