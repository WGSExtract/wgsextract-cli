package netcost

import (
	"context"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"
)

// LinuxEnv abstracts OS reads and commands so Linux network cost detection
// can be thoroughly unit-tested on any platform without touching real sysfs/procfs.
type LinuxEnv struct {
	RunCommand func(ctx context.Context, name string, args ...string) (string, error)
	ReadFile   func(path string) ([]byte, error)
	Stat       func(path string) (os.FileInfo, error)
	Readlink   func(path string) (string, error)
}

// DetectLinux determines network cost on Linux:
//  1. Identifies the lowest-metric active physical default-route uplink(s)
//     independently for IPv4 (/proc/net/route) and IPv6 (/proc/net/ipv6_route),
//     requiring physical sysfs backing (/sys/class/net/<iface>/device) and
//     excluding bridges, loopback, and virtual/tunnel interfaces.
//  2. Matches NetworkManager metered state (via nmcli) strictly against those
//     active physical uplink interface(s) when NM reports an explicit verdict
//     (YES/GUESS_YES -> "constrained", NO/GUESS_NO -> "unconstrained").
//  3. Falls back to sysfs interface classification for any active physical
//     uplink without a decisive NM metered state, then conservatively combines
//     IPv4 and IPv6 verdicts (if either active family is "constrained", returns
//     "constrained").
func DetectLinux(ctx context.Context, env LinuxEnv) string {
	if env.ReadFile == nil {
		return Unknown
	}
	var v4Routes, v6Routes []routeEntry
	if v4, err := env.ReadFile("/proc/net/route"); err == nil {
		v4Routes = ParseProcNetRoute(v4)
	}
	if v6, err := env.ReadFile("/proc/net/ipv6_route"); err == nil {
		v6Routes = ParseProcNetIPv6Route(v6)
	}

	v4Uplinks := selectFamilyActiveUplinks(v4Routes, env)
	v6Uplinks := selectFamilyActiveUplinks(v6Routes, env)
	if len(v4Uplinks) == 0 && len(v6Uplinks) == 0 {
		return Unknown
	}

	var nmByDevice map[string]string
	if env.RunCommand != nil {
		nmByDevice = probeNMCLIMeteredByDevice(ctx, env.RunCommand)
	}

	v4Active, v4Cost := evaluateFamilyUplinks(v4Uplinks, nmByDevice, env)
	v6Active, v6Cost := evaluateFamilyUplinks(v6Uplinks, nmByDevice, env)
	if !v4Active && !v6Active {
		return Unknown
	}

	// Conservatively combine IPv4 and IPv6 verdicts:
	// - If either active family routes via a constrained uplink -> constrained.
	// - Never let an unconstrained family mask an active family of unknown cost.
	if (v4Active && v4Cost == Constrained) || (v6Active && v6Cost == Constrained) {
		return Constrained
	}
	if (v4Active && v4Cost != Unconstrained) || (v6Active && v6Cost != Unconstrained) {
		return Unknown
	}
	return Unconstrained
}

func probeNMCLIMeteredByDevice(ctx context.Context, run func(context.Context, string, ...string) (string, error)) map[string]string {
	probeCtx, cancel := context.WithTimeout(ctx, 1500*time.Millisecond)
	defer cancel()
	out, err := run(probeCtx, "nmcli", "--terse", "--fields", "GENERAL.DEVICE,GENERAL.TYPE,GENERAL.STATE,GENERAL.METERED", "device", "show")
	if err != nil {
		return nil
	}
	return ParseNMCLIDeviceCosts(out)
}

// ParseNMCLIDeviceCosts parses `nmcli --terse --fields GENERAL.DEVICE,GENERAL.TYPE,GENERAL.STATE,GENERAL.METERED device show`
// into a map of connected device interface name -> decisive cost ("constrained" or "unconstrained").
// Devices that are disconnected, loopback, virtual, or report unknown metering are omitted.
func ParseNMCLIDeviceCosts(output string) map[string]string {
	trimmed := strings.TrimSpace(output)
	if trimmed == "" {
		return nil
	}
	normalized := strings.ReplaceAll(trimmed, "\r\n", "\n")
	blocks := splitBlankLineBlocks(normalized)
	costs := make(map[string]string, len(blocks))
	for _, block := range blocks {
		fields := map[string]string{}
		for _, line := range strings.Split(block, "\n") {
			idx := strings.IndexByte(line, ':')
			if idx <= 0 {
				continue
			}
			fields[strings.TrimSpace(line[:idx])] = strings.TrimSpace(line[idx+1:])
		}
		devName := fields["GENERAL.DEVICE"]
		devType := strings.ToLower(fields["GENERAL.TYPE"])
		state := fields["GENERAL.STATE"]
		if devName == "" || devType == "loopback" || isVirtualNMType(devType) || !isNMStateConnected(state) {
			continue
		}
		switch strings.ToLower(fields["GENERAL.METERED"]) {
		case "yes", "yes (guessed)":
			costs[devName] = Constrained
		case "no", "no (guessed)":
			costs[devName] = Unconstrained
		}
	}
	return costs
}

