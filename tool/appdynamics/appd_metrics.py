#!/usr/bin/env python3
"""Pull basic monitoring data from the AppDynamics SaaS controller.

Gets an OAuth token (client credentials), lists APM applications, and prints
calls per minute, average response time and errors per minute for each one.

Environment:
  APPD_CLIENT_SECRET  required. The API client's secret; never hard-code it.
  APPD_CONTROLLER     optional. Defaults to the trial controller below.
  APPD_CLIENT_ID      optional. Defaults to hamza-integration@<account>.

Usage:
  python tool/appdynamics/appd_metrics.py              # last 60 minutes
  python tool/appdynamics/appd_metrics.py --minutes 15
  python tool/appdynamics/appd_metrics.py --json       # raw output for other tools

Standard library only (no pip install needed).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_CONTROLLER = "https://curie202611260707187.saas.appdynamics.com"
DEFAULT_CLIENT_ID = "hamza-integration@curie202611260707187"

METRICS = {
    "calls_per_min": "Overall Application Performance|Calls per Minute",
    "avg_response_ms": "Overall Application Performance|Average Response Time (ms)",
    "errors_per_min": "Overall Application Performance|Errors per Minute",
}


class AppDClient:
    """Small controller client that refreshes its OAuth token before it expires."""

    # Tokens live 300 s; renew this many seconds early so a request never
    # leaves with a token that dies in flight.
    REFRESH_MARGIN_S = 30

    def __init__(self, controller: str, client_id: str, client_secret: str):
        self.base = controller.rstrip("/").removesuffix("/controller")
        self.client_id = client_id
        self.client_secret = client_secret
        self._token: str | None = None
        self._expires_at = 0.0

    # --- auth -------------------------------------------------------------

    def _fetch_token(self) -> None:
        body = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }).encode()
        # No Accept header on purpose: the token endpoint answers 406 to
        # "Accept: application/json". urllib sends none by default.
        req = urllib.request.Request(
            f"{self.base}/controller/api/oauth/access_token",
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.load(resp)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            raise SystemExit(f"Token request failed: HTTP {e.code} {detail}") from None
        self._token = payload["access_token"]
        self._expires_at = time.time() + int(payload.get("expires_in", 300))

    def token(self) -> str:
        if not self._token or time.time() >= self._expires_at - self.REFRESH_MARGIN_S:
            self._fetch_token()
        return self._token  # type: ignore[return-value]

    # --- requests ---------------------------------------------------------

    def get(self, path: str, params: dict | None = None):
        query = urllib.parse.urlencode({**(params or {}), "output": "json"})
        url = f"{self.base}/controller{path}?{query}"
        for attempt in (1, 2):
            req = urllib.request.Request(
                url, headers={"Authorization": f"Bearer {self.token()}"}
            )
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as e:
                # A 401 means the token was revoked or expired early: get a
                # fresh one and retry once.
                if e.code == 401 and attempt == 1:
                    self._token = None
                    continue
                detail = e.read().decode(errors="replace")[:300]
                raise SystemExit(f"GET {path} failed: HTTP {e.code} {detail}") from None

    def applications(self) -> list[dict]:
        return self.get("/rest/applications")

    def metric(self, app_id: int, metric_path: str, minutes: int) -> dict | None:
        """One rolled-up value for the window, or None if there's no data yet."""
        data = self.get(
            f"/rest/applications/{app_id}/metric-data",
            {
                "metric-path": metric_path,
                "time-range-type": "BEFORE_NOW",
                "duration-in-mins": minutes,
                "rollup": "true",
            },
        )
        for series in data or []:
            values = series.get("metricValues") or []
            if values:
                return values[0]
        return None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--minutes", type=int, default=60, help="window to roll up (default 60)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = ap.parse_args()

    secret = os.environ.get("APPD_CLIENT_SECRET")
    if not secret:
        raise SystemExit("Set APPD_CLIENT_SECRET to the API client's secret.")

    client = AppDClient(
        os.environ.get("APPD_CONTROLLER", DEFAULT_CONTROLLER),
        os.environ.get("APPD_CLIENT_ID", DEFAULT_CLIENT_ID),
        secret,
    )

    apps = client.applications()
    results = []
    for app in apps:
        row = {"id": app["id"], "name": app["name"]}
        for key, path in METRICS.items():
            mv = client.metric(app["id"], path, args.minutes)
            row[key] = mv["value"] if mv else None
            if key == "errors_per_min" and mv:
                row["errors_total"] = mv.get("sum")
        results.append(row)

    if args.json:
        json.dump(results, sys.stdout, indent=2)
        print()
        return

    if not results:
        print("No APM applications yet. Install an agent, send some traffic, then rerun.")
        return

    fmt = lambda v: "-" if v is None else str(v)
    print(f"Last {args.minutes} min")
    print(f"{'ID':>6}  {'Application':<30} {'Calls/min':>10} {'Resp ms':>8} {'Err/min':>8}")
    for r in results:
        print(
            f"{r['id']:>6}  {r['name'][:30]:<30} {fmt(r['calls_per_min']):>10} "
            f"{fmt(r['avg_response_ms']):>8} {fmt(r['errors_per_min']):>8}"
        )


if __name__ == "__main__":
    main()
