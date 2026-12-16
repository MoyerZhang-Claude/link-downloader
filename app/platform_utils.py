"""Small desktop-platform helpers shared by the Windows and macOS front ends."""
import os
import subprocess
import sys


def executable_name(name):
    """Return the executable file name used by the current desktop platform."""
    return name + '.exe' if os.name == 'nt' and not name.endswith('.exe') else name


def open_path(path):
    """Open a file, directory, or URL with the user's default application."""
    if not path:
        return False
    try:
        if os.name == 'nt':
            os.startfile(path)  # noqa: S606 - user-requested local path
        else:
            opener = 'open' if sys.platform == 'darwin' else 'xdg-open'
            subprocess.Popen([opener, os.fspath(path)], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
        return True
    except OSError:
        return False


def reveal_path(path):
    """Reveal a file in Finder/Explorer, or open the nearest existing directory."""
    if not path:
        return False
    path = os.path.abspath(path)
    if os.path.isfile(path):
        if os.name == 'nt':
            subprocess.Popen(['explorer', '/select,', os.path.normpath(path)])
            return True
        if sys.platform == 'darwin':
            try:
                subprocess.Popen(['open', '-R', path], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
                return True
            except OSError:
                return False
        return open_path(os.path.dirname(path))
    if os.path.isdir(path):
        return open_path(path)
    parent = os.path.dirname(path)
    while parent and not os.path.isdir(parent) and os.path.dirname(parent) != parent:
        parent = os.path.dirname(parent)
    return open_path(parent) if parent and os.path.isdir(parent) else False


def move_to_trash(path):
    """Move a user-visible result to the native trash, without deleting it outright."""
    if os.name == 'nt':
        return False  # The existing Windows implementation in gdrive handles this case.
    if sys.platform == 'darwin':
        # AppleScript's Finder command uses the native Trash and supports undo.
        quoted = os.path.abspath(path).replace('\\', '\\\\').replace('"', '\\"')
        script = f'tell application "Finder" to delete (POSIX file "{quoted}" as alias)'
        try:
            return subprocess.run(['osascript', '-e', script], capture_output=True, timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    return False