func splitBlankLineBlocks(s string) []string {
	var blocks []string
	var cur []string
	for _, line := range strings.Split(s, "\n") {
		if strings.TrimSpace(line) == "" {
			if len(cur) > 0 {
				blocks = append(blocks, strings.Join(cur, "\n"))
				cur = nil
			}
			continue
		}
		cur = append(cur, line)
	}
	if len(cur) > 0 {
		blocks = append(blocks, strings.Join(cur, "\n"))
	}
	return blocks
}

func isNMStateConnected(state string) bool {
	if !strings.HasPrefix(state, "100") {
		return false
	}
	if len(state) == 3 {
		return true
	}
	next := state[3]
	return next < '0' || next > '9'
}

func isVirtualNMType(devType string) bool {
	switch devType {
	case "tun", "tap", "wireguard", "bridge", "veth", "dummy", "vxlan", "macvlan", "vlan", "bond":
		return true
	default:
		return false
	}
}

type routeEntry struct {
	iface     string
	metric    uint64
	isDefault bool
}

// ParseProcNetRoute parses /proc/net/route and returns UP routes sorted by metric ascending.
func ParseProcNetRoute(data []byte) []routeEntry {
	var routes []routeEntry
	lines := strings.Split(string(data), "\n")
	for i, line := range lines {
		if i == 0 {
			continue // header
		}
		fields := strings.Fields(line)
		if len(fields) < 8 {
			continue
		}
		iface := fields[0]
		dest := fields[1]
		flagsHex := fields[3]
		metricStr := fields[6]
		mask := fields[7]

		flags, err := strconv.ParseUint(flagsHex, 16, 64)
		if err != nil || (flags&0x1) == 0 { // RTF_UP
			continue
		}
		metric, err := strconv.ParseUint(metricStr, 10, 64)
		if err != nil {
			metric = 0
		}
		isDef := dest == "00000000" && mask == "00000000"
		routes = append(routes, routeEntry{iface: iface, metric: metric, isDefault: isDef})
	}
	sort.SliceStable(routes, func(i, j int) bool {
		return routes[i].metric < routes[j].metric
	})
	return routes
}

// ParseProcNetIPv6Route parses /proc/net/ipv6_route and returns UP routes sorted by metric ascending.
func ParseProcNetIPv6Route(data []byte) []routeEntry {
	var routes []routeEntry
	for _, line := range strings.Split(string(data), "\n") {
		fields := strings.Fields(line)
		if len(fields) < 10 {
			continue
		}
		dest := fields[0]
		destPlen := fields[1]
		metricHex := fields[5]
		flagsHex := fields[8]
		iface := fields[9]

		flags, err := strconv.ParseUint(flagsHex, 16, 64)
		if err != nil || (flags&0x1) == 0 { // RTF_UP
			continue
		}
		metric, err := strconv.ParseUint(metricHex, 16, 64)
		if err != nil {
			metric = 0
		}
		isDef := dest == "00000000000000000000000000000000" && destPlen == "00"
		routes = append(routes, routeEntry{iface: iface, metric: metric, isDefault: isDef})
	}
	sort.SliceStable(routes, func(i, j int) bool {
		return routes[i].metric < routes[j].metric
	})
	return routes
}

func isIgnoredVirtualInterface(iface string) bool {
	if iface == "" || iface == "lo" {
		return true
	}
	lower := strings.ToLower(iface)
	for _, prefix := range []string{
		"tailscale",
		"wg",
		"tun",
		"tap",
		"docker",
		"br-",
		"veth",
		"virbr",
		"cni",
		"flannel",
		"podman",
		"dummy",
		"utun",
		"sit",
		"gre",
		"ip6tnl",
	} {
		if strings.HasPrefix(lower, prefix) {
			return true
		}
	}
	return false
}

