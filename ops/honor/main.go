// The Windows service accepts only HTTPS tunnels to two public procurement sites.
// The Linux process forwards the approved Docker clients' byte streams through local tailscaled.
package main

import (
	"bufio"
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/netip"
	"os"
	"strings"
	"time"
)

const maxSession = 10 * time.Minute

var overlay = netip.MustParsePrefix("100.64.0.0/10")

type settings struct {
	honor, peer netip.Addr
	relay       bool
	listening   chan struct{}
}

func main() {
	honor := flag.String("honor", "", "HONOR Tailscale IPv4")
	peer := flag.String("peer", "", "allowed Tailscale IPv4 of the BY node")
	flag.Parse()
	h, _ := netip.ParseAddr(*honor)
	p, _ := netip.ParseAddr(*peer)
	if !overlay.Contains(h) || !overlay.Contains(p) || p == h {
		os.Exit(2)
	}
	if err := run(settings{honor: h, peer: p}); err != nil {
		log.Fatal(err)
	}
}

func (cfg settings) serve(ctx context.Context) error {
	host := cfg.honor.String()
	if cfg.relay {
		host = "0.0.0.0"
	} // isolated Docker namespace, no published ports
	var listener net.Listener
	var err error
	for n := 0; n < 30; n++ {
		listener, err = net.Listen("tcp4", net.JoinHostPort(host, "3128"))
		if err == nil {
			break
		}
		if cfg.relay {
			return err
		}
		select {
		case <-ctx.Done():
			return nil
		case <-time.After(3 * time.Second):
		}
	}
	if err != nil {
		return err
	}
	if cfg.listening != nil {
		close(cfg.listening)
	}
	defer listener.Close()
	stop := context.AfterFunc(ctx, func() { listener.Close() })
	defer stop()
	slots := make(chan struct{}, 8)
	log.Print("ready")
	for {
		c, e := listener.Accept()
		if e != nil {
			if ctx.Err() != nil {
				return nil
			}
			return e
		}
		select {
		case slots <- struct{}{}:
			go func() { defer func() { <-slots }(); defer c.Close(); cfg.handle(ctx, c) }()
		default:
			c.Close()
		}
	}
}

func (cfg settings) handle(parent context.Context, c net.Conn) {
	ctx, cancel := context.WithTimeout(parent, 8*time.Second)
	defer cancel()
	remote := c.RemoteAddr().(*net.TCPAddr).AddrPort().Addr()
	c.SetDeadline(time.Now().Add(10 * time.Second))
	if cfg.relay {
		input := relayInput(ctx, c, remote, net.DefaultResolver.LookupNetIP)
		if input == nil {
			return
		}
		upstream, err := viaTailscale(ctx, cfg.honor)
		if err != nil {
			log.Print("overlay unavailable")
			return
		}
		defer upstream.Close()
		bridge(c, upstream, input)
		return
	}
	if remote != cfg.peer {
		return
	}
	serveConnect(ctx, c, dialPublic)
}

