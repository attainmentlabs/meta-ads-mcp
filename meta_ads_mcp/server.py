"""MCP server for Meta (Facebook/Instagram) ad campaign management.

Safety model (changed from 0.2.0; see REVIEW.md):
- Live writes need the operator to set META_ADS_ALLOW_LIVE=1 in the server's
  environment. The model cannot set that, so it is a real gate, not a flag the
  model can self-approve.
- Every live write also needs confirm=True (kept for an explicit review step).
- Every object ID must be numeric and must belong to META_AD_ACCOUNT_ID.
- Live budget changes require META_ADS_MAX_DAILY_BUDGET_CENTS to be set.
- The access token is sent in the Authorization header, never in the URL.
- Every HTTP call has a timeout.
"""

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("meta-ads")

REQUEST_TIMEOUT = (5, 30)  # (connect, read) seconds
_NUMERIC_ID = re.compile(r"^\d{1,25}$")
_ACCOUNT_ID = re.compile(r"^(act_)?\d{1,25}$")
_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
_TRUE_VALUES = {"1", "true", "yes"}


# ---------------------------------------------------------------------------
# Meta API client
# ---------------------------------------------------------------------------

class MetaAPIError(Exception):
    """Raised when the Meta API returns an error."""

    def __init__(self, status_code, message, error_code=None):
        self.status_code = status_code
        self.error_code = error_code
        super().__init__(message)


