"""Worker-owned operational logs. The supervisor holds a separate startup file."""
from __future__ import annotations

import os
import stat
from logging.handlers import RotatingFileHandler
from pathlib import Path


class ShopLog(RotatingFileHandler):
    def __init__(self, directory, *, maximum=32 * 1024 * 1024):
        path = Path(directory) / 'bot.log'
        super().__init__(path, maxBytes=maximum, backupCount=3, encoding='utf-8')
        self.namer = lambda name: name.replace('bot.log.', 'bot.log.roll.')

    def _open(self):
        def opener(path, flags):
            fd = os.open(path, flags | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            try:
                info = os.fstat(fd)
                path_info = os.lstat(path)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or getattr(path_info, 'st_file_attributes', 0) & 0x400
                        or not os.path.samestat(info, path_info)):
                    raise OSError('unsafe log destination')
                return fd
            except BaseException:
                os.close(fd)
                raise
        return open(self.baseFilename, mode='a', encoding='utf-8', opener=opener)

    def doRollover(self):
        try:
            super().doRollover()
        except OSError:
            # On Windows a concurrent reader can briefly deny the rename. Keep
            # writing and attempt rotation again on the next record.
            if self.stream is None:
                self.stream = self._open()
