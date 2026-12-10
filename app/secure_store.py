"""登录信息加密保存（电脑版和安卓版共用）。

B站登录、网站 Cookie 这类能直接当成账号用的东西不落明文：
- Windows：用系统的 DPAPI 加密，只有当前 Windows 用户能解开（和谷歌云盘令牌、网盘账号同一种做法）。
- macOS：用系统钥匙串（Keychain）里的一条通用密码加密 / 解密：密文本机保存，密钥只有这台 Mac 的
  当前用户能拿到（钥匙串用它自己的机制保护），换电脑或换用户都解不开。
- 安卓：android_bridge 启动时用 set_backend() 装上 Kotlin 端的加解密（密钥在 Android Keystore 里，导不出来）。
文件格式：4 字节标记 + 密文。读出来只放在内存里，不写临时文件。
"""
import ctypes
import hashlib
import hmac
import http.cookiejar
import json
import os
import platform
import subprocess
import threading

from . import sysenv

MAGIC = b'VDS1'             # 加密的（Windows DPAPI / 安卓 Keystore）
MAGIC_KEYCHAIN = b'VDS2'    # macOS 钥匙串
MAGIC_PLAIN = b'VDS0'       # 这个平台没有可用的加密（只在开发环境里出现）

_backend = None             # (加密函数, 解密函数)：bytes -> bytes
_lock = threading.Lock()


def set_backend(protect_fn, unprotect_fn):
    """安卓：换成 Keystore 的加解密。"""
    global _backend
    _backend = (protect_fn, unprotect_fn)


# ---------------------------------------------------------------- DPAPI（只有当前 Windows 用户能解开）
class _Blob(ctypes.Structure):
    _fields_ = [('cbData', ctypes.c_uint32), ('pbData', ctypes.POINTER(ctypes.c_char))]


def dpapi(data, protect):
    """原始的 DPAPI 加解密（谷歌云盘令牌直接用它，文件格式保持不变）。不是 Windows 时原样返回。"""
    if os.name != 'nt':
        return data
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    src, out = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), _Blob()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0x1, ctypes.byref(out)):    # CRYPTPROTECT_UI_FORBIDDEN
        raise OSError('登录信息加密 / 解密失败')
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def available():
    """这台设备能不能真的加密（安卓装了 Keystore 后端，或者是 Windows / macOS）"""
    return bool(_backend) or os.name == 'nt' or keychain_available()


def protect(data):
    if _backend:
        return MAGIC + _backend[0](data)
    if os.name == 'nt':
        return MAGIC + dpapi(data, True)
    if keychain_available():
        return MAGIC_KEYCHAIN + keychain_protect(data, True)
    return MAGIC_PLAIN + data


def unprotect(blob):
    head, body = blob[:4], blob[4:]
    if head == MAGIC_PLAIN:
        return body
    if head == MAGIC_KEYCHAIN:
        if _backend:
            raise OSError('这台设备解不开这个文件')
        return keychain_protect(body, False)
    if head != MAGIC:
        raise ValueError('不是加密的登录信息文件')
    if _backend:
        return _backend[1](body)
    if os.name == 'nt':
        return dpapi(body, False)
    raise OSError('这台设备解不开这个文件')


# ---------------------------------------------------------------- macOS 钥匙串
#
# 钥匙串里只放一条固定名字的通用密码（密钥），文件用「SHA-256 计数器流 + HMAC-SHA256」加密（加密再认证）：
#   VDS2 | nonce(16) | 密文 | tag(32)
# 通用密码的账户名带上当前用户和机器名：拷到别的 Mac / 换成别的用户，钥匙串里没有对应的条目，也就解不开。
# 密文里的附加数据（AAD）是同样的身份串，防止密文被挪到别的机器上解。
_KC_SERVICE = 'LinkDownloader'
_KC_TIMEOUT = 45            # 第一次访问时钥匙串可能弹窗要密码：等用户一下
_kc_cache = {'key': None, 'lock': threading.Lock()}


def keychain_available():
    """macOS 且有 /usr/bin/security（所有 macOS 都有）。"""
    return sysenv.IS_MAC and os.path.isfile('/usr/bin/security')


