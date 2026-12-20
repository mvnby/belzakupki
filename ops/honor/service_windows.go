package main

import (
	"context"
	"flag"
	"log"
	"time"

	"golang.org/x/sys/windows/svc"
	"golang.org/x/sys/windows/svc/eventlog"
	"golang.org/x/sys/windows/svc/mgr"
)

const name = "HonorProcurement"

type eventWriter struct{ l *eventlog.Log }

func (w eventWriter) Write(b []byte) (int, error) { return len(b), w.l.Info(1, string(b)) }

var recovery = flag.Bool("configure-recovery", false, "set recovery policy on the installed service")

func run(cfg settings) error {
	if !*recovery {
		return svc.Run(name, cfg)
	}
	scm, err := mgr.Connect()
	if err != nil {
		return err
	}
	defer scm.Disconnect()
	service, err := scm.OpenService(name)
	if err != nil {
		return err
	}
	defer service.Close()
	if err = service.SetRecoveryActions([]mgr.RecoveryAction{
		{Type: mgr.ServiceRestart, Delay: 15 * time.Second},
		{Type: mgr.ServiceRestart, Delay: time.Minute},
		{Type: mgr.ServiceRestart, Delay: 5 * time.Minute},
		{Type: mgr.NoAction},
	}, 86400); err != nil {
		return err
	}
	return service.SetRecoveryActionsOnNonCrashFailures(true)
}

func (cfg settings) Execute(_ []string, controls <-chan svc.ChangeRequest, status chan<- svc.Status) (bool, uint32) {
	pending := svc.Status{State: svc.StartPending, WaitHint: 12000, CheckPoint: 1}
	status <- pending
	if el, e := eventlog.Open(name); e == nil {
		defer el.Close()
		log.SetOutput(eventWriter{el})
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	cfg.listening = make(chan struct{})
	done := make(chan error, 1)
	go func() { done <- cfg.serve(ctx) }()
	ready := svc.Status{State: svc.Running, Accepts: svc.AcceptStop | svc.AcceptShutdown}
	ticker := time.NewTicker(4 * time.Second)
	defer ticker.Stop()
	bound := cfg.listening
	current := pending
	for {
		select {
		case <-ticker.C:
			current.CheckPoint++
			status <- current
		case <-bound:
			ticker.Stop()
			current = ready
			bound = nil
			status <- current
		case err := <-done:
			if err != nil {
				log.Print(err)
				return true, 1
			}
			return false, 0
		case req := <-controls:
			switch req.Cmd {
			case svc.Interrogate:
				status <- current
			case svc.Stop, svc.Shutdown:
				status <- svc.Status{State: svc.StopPending}
				cancel()
				<-done
				return false, 0
			}
		}
	}
}
