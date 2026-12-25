"""校验冲突自动解决脚本不会因行去重而吞掉定义块里的代码。"""

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "sync" / "resolve_conflict_file.py"


def _load_resolver():
    spec = importlib.util.spec_from_file_location("resolve_conflict_file", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_union_keeps_duplicate_lines_of_different_definition_blocks():
    resolver = _load_resolver()
    ours = [
        "    def refresh_netdisk_tokens(self):\n",
        "        if ready:\n",
        "            self.refresh()\n",
        "        return None\n",
    ]
    theirs = [
        "    def _recover_site_icon(self, site_id):\n",
        "        if ready:\n",
        "            self.recover(site_id)\n",
        "        return None\n",
    ]

    merged = resolver.union(ours, theirs)

    assert merged == ours + ["\n"] + theirs


def test_resolve_writes_both_sides_of_definition_conflict(tmp_path):
    resolver = _load_resolver()
    conflict = "class Demo:\n" + "".join([
        "<<<<<<< HEAD\n",
        "    def alpha(self):\n",
        "        if self.ok:\n",
        "            return 1\n",
        "        return 0\n",
        "=======\n",
        "    def beta(self):\n",
        "        if self.ok:\n",
        "            return 2\n",
        "        return 0\n",
        ">>>>>>> upstream\n",
    ])
    target = tmp_path / "demo.py"
    target.write_text(conflict, encoding="utf-8")

    assert resolver.resolve(str(target)) == 0

    resolved = target.read_text(encoding="utf-8")
    assert resolved == (
        "class Demo:\n"
        "    def alpha(self):\n"
        "        if self.ok:\n"
        "            return 1\n"
        "        return 0\n"
        "\n"
        "    def beta(self):\n"
        "        if self.ok:\n"
        "            return 2\n"
        "        return 0\n"
    )
    compile(resolved, "demo.py", "exec")
