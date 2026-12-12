package server

import (
	"fmt"
	"net"
	"net/netip"
	"os"
	"strings"
)

// RemoteAccessURL is a formatted URL presented to the user in Settings.
type RemoteAccessURL struct {
	URL  string `json:"url"`
	Kind string `json:"kind"` // "tailscale" | "lan" | "hostname"
}

// AddressTarget represents an unformatted host + kind pair before port formatting.
type AddressTarget struct {
	Host string
	Kind string
}

// DiscoveredRemoteAddresses holds the Host allow-list and display targets for the remote listener.
type DiscoveredRemoteAddresses struct {
	Hostnames []string
	Targets   []AddressTarget
}

// AddressDiscoveryInput is the pure input to BuildRemoteAddresses.
type AddressDiscoveryInput struct {
	IPs               []netip.Addr
	HostName          string
	TailscaleDNSNames []string
	TailscaleIPs      []string
	ExtraAllowedHosts []string
}

func isTailscaleIPv4(addr netip.Addr) bool {
	if !addr.Is4() {
		return false
	}
	b := addr.As4()
	return b[0] == 100 && b[1] >= 64 && b[1] <= 127
}

func isTailscaleIPv6(addr netip.Addr) bool {
	if !addr.Is6() {
		return false
	}
	return strings.HasPrefix(strings.ToLower(addr.String()), "fd7a:115c:a1e0:")
}

func normalizeRemoteHostname(raw string) string {
	cleaned := strings.ToLower(strings.TrimRight(strings.TrimSpace(raw), "."))
	if cleaned == "" || cleaned == "localhost" || strings.ContainsRune(cleaned, '*') || strings.ContainsAny(cleaned, " \t\r\n/\\") {
		return ""
	}
	return cleaned
}

func formatHostToken(address string) string {
	if strings.Contains(address, ":") && !strings.HasPrefix(address, "[") {
		return "[" + address + "]"
	}
	return address
}

// FormatServerURL formats an http://<host>:<port>/ URL with IPv6 bracketing.
func FormatServerURL(host string, port int) string {
	return fmt.Sprintf("http://%s:%d/", formatHostToken(host), port)
}

// FormatRemoteAccessURLs formats discovered targets with the active listening port.
func FormatRemoteAccessURLs(targets []AddressTarget, port int) []RemoteAccessURL {
	urls := make([]RemoteAccessURL, 0, len(targets))
	for _, t := range targets {
		urls = append(urls, RemoteAccessURL{
			URL:  FormatServerURL(t.Host, port),
			Kind: t.Kind,
		})
	}
	return urls
}

