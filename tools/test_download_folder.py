import os
import unittest
from unittest.mock import patch

from app import config


class DownloadFolderTests(unittest.TestCase):
    def test_missing_windows_api(self):
        with patch.object(config.sys, 'platform', 'win32'), \
                patch('ctypes.WinDLL', create=True, side_effect=OSError):
            self.assertEqual(config.downloads_folder(), os.path.join(os.path.expanduser('~'), 'Downloads'))

    def test_follow_default_only(self):
        old = config._LEGACY_DOWNLOAD_DIR
        moved = r'D:\下载\链接解析下载器'
        custom = r'E:\视频'
        with patch.object(config.sys, 'platform', 'win32'), \
                patch.object(config, 'DEFAULT_DOWNLOAD_DIR', moved), \
                patch.object(config, 'read_json') as read:
            read.return_value = dict(download_dir=old)
            settings = config.Settings.load()
            self.assertEqual(settings.download_dir, moved)
            read.return_value = dict(download_dir=custom)
            self.assertEqual(config.Settings.load().download_dir, custom)
            with patch.object(config, 'DEFAULT_DOWNLOAD_DIR', r'F:\下载\链接解析下载器'):
                read.return_value = dict(download_dir=moved, extra=settings.extra.copy())
                self.assertEqual(config.Settings.load().download_dir, config.DEFAULT_DOWNLOAD_DIR)
                read.return_value = dict(download_dir=old, extra=settings.extra.copy())
                self.assertEqual(config.Settings.load().download_dir, old)
