package main

import (
	"context"
	"os"
	"os/signal"
	"syscall"
)

func run(cfg settings) error {
	cfg.relay = true
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	return cfg.serve(ctx)
}