class MetaAdsAPI:
    """Lightweight wrapper around the Meta Marketing API."""

    def __init__(self, access_token, ad_account_id, page_id, api_version="v21.0", dry_run=False):
        ad_account_id = str(ad_account_id).strip()
        if ad_account_id.startswith("act_"):
            ad_account_id = ad_account_id[4:]
        if not _NUMERIC_ID.match(ad_account_id):
            raise ValueError("META_AD_ACCOUNT_ID must be numeric (with or without the act_ prefix).")
        self.access_token = access_token
        self.ad_account_id = ad_account_id
        self.act_id = f"act_{ad_account_id}"
        self.page_id = page_id
        self.api_version = api_version
        self.base_url = f"https://graph.facebook.com/{api_version}"
        self.dry_run = dry_run
        self._dry_run_counter = 0

    def _request(self, method, endpoint, **kwargs):
        """Make an API request to the Meta Graph API."""
        url = f"{self.base_url}/{endpoint}"
        params = dict(kwargs.pop("params", {}) or {})

        if self.dry_run:
            self._dry_run_counter += 1
            fake_id = f"dry_run_{self._dry_run_counter}"
            print(f"[DRY RUN] {method} {endpoint}", file=sys.stderr)
            if params:
                preview = json.dumps(params, indent=2)
                if len(preview) > 500:
                    preview = preview[:500] + "..."
                print(f"  Params: {preview}", file=sys.stderr)
            return {"id": fake_id}

        headers = {"Authorization": f"Bearer {self.access_token}"}
        try:
            resp = getattr(requests, method.lower())(
                url, params=params, headers=headers, timeout=REQUEST_TIMEOUT, **kwargs
            )
        except requests.RequestException as exc:
            # Do not include str(exc): it can contain the request URL.
            raise MetaAPIError(0, f"Network error calling {method} {endpoint}: {type(exc).__name__}") from None

        if resp.status_code != 200:
            try:
                error_data = resp.json().get("error", {})
                message = error_data.get("message", "Meta API error")
                error_code = error_data.get("code")
            except Exception:
                message = "Meta API error (non-JSON response)"
                error_code = None
            raise MetaAPIError(resp.status_code, message, error_code)

        return resp.json()

    def assert_in_account(self, object_id):
        """Reject any object that does not belong to the configured ad account.

        Skipped in dry-run, where the API is never called.
        """
        _validate_id(object_id, "object_id", allow_act=True)
        if self.dry_run or object_id == self.act_id or object_id == self.ad_account_id:
            return "skipped" if self.dry_run else "ok"
        data = self._request("GET", object_id, params={"fields": "account_id"})
        owner = str(data.get("account_id", ""))
        if owner != self.ad_account_id:
            raise ValueError(
                f"object {object_id} belongs to account {owner or 'unknown'}, "
                f"not the configured account {self.ad_account_id}. Refusing."
            )
        return "ok"

    def upload_image(self, image_path):
        """Upload an ad image. Returns the image hash."""
        path = _validate_image_path(image_path)
        content_type = _IMAGE_TYPES[path.suffix.lower()]
        with open(path, "rb") as f:
            result = self._request(
                "POST",
                f"{self.act_id}/adimages",
                files={"filename": (path.name, f, content_type)},
            )
        if self.dry_run:
            return "dry_run_hash"
        images = result.get("images", {})
        for key, val in images.items():
            return val.get("hash")
        raise MetaAPIError(0, "Unexpected image upload response")

    def create_campaign(self, name, objective="OUTCOME_TRAFFIC", status="PAUSED", special_ad_categories=None):
        """Create an ad campaign. Returns the campaign ID."""
        result = self._request(
            "POST",
            f"{self.act_id}/campaigns",
            params={
                "name": name,
                "objective": objective,
                "status": status,
                "special_ad_categories": json.dumps(special_ad_categories or []),
                "is_adset_budget_sharing_enabled": "false",
            },
        )
        return result.get("id", "dry_run_id")

    def create_ad_set(self, name, campaign_id, daily_budget, targeting,
                      optimization_goal="LINK_CLICKS", billing_event="IMPRESSIONS",
                      bid_strategy="LOWEST_COST_WITHOUT_CAP", status="PAUSED"):
        """Create an ad set with targeting. Returns the ad set ID."""
        _check_daily_budget_limit(daily_budget, "create_ad_set", dry_run=self.dry_run)
        targeting_spec = {
            "age_min": targeting.get("age_min", 18),
            "age_max": targeting.get("age_max", 65),
            "genders": targeting.get("genders", [0]),
            "geo_locations": {
                "countries": targeting.get("countries", ["US"]),
            },
        }
        if targeting.get("interests"):
            targeting_spec["flexible_spec"] = [
                {"interests": targeting["interests"]}
            ]
        platforms = targeting.get("platforms", ["facebook", "instagram"])
        targeting_spec["publisher_platforms"] = platforms
        if "facebook" in platforms:
            targeting_spec["facebook_positions"] = targeting.get("facebook_positions", ["feed"])
        if "instagram" in platforms:
            targeting_spec["instagram_positions"] = targeting.get(
                "instagram_positions", ["stream", "story", "reels"]
            )
        result = self._request(
            "POST",
            f"{self.act_id}/adsets",
            params={
                "name": name,
                "campaign_id": campaign_id,
                "daily_budget": str(daily_budget),
                "billing_event": billing_event,
                "optimization_goal": optimization_goal,
                "bid_strategy": bid_strategy,
                "status": status,
                "targeting": json.dumps(targeting_spec),
            },
        )
        return result.get("id", "dry_run_id")

    def create_ad_creative(self, name, image_hash, primary_text, headline, description, link, cta="LEARN_MORE"):
        """Create an ad creative. Returns the creative ID."""
        result = self._request(
            "POST",
            f"{self.act_id}/adcreatives",
            params={
                "name": name,
                "object_story_spec": json.dumps({
                    "link_data": {
                        "image_hash": image_hash,
                        "link": link,
                        "message": primary_text,
                        "name": headline,
                        "description": description,
                        "call_to_action": {
                            "type": cta,
                            "value": {"link": link},
                        },
                    },
                    "page_id": self.page_id,
                }),
            },
        )
        return result.get("id", "dry_run_id")

    def create_ad(self, name, ad_set_id, creative_id, status="PAUSED"):
        """Create an ad. Returns the ad ID."""
        result = self._request(
            "POST",
            f"{self.act_id}/ads",
            params={
                "name": name,
                "adset_id": ad_set_id,
                "creative": json.dumps({"creative_id": creative_id}),
                "status": status,
            },
        )
        return result.get("id", "dry_run_id")

    def get_campaign(self, campaign_id, fields="name,status,objective,daily_budget"):
        """Get campaign details."""
        _validate_id(campaign_id, "campaign_id")
        return self._request("GET", campaign_id, params={"fields": fields})

    def get_ad_account(self, fields="id,name,account_status,currency,timezone_name,amount_spent,balance"):
        """Get configured ad account details."""
        return self._request("GET", self.act_id, params={"fields": fields})

    def list_campaigns(self, fields="id,name,status,effective_status,objective,created_time,updated_time", limit=25):
        """List campaigns in the configured ad account."""
        result = self._request(
            "GET",
            f"{self.act_id}/campaigns",
            params={"fields": fields, "limit": str(limit)},
        )
        return result.get("data", [])

    def list_ad_sets(self, fields="id,name,status,effective_status,daily_budget,campaign_id", limit=25):
        """List ad sets in the configured ad account."""
        result = self._request(
            "GET",
            f"{self.act_id}/adsets",
            params={"fields": fields, "limit": str(limit)},
        )
        return result.get("data", [])

    def list_ads(self, fields="id,name,status,effective_status,adset_id,campaign_id", limit=25):
        """List ads in the configured ad account."""
        result = self._request(
            "GET",
            f"{self.act_id}/ads",
            params={"fields": fields, "limit": str(limit)},
        )
        return result.get("data", [])

    def get_ad_sets(self, campaign_id, fields="name,status,daily_budget"):
        """Get ad sets for a campaign."""
        _validate_id(campaign_id, "campaign_id")
        result = self._request("GET", f"{campaign_id}/adsets", params={"fields": fields})
        return result.get("data", [])

    def get_ads(self, campaign_id, fields="name,status,effective_status"):
        """Get ads for a campaign."""
        _validate_id(campaign_id, "campaign_id")
        result = self._request("GET", f"{campaign_id}/ads", params={"fields": fields})
        return result.get("data", [])

    def get_insights(
        self,
        object_id,
        fields="impressions,clicks,spend,cpc,cpm,ctr,actions",
        level=None,
        date_preset="last_7d",
        limit=25,
    ):
        """Get insights for an account, campaign, ad set, or ad."""
        _validate_id(object_id, "object_id", allow_act=True)
        params = {
            "fields": fields,
            "date_preset": date_preset,
            "limit": str(limit),
        }
        if level:
            params["level"] = level
        result = self._request("GET", f"{object_id}/insights", params=params)
        return result.get("data", [])

    def update_status(self, object_id, status):
        """Update the status of a campaign, ad set, or ad. Scope-checked."""
        _validate_id(object_id, "object_id")
        self.assert_in_account(object_id)
        return self._request("POST", object_id, params={"status": status})

    def update_daily_budget(self, object_id, daily_budget_cents):
        """Update daily budget for a campaign or ad set. Scope-checked."""
        _validate_id(object_id, "object_id")
        _check_daily_budget_limit(daily_budget_cents, "update_daily_budget", dry_run=self.dry_run)
        self.assert_in_account(object_id)
        return self._request(
            "POST",
            object_id,
            params={"daily_budget": str(daily_budget_cents)},
        )

    def delete_campaign(self, campaign_id):
        """Set a campaign to DELETED (Meta's soft delete). Scope-checked."""
        return self.update_status(campaign_id, "DELETED")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_api(dry_run: bool = False) -> MetaAdsAPI:
    missing = [k for k in ("META_ACCESS_TOKEN", "META_AD_ACCOUNT_ID", "META_PAGE_ID") if not os.environ.get(k)]
    if missing:
        raise ValueError(f"Missing environment variables: {', '.join(missing)}")
    return MetaAdsAPI(
        access_token=os.environ["META_ACCESS_TOKEN"],
        ad_account_id=os.environ["META_AD_ACCOUNT_ID"],
        page_id=os.environ["META_PAGE_ID"],
        api_version=os.environ.get("META_API_VERSION", "v21.0"),
        dry_run=dry_run,
    )


