package main

import (
	"context"
	"errors"
	"fmt"
	"net/netip"
	"strconv"
	"strings"
	"sync"
	"time"

	g "github.com/gosnmp/gosnmp"
)

type previousPort struct {
	at            time.Time
	in, out, disc uint64
	identity      string
}
type ifColumn struct{ oid, name string }

var columns = []ifColumn{
	{"1.3.6.1.2.1.2.2.1.2", "description"}, {"1.3.6.1.2.1.2.2.1.7", "admin"}, {"1.3.6.1.2.1.2.2.1.8", "oper"},
	{"1.3.6.1.2.1.31.1.1.1.1", "name"}, {"1.3.6.1.2.1.31.1.1.1.6", "in_octets"}, {"1.3.6.1.2.1.31.1.1.1.10", "out_octets"},
	{"1.3.6.1.2.1.2.2.1.13", "in_discards"}, {"1.3.6.1.2.1.2.2.1.14", "in_errors"}, {"1.3.6.1.2.1.2.2.1.19", "out_discards"},
	{"1.3.6.1.2.1.2.2.1.20", "out_errors"}, {"1.3.6.1.2.1.31.1.1.1.15", "speed_mbps"}, {"1.3.6.1.2.1.31.1.1.1.19", "discontinuity"},
}

func addRates(prev previousPort, now previousPort, row map[string]any) {
	elapsed := now.at.Sub(prev.at).Seconds()
	if prev.at.IsZero() || elapsed <= 0 || elapsed > 7200 || prev.identity != now.identity || prev.disc != now.disc || prev.in > now.in || prev.out > now.out {
		return
	}
	row["in_bps"] = float64(now.in-prev.in) * 8 / elapsed
	row["out_bps"] = float64(now.out-prev.out) * 8 / elapsed
}
func (w *worker) poll(ctx context.Context) error {
	last := map[string]map[int]previousPort{}
	var cached *configResponse
	period := time.Duration(w.grant.Interval) * time.Second
	if w.role == "discovery" && period < 15*time.Minute {
		period = 15 * time.Minute
	}
	for ctx.Err() == nil {
		start := time.Now()
		fetch, cancel := context.WithTimeout(ctx, 8*time.Second)
		conf, _, err := w.c.getConfig(fetch, "")
		cancel()
		if err != nil {
			w.fail(failureKind("inventory", err))
			var rejected *responseError
			if errors.As(err, &rejected) && rejected.statusCode >= 400 && rejected.statusCode < 500 && rejected.statusCode != 429 {
				cached = nil
			}
			// Cache lives only for this active lease. Role or assignment changes cancel this worker.
			conf = cached
		}
		if conf == nil || conf.SensorID != w.grant.Sensor || len(conf.Devices) > 1000 {
			cached = nil
		} else {
			cached = conf
			var wg sync.WaitGroup
			sem := make(chan struct{}, 64)
			for _, d := range conf.Devices {
				if ctx.Err() != nil {
					break
				}
				addr, e := netip.ParseAddr(d.IPAddress)
				if e != nil || !w.allowed[addr.Unmap().String()] || !d.SNMPEnabled || d.SNMP == nil {
					continue
				}
				if last[d.ID] == nil {
					last[d.ID] = map[int]previousPort{}
				}
				prev := last[d.ID]
				sem <- struct{}{}
				wg.Add(1)
				go func(d configDevice) {
					defer wg.Done()
					defer func() {
						<-sem
						if recover() != nil {
							w.fail("poll_panic")
						}
					}()
					if err := w.readSNMP(ctx, d, prev); err != nil {
						w.fail("snmp_poll")
						w.emit(d.IPAddress, map[string]any{"device": d.ID, "poll_failed": true})
					}
				}(d)
			}
			wg.Wait()
		}
		select {
		case <-ctx.Done():
			return nil
		case <-time.After(max(time.Second, period-time.Since(start))):
		}
	}
	return nil
}
func (w *worker) readSNMP(ctx context.Context, d configDevice, prev map[int]previousPort) error {
	s, err := snmpSession(d)
	if err != nil {
		return err
	}
	pctx, stop := context.WithTimeout(ctx, 25*time.Second)
	defer stop()
	s.Context = pctx
	if err = s.Connect(); err != nil {
		return err
	}
	defer s.Conn.Close()
	if w.role == "discovery" {
		// Inventory only existing assignments. Never sweep a network.
		p, e := s.Get([]string{"1.3.6.1.2.1.1.2.0", "1.3.6.1.2.1.1.5.0", "1.3.6.1.2.1.2.1.0"})
		if e != nil || p == nil || p.Error != g.NoError || len(p.Variables) != 3 {
			return errors.New("inventory unavailable")
		}
		row := map[string]any{"device": d.ID}
		for i, k := range []string{"object_id", "name", "interfaces"} {
			value := p.Variables[i].Value
			if b, ok := value.([]byte); ok {
				value = string(b)
			}
			row[k] = fmt.Sprint(value)
		}
		w.emit(d.IPAddress, row)
		return nil
	}
	rows := map[int]map[string]any{}
	for _, col := range columns {
		walk := s.BulkWalk
		if s.Version == g.Version1 {
			walk = s.Walk
		}
		err = walk(col.oid, func(p g.SnmpPDU) error {
			idx, e := strconv.Atoi(strings.TrimPrefix(strings.TrimPrefix(p.Name, "."), col.oid+"."))
			if e != nil || idx < 1 {
				return errors.New("unexpected interface index")
			}
			row := rows[idx]
			if row == nil {
				if len(rows) >= 4096 {
					return errors.New("interface limit")
				}
				row = map[string]any{"device": d.ID, "index": idx}
				rows[idx] = row
			}
			if b, ok := p.Value.([]byte); ok {
				row[col.name] = string(b[:min(len(b), 256)])
			} else if p.Value != nil {
				row[col.name] = g.ToBigInt(p.Value).Uint64()
			}
			return nil
		})
		if err != nil {
			return err
		}
	}
	if len(rows) == 0 {
		return errors.New("no interfaces")
	}
	now := time.Now()
	for idx, row := range rows {
		in, ok1 := row["in_octets"].(uint64)
		out, ok2 := row["out_octets"].(uint64)
		disc, _ := row["discontinuity"].(uint64)
		if ok1 && ok2 {
			cur := previousPort{now, in, out, disc, fmt.Sprint(row["name"], "/", row["description"])}
			addRates(prev[idx], cur, row)
			prev[idx] = cur
		}
		w.emit(d.IPAddress, row)
	}
	for idx := range prev {
		if rows[idx] == nil {
			delete(prev, idx)
		}
	}
	return nil
}
