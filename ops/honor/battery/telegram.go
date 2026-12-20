package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"regexp"
	"time"
)

var tokenPattern = regexp.MustCompile(`^[0-9]{5,16}:[a-zA-Z0-9_-]{30,100}$`)
var botNamePattern = regexp.MustCompile(`^[a-zA-Z0-9_]{3,64}$`)

type destination struct {
	Token string
	Chat  int64
}
type telegram struct {
	dest   destination
	client *http.Client
}

func newBot(token string) telegram {
	return telegram{destination{Token: token}, &http.Client{
		Timeout:       10 * time.Second,
		Transport:     &http.Transport{Proxy: nil, IdleConnTimeout: 30 * time.Second},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}}
}

var errDelivery = errors.New("Telegram недоступен или отклонил запрос")

// Never return raw HTTP errors, request URLs, bot replies or message text.
func (t telegram) call(ctx context.Context, method string, data, out any) (time.Duration, error) {
	body, err := json.Marshal(data)
	if err != nil || !tokenPattern.MatchString(t.dest.Token) {
		return 0, errDelivery
	}
	req, err := http.NewRequestWithContext(ctx, "POST", "https://api.telegram.org/bot"+t.dest.Token+"/"+method, bytes.NewReader(body))
	if err != nil {
		return 0, errDelivery
	}
	req.Header.Set("Content-Type", "application/json")
	res, err := t.client.Do(req)
	if err != nil {
		return 0, errDelivery
	}
	defer res.Body.Close()
	reply := struct {
		OK         bool
		Result     json.RawMessage
		Parameters struct {
			RetryAfter int `json:"retry_after"`
		}
	}{}
	if json.NewDecoder(io.LimitReader(res.Body, 2<<20)).Decode(&reply) != nil {
		return 0, errDelivery
	}
	if !reply.OK || res.StatusCode != http.StatusOK {
		return time.Duration(max(0, reply.Parameters.RetryAfter)) * time.Second, errDelivery
	}
	if json.Unmarshal(reply.Result, out) != nil {
		return 0, errDelivery
	}
	return 0, nil
}

func (t telegram) send(ctx context.Context, text string) (time.Duration, error) {
	if t.dest.Chat <= 0 {
		return 0, errDelivery
	}
	var result struct {
		ID   int64 `json:"message_id"`
		Chat struct{ ID int64 }
	}
	delay, err := t.call(ctx, "sendMessage", map[string]any{"chat_id": t.dest.Chat, "text": text}, &result)
	if err != nil || result.ID <= 0 || result.Chat.ID != t.dest.Chat {
		return delay, errDelivery
	}
	return 0, nil
}

func (t telegram) identify(ctx context.Context) (string, error) {
	var me struct {
		Username string
		Bot      bool `json:"is_bot"`
	}
	_, err := t.call(ctx, "getMe", struct{}{}, &me)
	if err != nil || !me.Bot || !botNamePattern.MatchString(me.Username) {
		return "", errDelivery
	}
	return me.Username, nil
}

// Only the installer reads a single pending batch. Do not acknowledge
// updates, change webhook settings, or run a second Telegram poller.
func (t telegram) pair(ctx context.Context, code string) (int64, error) {
	var updates []struct {
		Message struct {
			Chat struct {
				Type string
				ID   int64
			}
			From struct {
				ID  int64
				Bot bool `json:"is_bot"`
			}
			Text string
		}
	}
	_, err := t.call(ctx, "getUpdates", map[string]int{"timeout": 0, "limit": 100}, &updates)
	if err != nil {
		return 0, errDelivery
	}
	var id int64
	for _, u := range updates {
		m := u.Message
		if m.Text != code || m.Chat.Type != "private" || m.Chat.ID <= 0 || m.From.Bot || m.From.ID != m.Chat.ID {
			continue
		}
		if id != 0 && id != m.Chat.ID {
			return 0, errDelivery
		}
		id = m.Chat.ID
	}
	if id == 0 {
		return 0, errors.New("Код не найден в личном чате. Проверьте отправку кода и работу других обработчиков бота.")
	}
	return id, nil
}

func (t telegram) webhook(ctx context.Context) (bool, error) {
	var reply struct{ URL string }
	_, err := t.call(ctx, "getWebhookInfo", struct{}{}, &reply)
	return reply.URL != "", err
}

func (t telegram) personal(ctx context.Context, id int64) error {
	if id <= 0 {
		return errDelivery
	}
	var chat struct {
		Type string
		ID   int64
	}
	_, err := t.call(ctx, "getChat", map[string]int64{"chat_id": id}, &chat)
	if err != nil || chat.Type != "private" || chat.ID != id {
		return errDelivery
	}
	return nil
}