// BuildRemoteAddresses computes the remote listener's Host allow-list and prioritized
// display URLs, matching buildRemoteAddresses() in remote-addresses.ts.
func BuildRemoteAddresses(input AddressDiscoveryInput) DiscoveredRemoteAddresses {
	allowSet := make(map[string]struct{})
	var allowOrder []string
	targetSeen := make(map[string]struct{})

	var tailscaleNames []AddressTarget
	var tailscaleIPs []AddressTarget
	var lanIPs []AddressTarget
	var localNames []AddressTarget

	addAllowed := func(host string) {
		lower := strings.ToLower(strings.TrimSpace(host))
		if lower == "" {
			return
		}
		if _, exists := allowSet[lower]; !exists {
			allowSet[lower] = struct{}{}
			allowOrder = append(allowOrder, lower)
		}
	}
	addTarget := func(list *[]AddressTarget, host, kind string) {
		key := strings.ToLower(host)
		if _, exists := targetSeen[key]; exists {
			return
		}
		targetSeen[key] = struct{}{}
		*list = append(*list, AddressTarget{Host: host, Kind: kind})
	}

	for _, rawDNS := range input.TailscaleDNSNames {
		dns := normalizeRemoteHostname(rawDNS)
		if dns == "" {
			continue
		}
		addAllowed(dns)
		addTarget(&tailscaleNames, dns, "tailscale")
		if short, _, ok := strings.Cut(dns, "."); ok && short != "" && short != dns {
			addAllowed(short)
		}
	}

	for _, rawIP := range input.TailscaleIPs {
		ipStr := strings.TrimSpace(rawIP)
		if ipStr == "" {
			continue
		}
		addAllowed(formatHostToken(ipStr))
		if !strings.Contains(ipStr, ":") {
			addTarget(&tailscaleIPs, ipStr, "tailscale")
		}
	}

	for _, rawAddr := range input.IPs {
		addr := rawAddr.Unmap()
		if !addr.IsValid() || addr.IsLoopback() || addr.IsLinkLocalUnicast() || addr.IsLinkLocalMulticast() || addr.IsMulticast() || addr.IsUnspecified() {
			continue
		}
		ipStr := addr.WithZone("").String()
		if addr.Is4() {
			addAllowed(ipStr)
			if isTailscaleIPv4(addr) {
				addTarget(&tailscaleIPs, ipStr, "tailscale")
			} else {
				addTarget(&lanIPs, ipStr, "lan")
			}
		} else if addr.Is6() {
			addAllowed(formatHostToken(ipStr))
			if isTailscaleIPv6(addr) && len(tailscaleNames) == 0 && len(tailscaleIPs) == 0 {
				addTarget(&tailscaleIPs, ipStr, "tailscale")
			}
		}
	}

	if host := normalizeRemoteHostname(input.HostName); host != "" {
		addAllowed(host)
		if strings.HasSuffix(host, ".local") {
			if short := strings.TrimSuffix(host, ".local"); short != "" {
				addAllowed(short)
			}
			addTarget(&localNames, host, "hostname")
		} else {
			if short, _, _ := strings.Cut(host, "."); short != "" {
				addAllowed(short)
				addAllowed(short + ".local")
			}
			display := host
			if !strings.Contains(host, ".") {
				display = host + ".local"
			}
			addTarget(&localNames, display, "hostname")
		}
	}

	for _, extra := range input.ExtraAllowedHosts {
		trimmed := strings.ToLower(strings.TrimSpace(extra))
		if trimmed != "" && !strings.ContainsRune(trimmed, '*') && !strings.ContainsAny(trimmed, " \t\r\n/") {
			addAllowed(trimmed)
		}
	}

	targets := make([]AddressTarget, 0, len(tailscaleNames)+len(tailscaleIPs)+len(lanIPs)+len(localNames))
	targets = append(targets, tailscaleNames...)
	targets = append(targets, tailscaleIPs...)
	targets = append(targets, lanIPs...)
	targets = append(targets, localNames...)

	return DiscoveredRemoteAddresses{
		Hostnames: allowOrder,
		Targets:   targets,
	}
}

// DiscoverMachineRemoteAddresses inspects local OS network interfaces and hostname
// without spawning subprocesses or making external network calls.
func DiscoverMachineRemoteAddresses(extraAllowedHosts []string) (DiscoveredRemoteAddresses, error) {
	var ips []netip.Addr
	ifaces, err := net.Interfaces()
	if err == nil {
		for _, iface := range ifaces {
			if iface.Flags&net.FlagUp == 0 || iface.Flags&net.FlagLoopback != 0 {
				continue
			}
			addrs, aerr := iface.Addrs()
			if aerr != nil {
				continue
			}
			for _, a := range addrs {
				var ip net.IP
				switch v := a.(type) {
				case *net.IPNet:
					ip = v.IP
				case *net.IPAddr:
					ip = v.IP
				}
				if ip == nil {
					continue
				}
				if parsed, ok := netip.AddrFromSlice(ip); ok {
					ips = append(ips, parsed.Unmap())
				}
			}
		}
	}
	hostName, _ := os.Hostname()
	return BuildRemoteAddresses(AddressDiscoveryInput{
		IPs:               ips,
		HostName:          hostName,
		ExtraAllowedHosts: extraAllowedHosts,
	}), nil
}
