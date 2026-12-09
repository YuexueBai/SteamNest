"""文档契约回归：把 docs/AGENTS 中的约定变成可执行检查。

覆盖：
1. `.env.example` 中声明的变量必须在 `backend/app/config.py` 中存在；
2. README 里反引号包裹的 API 路径必须注册在 FastAPI OpenAPI 中；
3. 活跃文档不得再出现已下线/已重命名的术语；
4. Markdown 本地相对链接必须可解析；
5. `AGENTS.md` 保持精简（< 100 行）。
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

# 已经下线或重命名的术语；只扫活跃文档，历史事故报告中的历史描述也一并对齐。
BANNED_TERMS = (
    "routers/steam.py",
    "routers/admin.py",
    "clientjstoken",
    "sendgift",
    "out_of_stock",
    "available_gifts",
    "free_mode",
)

ACTIVE_DOCS = (
    Path("README.md"),
    Path("AGENTS.md"),
    *sorted(Path("docs").rglob("*.md")),
    *sorted(Path("design").rglob("*.md")),
)

API_PREFIXES = ("/auth", "/steam", "/payments", "/admin", "/system", "/features", "/health")


def _env_example_keys() -> set[str]:
    keys: set[str] = set()
    for raw_line in (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        keys.add(line.split("=", 1)[0].strip())
    return keys


def _config_names() -> set[str]:
    tree = ast.parse((BACKEND_DIR / "app" / "config.py").read_text(encoding="utf-8"))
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


def _markdown_api_paths(text: str) -> set[str]:
    paths: set[str] = set()
    for token in re.findall(r"`([^`]+)`", text):
        for part in re.split(r"[\s|]+", token):
            for candidate in re.findall(r"/[A-Za-z0-9_\-{}./]+", part):
                path = candidate.split("?", 1)[0].rstrip(".,;)")
                if "*" in path:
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
        missing = declared - _openapi_paths()
        self.assertEqual(set(), missing, f"README 中的 API 路径未注册: {sorted(missing)}")

    def test_active_docs_do_not_mention_removed_terms(self) -> None:
        violations: list[str] = []
        for relative in ACTIVE_DOCS:
            path = REPO_ROOT / relative
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            for term in BANNED_TERMS:
                if term in text:
                    violations.append(f"{relative}: {term}")
        self.assertEqual([], violations, "活跃文档出现已下线术语: " + ", ".join(violations))

    def test_markdown_relative_links_resolve(self) -> None:
        broken: list[str] = []
        for relative in ACTIVE_DOCS:
            path = REPO_ROOT / relative
            if not path.is_file():
                continue
            for target in _markdown_links(path.read_text(encoding="utf-8")):
                if not target or target.startswith(("http://", "https://", "mailto:", "file:")):
                    continue
                if not (path.parent / target).resolve().exists():
                    broken.append(f"{relative} -> {target}")
        self.assertEqual([], broken, "Markdown 本地链接失效: " + ", ".join(broken))

    def test_agents_md_stays_compact(self) -> None:
        lines = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8").splitlines()
        self.assertLess(len(lines), 100, "AGENTS.md 超过 100 行，应先压缩再新增规则")


if __name__ == "__main__":
    unittest.main()
