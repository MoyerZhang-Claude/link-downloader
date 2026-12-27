import re

APP_NAME = '链接解析下载器'
APP_VERSION = '2.9.8'
VERSION_PATTERN = r'\d+(?:\.\d+)*(?:-preview\.[1-9]\d*)?'


def version_key(value):
    """同一版的预览版按序号递增，正式版排在所有预览版之后。"""
    base, _, preview = (value or '').partition('-preview.')
    return tuple(map(int, re.findall(r'\d+', base))), not preview, int(preview) if preview.isdecimal() else 0