def _validate_id(value, what="id", allow_act=False):
    text = str(value).strip() if value is not None else ""
    pattern = _ACCOUNT_ID if allow_act else _NUMERIC_ID
    if not pattern.match(text):
        raise ValueError(f"{what} must be a numeric Meta ID, got {value!r}.")
    return text


def _validate_image_path(image_path) -> Path:
    path = Path(str(image_path)).expanduser()
    if path.suffix.lower() not in _IMAGE_TYPES:
        raise ValueError("image_path must end in .png, .jpg or .jpeg.")
    if not path.is_file():
        raise ValueError(f"image_path does not exist or is not a file: {path.name}")
    return path


def _validate_ads(ads) -> None:
    if not isinstance(ads, list):
        raise ValueError("ads must be a list.")
    required = ("name", "image_path", "primary_text", "link")
    for i, ad in enumerate(ads):
        if not isinstance(ad, dict):
            raise ValueError(f"ads[{i}] must be an object.")
        missing = [k for k in required if not ad.get(k)]
        if missing:
            raise ValueError(f"ads[{i}] is missing: {', '.join(missing)}.")
        if not str(ad["link"]).startswith(("https://", "http://")):
            raise ValueError(f"ads[{i}].link must start with http:// or https://.")
        _validate_image_path(ad["image_path"])