// Resolve every connection. Block unknown or ambiguous identities before
// contacting the Windows proxy. Only the worker may also request IceTrade.
func relayInput(ctx context.Context, c net.Conn, remote netip.Addr,
	resolve func(context.Context, string, string) ([]netip.Addr, error)) io.Reader {
	matches := func(name string) bool {
		ips, err := resolve(ctx, "ip4", name)
		return err == nil && len(ips) == 1 && ips[0].Unmap() == remote
	}
	worker := matches("belzakupki-worker-1.")
	api := matches("belzakupki-api-1.")
	if worker == api {
		return nil
	}
	if worker {
		return c
	}
	// Preserve the CONNECT request byte-for-byte, including buffered headers.
	// HONOR still validates the entire request and resolves the public host.
	reader := bufio.NewReaderSize(c, 8192)
	const request = "CONNECT goszakupki.by:443 HTTP/1.1\r\n"
	line, err := reader.ReadSlice('\n')
	if err != nil || string(line) != request {
		io.WriteString(c, "HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
		return nil
	}
	return io.MultiReader(strings.NewReader(request), reader)
}

func viaTailscale(ctx context.Context, ip netip.Addr) (net.Conn, error) {
	c, err := (&net.Dialer{}).DialContext(ctx, "tcp4", "127.0.0.1:1055")
	if err != nil {
		return nil, err
	}
	c.SetDeadline(time.Now().Add(8 * time.Second))
	target := net.JoinHostPort(ip.String(), "3128")
	_, err = fmt.Fprintf(c, "CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n", target, target)
	if err == nil {
		resp, e := http.ReadResponse(bufio.NewReader(c), &http.Request{Method: "CONNECT"})
		if e == nil && resp.StatusCode == 200 {
			return c, nil
		}
	}
	c.Close()
	return nil, errors.New("tailscaled connection failed")
}

func allowed(host string) bool { return host == "goszakupki.by" || host == "icetrade.by" }

func serveConnect(ctx context.Context, c net.Conn, dial func(context.Context, string) (net.Conn, error)) {
	// No request bodies, absolute URIs, proxy credentials, or URL logging.
	r := bufio.NewReaderSize(c, 8192)
	line, err := r.ReadSlice('\n')
	if err != nil {
		return
	}
	fields := strings.Split(strings.TrimSuffix(string(line), "\r\n"), " ")
	deny := func() { io.WriteString(c, "HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n") }
	if len(fields) != 3 || fields[0] != "CONNECT" || fields[2] != "HTTP/1.1" {
		deny()
		return
	}
	host, port, err := net.SplitHostPort(fields[1])
	if err != nil || !allowed(host) || port != "443" || fields[1] != host+":443" {
		deny()
		return
	}
	seen := false
	for total := len(line); ; {
		h, err := r.ReadSlice('\n')
		total += len(h)
		if err != nil || total > 8192 {
			deny()
			return
		}
		if string(h) == "\r\n" {
			break
		}
		key, val, ok := strings.Cut(string(h), ":")
		if !ok {
			deny()
			return
		}
		switch strings.ToLower(key) {
		case "host":
			if seen || strings.TrimSpace(val) != fields[1] {
				deny()
				return
			}
			seen = true
		case "user-agent", "accept", "accept-encoding", "connection", "proxy-connection":
		default:
			deny()
			return
		}
	}
	if !seen {
		deny()
		return
	}
	upstream, err := dial(ctx, host)
	if err != nil {
		log.Printf("%s upstream unavailable", host)
		io.WriteString(c, "HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
		return
	}
	defer upstream.Close()
	if _, err = io.WriteString(c, "HTTP/1.1 200 Connection Established\r\n\r\n"); err != nil {
		return
	}
	log.Printf("CONNECT %s", host)
	bridge(c, upstream, r)
}

var reserved = []netip.Prefix{
	netip.MustParsePrefix("0.0.0.0/8"), overlay, netip.MustParsePrefix("192.0.0.0/24"),
	netip.MustParsePrefix("192.0.2.0/24"), netip.MustParsePrefix("192.88.99.0/24"),
	netip.MustParsePrefix("198.18.0.0/15"), netip.MustParsePrefix("198.51.100.0/24"),
	netip.MustParsePrefix("203.0.113.0/24"), netip.MustParsePrefix("240.0.0.0/4"),
}

func public(ip netip.Addr) bool {
	if !ip.Is4() || !ip.IsGlobalUnicast() || ip.IsPrivate() {
		return false
	}
	for _, prefix := range reserved {
		if prefix.Contains(ip) {
			return false
		}
	}
	return true
}

func dialPublic(ctx context.Context, host string) (net.Conn, error) {
	if !allowed(host) {
		return nil, errors.New("invalid host")
	}
	ips, err := net.DefaultResolver.LookupNetIP(ctx, "ip4", host)
	if err != nil {
		return nil, err
	}
	for _, ip := range ips {
		if !public(ip.Unmap()) {
			return nil, errors.New("nonpublic DNS answer")
		}
	}
	for _, ip := range ips {
		conn, err := (&net.Dialer{Timeout: 4 * time.Second}).DialContext(ctx, "tcp4", net.JoinHostPort(ip.Unmap().String(), "443"))
		if err == nil {
			return conn, nil
		}
	}
	return nil, errors.New("no public endpoint")
}

func bridge(client, up net.Conn, input io.Reader) {
	deadline := time.Now().Add(maxSession)
	client.SetDeadline(deadline)
	up.SetDeadline(deadline)
	done := make(chan struct{})
	go func() { io.Copy(up, input); up.Close(); close(done) }()
	io.Copy(client, up)
	client.Close()
	up.Close()
	<-done
}
