package main

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"math/big"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/svc"
	"golang.org/x/sys/windows/svc/eventlog"
	"golang.org/x/sys/windows/svc/mgr"
)

func console(hidden bool) (string, error) {
	h := windows.Handle(os.Stdin.Fd())
	var mode uint32
	if err := windows.GetConsoleMode(h, &mode); err != nil {
		return "", err
	}
	if hidden {
		if err := windows.SetConsoleMode(h, mode&^windows.ENABLE_ECHO_INPUT); err != nil {
			return "", err
		}
		defer windows.SetConsoleMode(h, mode)
		defer fmt.Println()
	}
	var buf [256]uint16
	defer clear(buf[:])
	var n uint32
	if err := windows.ReadConsole(h, &buf[0], uint32(len(buf)), &n, nil); err != nil {
		return "", err
	}
	if n == 0 || n >= uint32(len(buf)) {
		return "", errors.New("Проверьте ввод")
	}
	return strings.TrimSpace(windows.UTF16ToString(buf[:n])), nil
}

func setupBot() (destination, error) {
	fmt.Println("Вставьте токен DevBot и нажмите Enter. Ввод скрыт.")
	token, err := console(true)
	if err != nil || !tokenPattern.MatchString(token) {
		return destination{}, errors.New("Проверьте формат токена DevBot.")
	}
	tg := newBot(token)
	ctx := context.Background()
	username, err := tg.identify(ctx)
	if err != nil {
		return destination{}, err
	}
	hook, err := tg.webhook(ctx)
	if err != nil {
		return destination{}, err
	}
	fmt.Printf("Проверьте имя бота @%s. Если это другой бот, закройте окно.\n", username)
	var id int64
	if !hook {
		n, err := rand.Int(rand.Reader, big.NewInt(10000000000))
		if err != nil {
			return destination{}, err
		}
		code := fmt.Sprintf("%010d", n)
		fmt.Printf("Отправьте эти 10 цифр в личный чат с ботом в Telegram\n\n    %s\n\n", code)
		fmt.Println("После отправки нажмите Enter. Если у бота есть активный обработчик сообщений, введите слово ID и нажмите Enter.")
		answer, err := console(false)
		if err != nil {
			return destination{}, err
		}
		if answer == "" {
			id, err = tg.pair(ctx, code)
			if err != nil {
				fmt.Println("Не удалось подтвердить код.")
			}
		}
	}
	if id == 0 {
		fmt.Println("Введите числовой chat_id своей личной переписки с этим ботом или закройте окно.")
		answer, err := console(false)
		if err != nil {
			return destination{}, err
		}
		id, err = strconv.ParseInt(answer, 10, 64)
		if err != nil || tg.personal(ctx, id) != nil {
			return destination{}, errors.New("Личный чат не подтверждён.")
		}
	}
	return destination{Token: token, Chat: id}, nil
}

func directoryACL(sid, rights string) string {
	return "D:P(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)(A;OICI;" + rights + ";;;" + sid + ")"
}

// Create with a protected ACL before writing any data. Machine DPAPI
// alone cannot isolate services or different local users.
func protectedDir(path, sid, rights string) error {
	sd, err := windows.SecurityDescriptorFromString(directoryACL(sid, rights))
	if err != nil {
		return err
	}
	p, err := windows.UTF16PtrFromString(path)
	if err != nil {
		return err
	}
	var attrs windows.SecurityAttributes
	attrs.Length = uint32(unsafe.Sizeof(attrs))
	attrs.SecurityDescriptor = sd
	return windows.CreateDirectory(p, &attrs)
}

