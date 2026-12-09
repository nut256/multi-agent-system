"""安全策略：.agent-hub/policy.json。

- sandbox：是否用 agent-hub 的沙箱运行 agent（默认开启；关闭后所有实例都无沙箱运行，只在排查问题时用）。
- network_allowed_domains：所有实例共用的放行域名（例如 PyPI）；每个实例自己的模型服务域名记在它的启动配置里。
- read_deny：所有实例都不能读的额外路径（在内置的 ~/.ssh、~/.aws 等之外）。

修改后运行 `agent-hub policy apply`：已有的沙箱配置会更新，运行中的实例立即按新的域名放行。
沙箱的具体规则见 sandbox.py。
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

POLICY_FILE = "policy.json"

DEFAULT_POLICY: dict[str, Any] = {
    "_说明": "agent 安全策略。修改后运行 `agent-hub policy apply`。每个实例的模型服务域名用 `agent-hub network` 管理。",
    "sandbox": True,
    "network_allowed_domains": [],
    "read_deny": [],
}


def load_policy(hub_dir: Path) -> dict[str, Any]:
    """读取策略文件；不存在则写入默认策略。缺失的键用默认值补齐（旧版本的 roles 等键被忽略）。"""
    path = hub_dir / POLICY_FILE
    if not path.exists():
        path.write_text(json.dumps(DEFAULT_POLICY, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return deepcopy(DEFAULT_POLICY)
    data = json.loads(path.read_text(encoding="utf-8"))
    policy = deepcopy(DEFAULT_POLICY)
    policy.update({k: v for k, v in data.items() if k in DEFAULT_POLICY})
    return policy
