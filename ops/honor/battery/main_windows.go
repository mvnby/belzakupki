package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/svc"
	"golang.org/x/sys/windows/svc/eventlog"
)

const serviceName = "HonorBattery"
const binaryName = serviceName + ".exe"

var getPower = windows.NewLazySystemDLL("kernel32.dll").NewProc("GetSystemPowerStatus")

func power() reading {
	var status struct {
		Line, Flag, Level, Saver byte
		Remaining, Full          uint32
	}
	ok, _, _ := getPower.Call(uintptr(unsafe.Pointer(&status)))
	if ok == 0 || status.Flag&128 != 0 {
		return reading{255, 255}
	}
	return reading{status.Line, status.Level}
}

func protect(data []byte, encrypt bool) ([]byte, error) {
	if len(data) == 0 || len(data) > 16384 {
		return nil, errors.New("invalid data length")
	}
	input := windows.DataBlob{Size: uint32(len(data)), Data: &data[0]}
	var output windows.DataBlob
	var err error
	if encrypt {
		err = windows.CryptProtectData(&input, nil, nil, 0, nil, windows.CRYPTPROTECT_UI_FORBIDDEN|windows.CRYPTPROTECT_LOCAL_MACHINE, &output)
	} else {
		err = windows.CryptUnprotectData(&input, nil, nil, 0, nil, windows.CRYPTPROTECT_UI_FORBIDDEN, &output)
	}
	if err != nil {
		return nil, err
	}
	defer windows.LocalFree(windows.Handle(unsafe.Pointer(output.Data)))
	raw := unsafe.Slice(output.Data, int(output.Size))
	defer clear(raw)
	return append([]byte(nil), raw...), nil
}

func load(dir string) (telegram, error) {
	data, err := os.ReadFile(filepath.Join(dir, "private", "destination.dat"))
	if err != nil {
		return telegram{}, err
	}
	raw, err := protect(data, false)
	if err != nil {
		return telegram{}, err
	}
	defer clear(raw)
	var d destination
	if json.Unmarshal(raw, &d) != nil || !tokenPattern.MatchString(d.Token) || d.Chat <= 0 {
		return telegram{}, errors.New("invalid settings")
	}
	t := newBot(d.Token)
	t.dest = d
	return t, nil
}

type service struct{}

func (service) Execute(args []string, controls <-chan svc.ChangeRequest, status chan<- svc.Status) (bool, uint32) {
	status <- svc.Status{State: svc.StartPending, WaitHint: 10000}
	log, err := eventlog.Open(serviceName)
	if err != nil {
		return true, 1
	}
	defer log.Close()
	exe, err := os.Executable()
	if err != nil {
		return true, 2
	}
	dir := filepath.Dir(exe)
	tg, err := load(dir)
	if err != nil {
		log.Error(1, "Cannot read protected DevBot settings.")
		return true, 3
	}
	state := filepath.Join(dir, "state")
	probe := filepath.Join(state, "check")
	if os.WriteFile(probe, []byte("ok"), 0600) != nil || os.Remove(probe) != nil {
		log.Error(1, "Cannot persist battery warning state.")
		return true, 5
	}
	marker := filepath.Join(state, "sent")
	_, err = os.Stat(marker)
	if err != nil && !os.IsNotExist(err) {
		return true, 4
	}
	m := monitor{sent: err == nil, send: tg.send, save: func(sent bool) error {
		if sent {
			return os.WriteFile(marker, []byte("1"), 0600)
		}
		e := os.Remove(marker)
		if os.IsNotExist(e) {
			return nil
		}
		return e
	}}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	ready := svc.Status{State: svc.Running, Accepts: svc.AcceptStop | svc.AcceptShutdown}
	status <- ready
	done := make(chan struct{})
	go func() {
		defer close(done)
		if len(args) == 2 && args[1] == "verify" {
			r := power()
			ok := false
			if r.valid() {
				_, e := tg.send(ctx, r.message(true))
				ok = e == nil
			}
			if ok {
				if os.WriteFile(filepath.Join(state, "verified"), []byte("ok"), 0600) != nil {
					log.Warning(1, "Test receipt could not be saved.")
				}
				log.Info(1, "Telegram test delivered.")
			} else {
				log.Warning(1, "Telegram test not confirmed.")
			}
		}
		ticker := time.NewTicker(interval)
		defer ticker.Stop()
		var failure bool
		for {
			sent := m.sent
			err := m.check(ctx, time.Now(), power())
			if !sent && m.sent {
				log.Info(1, "Low battery warning delivered.")
			}
			if err != nil && !failure {
				log.Warning(1, "Battery notification or state update failed.")
			}
			failure = err != nil
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
			}
		}
	}()
	for c := range controls {
		switch c.Cmd {
		case svc.Interrogate:
			status <- ready
		case svc.Stop, svc.Shutdown:
			status <- svc.Status{State: svc.StopPending, WaitHint: 12000}
			cancel()
			<-done
			return false, 0
		}
	}
	cancel()
	<-done
	return false, 0
}

func main() {
	if len(os.Args) == 2 && os.Args[1] == "--check" {
		r := power()
		fmt.Printf("line=%d battery=%d threshold=%d valid=%t\n", r.line, r.percent, threshold, r.valid())
		if !r.valid() {
			os.Exit(1)
		}
		return
	}
	if len(os.Args) == 2 && os.Args[1] == "--service" {
		if svc.Run(serviceName, service{}) != nil {
			os.Exit(1)
		}
		return
	}
	if len(os.Args) != 1 {
		os.Exit(2)
	}
	err := install()
	if err != nil {
		fmt.Println("STOP", err)
	}
	fmt.Println("Нажмите Enter, чтобы закрыть окно.")
	console(false)
	if err != nil {
		os.Exit(1)
	}
}
