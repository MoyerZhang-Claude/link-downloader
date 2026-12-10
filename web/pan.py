"""JSON-lines bridge to the existing PanDL process."""

import itertools
import json
import logging
import subprocess
import threading
from concurrent.futures import Future, TimeoutError

log = logging.getLogger(__name__)


class PanError(RuntimeError):
    pass


class PanEngine:
    def __init__(self, binary, data_dir, download_dir, version):
        self.command = [str(binary), '-data', str(data_dir), '-download', str(download_dir),
                        '-app-version', version, '-non-interactive']
        self.process = None
        self.lock = threading.RLock()
        self.closed = False
        self.sequence = itertools.count(1)
        self.pending = {}

    def start(self):
        if self.closed:
            raise PanError('网盘引擎已关闭')
        if self.process and self.process.poll() is None:
            return self.process
        try:
            process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       text=True, encoding='utf-8', bufsize=1,
                                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except OSError as exc:
            raise PanError('网盘引擎尚未启动') from exc
        self.process = process
        threading.Thread(target=self.read, args=(process,), daemon=True, name='pan-rpc').start()
        return process

    def read(self, process):
        failure = '网盘引擎已退出'
        try:
            for line in process.stdout:
                message = json.loads(line)
                if message.get('event') == 'fatal':
                    failure = message['data']
                with self.lock:
                    future = self.pending.pop((process, message.get('id')), None)
                if future is None:
                    continue
                if message.get('error'):
                    future.set_exception(PanError(message['error']))
                else:
                    future.set_result(message.get('result'))
        except (OSError, ValueError):
            log.exception('读取网盘引擎响应失败')
        finally:
            process.stdout.close()
            with self.lock:
                for key in list(self.pending):
                    if key[0] is process:
                        self.pending.pop(key).set_exception(PanError(failure))

    def call(self, method, *, timeout=45, **params):
        future = Future()
        with self.lock:
            process = self.start()
            request_id = next(self.sequence)
            key = process, request_id
            self.pending[key] = future
            try:
                self.send(process, request_id, method, params)
            except OSError as exc:
                self.pending.pop(key, None)
                raise PanError('网盘引擎连接已关闭') from exc
        try:
            return future.result(timeout=timeout)
        except TimeoutError as exc:
            with self.lock:
                self.pending.pop(key, None)
                if not self.closed:
                    try:
                        self.send(process, 0, 'cancel', {'request': request_id})
                    except OSError:
                        pass
            raise PanError('网盘请求超时') from exc

    @staticmethod
    def send(process, request_id, method, params):
        process.stdin.write(json.dumps({'id': request_id, 'method': method, 'params': params}) + '\n')
        process.stdin.flush()

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            process = self.process
            if process is None:
                return
            if process.poll() is None:
                try:
                    self.send(process, 0, 'shutdown', {})
                except OSError:
                    pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        finally:
            process.stdin.close()