def _kc_identity():
    user = os.environ.get('USER') or 'user'
    host = ''
    try:
        out = subprocess.run(['/usr/sbin/ioreg', '-rd1', '-c', 'IOPlatformExpertDevice'],
                             capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            if 'IOPlatformUUID' in line and line.count('"') >= 3:
                host = line.split('"')[-2]
                break
    except Exception:  # noqa: BLE001
        pass
    return f'{user}@{host or platform.node() or "mac"}'


def _security(args):
    return subprocess.run(['/usr/bin/security', *args], capture_output=True, timeout=_KC_TIMEOUT)


def _keychain_key():
    """取出（没有就创建）这台机器上的 AES 密钥。"""
    if _kc_cache['key']:
        return _kc_cache['key']
    with _kc_cache['lock']:
        if _kc_cache['key']:
            return _kc_cache['key']
        account = 'master:' + _kc_identity()
        r = _security(['find-generic-password', '-s', _KC_SERVICE, '-a', account, '-w'])
        if r.returncode == 0:
            key = bytes.fromhex(r.stdout.decode().strip())
            if len(key) != 32:
                raise OSError('钥匙串里的加密密钥格式不对')
        else:
            key = os.urandom(32)
            r = _security(['add-generic-password', '-U', '-s', _KC_SERVICE, '-a', account,
                           '-l', '链接解析下载器 · 登录信息密钥', '-w', key.hex()])
            if r.returncode != 0:
                raise OSError('无法在钥匙串里保存加密密钥：' + r.stderr.decode('utf-8', 'replace').strip()[:200])
        _kc_cache['key'] = key
        return key


def _mac_hmac(key, data):
    return hmac.new(key, data, hashlib.sha256).digest()


# 认证 tag 用的是和加密不同的密钥（密钥后半段）


def keychain_protect(data, encrypt):
    """加密 / 解密。解密时校验 tag，对不上说明文件被改过或是别的机器上保存的，抛 OSError。"""
    key = _keychain_key()
    aad = _kc_identity().encode('utf-8')
    if encrypt:
        nonce = os.urandom(16)
        ct = sysenv.stream_xor(key, nonce, data)
        tag = _mac_hmac(key[16:] + nonce, aad + ct)
        return nonce + ct + tag
    if len(data) < 48:
        raise ValueError('加密的登录信息文件不完整')
    nonce, ct, tag = data[:16], data[16:-32], data[-32:]
    if not hmac.compare_digest(tag, _mac_hmac(key[16:] + nonce, aad + ct)):
        raise OSError('登录信息校验失败（文件被改过，或者是别的 Mac 上保存的）')
    return sysenv.stream_xor(key, nonce, ct)


# ---------------------------------------------------------------- 文件
def write(path, data):
    """加密后写入（先写临时文件再替换，写到一半断电也不会坏）。"""
    blob = protect(data)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with _lock:
        with open(tmp, 'wb') as f:
            f.write(blob)
        os.replace(tmp, path)


def read(path):
    """读出并解密；文件不存在、解不开（换了电脑 / 换了系统用户）返回 None。"""
    try:
        with open(path, 'rb') as f:
            blob = f.read()
        return unprotect(blob)
    except (OSError, ValueError):
        return None


def write_json(path, obj):
    write(path, json.dumps(obj, ensure_ascii=False).encode('utf-8'))


def read_json(path, default=None):
    data = read(path)
    if data is None:
        return default
    try:
        return json.loads(data.decode('utf-8'))
    except ValueError:
        return default


def remove(path):
    for p in (path, path + '.tmp'):
        try:
            os.remove(p)
        except OSError:
            pass


# ---------------------------------------------------------------- Cookie（Netscape 格式的文本 <-> Cookie 对象）
_HEADER = '# Netscape HTTP Cookie File\n'


def parse_cookies(text):
    """Netscape 格式（浏览器扩展导出的 cookies.txt）→ Cookie 列表。
    兼容没有文件头、Windows 换行、UTF-8 BOM、#HttpOnly_ 前缀；格式不对的行跳过。"""
    out = []
    for line in text.lstrip(chr(0xFEFF)).replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        http_only = line.startswith('#HttpOnly_')
        if http_only:
            line = line[len('#HttpOnly_'):]
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        parts = line.split('\t')
        if len(parts) == 6:             # 值为空的 cookie：名字在最后一列
            parts.append('')
        if len(parts) != 7:
            continue
        domain, domain_specified, path, secure, expires, name, value = parts
        if not name:                    # 旧浏览器的写法：只有值没有名字
            name, value = value, None
        try:
            exp = int(float(expires)) if expires.strip() else None
        except ValueError:
            exp = None
        out.append(http.cookiejar.Cookie(
            0, name, value, None, False, domain, domain_specified.upper() == 'TRUE', domain.startswith('.'),
            path, True, secure.upper() == 'TRUE', exp or None, not exp, None, None,
            {'HttpOnly': None} if http_only else {}))
    return out


def dump_cookies(cookies):
    lines = [_HEADER, '# 由链接解析下载器保存\n\n']
    for c in cookies:
        name, value = (c.name, c.value) if c.value is not None else ('', c.name)
        prefix = '#HttpOnly_' if c.has_nonstandard_attr('HttpOnly') else ''
        lines.append('\t'.join((
            prefix + c.domain, 'TRUE' if c.domain.startswith('.') else 'FALSE', c.path or '/',
            'TRUE' if c.secure else 'FALSE', str(int(c.expires)) if c.expires else '0', name, value or '')) + '\n')
    return ''.join(lines)


_cookie_cache = {}          # 路径 -> (修改时间, Cookie 列表)


def load_cookies(path):
    """读加密保存的 Cookie（按文件修改时间缓存，避免每次解析 / 下载都解密一遍）。"""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        _cookie_cache.pop(path, None)
        return []
    cached = _cookie_cache.get(path)
    if not cached or cached[0] != mtime:
        data = read(path)
        cached = (mtime, parse_cookies(data.decode('utf-8', 'replace')) if data else [])
        _cookie_cache[path] = cached
    return list(cached[1])


def save_cookies(path, cookies):
    write(path, dump_cookies(cookies).encode('utf-8'))
    _cookie_cache.pop(path, None)


def forget(path):
    _cookie_cache.pop(path, None)


def import_plain_cookies(txt_path, bin_path):
    """把明文的 cookies.txt 加密保存成 bin_path，然后删掉明文文件。返回导入了多少条。
    读不出来返回 -1、里面没有 cookie 返回 0，这两种情况文件都留着不动；加密失败抛 OSError（明文也留着）。"""
    try:
        with open(txt_path, 'rb') as f:
            cookies = parse_cookies(f.read().decode('utf-8-sig', 'replace'))
    except OSError:
        return -1
    if not cookies:
        return 0
    try:
        st = os.stat(txt_path)
    except OSError:
        st = None
    save_cookies(bin_path, cookies)
    try:
        if st is not None:      # 保留原来的时间：界面上显示的「几天前导入」不会因为加密了一下就变成今天
            os.utime(bin_path, (st.st_atime, st.st_mtime))
        os.remove(txt_path)
    except OSError:
        pass
    return len(cookies)