func isTunnelDefaultInterface(iface string) bool {
	if iface == "" || iface == "lo" {
		return false
	}
	lower := strings.ToLower(iface)
	for _, prefix := range []string{"tailscale", "wg", "tun", "tap", "utun"} {
		if strings.HasPrefix(lower, prefix) {
			return true
		}
	}
	return false
}

// selectFamilyActiveUplinks returns the active interface(s) tied for the lowest
// metric within a single address family (IPv4 or IPv6).
// Metrics among active non-tunnel default routes are compared BEFORE filtering
// out software bridges (such as br0) so a winning bridge never silently falls
// back to a higher-metric backup NIC. Pure VPN/tunnel overlays (tailscale*,
// wg*, tun*, tap*, utun*) are skipped only to inspect the underlying physical
// uplink when no non-tunnel default route exists.
func selectFamilyActiveUplinks(routes []routeEntry, env LinuxEnv) []string {
	if len(routes) == 0 {
		return nil
	}
	var nonTunnelDefaults []routeEntry
	hasTunnelDefault := false
	for _, rt := range routes {
		if !rt.isDefault || rt.iface == "" || rt.iface == "lo" {
			continue
		}
		if isTunnelDefaultInterface(rt.iface) {
			hasTunnelDefault = true
			continue
		}
		if !isSysfsInterfaceActive(rt.iface, env) {
			continue
		}
		nonTunnelDefaults = append(nonTunnelDefaults, rt)
	}
	if chosen := lowestMetricIfaces(nonTunnelDefaults); len(chosen) > 0 {
		return chosen
	}

	// When a VPN/tunnel (e.g. Tailscale exit node or WireGuard full tunnel) owns
	// the default route, inspect active physical interfaces carrying non-default routes.
	if hasTunnelDefault {
		var underlying []routeEntry
		for _, rt := range routes {
			if rt.isDefault {
				continue
			}
			if isActivePhysicalInterface(rt.iface, env) {
				underlying = append(underlying, rt)
			}
		}
		return lowestMetricIfaces(underlying)
	}

	return nil
}

func isSysfsInterfaceActive(iface string, env LinuxEnv) bool {
	base := "/sys/class/net/" + iface
	oper := readTrimmed(env.ReadFile, base+"/operstate")
	carrier := readTrimmed(env.ReadFile, base+"/carrier")
	return isInterfaceActive(oper, carrier)
}

func lowestMetricIfaces(entries []routeEntry) []string {
	if len(entries) == 0 {
		return nil
	}
	// entries is already sorted by metric ascending.
	lowest := entries[0].metric
	seen := map[string]bool{}
	var out []string
	for _, rt := range entries {
		if rt.metric > lowest {
			break
		}
		if seen[rt.iface] {
			continue
		}
		seen[rt.iface] = true
		out = append(out, rt.iface)
	}
	return out
}

func evaluateFamilyUplinks(ifaces []string, nmByDevice map[string]string, env LinuxEnv) (bool, string) {
	if len(ifaces) == 0 {
		return false, Unknown
	}
	hasUnknown := false
	for _, iface := range ifaces {
		var cost string
		if isActivePhysicalInterface(iface, env) {
			if nmByDevice != nil {
				cost = nmByDevice[iface]
			}
			if cost == "" {
				cost = classifyLinuxInterface(iface, env)
			}
		} else {
			cost = Unknown
		}
		if cost == Constrained {
			return true, Constrained
		}
		if cost != Unconstrained {
			hasUnknown = true
		}
	}
	if hasUnknown {
		return true, Unknown
	}
	return true, Unconstrained
}

// isActivePhysicalInterface reports whether iface is an active, physical (non-bridge,
// non-virtual) network interface backed by /sys/class/net/<iface>/device.
func isActivePhysicalInterface(iface string, env LinuxEnv) bool {
	if isIgnoredVirtualInterface(iface) {
		return false
	}
	base := "/sys/class/net/" + iface
	oper := readTrimmed(env.ReadFile, base+"/operstate")
	carrier := readTrimmed(env.ReadFile, base+"/carrier")
	if !isInterfaceActive(oper, carrier) {
		return false
	}
	if isVirtualSysfsDevice(base, env) {
		return false
	}
	return hasPhysicalDeviceBacking(base, env)
}

