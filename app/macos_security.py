"""macOS Keychain-backed key for encrypted local credentials."""
import os
import subprocess
import threading

_lock = threading.Lock()
_key = None
_SERVICE = 'com.linkdownloader.local-credentials'
_ACCOUNT = 'encryption-key-v1'


def key():
    global _key
    with _lock:
        if _key is not None:
            return _key
        result = subprocess.run(['/usr/bin/security', 'find-generic-password', '-s', _SERVICE,
                                 '-a', _ACCOUNT, '-w'], capture_output=True, text=True)
        if result.returncode == 44:
            value = os.urandom(32).hex()
            added = subprocess.run(['/usr/bin/security', 'add-generic-password', '-s', _SERVICE,
                                    '-a', _ACCOUNT, '-w', value], capture_output=True, text=True)
            if added.returncode:
                raise OSError('无法将加密密钥保存到 macOS 钥匙串')
        elif result.returncode:
            raise OSError('无法读取 macOS 钥匙串中的加密密钥')
        else:
            value = result.stdout.strip()
        try:
            decoded = bytes.fromhex(value)
            if len(decoded) != 32:
                raise ValueError('invalid key length')
        except ValueError as exc:
            raise OSError('macOS 钥匙串中的加密密钥无效') from exc
        _key = decoded
        return _key


def encrypt(data):
    from Cryptodome.Cipher import AES
    cipher = AES.new(key(), AES.MODE_GCM)
    ciphertext, tag = cipher.encrypt_and_digest(data)
    return cipher.nonce + tag + ciphertext


def decrypt(data):
    from Cryptodome.Cipher import AES
    if len(data) < 32:
        raise ValueError('加密数据不完整')
    try:
        return AES.new(key(), AES.MODE_GCM, nonce=data[:16]).decrypt_and_verify(data[32:], data[16:32])
    except ValueError as exc:
        raise OSError('登录信息解密失败') from exc
