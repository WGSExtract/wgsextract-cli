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
//  1. NetworkManager metered state via nmcli when NM is running and reports an
//     explicit YES / GUESS_YES ("constrained") or NO / GUESS_NO ("unconstrained").
//  2. Fallback to active default-route physical uplinks via /proc/net/route
//     (and /proc/net/ipv6_route) + /sys/class/net/<iface>/.
func DetectLinux(ctx context.Context, env LinuxEnv) string {
	if env.RunCommand != nil {
		if cost, ok := detectViaNMCLI(ctx, env.RunCommand); ok {
			return cost
		}
	}
	return detectViaProcAndSysfs(env)
}

func detectViaNMCLI(ctx context.Context, run func(context.Context, string, ...string) (string, error)) (string, bool) {
	probeCtx, cancel := context.WithTimeout(ctx, 1500*time.Millisecond)
	defer cancel()
	out, err := run(probeCtx, "nmcli", "--terse", "--fields", "GENERAL.TYPE,GENERAL.STATE,GENERAL.METERED", "device", "show")
	if err != nil {
		return Unknown, false
	}
	return ParseNMCLIOutput(out)
}

// ParseNMCLIOutput parses `nmcli --terse --fields GENERAL.TYPE,GENERAL.STATE,GENERAL.METERED device show`.
// Returns (cost, true) only when NetworkManager reports a decisive metered state
// for active connected non-loopback devices; otherwise returns (Unknown, false)
// so callers can fall back to procfs/sysfs inspection.
func ParseNMCLIOutput(output string) (string, bool) {
	trimmed := strings.TrimSpace(output)
	if trimmed == "" {
		return Unknown, false
	}
	// Devices are separated by blank lines.
	normalized := strings.ReplaceAll(trimmed, "\r\n", "\n")
	blocks := splitBlankLineBlocks(normalized)
	knownUnconstrained := false
	hasUnknown := false
	for _, block := range blocks {
		fields := map[string]string{}
		for _, line := range strings.Split(block, "\n") {
			idx := strings.IndexByte(line, ':')
			if idx <= 0 {
				continue
			}
			fields[strings.TrimSpace(line[:idx])] = strings.TrimSpace(line[idx+1:])
		}
		devType := strings.ToLower(fields["GENERAL.TYPE"])
		state := fields["GENERAL.STATE"]
		if devType == "loopback" || !isNMStateConnected(state) {
			continue
		}
		metered := strings.ToLower(fields["GENERAL.METERED"])
		switch metered {
		case "yes", "yes (guessed)":
			return Constrained, true
		case "no", "no (guessed)":
			knownUnconstrained = true
		default:
			if !isVirtualNMType(devType) {
				hasUnknown = true
			}
		}
	}
	if knownUnconstrained && !hasUnknown {
		return Unconstrained, true
	}
	return Unknown, false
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
	case "tun", "tap", "wireguard", "bridge", "veth", "dummy", "vxlan", "macvlan":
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

func detectViaProcAndSysfs(env LinuxEnv) string {
	if env.ReadFile == nil {
		return Unknown
	}
	var allRoutes []routeEntry
	if v4, err := env.ReadFile("/proc/net/route"); err == nil {
		allRoutes = append(allRoutes, ParseProcNetRoute(v4)...)
	}
	if v6, err := env.ReadFile("/proc/net/ipv6_route"); err == nil {
		allRoutes = append(allRoutes, ParseProcNetIPv6Route(v6)...)
	}
	if len(allRoutes) == 0 {
		return Unknown
	}

	sort.SliceStable(allRoutes, func(i, j int) bool {
		return allRoutes[i].metric < allRoutes[j].metric
	})

	// 1. Check physical default-route interfaces first.
	var physicalDefaults []routeEntry
	hasTunnelDefault := false
	for _, rt := range allRoutes {
		if !rt.isDefault {
			continue
		}
		if isIgnoredVirtualInterface(rt.iface) {
			if rt.iface != "lo" {
				hasTunnelDefault = true
			}
			continue
		}
		physicalDefaults = append(physicalDefaults, rt)
	}

	if cost := evaluateCandidates(physicalDefaults, env); cost != Unknown {
		return cost
	}

	// 2. When a VPN/tunnel (e.g. Tailscale exit node or WireGuard full tunnel) owns
	//    the default route, inspect active physical interfaces carrying non-default routes.
	if hasTunnelDefault {
		var physicalUnderlying []routeEntry
		for _, rt := range allRoutes {
			if rt.isDefault || isIgnoredVirtualInterface(rt.iface) {
				continue
			}
			physicalUnderlying = append(physicalUnderlying, rt)
		}
		if cost := evaluateCandidates(physicalUnderlying, env); cost != Unknown {
			return cost
		}
	}

	return Unknown
}

func evaluateCandidates(candidates []routeEntry, env LinuxEnv) string {
	if len(candidates) == 0 {
		return Unknown
	}
	seen := map[string]bool{}
	var (
		haveLowest   bool
		lowestMetric uint64
		bestCost     = Unknown
	)
	for _, rt := range candidates {
		if seen[rt.iface] {
			continue
		}
		seen[rt.iface] = true
		cost := classifyLinuxInterface(rt.iface, env)
		if cost == Unknown {
			continue
		}
		if !haveLowest {
			haveLowest = true
			lowestMetric = rt.metric
			bestCost = cost
			continue
		}
		// Only break ties among interfaces sharing the lowest active metric:
		// prefer constrained (fail-safe) when tied at the same metric.
		if rt.metric > lowestMetric {
			break
		}
		if cost == Constrained {
			bestCost = Constrained
		}
	}
	return bestCost
}

func classifyLinuxInterface(iface string, env LinuxEnv) string {
	base := "/sys/class/net/" + iface
	oper := readTrimmed(env.ReadFile, base+"/operstate")
	carrier := readTrimmed(env.ReadFile, base+"/carrier")
	if !isInterfaceActive(oper, carrier) {
		return Unknown
	}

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

	// Wired Ethernet: ARPHRD_ETHER (type == 1) and not wireless/cellular/tether.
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
	for _, prefix := range []string{"wwan", "wwp", "rmnet", "ccmni", "rndis", "ppp"} {
		if strings.HasPrefix(lowerIface, prefix) {
			return true
		}
	}
	lowerDriver := strings.ToLower(driver)
	switch lowerDriver {
	case "ipheth", "rndis_host", "cdc_ncm", "cdc_mbim", "qmi_wwan", "cdc_wdm", "sierra_net", "huawei_cdc_ncm", "option", "qcserial":
		return true
	}
	if strings.HasPrefix(lowerIface, "usb") && (lowerDriver == "" || lowerDriver == "cdc_ether") {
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
