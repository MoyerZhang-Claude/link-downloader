"""AES-256-GCM（给 secure_store 的 macOS 分支用）。依赖 yt-dlp 默认就带的 pycryptodomex。

文件格式：12 字节 nonce + 16 字节 tag + 密文。GCM 自带完整性校验：数据被改过、密钥不对都会解密失败。"""
import os

from Cryptodome.Cipher import AES

_NONCE = 12


def gcm_encrypt(key, data):
    cipher = AES.new(key, AES.MODE_GCM, nonce=os.urandom(_NONCE))
    body, tag = cipher.encrypt_and_digest(data)
    return cipher.nonce + tag + body


def gcm_decrypt(key, blob):
    if len(blob) < _NONCE + 16:
        raise ValueError('密文太短')
    cipher = AES.new(key, AES.MODE_GCM, nonce=blob[:_NONCE])
    return cipher.decrypt_and_verify(blob[_NONCE + 16:], blob[_NONCE:_NONCE + 16])
