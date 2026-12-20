package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"
)

func TestOnePerDischarge(t *testing.T) {
	var sent []string
	var stored bool
	start := func() monitor {
		return monitor{sent: stored, save: func(v bool) error { stored = v; return nil }, send: func(_ context.Context, s string) (time.Duration, error) {
			sent = append(sent, s)
			return 0, nil
		}}
	}
	m := start()
	check := func(r reading, n int) {
		t.Helper()
		if err := m.check(t.Context(), time.Now(), r); err != nil || len(sent) != n {
			t.Fatalf("reading %+v sent %v: %v", r, sent, err)
		}
	}
	for _, r := range []reading{{1, 19}, {0, 21}, {255, 19}, {0, 255}} {
		check(r, 0)
	}
	check(reading{0, 20}, 1)
	if !stored || !strings.Contains(sent[0], "20%") || !strings.Contains(sent[0], "15%") {
		t.Fatal(sent)
	}
	m = start()
	for _, r := range []reading{{0, 20}, {0, 21}, {0, 19}, {255, 1}, {0, 17}} {
		check(r, 1)
	}
	check(reading{1, 17}, 1)
	check(reading{0, 17}, 1)
	check(reading{1, 17}, 1)
	check(reading{1, 17}, 1)
	if stored {
		t.Fatal("not rearmed")
	}
	m = start()
	check(reading{0, 18}, 2)
	if !strings.Contains(sent[1], "18%") {
		t.Fatal(sent)
	}
}
func TestRetryOnlyWhileStillOnBattery(t *testing.T) {
	var calls int
	now := time.Now()
	m := monitor{save: func(bool) error { return nil }, send: func(context.Context, string) (time.Duration, error) {
		calls++
		if calls == 1 {
			return 80 * time.Second, errDelivery
		}
		return 0, nil
	}}
	if m.check(t.Context(), now, reading{0, 19}) == nil || m.sent {
		t.Fatal("failure acknowledged")
	}
	m.check(t.Context(), now.Add(time.Minute), reading{0, 18})
	m.check(t.Context(), now.Add(90*time.Second), reading{1, 17})
	if calls != 1 {
		t.Fatal("unexpected retry")
	}
	m.check(t.Context(), now.Add(120*time.Second), reading{0, 17})
	if calls != 2 || !m.sent {
		t.Fatal("did not retry")
	}
}

type transport func(*http.Request) (*http.Response, error)

func (fn transport) RoundTrip(req *http.Request) (*http.Response, error) { return fn(req) }

func stub(t *testing.T, method string, code int, body string) telegram {
	t.Helper()
	bot := newBot("123456:" + strings.Repeat("x", 35))
	bot.dest.Chat = 73
	bot.client.Transport = transport(func(req *http.Request) (*http.Response, error) {
		if req.Method != "POST" || req.URL.Scheme != "https" || req.URL.Host != "api.telegram.org" || !strings.HasSuffix(req.URL.Path, "/"+method) || req.URL.RawQuery != "" {
			t.Fatal("unexpected request")
		}
		var data map[string]any
		if json.NewDecoder(req.Body).Decode(&data) != nil {
			t.Fatal("invalid body")
		}
		switch method {
		case "getUpdates":
			if len(data) != 2 || data["timeout"] != float64(0) || data["limit"] != float64(100) {
				t.Fatal("unexpected update options")
			}
		case "sendMessage":
			if data["chat_id"] != float64(73) || data["text"] == nil {
				t.Fatal("wrong destination")
			}
		}
		if code == 0 {
			return nil, errors.New(req.URL.String())
		}
		return &http.Response{StatusCode: code, Header: http.Header{"Location": []string{"https://example.invalid/"}}, Body: io.NopCloser(strings.NewReader(body))}, nil
	})
	return bot
}
func TestPrivatePairing(t *testing.T) {
	row := func(kind string, from, chat int, text string) string {
		return fmt.Sprintf(`{"message":{"chat":{"type":%q,"id":%d},"from":{"id":%d},"text":%q}}`, kind, chat, from, text)
	}
	correct := row("private", 73, 73, "0011223344")
	for _, test := range []struct {
		messages string
		want     int64
	}{
		{correct, 73},
		{row("private", 42, 42, "other") + "," + correct, 73},
		{row("group", 73, -123, "0011223344"), 0},
		{row("private", 73, 73, "other"), 0},
		{row("private", 44, 73, "0011223344"), 0},
		{correct + "," + row("private", 42, 42, "0011223344"), 0},
	} {
		tg := stub(t, "getUpdates", 200, `{"ok":true,"result":[`+test.messages+`]}`)
		got, err := tg.pair(t.Context(), "0011223344")
		if got != test.want || (err != nil) != (test.want == 0) {
			t.Fatalf("got %d %v", got, err)
		}
	}
}
func TestBotAndDelivery(t *testing.T) {
	name, err := stub(t, "getMe", 200, `{"ok":true,"result":{"is_bot":true,"username":"ExampleBot"}}`).identify(t.Context())
	if err != nil || name != "ExampleBot" {
		t.Fatal("getMe")
	}
	test := reading{1, 70}.message(true)
	if !strings.Contains(test, "Проверка HONOR") || !strings.Contains(test, "70%") {
		t.Fatal(test)
	}
	for _, tc := range []struct {
		code  int
		body  string
		ok    bool
		retry time.Duration
	}{
		{200, `{"ok":true,"result":{"message_id":11,"chat":{"id":73}}}`, true, 0},
		{200, `{"ok":true,"result":{"message_id":11,"chat":{"id":7}}}`, false, 0},
		{200, `{"ok":false}`, false, 0}, {200, "invalid", false, 0},
		{429, `{"ok":false,"parameters":{"retry_after":90}}`, false, 90 * time.Second},
		{302, "", false, 0}, {0, "", false, 0},
	} {
		bot := stub(t, "sendMessage", tc.code, tc.body)
		delay, err := bot.send(t.Context(), test)
		if (err == nil) != tc.ok || delay != tc.retry || (err != nil && strings.Contains(err.Error(), bot.dest.Token)) {
			t.Fatalf("unexpected result for %d", tc.code)
		}
	}
}

func TestMarkerWriteRetriedWithoutResending(t *testing.T) {
	var saved, sends int
	m := monitor{send: func(context.Context, string) (time.Duration, error) { sends++; return 0, nil }, save: func(v bool) error {
		saved++
		if saved == 1 {
			return errors.New("full")
		}
		return nil
	}}
	if m.check(t.Context(), time.Now(), reading{0, 20}) == nil {
		t.Fatal("write error lost")
	}
	if m.check(t.Context(), time.Now(), reading{0, 19}) != nil || saved != 2 || sends != 1 || m.dirty {
		t.Fatal("marker retry failed")
	}
}

func TestWebhookAndKnownPrivateChat(t *testing.T) {
	tg := stub(t, "getWebhookInfo", 200, `{"ok":true,"result":{"url":"https://example.invalid"}}`)
	if active, err := tg.webhook(t.Context()); !active || err != nil {
		t.Fatal("webhook not recognized")
	}
	for _, kind := range []string{"private", "group", "channel"} {
		tg = stub(t, "getChat", 200, fmt.Sprintf(`{"ok":true,"result":{"type":%q,"id":73}}`, kind))
		if (tg.personal(t.Context(), 73) == nil) != (kind == "private") {
			t.Fatal("chat validation", kind)
		}
		if tg.personal(t.Context(), 88) == nil {
			t.Fatal("wrong chat accepted")
		}
	}
}
