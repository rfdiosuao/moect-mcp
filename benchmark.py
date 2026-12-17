"""Repeatable 200k-message benchmark. No personal snapshot access."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from statistics import median
from time import perf_counter

from mcp_server import create_server
from test_history import make_archive


def main():
    with TemporaryDirectory() as folder:
        home = Path(folder)
        make_archive(home / "synthetic", n=50000)
        (home / "config.json").write_text(json.dumps({
            "library": {"root": str(home / "synthetic")}
        }), encoding="utf8")
        run = create_server(home)._tool_manager.get_tool("analyze_history").fn
        counts = run(refresh_first=False)
        matches = run(refresh_first=False, revision=counts["revision"],
                      keywords=["price", "价格", "你好"], samples=1)
        assert counts["messages"] == matches["matched"] == 200000
        assert matches["by_keyword"] == {"price": 200000, "价格": 100000, "你好": 0}
        warm = []
        for _ in range(15):
            start = perf_counter()
            same = run(revision=counts["revision"], keywords=["price", "价格", "你好"], samples=1)
            warm.append((perf_counter()-start)*1000)
            assert same["cached"] and same["by_keyword"] == matches["by_keyword"]
        print(f"200000 rows | build + count {counts['analysis_ms']} ms | "
              f"first indexed query {matches['analysis_ms']} ms | repeat median {median(warm):.2f} ms")


if __name__ == "__main__":
    main()
