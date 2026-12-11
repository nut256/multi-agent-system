"""测试用的钥匙串后端：存在 FAKE_KEYRING_FILE 指向的 JSON 文件里，子进程（运行器）也能读到。

用法：PYTHON_KEYRING_BACKEND=fake_keyring.FileKeyring，并把 tests 目录放进 PYTHONPATH。
"""

from __future__ import annotations

import json
import os

from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError


class FileKeyring(KeyringBackend):
    priority = 1

    def _load(self) -> dict:
        path = os.environ.get("FAKE_KEYRING_FILE", "")
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        with open(os.environ["FAKE_KEYRING_FILE"], "w", encoding="utf-8") as f:
            json.dump(data, f)

    def get_password(self, service, username):
        return self._load().get(f"{service}/{username}")

    def set_password(self, service, username, password):
        data = self._load()
        data[f"{service}/{username}"] = password
        self._save(data)

    def delete_password(self, service, username):
        data = self._load()
        if f"{service}/{username}" not in data:
            raise PasswordDeleteError(username)
        del data[f"{service}/{username}"]
        self._save(data)
