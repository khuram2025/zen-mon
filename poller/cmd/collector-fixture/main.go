// Local-only SNMP responder for the isolated collector capacity exercise.
// Every address belongs to the loopback network. It does not enumerate hosts.
package main

import (
	"fmt"
	g "github.com/gosnmp/gosnmp"
	"net"
	"os"
	"strings"
	"sync/atomic"
	"time"
)

var total atomic.Uint64

func main() {
	raw, err := os.ReadFile("snmp.fixture")
	if err != nil {
		panic(err)
	}
	for i := 1; i <= 1000; i++ {
		addr := net.UDPAddr{IP: net.IPv4(127, 0, byte(i/256), byte(i%256)), Port: 1161}
		conn, err := net.ListenUDP("udp4", &addr)
		if err != nil {
			panic(err)
		}
		go serve(conn, string(raw))
	}
	for range time.Tick(10 * time.Second) {
		fmt.Println("requests", total.Load())
	}
}
func serve(c *net.UDPConn, community string) {
	b := make([]byte, 65535)
	s := &g.GoSNMP{Version: g.Version2c, Community: community}
	for {
		n, peer, err := c.ReadFromUDP(b)
		if err != nil {
			return
		}
		p, err := s.SnmpDecodePacket(b[:n])
		if err != nil || p.Community != community || len(p.Variables) == 0 {
			continue
		}
		total.Add(1)
		vars := []g.SnmpPDU{}
		switch p.PDUType {
		case g.GetRequest:
			for _, v := range p.Variables {
				v.Type = g.OctetString
				v.Value = []byte("test-switch")
				if strings.HasSuffix(v.Name, ".1.2.0") {
					v.Type = g.ObjectIdentifier
					v.Value = ".1.3.6.1.4.1.9999"
				}
				if strings.HasSuffix(v.Name, ".2.1.0") {
					v.Type = g.Integer
					v.Value = 24
				}
				vars = append(vars, v)
			}
		case g.GetBulkRequest, g.GetNextRequest:
			base := p.Variables[0].Name
			for i := 1; i <= 24; i++ {
				v := g.SnmpPDU{Name: fmt.Sprintf("%s.%d", base, i), Type: g.Integer, Value: 1}
				if strings.HasSuffix(base, ".1.6") || strings.HasSuffix(base, ".1.10") {
					v.Type = g.Counter64
					v.Value = uint64(time.Now().Unix()) * 1000
				}
				if strings.HasSuffix(base, ".1.2") || strings.HasSuffix(base, ".1.1") {
					v.Type = g.OctetString
					v.Value = []byte(fmt.Sprintf("eth%d", i))
				}
				vars = append(vars, v)
			}
			vars = append(vars, g.SnmpPDU{Name: base + ".25", Type: g.EndOfMibView, Value: nil})
		default:
			continue
		}
		resp := g.SnmpPacket{Version: g.Version2c, Community: community, PDUType: g.GetResponse, RequestID: p.RequestID, Variables: vars}
		if out, e := resp.MarshalMsg(); e == nil {
			c.WriteToUDP(out, peer)
		}
	}
}
