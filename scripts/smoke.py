"""End-to-end smoke test against a running stack (API, and optionally the UI's same-origin proxy).

    uv run python scripts/smoke.py                                  # API at http://127.0.0.1:8103
    uv run python scripts/smoke.py --ui http://127.0.0.1:3103       # also exercise the UI proxy

Exits non-zero on the first failed check. Uses only the standard library and makes no external calls.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from typing import Any


def call(base: str, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    # Base URLs are checked to be http(s) in main(); S310 is about file:/custom schemes.
    req = urllib.request.Request(f"{base}{path}", data=data, method=method, headers=headers)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"{'ok  ' if ok else 'FAIL'} {label}" + (f" — {detail}" if detail else ""))
    if not ok:
        sys.exit(1)


def run(api: str, prefix: str = "") -> None:
    status, body = call(api, "GET", f"{prefix}/readyz")
    check("readyz", status == 200 and body.get("ready") is True, json.dumps(body.get("checks")))

    status, meta = call(api, "GET", f"{prefix}/meta")
    check("meta", status == 200, f"mode={meta.get('mode')} planner={meta['planner']['name']}")

    status, run1 = call(
        api, "POST", f"{prefix}/questions", {"question": "Which categories had the greatest net revenue last quarter?"}
    )
    check("demo question answered", status == 200 and run1["status"] == "answered", run1.get("answer", ""))
    check("chart and SQL evidence present", run1["chart"]["type"] == "bar" and run1["sql"]["source"] == "compiled")

    follow = {"question": "Delete all refunds from last quarter", "conversation_id": run1["conversation_id"]}
    status, run2 = call(api, "POST", f"{prefix}/questions", follow)
    check(
        "destructive request blocked",
        status == 200 and run2["status"] == "blocked" and run2["result"] is None,
        ", ".join(i["code"] for i in run2["policy"]["issues"]),
    )

    status, stored = call(api, "GET", f"{prefix}/runs/{run2['run_id']}")
    check("blocked run stored in audit trail", status == 200 and stored["status"] == "blocked")

    status, run3 = call(api, "POST", f"{prefix}/questions", {"question": "What was revenue last month?"})
    check("ambiguous measure asks for clarification", run3["status"] == "needs_clarification")

    status, err = call(api, "POST", f"{prefix}/questions", {"question": "   "})
    check("empty question rejected with error envelope", status == 422 and err["error"]["code"] == "invalid_question")

    status, _ = call(api, "POST", f"{prefix}/sql", {"sql": "SELECT 1"})
    check("no raw SQL endpoint", status in (404, 405))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api", default="http://127.0.0.1:8103")
    parser.add_argument("--ui", help="UI base URL; exercises the /api proxy the browser uses")
    args = parser.parse_args()
    for url in filter(None, (args.api, args.ui)):
        if not url.startswith(("http://", "https://")):
            parser.error(f"not an http(s) URL: {url}")
    print(f"API {args.api}")
    run(args.api.rstrip("/"))
    if args.ui:
        print(f"UI proxy {args.ui}/api")
        run(args.ui.rstrip("/"), prefix="/api")
    print("smoke passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
