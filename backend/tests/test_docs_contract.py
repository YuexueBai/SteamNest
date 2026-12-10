"""文档契约回归：把 docs/AGENTS 中的约定变成可执行检查。

覆盖：
1. `.env.example` 中声明的变量必须在 `backend/app/core/config.py` 中存在；
2. README 里内联代码中的 API 路径必须注册在 FastAPI OpenAPI 中；
3. 活跃文档不得再出现已下线/已重命名的术语；
4. Markdown 本地相对链接必须可解析；
5. `AGENTS.md` 保持精简（< 100 行）。

注意：本测试只覆盖 `.env.example` 中出现、且由 `config.py` 读取的变量。
少数部署级变量（`AVATAR_*`、`WEB_CONCURRENCY` 等）由 Compose 或 `avatar_store` /
`database` 直接读取，不在本契约范围内。
"""

from __future__ import annotations

import ast
from pathlib import Path
import re
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import main  # noqa: E402

# Compose 层使用的变量，由 docker-compose 读取，不进入 config.py。
COMPOSE_ONLY_ENV_KEYS = frozenset({"STEAMNEST_HTTP_PORT"})

# 已经下线或重命名的术语。
BANNED_TERMS = (
    "routers/steam.py",
    "routers/admin.py",
    "clientjstoken",
    "sendgift",
    "out_of_stock",
    "available_gifts",
    "free_mode",
    "friend_duration_restricted",
)

ACTIVE_DOCS = (
    REPO_ROOT / "README.md",
    REPO_ROOT / "AGENTS.md",
    *sorted((REPO_ROOT / "docs").rglob("*.md")),
    *sorted((REPO_ROOT / "design").rglob("*.md")),
)

API_PREFIXES = ("/auth", "/steam", "/payments", "/admin", "/system", "/features", "/health")

# 文档里作为目录/代理前缀提到的裸路径，不对应具体端点。
BARE_PREFIXES = frozenset({"/auth", "/steam", "/payments", "/admin", "/system"})


def _env_example_keys() -> set[str]:
    keys: set[str] = set()
    for raw_line in (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        keys.add(line.split("=", 1)[0].strip())
    return keys


def _config_names() -> set[str]:
    tree = ast.parse((BACKEND_DIR / "app" / "core" / "config.py").read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id.isupper():
                    names.add(target.id)
    return names


def _normalize_path(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


def _openapi_paths() -> set[str]:
    return {_normalize_path(path) for path in main.app.openapi()["paths"]}


def _inline_code_spans(text: str) -> list[str]:
    # 先移除 ``` 围栏块，避免围栏与单反引号错配导致后续扫描整体偏移。
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    return re.findall(r"`([^`]+)`", text)


def _expand_pipe_alternatives(token: str) -> set[str]:
    """把 `/orders/{id}/gift|cancel` 展开为 gift 与 cancel 两个路径。"""
    expanded: set[str] = set()
    for match in re.finditer(r"(/[A-Za-z0-9_\-{}/.]+)\|([A-Za-z0-9_\-/]+)", token):
        base, alternative = match.group(1), match.group(2)
        expanded.add(base)
        expanded.add(base.rsplit("/", 1)[0] + "/" + alternative)
    return expanded


def _markdown_api_paths(text: str) -> set[str]:
    paths: set[str] = set()
    for token in _inline_code_spans(text):
        candidates = _expand_pipe_alternatives(token)
        for part in re.split(r"[\s|]+", token):
            candidates.update(re.findall(r"/[A-Za-z0-9_\-{}./]+", part))
        for candidate in candidates:
            path = candidate.split("?", 1)[0].rstrip(".,;)")
            if not path or path.endswith("/") or "*" in path:
                continue
            if path.rstrip("/") in BARE_PREFIXES:
                continue
            if not any(path == prefix or path.startswith(prefix + "/") for prefix in API_PREFIXES):
                continue
            paths.add(_normalize_path(path))
    return paths


def _markdown_links(text: str) -> list[str]:
    return [match.group(1).split("#", 1)[0] for match in re.finditer(r"\[[^\]]*\]\(([^)]+)\)", text)]


class DocsContractTests(unittest.TestCase):
    def test_env_example_keys_exist_in_config(self) -> None:
        unknown = _env_example_keys() - _config_names() - COMPOSE_ONLY_ENV_KEYS
        self.assertEqual(set(), unknown, f".env.example 出现未在 config.py 声明的变量: {sorted(unknown)}")

    def test_readme_api_paths_exist_in_openapi(self) -> None:
        declared = _markdown_api_paths((REPO_ROOT / "README.md").read_text(encoding="utf-8"))
        # 防止提取逻辑再次退化为零路径的“空通过”。
        self.assertGreaterEqual(len(declared), 20, f"README API 路径提取过少: {sorted(declared)}")
        missing = declared - _openapi_paths()
        self.assertEqual(set(), missing, f"README 中的 API 路径未注册: {sorted(missing)}")

    def test_active_docs_do_not_mention_removed_terms(self) -> None:
        violations: list[str] = []
        for path in ACTIVE_DOCS:
            text = path.read_text(encoding="utf-8")
            for term in BANNED_TERMS:
                if term in text:
                    violations.append(f"{path.relative_to(REPO_ROOT)}: {term}")
        self.assertEqual([], violations, "活跃文档出现已下线术语: " + ", ".join(violations))

    def test_markdown_relative_links_resolve(self) -> None:
        broken: list[str] = []
        for path in ACTIVE_DOCS:
            for target in _markdown_links(path.read_text(encoding="utf-8")):
                if not target or target.startswith(("http://", "https://", "mailto:", "file:")):
                    continue
                if not (path.parent / target).resolve().exists():
                    broken.append(f"{path.relative_to(REPO_ROOT)} -> {target}")
        self.assertEqual([], broken, "Markdown 本地链接失效: " + ", ".join(broken))

    def test_agents_md_stays_compact(self) -> None:
        lines = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8").splitlines()
        self.assertLess(len(lines), 100, "AGENTS.md 超过 100 行，应先压缩再新增规则")


if __name__ == "__main__":
    unittest.main()
