package main

import (
	"context"
	"fmt"
	"time"
)

const threshold = 20
const interval = 30 * time.Second

type reading struct {
	line    byte // GetSystemPowerStatus: 0 battery, 1 AC, 255 unknown
	percent byte
}

func (r reading) valid() bool { return r.line <= 1 && r.percent <= 100 }

func (r reading) message(test bool) string {
	if test {
		source := "от аккумулятора"
		if r.line == 1 {
			source = "от сети"
		}
		return fmt.Sprintf("✅ Проверка HONOR · Витебск\nЗаряд %d%%, питание %s. Предупреждение включено при 20%% на аккумуляторе.", r.percent, source)
	}
	return fmt.Sprintf("🪫 HONOR · Витебск · заряд %d%%\nНоутбук работает от аккумулятора. Проверьте розетку и зарядное устройство. При 15%% Windows перейдёт в гибернацию, и сбор через HONOR прервётся.", r.percent)
}

type monitor struct {
	sent    bool
	dirty   bool
	acSeen  bool
	backoff time.Duration
	retryAt time.Time
	send    func(context.Context, string) (time.Duration, error)
	save    func(bool) error
}

// Retain the latch across service restarts. A fluctuating percentage must
// not re-arm an alert while the machine continues discharging.
func (m *monitor) check(ctx context.Context, now time.Time, r reading) error {
	if !r.valid() {
		m.acSeen = false
		return nil
	}
	if r.line == 1 {
		// Debounce a loose plug near the threshold.
		if m.acSeen || r.percent > threshold {
			if m.sent {
				m.sent = false
				m.dirty = true
			}
			m.backoff = 0
		}
		m.acSeen = true
	} else {
		m.acSeen = false
		if r.percent <= threshold && !m.sent && !now.Before(m.retryAt) {
			started := time.Now()
			after, err := m.send(ctx, r.message(false))
			if err != nil {
				m.backoff = min(2*time.Minute, max(interval, 2*m.backoff))
				m.retryAt = now.Add(time.Since(started) + max(m.backoff, after))
				return err
			}
			m.sent = true
			m.dirty = true
		}
	}
	if m.dirty {
		if err := m.save(m.sent); err != nil {
			return err
		}
		m.dirty = false
	}
	return nil
}
