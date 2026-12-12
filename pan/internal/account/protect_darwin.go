//go:build darwin

package account

// macOS：网盘账号的加密。
//
// 没有 DPAPI，等价物是系统钥匙串（Keychain）。这里不引入 cgo，也不额外加依赖：
// 1. 第一次用时在钥匙串里放一个 32 字节的主密钥（通用密码条目，service/account 见下）；
//    用 /usr/bin/security 命令读写，-T 允许它自己访问，之后不会反复弹窗。
// 2. 账号文件本身用 AES-256-GCM（Go 标准库）加密：nonce(12) + 密文 + tag。
//
// 主密钥留在钥匙串里，所以换用户 / 换电脑解不开；和 Windows 的 DPAPI 语义一致。

import (
	"crypto/aes"
	"crypto/cipher"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"os/exec"
	"strings"
	"sync"
)

const (
	keychainService = "VideoDownloader.App"
	keychainAccount = "pan-master-key"
	securityBin     = "/usr/bin/security"
)

var (
	masterOnce sync.Once
	masterKey  []byte
	masterErr  error
)

type keychain struct{}

// DefaultProtector 在 macOS 上使用钥匙串里的主密钥 + AES-256-GCM。
func DefaultProtector() Protector { return keychain{} }

func runSecurity(args ...string) (string, error) {
	out, err := exec.Command(securityBin, args...).Output()
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(string(out)), nil
}

func loadMasterKey() ([]byte, error) {
	masterOnce.Do(func() {
		if text, err := runSecurity("find-generic-password", "-s", keychainService, "-a", keychainAccount, "-w"); err == nil {
			if key, err := hex.DecodeString(text); err == nil && len(key) == 32 {
				masterKey = key
				return
			}
		}
		key := make([]byte, 32)
		if _, err := rand.Read(key); err != nil {
			masterErr = err
			return
		}
		if _, err := runSecurity("add-generic-password", "-U", "-s", keychainService, "-a", keychainAccount,
			"-w", hex.EncodeToString(key), "-T", securityBin); err != nil {
			masterErr = errors.New("钥匙串不可用，网盘账号无法加密保存：" + err.Error())
			return
		}
		masterKey = key
	})
	return masterKey, masterErr
}

func (keychain) Protect(plain []byte) ([]byte, error) {
	key, err := loadMasterKey()
	if err != nil {
		return nil, err
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, err
	}
	gcm, err := cipher.NewGCM(block)
	if err != nil {
		return nil, err
	}
	nonce := make([]byte, gcm.NonceSize())
	if _, err := rand.Read(nonce); err != nil {
		return nil, err
	}
	return gcm.Seal(nonce, nonce, plain, nil), nil
}

func (keychain) Unprotect(data []byte) ([]byte, error) {
	key, err := loadMasterKey()
	if err != nil {
		return nil, err
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, err
	}
	gcm, err := cipher.NewGCM(block)
	if err != nil {
		return nil, err
	}
	if len(data) < gcm.NonceSize() {
		return nil, errors.New("账号文件不完整")
	}
	nonce, body := data[:gcm.NonceSize()], data[gcm.NonceSize():]
	return gcm.Open(nil, nonce, body, nil)
}
