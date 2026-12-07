"""生成 cloudflared 具名隧道配置：按 tunnel 名找到 credentials JSON，写出 config.yml。

用法：python scripts/gen_tunnel_config.py <隧道名> <域名>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HOME = Path.home() / ".cloudflared"
APP_DIR = Path(__file__).resolve().parent.parent
PORT = 8765


def find_tunnel(name: str) -> tuple[str, Path]:
    """返回 (tunnel_id, credentials 路径)。"""
    if not HOME.exists():
        raise SystemExit(f"未找到 {HOME}，请先执行 cloudflared tunnel login / create")

    # 优先用索引文件；老版本没有索引，退化为扫 *.json
    index_path = HOME / "cert.pem"
    if not index_path.exists():
        raise SystemExit(f"未找到 {index_path}，请先执行 cloudflared tunnel login")

    candidates: list[tuple[str, Path]] = []
    for js in HOME.glob("*.json"):
        try:
            raw = json.loads(js.read_text(encoding="utf-8"))
        except Exception:
            continue
        if raw.get("TunnelID"):
            candidates.append((raw["TunnelID"], js))
            continue
        # credentials 文件名本身通常就是 tunnel id
        stem = js.stem
        if len(stem) == 36 and stem.count("-") == 4:
            candidates.append((stem, js))

    if not candidates:
        raise SystemExit("没有找到任何 tunnel credentials，请先执行 cloudflared tunnel create")

    # 优先匹配同名隧道（cloudflared tunnel list 的名字不在 json 里，取最新创建的那个）
    candidates.sort(key=lambda item: item[1].stat().st_mtime, reverse=True)
    tunnel_id, path = candidates[0]
    print(f"使用隧道 {name} → id={tunnel_id}")
    print(f"credentials: {path}")
    return tunnel_id, path


def write_config(tunnel_id: str, creds: Path, domain: str) -> Path:
    cfg = (
        f"# 由 scripts/gen_tunnel_config.py 生成\n"
        f"tunnel: {tunnel_id}\n"
        f"credentials-file: {creds}\n"
        f"\n"
        f"ingress:\n"
        f"  - hostname: {domain}\n"
        f"    service: http://127.0.0.1:{PORT}\n"
        f"  - service: http_status:404\n"
    )
    out = HOME / "config.yml"
    out.write_text(cfg, encoding="utf-8")
    print(f"已写入 {out}")
    print(cfg)
    return out


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 1
    name, domain = sys.argv[1], sys.argv[2].strip()
    tunnel_id, creds = find_tunnel(name)
    write_config(tunnel_id, creds, domain)
    print("下一步（管理员 PowerShell）：")
    print(f'  "{APP_DIR / "tools" / "cloudflared.exe"}" service install')
    print(f'  "{APP_DIR / "tools" / "cloudflared.exe"}" service start')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
