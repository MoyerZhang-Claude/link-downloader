"""几份离线测试共用的小工具（自己不是测试）。"""
import atexit
import functools
import importlib.util
import os
import re
import shutil
import sys
import tempfile
import traceback
import unittest

if os.environ.get('VD_BARE'):
    # 装作没装这些：GitHub 上有一项（Linux）只装了解析用的。用到它们又没写 @needs 的测试，在这里先露馅（release_check.py 会这样跑一遍）
    sys.modules.update(dict.fromkeys(('PySide6', 'shiboken6', 'zxingcpp', 'segno', 'PyInstaller', 'fontTools')))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXE = '.exe' if os.name == 'nt' else ''      # 和 app/config.py 的 exe_name 一样（这里还不能导入 app）
PROGRAMS = {'ffmpeg': os.path.join(ROOT, 'ffmpeg', 'ffmpeg' + EXE), 'node': shutil.which('node') or r'D:\AI\nodejs\node.exe'}
BRIDGE = os.path.join(ROOT, 'android', 'app', 'src', 'main', 'python')       # 手机版的 Python（android_bridge、cloud_bridge）
_box = None


def sandbox():
    """把数据文件夹换成临时的（不碰本机的设置、历史、登录），跑完自己删掉。返回这个文件夹。
    要在 import app 之前调用：app/config.py 一导入，数据文件夹就定下来了。一个进程里只建一次，几份测试一起跑也用同一个"""
    global _box
    if _box is None:
        _box = tempfile.mkdtemp(prefix='vd-test-')
        atexit.register(shutil.rmtree, _box, True)
        os.environ['APPDATA'] = _box
        if ROOT not in sys.path:
            sys.path.insert(0, ROOT)
        # 项目文件夹里可能有旧版留下的数据。数据文件夹是空的，config.py 就会去那里搬；B站 登录的旧文件搬完还会删掉。
        # 先放一份空的设置，再让它别看那个地方
        os.mkdir(os.path.join(_box, 'VideoDownloader'))
        with open(os.path.join(_box, 'VideoDownloader', 'config.json'), 'w', encoding='utf-8') as f:
            f.write('{}')
        from app import bilibili
        bilibili._OLD_PATHS = [p for p in bilibili._OLD_PATHS if p.startswith(_box)]
    return _box


def needs(*mods):
    """没装这些包就跳过这个测试（GitHub 上的自动检查不是每一项都装齐了依赖）。发布前检查（VD_FULL）里少了就算没过"""
    missing = [m for m in mods if not importlib.util.find_spec(m)]
    if missing and os.environ.get('VD_FULL'):
        raise ModuleNotFoundError('没装 ' + '、'.join(missing))
    return unittest.skipIf(missing, '没装 ' + '、'.join(missing))


def needs_program(name):
    """要用到 ffmpeg、node 的测试（在哪见 PROGRAMS），没有就跳过。发布前检查（VD_FULL）里少了就算没过，除非说好了没有（VD_WITHOUT）"""
    paths = [PROGRAMS[name]]
    if name == 'ffmpeg':
        paths.append(os.path.join(ROOT, 'ffmpeg', 'ffprobe' + EXE))
    missing = [p for p in paths if not os.path.isfile(p)]
    have = not missing
    if not have and os.environ.get('VD_FULL') and os.environ.get('VD_WITHOUT') != name:
        raise FileNotFoundError('没有 ' + '、'.join(missing))
    return unittest.skipUnless(have, f'没有 {name}')


def known_bug(item, looks):
    """还没修的毛病：这条测试现在一定不过，而且是 looks（正则）说的那种不过。item = 2.9.0 任务书里的编号。

    结果里算 expected failures，不影响整份测试通过。修好以后会报 UNEXPECTED SUCCESS、整份测试不过：
    去掉这个标记，它就成了普通的回归测试。
    不过的样子变了（改了函数名、测试自己坏了）也一样报出来，免得被当成「毛病还在」混过去。"""
    def mark(fn):
        @functools.wraps(fn)
        def run(self):
            try:
                fn(self)
            except unittest.SkipTest:
                raise
            except AssertionError as e:
                if re.search(looks, str(e), re.S):
                    raise                       # 还是那个毛病
                why = f'不过的样子变了，不是原来的「{looks}」：\n{traceback.format_exc()}'
            except Exception:  # noqa: BLE001 - 测试自己出错，不能算「毛病还在」
                why = '测试自己出错了：\n' + traceback.format_exc()
            else:
                why = '已经好了：去掉 @known_bug'
            print(f'\n[{item}] {self.id()} {why}', file=sys.stderr)
        return unittest.expectedFailure(run)
    return mark


class CheckedResult(unittest.TextTestResult):
    def addSuccess(self, test):
        super().addSuccess(test)
        case = '.'.join(test.id().split('.')[-2:])
        if case in os.environ.get('VD_REQUIRED', '').split():
            self.stream.writeln(f'VD-OK {case}')


class CheckedRunner(unittest.TextTestRunner):
    resultclass = CheckedResult