def _audit_log_path() -> Path:
    configured = os.environ.get("META_ADS_AUDIT_LOG_PATH")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".meta-ads-mcp" / "audit.jsonl"


def _check_audit_log_writable() -> None:
    path = _audit_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8"):
            pass
    except OSError as exc:
        raise ValueError(f"Audit log is not writable at {path}: {exc}") from exc


def _write_audit(action: str, request: dict, result: dict) -> str | None:
    """Write a local audit event without credentials or secrets."""
    path = _audit_log_path()
    event = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "ad_account_id": os.environ.get("META_AD_ACCOUNT_ID"),
        "request": request,
        "result": result,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, sort_keys=True) + "\n")
    except OSError as exc:
        return f"Audit log write failed at {path}: {exc}"
    return None


def _add_audit_warning(result: dict, warning: str | None) -> dict:
    if warning:
        result["audit_warning"] = warning
    return result


def _require_live_gate(dry_run: bool, action: str) -> None:
    """Live writes need the operator's environment opt-in, which the model cannot set."""
    if dry_run:
        return
    if os.environ.get("META_ADS_ALLOW_LIVE", "").strip().lower() not in _TRUE_VALUES:
        raise ValueError(
            f"{action} is a live write, and live writes are disabled. The operator must set "
            "META_ADS_ALLOW_LIVE=1 in the server environment to allow them."
        )


def _require_confirmation(confirm: bool, action: str) -> None:
    if not confirm:
        raise ValueError(
            f"{action} changes a live Meta ad account. Re-run with confirm=True after reviewing the plan."
        )


