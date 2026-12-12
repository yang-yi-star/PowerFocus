"""Inspect the four Python components in the current kernel slot."""
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CURRENT = json.loads((REPO / "versions/current.json").read_text(encoding="utf-8-sig"))
ROOT = REPO / "versions" / CURRENT["version"]
NAMES = ["dependency_bootstrap.py", "engine_adapters.py", "kvrt_bundle.py", "security_scan.py"]

SYM = re.compile(r"^(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", re.MULTILINE)


def main() -> int:
    missing = False
    print(f"KERNEL={CURRENT['version']}")
    for name in NAMES:
        p = ROOT / name
        if not p.exists():
            print(f"{name}: 不存在")
            missing = True
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        syms = SYM.findall(text)
        print(f"{name:<26} {len(lines):>5} 行  {p.stat().st_size/1024:>6.1f} KB  符号 {len(syms)}")
        print("    " + "、".join(syms[:16]))
        if len(syms) > 16:
            print(f"    ... 另有 {len(syms)-16} 个")
        print()
    return int(missing)


if __name__ == "__main__":
    sys.exit(main())
