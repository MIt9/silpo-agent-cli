"""Update the installed CLI using the tool that manages its environment."""

import json
import subprocess
import sys
from importlib.metadata import distribution
from pathlib import Path


def update_cli(print_fn=print) -> int:
    dist = distribution("silpo-agent-cli")
    direct_url = dist.read_text("direct_url.json")
    if direct_url:
        try:
            source = json.loads(direct_url)
        except ValueError:
            source = {}
        if source.get("dir_info", {}).get("editable"):
            print_fn("This is an editable installation. Update the source checkout instead.")
        else:
            print_fn("This installation has a custom source. Update it using the original install command.")
        return 1

    prefix = Path(sys.prefix)
    if (prefix / "pipx_metadata.json").is_file():
        command = ["pipx", "upgrade", "silpo-agent-cli"]
    elif (prefix / "uv-receipt.toml").is_file():
        command = ["uv", "tool", "upgrade", "silpo-agent-cli"]
    elif "uv" in prefix.parts and "archive-v0" in prefix.parts:
        print_fn("This is a temporary uvx environment. Run 'uvx --refresh --from silpo-agent-cli silpo-agent' to refresh it.")
        return 1
    elif (dist.read_text("INSTALLER") or "").strip() == "pip":
        command = [sys.executable, "-m", "pip", "install", "--upgrade", "silpo-agent-cli"]
    else:
        print_fn("Cannot determine how this installation is managed. Update it using its original package manager.")
        return 1

    print_fn("Updating silpo-agent-cli…")
    try:
        result = subprocess.run(command, check=False)
    except OSError as exc:
        print_fn(f"Could not run the update: {exc}")
        return 1
    if result.returncode:
        print_fn(f"Update failed (exit code {result.returncode}).")
        return result.returncode if result.returncode > 0 else 1
    print_fn("Update completed. Run 'silpo-agent --version' to check the installed version.")
    return 0