def _check_daily_budget_limit(daily_budget_cents, action: str, dry_run: bool = False) -> None:
    if isinstance(daily_budget_cents, bool) or not isinstance(daily_budget_cents, int):
        raise ValueError(f"{action} daily_budget_cents must be an integer.")
    if daily_budget_cents <= 0:
        raise ValueError(f"{action} daily_budget_cents must be positive.")
    raw_limit = os.environ.get("META_ADS_MAX_DAILY_BUDGET_CENTS")
    if not raw_limit:
        if not dry_run:
            raise ValueError(
                "META_ADS_MAX_DAILY_BUDGET_CENTS must be set before live budget changes. "
                "Its unit is the account currency's minor unit (paise for INR)."
            )
        return
    try:
        limit = int(raw_limit)
    except ValueError as exc:
        raise ValueError("META_ADS_MAX_DAILY_BUDGET_CENTS must be an integer.") from exc
    if daily_budget_cents > limit:
        raise ValueError(
            f"{action} budget {daily_budget_cents} exceeds META_ADS_MAX_DAILY_BUDGET_CENTS={limit}."
        )


def _bounded_limit(limit: int) -> int:
    if limit < 1:
        return 1
    if limit > 100:
        return 100
    return limit


# ---------------------------------------------------------------------------
# MCP Tools
# ---------------------------------------------------------------------------

@mcp.tool()
def create_meta_campaign(
    campaign_name: str,
    ad_set_name: str,
    objective: str = "OUTCOME_TRAFFIC",
    countries: list = ["US"],
    age_min: int = 18,
    age_max: int = 65,
    daily_budget_cents: int = 1000,
    optimization_goal: str = "LINK_CLICKS",
    ads: list = [],
    dry_run: bool = True,
    confirm: bool = False,
) -> dict:
    """Create a complete Meta ad campaign: campaign, ad set, creatives, and ads.

    Each item in `ads` is a dict with:
      - name (str): ad name
      - image_path (str): absolute path to a .png/.jpg/.jpeg file on disk
      - primary_text (str): ad body copy
      - link (str): destination URL (http or https)
      - headline (str, optional)
      - cta (str, optional): default "LEARN_MORE"
      - description (str, optional)

    daily_budget_cents: budget in the account currency's minor unit (paise for INR).
    dry_run: when True (default), simulates all API calls.
    Live runs need the operator to set META_ADS_ALLOW_LIVE=1, plus dry_run=False
    and confirm=True. All campaigns start as PAUSED regardless.
    """
    _require_live_gate(dry_run, "create_meta_campaign")
    if not dry_run:
        _require_confirmation(confirm, "create_meta_campaign")
        _check_audit_log_writable()
    # Validate everything before the first API call, so bad input cannot leave
    # a half-built campaign behind.
    _check_daily_budget_limit(daily_budget_cents, "create_meta_campaign", dry_run=dry_run)
    _validate_ads(ads)
    api = _get_api(dry_run=dry_run)

    targeting = {
        "countries": countries,
        "age_min": age_min,
        "age_max": age_max,
    }

    result = {
        "dry_run": dry_run,
        "confirmed": confirm,
        "campaign_id": None,
        "ad_set_id": None,
        "creatives": [],
        "ads": [],
    }
    audit_request = {
        "campaign_name": campaign_name,
        "ad_set_name": ad_set_name,
        "objective": objective,
        "countries": countries,
        "age_min": age_min,
        "age_max": age_max,
        "daily_budget_cents": daily_budget_cents,
        "optimization_goal": optimization_goal,
        "ad_count": len(ads),
        "dry_run": dry_run,
        "confirmed": confirm,
    }

    try:
        image_hashes = {}
        for ad in ads:
            image_hashes[ad["name"]] = api.upload_image(ad["image_path"])

        campaign_id = api.create_campaign(
            name=campaign_name,
            objective=objective,
            status="PAUSED",
        )
        result["campaign_id"] = campaign_id

        ad_set_id = api.create_ad_set(
            name=ad_set_name,
            campaign_id=campaign_id,
            daily_budget=daily_budget_cents,
            targeting=targeting,
            optimization_goal=optimization_goal,
            status="PAUSED",
        )
        result["ad_set_id"] = ad_set_id

        for ad in ads:
            creative_id = api.create_ad_creative(
                name=f"{ad['name']} - Creative",
                image_hash=image_hashes[ad["name"]],
                primary_text=str(ad["primary_text"]).strip(),
                headline=ad.get("headline", ""),
                description=ad.get("description", ""),
                link=ad["link"],
                cta=ad.get("cta", "LEARN_MORE"),
            )
            result["creatives"].append(creative_id)

            ad_id = api.create_ad(
                name=ad["name"],
                ad_set_id=ad_set_id,
                creative_id=creative_id,
                status="PAUSED",
            )
            result["ads"].append(ad_id)
    except Exception as exc:
        failure = {
            "success": False,
            "dry_run": dry_run,
            "confirmed": confirm,
            "partial_result": result,
            "error": str(exc),
            "error_type": type(exc).__name__,
        }
        _add_audit_warning(failure, _write_audit("create_meta_campaign", audit_request, failure))
        raise

    return _add_audit_warning(result, _write_audit("create_meta_campaign", audit_request, result))


