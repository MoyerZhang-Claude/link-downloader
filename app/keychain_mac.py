"""macOS 的登录信息加密：借用系统钥匙串（Keychain）里的通用密码条目。

为什么要这么绕：Windows 上可以用 DPAPI（一个 API 就完事），macOS 上等价的东西只有 Security.framework。
这里不引入 pyobjc / cryptography，直接调系统自带的 /usr/bin/security 命令：
- 写：security add-generic-password -U（同一个 service + account 存在就覆盖）
- 读：security find-generic-password -w

数据本身先 base64（钥匙串里存的是文本），超过命令行长度上限时按 30KB 分块存成
`<account>.0`、`<account>.1`……再存一个 `<account>.n` 记录块数。

同一台机器、同一个用户才能读；换用户 / 换机器解不开，行为和 Windows 的 DPAPI 一致。
第一次从别的程序访问时系统可能弹一次「允许访问钥匙串」，点「始终允许」即可。
"""
import base64
import hashlib
import subprocess
import sys

SERVICE = 'VideoDownloader.App'
_SECURITY = '/usr/bin/security'
_CHUNK = 30000              # 单个命令行参数的字符数（远小于 ARG_MAX，留足余量）


def available():
    """钥匙串能不能用：系统里有 security 命令就算能用（真正锁着会在读写时报错）。"""
    return sys.platform == 'darwin' and _security_exists()


def _security_exists():
    import os
    return os.path.isfile(_SECURITY) and os.access(_SECURITY, os.X_OK)


def _account(ident):
    """每个文件一个独立条目：用路径的 sha256 做 account，避免路径里有奇怪字符。"""
    raw = str(ident or '').encode('utf-8', 'replace')
    return base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode('ascii').rstrip('=')[:43]


def _run(args, timeout=10):
    try:
        return subprocess.run([_SECURITY] + args, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        raise OSError(f'钥匙串不可用：{e}') from None


def _add(account, value):
    # -U 已存在就更新；-T 允许 security 自己访问，避免每次读都弹窗
    r = _run(['add-generic-password', '-U', '-s', SERVICE, '-a', account, '-w', value,
              '-T', _SECURITY])
    if r.returncode != 0:
        msg = (r.stderr or b'').decode('utf-8', 'replace').strip()
        raise OSError(f'保存到钥匙串失败：{msg or r.returncode}')


def _get(account):
    r = _run(['find-generic-password', '-s', SERVICE, '-a', account, '-w'])
    if r.returncode == 44:                  # errSecItemNotFound
        return None
    if r.returncode != 0:
        msg = (r.stderr or b'').decode('utf-8', 'replace').strip()
        raise OSError(f'从钥匙串读取失败：{msg or r.returncode}')
    return (r.stdout or b'').decode('utf-8', 'replace').rstrip('\n')


def _delete(account):
    _run(['delete-generic-password', '-s', SERVICE, '-a', account])


def protect(data, ident=''):
    """加密（其实是由系统钥匙串保管）。返回直接写盘的那 4 字节标记 + 物品引用。"""
    b64 = base64.b64encode(bytes(data)).decode('ascii')
    account = _account(ident)
    chunks = [b64[i:i + _CHUNK] for i in range(0, len(b64), _CHUNK)] or ['']
    for i, chunk in enumerate(chunks):
        _add(f'{account}.{i}', chunk)
    _add(f'{account}.n', str(len(chunks)))
    # 上一次的块可能比这次多：删掉多余的，免得解出来还是旧数据
    for i in range(len(chunks), len(chunks) + 8):
        try:
            _delete(f'{account}.{i}')
        except OSError:
            break
    return b'VDSK'                       # 标记：钥匙串保管


def unprotect(blob, ident=''):
    data = bytes(blob[4:])
    account = _account(ident)
    count_text = _get(f'{account}.n')
    if count_text is None:
        # 没有分块记录：兼容早期只写了一块的情况
        one = _get(account)
        if one is None:
            raise OSError('钥匙串里没有这条登录信息（可能换了电脑或换了系统用户）')
        return base64.b64decode(one)
    count = int(count_text or '0')
    parts = []
    for i in range(max(1, count)):
        chunk = _get(f'{account}.{i}')
        if chunk is None:
            raise OSError('钥匙串里的登录信息不完整')
        parts.append(chunk)
    return base64.b64decode(''.join(parts))
