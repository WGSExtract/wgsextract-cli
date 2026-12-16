//go:build !linux

package netcost

func detectOS() string {
	return Unknown
}
