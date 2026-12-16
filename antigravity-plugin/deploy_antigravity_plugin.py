"""Deploy Antigravity MCP App plugin from authoritative source to ~/.gemini/config/plugins/agent-usage-hub."""
from __future__ import annotations

import json
import os
import shutil
import sys
import urllib.request
from pathlib import Path

SRC = Path(__file__).resolve().parent
REPO_ROOT = SRC.parent
DST = Path.home() / ".gemini" / "config" / "plugins" / "agent-usage-hub"
SKILL_SRC = Path(os.environ.get("USAGE_HUB_SKILL_SRC") or (SRC / "skills" / "usage-hub"))

FILES = [
    "plugin.json",
    "assets/logo.svg",
    "bin/server.py",
    "bin/dashboard.html",
]

SKILL_FILES = [
    "SKILL.md",
    "scripts/usage_hub_cli.py",
]


def _refresh_mcp_server() -> None:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    if not addr or not csrf:
        return
    req = urllib.request.Request(
        f"http://{addr}/exa.language_server_pb.LanguageServerService/RefreshMcpServers",
        data=json.dumps({"serverName": "agent-usage-hub_agent_usage_hub"}).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-codeium-csrf-token": csrf},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            print(f"Refreshed MCP server agent-usage-hub_agent_usage_hub (HTTP {resp.status})")
    except Exception as exc:
        print(f"Warning: RefreshMcpServers failed ({exc})")


def main() -> None:
    for rel in FILES:
        s = SRC / rel
        if not s.is_file():
            raise FileNotFoundError(f"Missing build artifact: {s}")
        d = DST / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(s, d)
        print(f"Deployed {rel} -> {d}")

    # Materialize localized mcp_config.json only in the user's local plugin installation
    mcp_template = json.loads((SRC / "mcp_config.json").read_text(encoding="utf-8"))
    srv = mcp_template.get("mcpServers", {}).get("agent_usage_hub", {})
    srv["command"] = sys.executable
    srv.setdefault("env", {})["AGENT_USAGE_HUB_APP_DIR"] = str(REPO_ROOT)
    (DST / "mcp_config.json").write_text(
        json.dumps(mcp_template, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"Deployed mcp_config.json -> {DST / 'mcp_config.json'}")

    stale_sidecars = DST / "sidecars"
    if stale_sidecars.exists():
        shutil.rmtree(stale_sidecars, ignore_errors=True)
        print(f"Cleaned redundant sidecars dir -> {stale_sidecars}")

    if SKILL_SRC.is_dir():
        for rel in SKILL_FILES:
            s = SKILL_SRC / rel
            if s.is_file():
                d = DST / "skills" / "usage-hub" / rel
                d.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(s, d)
                print(f"Deployed skill/{rel} -> {d}")
    _refresh_mcp_server()
    print(f"Done. Plugin root: {DST}")


if __name__ == "__main__":
    main()
