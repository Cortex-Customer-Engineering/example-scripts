#!/usr/bin/env python3
import os
import sys
import time
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

# -------------------------
# Configuration
# -------------------------

CONFIG = {
    # Honeycomb
    "HNY_BASE_URL": os.getenv("HNY_BASE_URL", "https://api.honeycomb.io"),
    "HNY_API_KEY": os.getenv("HNY_API_KEY"),
    # Dataset slug or "__all__" if you use environment wide SLOs
    "HNY_DATASET_SLUG": os.getenv("HNY_DATASET_SLUG", "__all__"),

    # Cortex
    "CORTEX_BASE_URL": os.getenv("CORTEX_BASE_URL", "https://api.getcortexapp.com"),
    "CORTEX_API_KEY": os.getenv("CORTEX_API_KEY"),

    # SLO tag key that identifies the team, for example "team"
    "TEAM_TAG_KEY": os.getenv("TEAM_TAG_KEY", "team"),

    # Custom metric keys in Cortex (must exist ahead of time)
    "METRIC_KEYS": {
        "compliance": "hny-slo-compliance",
        "budget_remaining": "hny-slo-budget-remaining",
        "burn_rate": "hny-slo-burn-rate",
    },
}


class HoneycombClient:
    def __init__(self, base_url: str, api_key: str, dataset_slug: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.dataset_slug = dataset_slug

    def _headers(self) -> Dict[str, str]:
        return {
            "X-Honeycomb-Team": self.api_key,
            "Content-Type": "application/json",
        }

    def list_slos(self) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/1/slos/{self.dataset_slug}"
        resp = requests.get(url, headers=self._headers(), timeout=30)
        resp.raise_for_status()
        slos = resp.json()
        logging.info("Fetched %d SLOs from Honeycomb", len(slos))
        return slos

    def get_slo_detailed(self, slo_id: str) -> Dict[str, Any]:
        url = f"{self.base_url}/1/slos/{self.dataset_slug}/{slo_id}"
        params = {"detailed": "true"}
        resp = requests.get(url, headers=self._headers(), params=params, timeout=30)
        resp.raise_for_status()
        return resp.json()


class CortexClient:
    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def post_metric_bulk(
        self,
        custom_metric_key: str,
        tag_or_id: str,
        series: List[Dict[str, Any]],
    ) -> None:
        if not series:
            return

        url = (
            f"{self.base_url}/api/v1/eng-intel/custom-metrics/"
            f"{custom_metric_key}/entity/{tag_or_id}/bulk"
        )
        payload = {"series": series}
        resp = requests.post(url, headers=self._headers(), json=payload, timeout=30)
        if resp.status_code >= 300:
            logging.error(
                "Failed to write custom metric %s for %s: %s %s",
                custom_metric_key,
                tag_or_id,
                resp.status_code,
                resp.text,
            )
            resp.raise_for_status()
        else:
            logging.info(
                "Wrote %d points to custom metric %s for entity %s",
                len(series),
                custom_metric_key,
                tag_or_id,
            )


def get_team_tag_value(slo: Dict[str, Any], tag_key: str) -> Optional[str]:
    for tag in slo.get("tags", []):
        if tag.get("key") == tag_key:
            return tag.get("value")
    return None


def extract_metric_values(slo: Dict[str, Any]) -> Dict[str, Optional[float]]:
    compliance = slo.get("compliance")
    budget_remaining = slo.get("budget_remaining")
    burn_rate = slo.get("burn_rate")

    # Optional conversion to percent if Honeycomb returns values as fractions
    # if compliance is not None and 0 <= compliance <= 1:
    #     compliance *= 100.0

    return {
        "compliance": compliance,
        "budget_remaining": budget_remaining,
        "burn_rate": burn_rate,
    }


def sync_slos_to_cortex() -> None:
    if not CONFIG["HNY_API_KEY"]:
        logging.error("HNY_API_KEY is not set")
        sys.exit(1)
    if not CONFIG["CORTEX_API_KEY"]:
        logging.error("CORTEX_API_KEY is not set")
        sys.exit(1)

    hny = HoneycombClient(
        base_url=CONFIG["HNY_BASE_URL"],
        api_key=CONFIG["HNY_API_KEY"],
        dataset_slug=CONFIG["HNY_DATASET_SLUG"],
    )
    cortex = CortexClient(
        base_url=CONFIG["CORTEX_BASE_URL"],
        api_key=CONFIG["CORTEX_API_KEY"],
    )

    slos = hny.list_slos()

    grouped: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    now = datetime.now(timezone.utc).isoformat()

    for slo in slos:
        slo_id = slo.get("id")
        slo_name = slo.get("name", "<unnamed>")
        if not slo_id:
            logging.warning("Skipping SLO without id: %r", slo)
            continue

        team_tag_value = get_team_tag_value(slo, CONFIG["TEAM_TAG_KEY"])
        if not team_tag_value:
            logging.info(
                "Skipping SLO %s (%s) because it has no '%s' tag",
                slo_id,
                slo_name,
                CONFIG["TEAM_TAG_KEY"],
            )
            continue

        detailed = hny.get_slo_detailed(slo_id)
        metrics = extract_metric_values(detailed)

        for field_name, value in metrics.items():
            if value is None:
                continue
            metric_key = CONFIG["METRIC_KEYS"].get(field_name)
            if not metric_key:
                continue

            grouped.setdefault(metric_key, {}).setdefault(team_tag_value, []).append(
                {
                    "timestamp": now,
                    "value": float(value),
                }
            )

    for metric_key, per_entity in grouped.items():
        for tag_or_id, series in per_entity.items():
            cortex.post_metric_bulk(metric_key, tag_or_id, series)

    logging.info("Sync complete")


if __name__ == "__main__":
    start = time.time()
    try:
        sync_slos_to_cortex()
    except Exception as exc:
        logging.exception("Sync failed: %s", exc)
        sys.exit(1)
    duration = time.time() - start
    logging.info("Finished in %.2f seconds", duration)

