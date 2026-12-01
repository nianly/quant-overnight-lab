"""Read paper work or submit one typed action from a bot's authorized environment."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


ROLE_TOKENS = {
    "laopan": "SPIDER_LAOPAN_TOKEN",
    "telegram": "SPIDER_TG_AGENT_TOKEN",
    "coco": "SPIDER_COCO_TOKEN",
}


def role_settings(role: str) -> dict[str, str]:
    """Read just the requested role and base address from the local desk config."""
    allowed = {"SPIDER_PAPER_API_BASE", ROLE_TOKENS[role]}
    env_file = Path(__file__).resolve().parent.parent / ".env"
    if not env_file.is_file():
        return {}
    return {
        key: value.strip().strip('"').strip("'")
        for line in env_file.read_text(encoding="utf-8").splitlines()
        for key, separator, value in [line.strip().partition("=")]
        if separator and key in allowed
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=tuple(ROLE_TOKENS), help="use this role's credentials on the desk host")
    parser.add_argument("command", choices=("work", "submit", "notifications", "listen"))
    parser.add_argument("action_file", nargs="?", default="-", help="action JSON file or '-' for stdin")
    args = parser.parse_args()
    settings = role_settings(args.role) if args.role else {}
    base_url = os.environ.get(
        "SPIDER_PAPER_API_BASE", settings.get("SPIDER_PAPER_API_BASE", "http://127.0.0.1:18878"),
    ).rstrip("/")
    parsed = urlsplit(base_url)
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        parser.error("SPIDER_PAPER_API_BASE must be a service URL")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
    ):
        parser.error("use the local loopback or a private HTTPS endpoint")
    token = os.environ.get("SPIDER_PAPER_BOT_TOKEN", settings.get(ROLE_TOKENS.get(args.role, ""), "")).strip()
    if not token:
        parser.error("SPIDER_PAPER_BOT_TOKEN is required")
    route, data = "/api/paper/work", None
    if args.command == "notifications":
        route = "/api/paper/tg/notifications"
    elif args.command == "listen":
        route = "/api/paper/tg/stream"
    elif args.command == "submit":
        route = "/api/paper/actions"
        action = json.load(sys.stdin) if args.action_file == "-" else json.loads(Path(args.action_file).read_text(encoding="utf-8"))
        data = json.dumps(action, ensure_ascii=False).encode("utf-8")
    request = Request(base_url + route, data=data, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
    })
    try:
        if args.command == "listen":
            with build_opener(NoRedirect()).open(request, timeout=60) as stream:
                for raw_line in stream:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if line.startswith("data: "):
                        print(line[6:], flush=True)
            return 0
        with build_opener(NoRedirect()).open(request, timeout=15) as result:
            print(json.dumps(json.load(result), ensure_ascii=False))
    except HTTPError as exc:
        print(exc.read().decode("utf-8", errors="replace"), file=sys.stderr)
        return 1
    except URLError as exc:
        print(f"Cannot reach paper desk: {exc.reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