@mcp.tool()
def get_ad_account_summary() -> dict:
    """Get the configured Meta ad account summary.

    Read-only. Use this before campaign work to confirm the connected account,
    currency, timezone, spend, balance, and account status.
    """
    api = _get_api()
    account = api.get_ad_account()
    return {
        "id": account.get("id"),
        "name": account.get("name"),
        "account_status": account.get("account_status"),
        "currency": account.get("currency"),
        "timezone_name": account.get("timezone_name"),
        "amount_spent": account.get("amount_spent"),
        "balance": account.get("balance"),
    }


@mcp.tool()
def list_campaigns(limit: int = 25) -> dict:
    """List recent campaigns in the configured Meta ad account.

    Read-only. Use this to find campaign IDs before status, insights, budget,
    pause, activate, or bulk operations.
    """
    api = _get_api()
    campaigns = api.list_campaigns(limit=_bounded_limit(limit))
    return {"campaigns": campaigns, "count": len(campaigns)}


@mcp.tool()
def list_ad_sets(limit: int = 25) -> dict:
    """List recent ad sets in the configured Meta ad account.

    Read-only. Use this to find ad set IDs before budget or status changes.
    """
    api = _get_api()
    ad_sets = api.list_ad_sets(limit=_bounded_limit(limit))
    return {"ad_sets": ad_sets, "count": len(ad_sets)}


@mcp.tool()
def list_ads(limit: int = 25) -> dict:
    """List recent ads in the configured Meta ad account.

    Read-only. Use this to find ad IDs and inspect delivery status.
    """
    api = _get_api()
    ads = api.list_ads(limit=_bounded_limit(limit))
    return {"ads": ads, "count": len(ads)}


@mcp.tool()
def get_meta_insights(
    object_id: str = "",
    level: str = "",
    date_preset: str = "last_7d",
    limit: int = 25,
) -> dict:
    """Get Meta Ads performance insights.

    Read-only. object_id can be an ad account, campaign, ad set, or ad ID.
    Leave object_id blank to use the configured ad account. Use level for
    account breakdowns such as campaign, adset, or ad.
    """
    api = _get_api()
    target = object_id or api.act_id
    _validate_id(target, "object_id", allow_act=True)
    api.assert_in_account(target)
    insights = api.get_insights(
        object_id=target,
        level=level or None,
        date_preset=date_preset,
        limit=_bounded_limit(limit),
    )
    return {
        "object_id": target,
        "level": level or None,
        "date_preset": date_preset,
        "insights": insights,
        "count": len(insights),
    }


