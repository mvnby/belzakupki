package main

import (
	"bufio"
	"context"
	"io"
	"net"
	"net/netip"
	"strings"
	"testing"
	"time"
)

func TestDestination(t *testing.T) {
	for _, s := range []string{"127.0.0.1", "0.1.2.3", "10.0.0.1", "100.64.0.10", "172.16.0.1", "169.254.169.254", "192.168.1.1", "192.0.2.3", "224.0.0.1", "192.0.0.1", "198.18.0.1", "198.51.100.1", "203.0.113.1", "240.0.0.1", "::1", "fc00::1", "::ffff:10.0.0.1"} {
		if public(netip.MustParseAddr(s)) {
			t.Errorf("accepted %s", s)
		}
	}
	if !public(netip.MustParseAddr("1.1.1.1")) {
		t.Fatal("public address rejected")
	}
}
func TestReject(t *testing.T) {
	for _, addr := range []string{"example.org:443", "icetrade.by:80", "goszakupki.by:22", "goszakupki.by.evil:443", "user@goszakupki.by:443", "goszakupki.by.:443", "[icetrade.by]:443", "127.0.0.1:443", "goszakupki.by:443/path", "icetrade.by:443 HTTP/1.1\r\nAuthorization: x"} {
		request(t, "CONNECT "+addr+" HTTP/1.1\r\nHost: "+addr+"\r\n\r\n", "")
	}
	for _, h := range []string{"", "Host: example.org:443\r\n", "Host: goszakupki.by:443\r\nContent-Length: 1\r\n", "Host: goszakupki.by:443\r\nHost: goszakupki.by:443\r\n", "Host: goszakupki.by:443\r\nProxy-Authorization: Basic abc\r\n"} {
		request(t, "CONNECT goszakupki.by:443 HTTP/1.1\r\n"+h+"\r\n", "")
	}
	request(t, "GET / HTTP/1.1\r\nHost: goszakupki.by:443\r\n\r\n", "")
}
func TestTunnel(t *testing.T) {
	for _, s := range []string{"goszakupki.by", "icetrade.by"} {
		request(t, "CONNECT "+s+":443 HTTP/1.1\r\nHost: "+s+":443\r\nAccept: */*\r\n\r\n", s)
	}
}
func request(t *testing.T, req, want string) {
	t.Helper()
	client, server := net.Pipe()
	defer client.Close()
	client.SetDeadline(time.Now().Add(2 * time.Second))
	finish := make(chan string, 1)
	go func() {
		defer server.Close()
		got := ""
		serveConnect(context.Background(), server, func(ctx context.Context, h string) (net.Conn, error) {
			got = h
			u, v := net.Pipe()
			go func() { defer v.Close(); io.Copy(v, v) }()
			return u, nil
		})
		finish <- got
	}()
	if _, err := io.WriteString(client, req); err != nil {
		t.Fatal(err)
	}
	r := bufio.NewReader(client)
	status, err := r.ReadString('\n')
	if err != nil {
		t.Fatal(err)
	}
	if want != "" {
		if !strings.HasPrefix(status, "HTTP/1.1 200") {
			t.Fatal(status)
		}
		if s, err := r.ReadString('\n'); err != nil || s != "\r\n" {
			t.Fatal(s, err)
		}
		io.WriteString(client, "echo\n")
		if s, err := r.ReadString('\n'); s != "echo\n" || err != nil {
			t.Fatal(s, err)
		}
	} else if !strings.HasPrefix(status, "HTTP/1.1 403") {
		t.Fatal(status)
	}
	client.Close()
	select {
	case got := <-finish:
		if got != want {
			t.Fatalf("dialed %q, want %q", got, want)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("tunnel did not exit")
	}
}

func TestOnlyAssignedPeerCanUseWindowsHandler(t *testing.T) {
	l, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	c, err := net.Dial("tcp4", l.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	peer, err := l.Accept()
	if err != nil {
		t.Fatal(err)
	}
	defer peer.Close()
	c.SetDeadline(time.Now().Add(time.Second))
	io.WriteString(c, "CONNECT example.invalid:443 HTTP/1.1\r\nHost: example.invalid:443\r\n\r\n")
	settings{peer: netip.MustParseAddr("100.64.0.11")}.handle(context.Background(), peer)
	peer.Close()
	if n, e := c.Read(make([]byte, 128)); n != 0 || e == nil {
		t.Fatal("untrusted peer reached HTTP handler")
	}
}

func TestRelayInputs(t *testing.T) {
	worker := netip.MustParseAddr("172.18.0.4")
	api := netip.MustParseAddr("172.18.0.5")
	other := netip.MustParseAddr("172.18.0.7")
	const gos = "CONNECT goszakupki.by:443 HTTP/1.1\r\nHost: goszakupki.by:443\r\n\r\n"
	for _, test := range []struct {
		name      string
		remote    netip.Addr
		request   string
		want      string
		ambiguous bool
	}{
		{"api", api, gos, "allow", false},
		{"worker", worker, "CONNECT icetrade.by:443 HTTP/1.1\r\n", "allow", false},
		{"api-other-site", api, "CONNECT icetrade.by:443 HTTP/1.1\r\n", "deny", false},
		{"api-suffix", api, "CONNECT goszakupki.by.evil:443 HTTP/1.1\r\n", "deny", false},
		{"other-container", other, gos, "close", false},
		{"ambiguous", api, gos, "close", true},
		{"same-address", worker, gos, "close", false},
	} {
		t.Run(test.name, func(t *testing.T) {
			resolve := func(_ context.Context, network, host string) ([]netip.Addr, error) {
				if network != "ip4" {
					t.Fatal(network)
				}
				switch host {
				case "belzakupki-worker-1.":
					return []netip.Addr{worker}, nil
				case "belzakupki-api-1.":
					if test.name == "same-address" {
						return []netip.Addr{worker}, nil
					}
					if test.ambiguous {
						return []netip.Addr{api, other}, nil
					}
					return []netip.Addr{api}, nil
				}
				t.Fatal(host)
				return nil, nil
			}
			client, server := net.Pipe()
			defer client.Close()
			defer server.Close()
			client.SetDeadline(time.Now().Add(2 * time.Second))
			server.SetDeadline(time.Now().Add(2 * time.Second))
			result := make(chan string, 1)
			go func() {
				if test.want != "close" {
					io.WriteString(client, test.request)
				}
				if test.want == "deny" {
					response, _ := bufio.NewReader(client).ReadString('\n')
					result <- response
					return
				}
				result <- ""
			}()
			input := relayInput(context.Background(), server, test.remote, resolve)
			if test.want == "allow" {
				if input == nil {
					t.Fatal("missing tunnel")
				}
				got := make([]byte, len(test.request))
				if _, err := io.ReadFull(input, got); err != nil || string(got) != test.request {
					t.Fatalf("request changed %q %v", got, err)
				}
			} else if input != nil {
				t.Fatal("unexpected access")
			}
			if response := <-result; test.want == "deny" && !strings.HasPrefix(response, "HTTP/1.1 403") {
				t.Fatal(response)
			}
		})
	}
}