func isVirtualSysfsDevice(sysfsBase string, env LinuxEnv) bool {
	// Reject software Linux bridges (e.g. br0, lan0) even when they don't start with "br-".
	if env.Stat != nil {
		if _, err := env.Stat(sysfsBase + "/bridge"); err == nil {
			return true
		}
	}
	uevent := readTrimmed(env.ReadFile, sysfsBase+"/uevent")
	switch strings.ToLower(parseUeventValue(uevent, "DEVTYPE")) {
	case "bridge", "vlan", "bond", "veth", "dummy", "wireguard", "tun", "tap":
		return true
	}
	return false
}

func hasPhysicalDeviceBacking(sysfsBase string, env LinuxEnv) bool {
	if env.Stat != nil {
		if _, err := env.Stat(sysfsBase + "/device"); err == nil {
			return true
		}
	}
	if env.Readlink != nil {
		if target, err := env.Readlink(sysfsBase + "/device"); err == nil && strings.TrimSpace(target) != "" {
			return true
		}
		if target, err := env.Readlink(sysfsBase + "/device/driver"); err == nil && strings.TrimSpace(target) != "" {
			return true
		}
	}
	return false
}

func classifyLinuxInterface(iface string, env LinuxEnv) string {
	if !isActivePhysicalInterface(iface, env) {
		return Unknown
	}
	base := "/sys/class/net/" + iface
	uevent := readTrimmed(env.ReadFile, base+"/uevent")
	devType := parseUeventValue(uevent, "DEVTYPE")
	driver := readDriverName(env.Readlink, base+"/device/driver")

	// Cellular / USB tethering uplinks are constrained.
	if isCellularOrTether(iface, devType, driver) {
		return Constrained
	}

	// Wi-Fi without an explicit NM metered signal: unconstrained.
	if isWirelessInterface(base, devType, env.Stat) {
		return Unconstrained
	}

	// Wired Ethernet: ARPHRD_ETHER (type == 1) and physically backed, not wireless/cellular/tether.
	ifType := readTrimmed(env.ReadFile, base+"/type")
	if ifType == "1" {
		return Unconstrained
	}

	return Unknown
}

func isInterfaceActive(operstate, carrier string) bool {
	op := strings.ToLower(strings.TrimSpace(operstate))
	car := strings.TrimSpace(carrier)
	if op == "down" || op == "notpresent" || op == "lowerlayerdown" || car == "0" {
		return false
	}
	return op == "up" || car == "1"
}

func isCellularOrTether(iface, devType, driver string) bool {
	if strings.EqualFold(devType, "wwan") {
		return true
	}
	lowerIface := strings.ToLower(iface)
	// Treat any usb* interface conservatively as constrained regardless of driver name.
	for _, prefix := range []string{"wwan", "wwp", "rmnet", "ccmni", "rndis", "ppp", "usb"} {
		if strings.HasPrefix(lowerIface, prefix) {
			return true
		}
	}
	lowerDriver := strings.ToLower(driver)
	switch lowerDriver {
	case "ipheth", "rndis_host", "cdc_ncm", "cdc_mbim", "qmi_wwan", "cdc_wdm", "sierra_net", "huawei_cdc_ncm", "option", "qcserial":
		return true
	}
	return false
}

func isWirelessInterface(sysfsBase, devType string, statFn func(string) (os.FileInfo, error)) bool {
	if strings.EqualFold(devType, "wlan") {
		return true
	}
	if statFn != nil {
		if info, err := statFn(sysfsBase + "/wireless"); err == nil && info != nil && info.IsDir() {
			return true
		}
	}
	return false
}

func readTrimmed(readFile func(string) ([]byte, error), path string) string {
	if readFile == nil {
		return ""
	}
	raw, err := readFile(path)
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(raw))
}

func parseUeventValue(uevent, key string) string {
	prefix := key + "="
	for _, line := range strings.Split(uevent, "\n") {
		line = strings.TrimSpace(line)
		if strings.HasPrefix(line, prefix) {
			return strings.TrimSpace(strings.TrimPrefix(line, prefix))
		}
	}
	return ""
}

func readDriverName(readlink func(string) (string, error), path string) string {
	if readlink == nil {
		return ""
	}
	target, err := readlink(path)
	if err != nil || strings.TrimSpace(target) == "" {
		return ""
	}
	return filepath.Base(strings.TrimSpace(target))
}