@mcp.tool()
def upload_ad_image(image_path: str, dry_run: bool = True, confirm: bool = False) -> dict:
    """Upload an image to the configured Meta ad account.

    dry_run defaults to True. Live uploads need META_ADS_ALLOW_LIVE=1 set by
    the operator, plus dry_run=False and confirm=True.
    Returns an image hash that can be used in ad creatives.
    """
    _require_live_gate(dry_run, "upload_ad_image")
    if not dry_run:
        _require_confirmation(confirm, "upload_ad_image")
        _check_audit_log_writable()
    _validate_image_path(image_path)
    api = _get_api(dry_run=dry_run)
    image_hash = api.upload_image(image_path)
    result = {"dry_run": dry_run, "confirmed": confirm, "image_hash": image_hash}
    return _add_audit_warning(
        result,
        _write_audit(
            "upload_ad_image",
            {"image_path": image_path, "dry_run": dry_run, "confirmed": confirm},
            result,
        ),
    )


@mcp.tool()
def update_daily_budget(
    object_id: str,
    daily_budget_cents: int,
    dry_run: bool = True,
    confirm: bool = False,
) -> dict:
    """Update daily budget for a campaign or ad set.

    dry_run defaults to True. Live changes need META_ADS_ALLOW_LIVE=1 set by
    the operator, plus dry_run=False and confirm=True. META_ADS_MAX_DAILY_BUDGET_CENTS
    must be set for live changes, and the budget cannot exceed it.
    """
    _validate_id(object_id, "object_id")
    _require_live_gate(dry_run, "update_daily_budget")
    if not dry_run:
        _require_confirmation(confirm, "update_daily_budget")
        _check_audit_log_writable()
    api = _get_api(dry_run=dry_run)
    api.update_daily_budget(object_id, daily_budget_cents)
    result = {
        "success": True,
        "object_id": object_id,
        "daily_budget_cents": daily_budget_cents,
        "dry_run": dry_run,
        "confirmed": confirm,
    }
    return _add_audit_warning(
        result,
        _write_audit(
            "update_daily_budget",
            {
                "object_id": object_id,
                "daily_budget_cents": daily_budget_cents,
                "dry_run": dry_run,
                "confirmed": confirm,
            },
            result,
        ),
    )


@mcp.tool()
def bulk_update_campaign_status(
    campaign_ids: list,
    status: str,
    dry_run: bool = True,
    confirm: bool = False,
) -> dict:
    """Bulk pause, activate, or delete campaigns.

    status must be PAUSED, ACTIVE, or DELETED. dry_run defaults to True.
    Live runs need META_ADS_ALLOW_LIVE=1 set by the operator, plus dry_run=False
    and confirm=True. Every ID must belong to the configured ad account.
    """
    if not isinstance(campaign_ids, list) or not campaign_ids:
        raise ValueError("campaign_ids must be a non-empty list of IDs.")
    campaign_ids = [_validate_id(c, "campaign_id") for c in campaign_ids]
    status = status.upper()
    if status not in {"PAUSED", "ACTIVE", "DELETED"}:
        raise ValueError("status must be PAUSED, ACTIVE, or DELETED.")
    _require_live_gate(dry_run, "bulk_update_campaign_status")
    if not dry_run:
        _require_confirmation(confirm, "bulk_update_campaign_status")
        _check_audit_log_writable()
    api = _get_api(dry_run=dry_run)
    changed = []
    current_campaign_id = None
    try:
        for campaign_id in campaign_ids:
            current_campaign_id = campaign_id
            api.update_status(campaign_id, status)
            changed.append({"campaign_id": campaign_id, "status": status})
    except Exception as exc:
        failure = {
            "success": False,
            "dry_run": dry_run,
            "confirmed": confirm,
            "changed": changed,
            "failed_campaign_id": current_campaign_id,
            "error": str(exc),
            "error_type": type(exc).__name__,
        }
        _add_audit_warning(
            failure,
            _write_audit(
                "bulk_update_campaign_status",
                {
                    "campaign_ids": campaign_ids,
                    "status": status,
                    "dry_run": dry_run,
                    "confirmed": confirm,
                },
                failure,
            ),
        )
        raise
    result = {
        "success": True,
        "dry_run": dry_run,
        "confirmed": confirm,
        "changed": changed,
        "count": len(changed),
    }
    return _add_audit_warning(
        result,
        _write_audit(
            "bulk_update_campaign_status",
            {
                "campaign_ids": campaign_ids,
                "status": status,
                "dry_run": dry_run,
                "confirmed": confirm,
            },
            result,
        ),
    )