func install() error {
	if !windows.GetCurrentProcessToken().IsElevated() {
		return errors.New("Запустите HonorBattery.exe от имени администратора.")
	}
	if !power().valid() {
		return errors.New("Windows не видит заряд аккумулятора.")
	}
	root, err := windows.KnownFolderPath(windows.FOLDERID_ProgramFiles, 0)
	if err != nil {
		return err
	}
	dir := filepath.Join(root, serviceName)
	if _, err = os.Lstat(dir); !os.IsNotExist(err) {
		return errors.New("Каталог HonorBattery уже существует. Проверьте службу.")
	}
	manager, err := mgr.Connect()
	if err != nil {
		return err
	}
	defer manager.Disconnect()
	if s, err := manager.OpenService(serviceName); err == nil {
		s.Close()
		return errors.New("Служба уже установлена.")
	} else if !errors.Is(err, windows.ERROR_SERVICE_DOES_NOT_EXIST) {
		return err
	}
	d, err := setupBot()
	if err != nil {
		return err
	}
	raw, err := json.Marshal(d)
	if err != nil {
		return err
	}
	secret, err := protect(raw, true)
	clear(raw)
	if err != nil {
		return err
	}
	src, err := os.Executable()
	if err != nil {
		return err
	}
	data, err := os.ReadFile(src)
	if err != nil {
		return err
	}
	if err = os.Mkdir(dir, 0755); err != nil {
		return err
	}
	keep := false
	defer func() {
		if !keep {
			os.RemoveAll(dir)
		}
	}()
	exe := filepath.Join(dir, binaryName)
	if err = os.WriteFile(exe, data, 0600); err != nil {
		return err
	}
	s, err := manager.CreateService(serviceName, exe, mgr.Config{
		StartType: mgr.StartManual, DisplayName: "HONOR Battery Alert", ErrorControl: mgr.ErrorNormal,
		ServiceStartName: `NT AUTHORITY\LocalService`, SidType: windows.SERVICE_SID_TYPE_UNRESTRICTED,
	}, "--service")
	if err != nil {
		return err
	}
	defer s.Close()
	defer func() {
		if !keep {
			s.Delete()
		}
	}()
	sid, _, _, err := windows.LookupSID("", `NT SERVICE\`+serviceName)
	if err != nil {
		return err
	}
	private := filepath.Join(dir, "private")
	state := filepath.Join(dir, "state")
	if err = protectedDir(private, sid.String(), "FRFX"); err != nil {
		return err
	}
	if err = protectedDir(state, sid.String(), "0x1301bf"); err != nil {
		return err
	}
	if err = os.WriteFile(filepath.Join(private, "destination.dat"), secret, 0600); err != nil {
		return err
	}
	if err = eventlog.InstallAsEventCreate(serviceName, eventlog.Info|eventlog.Warning|eventlog.Error); err != nil {
		return err
	}
	defer func() {
		if !keep {
			eventlog.Remove(serviceName)
		}
	}()
	if err = s.Start("verify"); err != nil {
		return err
	}
	keep = true
	configured := false
	for end := time.Now().Add(25 * time.Second); time.Now().Before(end); {
		status, err := s.Query()
		if err != nil {
			return err
		}
		if status.State == svc.Stopped {
			if !configured {
				keep = false
			}
			return fmt.Errorf("Служба остановлена. Код %d", status.ServiceSpecificExitCode)
		}
		if status.State == svc.Running {
			if !configured {
				if err = s.SetRecoveryActions([]mgr.RecoveryAction{
					{Type: mgr.ServiceRestart, Delay: 30 * time.Second}, {Type: mgr.ServiceRestart, Delay: time.Minute},
					{Type: mgr.ServiceRestart, Delay: 5 * time.Minute}, {Type: mgr.NoAction},
				}, 86400); err != nil {
					return err
				}
				if err = s.SetRecoveryActionsOnNonCrashFailures(true); err != nil {
					return err
				}
				if err = windows.ChangeServiceConfig(s.Handle, windows.SERVICE_NO_CHANGE, windows.SERVICE_AUTO_START, windows.SERVICE_NO_CHANGE, nil, nil, nil, nil, nil, nil, nil); err != nil {
					return err
				}
				configured = true
			}

			if _, err = os.Stat(filepath.Join(state, "verified")); err == nil {
				fmt.Println("READY. Служба работает. Telegram подтвердил доставку теста.")
				return nil
			}
		}
		time.Sleep(500 * time.Millisecond)
	}
	return errors.New("Служба установлена, но проверка Telegram не подтверждена. Не переустанавливайте службу.")
}