@mcp.tool()
def get_campaign_status(campaign_id: str) -> dict:
    """Get the status of a Meta campaign including its ad sets and ads.

    Returns campaign name, status, objective, and lists of ad sets and ads
    with their statuses and budgets.
    """
    _validate_id(campaign_id, "campaign_id")
    api = _get_api()
    api.assert_in_account(campaign_id)
    campaign = api.get_campaign(campaign_id, fields="id,name,status,objective,daily_budget")
    ad_sets = api.get_ad_sets(campaign_id, fields="id,name,status,daily_budget")
    ads = api.get_ads(campaign_id, fields="id,name,status,effective_status")

    return {
        "campaign": {
            "id": campaign.get("id"),
            "name": campaign.get("name"),
            "status": campaign.get("status"),
            "objective": campaign.get("objective"),
        },
        "ad_sets": [
            {
                "id": s.get("id"),
                "name": s.get("name"),
                "status": s.get("status"),
                "daily_budget_cents": s.get("daily_budget"),
            }
            for s in ad_sets
        ],
        "ads": [
            {
                "id": a.get("id"),
                "name": a.get("name"),
                "status": a.get("status"),
                "effective_status": a.get("effective_status"),
            }
            for a in ads
        ],
    }


@mcp.tool()
def pause_campaign(campaign_id: str) -> dict:
    """Pause a live Meta campaign. Safe to call on already-paused campaigns.

    Pausing is the safe direction, so it does not need the live-write gate,
    but the campaign must belong to the configured ad account.
    """
    _validate_id(campaign_id, "campaign_id")
    _check_audit_log_writable()
    api = _get_api()
    api.update_status(campaign_id, "PAUSED")
    result = {"success": True, "campaign_id": campaign_id, "status": "PAUSED"}
    return _add_audit_warning(result, _write_audit("pause_campaign", {"campaign_id": campaign_id}, result))


@mcp.tool()
def activate_campaign(campaign_id: str, confirm: bool = False) -> dict:
    """Activate (unpause) a Meta campaign. This will resume ad spending.

    Needs META_ADS_ALLOW_LIVE=1 set by the operator, plus confirm=True after
    reviewing the campaign in Ads Manager.
    """
    _validate_id(campaign_id, "campaign_id")
    _require_live_gate(False, "activate_campaign")
    _require_confirmation(confirm, "activate_campaign")
    _check_audit_log_writable()
    api = _get_api()
    api.update_status(campaign_id, "ACTIVE")
    result = {"success": True, "campaign_id": campaign_id, "status": "ACTIVE", "confirmed": confirm}
    return _add_audit_warning(
        result,
        _write_audit("activate_campaign", {"campaign_id": campaign_id, "confirmed": confirm}, result),
    )


@mcp.tool()
def delete_campaign(campaign_id: str, confirm: bool = False) -> dict:
    """Delete a Meta campaign (Meta sets its status to DELETED).

    Needs META_ADS_ALLOW_LIVE=1 set by the operator, plus confirm=True after
    reviewing the campaign ID.
    """
    _validate_id(campaign_id, "campaign_id")
    _require_live_gate(False, "delete_campaign")
    _require_confirmation(confirm, "delete_campaign")
    _check_audit_log_writable()
    api = _get_api()
    api.delete_campaign(campaign_id)
    result = {"success": True, "campaign_id": campaign_id, "status": "DELETED", "confirmed": confirm}
    return _add_audit_warning(
        result,
        _write_audit("delete_campaign", {"campaign_id": campaign_id, "confirmed": confirm}, result),
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    mcp.run()


if __name__ == "__main__":
    main()
