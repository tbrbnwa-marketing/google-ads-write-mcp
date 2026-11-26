"""google-ads-write-mcp — a small, allow-listed WRITE-side MCP server for Google Ads.

Trimmed fork of Luxand/google-ads-write-mcp v0.15.0: six tools only, locked to an
explicit list of customer ids.

Safety model
------------
* Every tool is a DRY RUN by default: the request is sent with ``validate_only=True``;
  Google validates auth + payload and changes nothing.  Pass ``confirm=true`` to apply.
* Account allow-list: every tool refuses any customer id that is not listed in
  ``GOOGLE_ADS_WRITE_ALLOWED_CUSTOMER_IDS``.  The server does not start without it.
* Only six tools exist: add_negative_keywords, set_status, set_campaign_daily_budget,
  add_sitelinks, add_callouts, audit_log_tail.  Nothing here can remove an entity, create a
  campaign, or touch bidding, conversions or experiments.
* ``set_campaign_daily_budget`` refuses amounts above ``GOOGLE_ADS_WRITE_MAX_DAILY_BUDGET``
  and refuses everything while that cap is unset.
* Every call (dry run or applied) is appended to an audit log (JSONL), without secrets.
* Credentials come from the same files the official read-only Google Ads MCP uses
  (developer-token file + Ads ADC ``authorized_user`` JSON). ``main()`` resolves them from
  environment variables or their default locations; nothing is stored by this package.

Configuration (environment variables):
  GOOGLE_ADS_WRITE_ALLOWED_CUSTOMER_IDS  REQUIRED. Comma-separated customer ids this server may
                                    touch, e.g. "7055173988" (dashes allowed)
  GOOGLE_ADS_WRITE_MAX_DAILY_BUDGET  highest daily budget (account currency) that
                                    set_campaign_daily_budget accepts; required for that tool
  GOOGLE_ADS_DEVELOPER_TOKEN        the token itself, or
  GOOGLE_ADS_DEVELOPER_TOKEN_FILE   path to a file holding it
                                    (default ~/.config/google-ads-mcp/developer-token)
  GOOGLE_APPLICATION_CREDENTIALS    Ads ADC JSON
                                    (default ~/.config/google-ads-mcp/gcloud/application_default_credentials.json)
  GOOGLE_ADS_LOGIN_CUSTOMER_ID      manager (MCC) id when the target account is under one
                                    (GOOGLE_ADS_MCP_LOGIN_CUSTOMER_ID is accepted as an alias)
  GOOGLE_ADS_WRITE_AUDIT_LOG        audit log path
                                    (default ~/.local/share/google-ads-write-mcp/audit.jsonl)
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Union

from google.api_core import protobuf_helpers
from google.ads.googleads.client import GoogleAdsClient
from google.ads.googleads.errors import GoogleAdsException
from google.oauth2.credentials import Credentials
from mcp.server.fastmcp import FastMCP

DEFAULT_TOKEN_FILE = "~/.config/google-ads-mcp/developer-token"
DEFAULT_ADC_FILE = "~/.config/google-ads-mcp/gcloud/application_default_credentials.json"
DEFAULT_AUDIT_LOG = "~/.local/share/google-ads-write-mcp/audit.jsonl"

AUDIT_LOG = os.path.expanduser(os.environ.get("GOOGLE_ADS_WRITE_AUDIT_LOG", DEFAULT_AUDIT_LOG))

ALLOWED_ENV = "GOOGLE_ADS_WRITE_ALLOWED_CUSTOMER_IDS"
MAX_BUDGET_ENV = "GOOGLE_ADS_WRITE_MAX_DAILY_BUDGET"


def _parse_allowed(raw: str) -> frozenset:
    """Comma/space separated customer ids -> set of 10-digit strings. Anything malformed is an error."""
    ids = set()
    for part in re.split(r"[,\s]+", raw.strip()):
        if not part:
            continue
        digits = part.replace("-", "")
        if not re.fullmatch(r"\d{10}", digits):
            raise ValueError(f"{ALLOWED_ENV}: {part!r} is not a 10-digit customer id")
        ids.add(digits)
    return frozenset(ids)


def _parse_max_budget(raw: str) -> Optional[float]:
    raw = raw.strip()
    if not raw:
        return None
    value = float(raw)
    if not (0 < value < 1_000_000):
        raise ValueError(f"{MAX_BUDGET_ENV}: {raw!r} is out of range")
    return value


# The only accounts this server may touch. Empty = every call is refused.
ALLOWED_CUSTOMER_IDS = _parse_allowed(os.environ.get(ALLOWED_ENV, ""))
# Upper bound for set_campaign_daily_budget. None = that tool refuses.
MAX_DAILY_BUDGET = _parse_max_budget(os.environ.get(MAX_BUDGET_ENV, ""))

# Names reachable through the --call command-line mode.
TOOL_NAMES = ("add_negative_keywords", "set_status", "set_campaign_daily_budget",
              "add_sitelinks", "add_callouts", "audit_log_tail")


def _configure() -> Dict[str, str]:
    """Resolve credentials from env/defaults into the env vars the client reads.
    Returns a secret-free summary for --check."""
    token_file = os.path.expanduser(os.environ.get("GOOGLE_ADS_DEVELOPER_TOKEN_FILE", DEFAULT_TOKEN_FILE))
    if not os.environ.get("GOOGLE_ADS_DEVELOPER_TOKEN"):
        if os.path.isfile(token_file):
            with open(token_file) as fh:
                os.environ["GOOGLE_ADS_DEVELOPER_TOKEN"] = fh.readline().strip()
    adc = os.path.expanduser(os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", DEFAULT_ADC_FILE))
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = adc
    if not os.environ.get("GOOGLE_ADS_LOGIN_CUSTOMER_ID") and os.environ.get("GOOGLE_ADS_MCP_LOGIN_CUSTOMER_ID"):
        os.environ["GOOGLE_ADS_LOGIN_CUSTOMER_ID"] = os.environ["GOOGLE_ADS_MCP_LOGIN_CUSTOMER_ID"]
    return {
        "developer_token": "set" if os.environ.get("GOOGLE_ADS_DEVELOPER_TOKEN") else f"MISSING (looked in {token_file})",
        "ads_adc": adc if os.path.isfile(adc) else f"MISSING ({adc})",
        "login_customer_id": os.environ.get("GOOGLE_ADS_LOGIN_CUSTOMER_ID") or "(none: direct accounts)",
        "audit_log": AUDIT_LOG,
        "allowed_customer_ids": ", ".join(sorted(ALLOWED_CUSTOMER_IDS)) or f"MISSING (set {ALLOWED_ENV})",
        "max_daily_budget": MAX_DAILY_BUDGET if MAX_DAILY_BUDGET is not None
        else f"(unset: set_campaign_daily_budget refuses; set {MAX_BUDGET_ENV})",
    }

mcp = FastMCP(
    "google-ads-write",
    instructions=(
        "Write-side companion to the read-only Google Ads MCP. Every tool is a DRY RUN "
        "(validate_only) unless confirm=true. Use the read MCP (search) to look up ids / "
        "resource names first. Only allow-listed customer ids are accepted; any other id is "
        "refused. Nothing here can remove entities. Customer ids may contain dashes."
    ),
)

# --------------------------------------------------------------------------- helpers
_client: Optional[GoogleAdsClient] = None


def _get_client() -> GoogleAdsClient:
    global _client
    if _client is None:
        adc_path = os.environ["GOOGLE_APPLICATION_CREDENTIALS"]
        dev_token = os.environ["GOOGLE_ADS_DEVELOPER_TOKEN"]
        login_cid = os.environ.get("GOOGLE_ADS_LOGIN_CUSTOMER_ID") or None
        with open(adc_path) as fh:
            adc = json.load(fh)
        creds = Credentials(
            None,
            refresh_token=adc["refresh_token"],
            token_uri="https://oauth2.googleapis.com/token",
            client_id=adc["client_id"],
            client_secret=adc["client_secret"],
            scopes=["https://www.googleapis.com/auth/adwords"],
        )
        _client = GoogleAdsClient(
            credentials=creds,
            developer_token=dev_token,
            login_customer_id=login_cid,
            use_proto_plus=True,
        )
    return _client


class AccountNotAllowed(PermissionError):
    """Raised for any customer id outside ALLOWED_CUSTOMER_IDS."""


def _cid(customer_id: Union[str, int]) -> str:
    """Normalise a customer id and enforce the allow-list. Every tool calls this first,
    so a tool cannot reach the API with an account that is not listed."""
    cid = str(customer_id).replace("-", "").strip()
    if cid not in ALLOWED_CUSTOMER_IDS:
        shown = cid if re.fullmatch(r"\d{1,12}", cid) else "(malformed)"
        _audit("account_guard", shown, {}, {"status": "ACCOUNT_NOT_ALLOWED"}, applied=False)
        raise AccountNotAllowed(
            f"customer id {shown} is not in {ALLOWED_ENV}; this server refuses to touch it")
    return cid


def _num_id(value: Union[str, int], label: str) -> str:
    """Campaign / ad group ids must be plain digits."""
    text = str(value).strip()
    if not re.fullmatch(r"\d{1,20}", text):
        raise ValueError(f"{label} must be numeric, got {text!r}")
    return text


def _audit(tool: str, customer_id: str, payload: Dict[str, Any], result: Dict[str, Any], applied: bool) -> None:
    rec = {
        "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "tool": tool,
        "customer_id": customer_id,
        "login_customer_id": os.environ.get("GOOGLE_ADS_LOGIN_CUSTOMER_ID") or None,
        "applied": applied,
        "payload": payload,
        "result": result,
    }
    os.makedirs(os.path.dirname(AUDIT_LOG), exist_ok=True)
    with open(AUDIT_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


def _fail(tool: str, customer_id: str, payload: Dict[str, Any], msg: str) -> Dict[str, Any]:
    out = {"status": "INVALID_INPUT", "error": msg}
    _audit(tool, customer_id, payload, out, applied=False)
    return out


def _run_mutate(tool: str, customer_id: str, operations: list, confirm: bool, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Send one atomic MutateGoogleAdsRequest. Dry run unless confirm."""
    if customer_id not in ALLOWED_CUSTOMER_IDS:  # second check at the single point that reaches the API
        raise AccountNotAllowed(f"customer id is not in {ALLOWED_ENV}")
    c = _get_client()
    svc = c.get_service("GoogleAdsService")
    req = c.get_type("MutateGoogleAdsRequest")
    req.customer_id = customer_id
    req.mutate_operations.extend(operations)
    req.validate_only = not confirm
    req.partial_failure = False
    try:
        resp = svc.mutate(request=req)
    except GoogleAdsException as exc:
        errs = []
        for err in exc.failure.errors:
            errs.append(
                {
                    "code": str(err.error_code).strip().replace("\n", " "),
                    "message": err.message,
                    "field_path": ".".join(fe.field_name for fe in err.location.field_path_elements),
                }
            )
        out = {"status": "REJECTED_BY_API", "dry_run": not confirm, "errors": errs, "request_id": exc.request_id}
        _audit(tool, customer_id, payload, out, applied=False)
        return out
    names: List[str] = []
    for r in resp.mutate_operation_responses:
        which = r._pb.WhichOneof("response")
        if which:
            sub = getattr(r, which)
            rn = getattr(sub, "resource_name", "")
            if rn:
                names.append(rn)
    out: Dict[str, Any] = {
        "status": "APPLIED" if confirm else "VALIDATED_DRY_RUN",
        "dry_run": not confirm,
        "operations": len(operations),
        "resource_names": names,
    }
    if not confirm:
        out["note"] = "Nothing was changed. Google validated the request. Re-run with confirm=true to apply."
    _audit(tool, customer_id, payload, out, applied=confirm)
    return out


def _len_check(items: List[str], max_len: int, label: str) -> Optional[str]:
    for t in items:
        if len(t) > max_len:
            return f"{label} too long ({len(t)} > {max_len}): {t!r}"
        if not t.strip():
            return f"{label} is empty"
    return None


# --------------------------------------------------------------------------- tools
@mcp.tool()
def add_negative_keywords(
    customer_id: str,
    keywords: List[str],
    campaign_id: Optional[str] = None,
    ad_group_id: Optional[str] = None,
    match_type: str = "PHRASE",
    confirm: bool = False,
) -> Dict[str, Any]:
    """Add NEGATIVE keywords at campaign level (campaign_id) or ad-group level (ad_group_id).
    match_type: PHRASE (default) | EXACT | BROAD. Dry run unless confirm=true."""
    cid = _cid(customer_id)
    payload = dict(keywords=keywords, campaign_id=campaign_id, ad_group_id=ad_group_id, match_type=match_type)
    tool = "add_negative_keywords"
    if bool(campaign_id) == bool(ad_group_id):
        return _fail(tool, cid, payload, "give exactly one of campaign_id or ad_group_id")
    mt = match_type.upper()
    if mt not in ("EXACT", "PHRASE", "BROAD"):
        return _fail(tool, cid, payload, f"bad match_type {mt!r}")
    if not keywords:
        return _fail(tool, cid, payload, "no keywords given")
    try:
        if campaign_id:
            campaign_id = _num_id(campaign_id, "campaign_id")
        else:
            ad_group_id = _num_id(ad_group_id, "ad_group_id")
    except ValueError as exc:
        return _fail(tool, cid, payload, str(exc))
    c = _get_client()
    ops = []
    for text in keywords:
        op = c.get_type("MutateOperation")
        if campaign_id:
            crit = op.campaign_criterion_operation.create
            crit.campaign = c.get_service("CampaignService").campaign_path(cid, str(campaign_id))
        else:
            crit = op.ad_group_criterion_operation.create
            crit.ad_group = c.get_service("AdGroupService").ad_group_path(cid, str(ad_group_id))
        crit.negative = True
        crit.keyword.text = text
        crit.keyword.match_type = getattr(c.enums.KeywordMatchTypeEnum, mt)
        ops.append(op)
    return _run_mutate(tool, cid, ops, confirm, payload)


def _campaign_asset_ops(c: GoogleAdsClient, cid: str, campaign_id: str, assets: list, field_type: str,
                        ad_group_id: Optional[str] = None):
    """Create N assets with temp ids and link each to the campaign - or, if ad_group_id is given,
    to that ad group (ad-group-level assets override campaign-level ones of the same type) - atomically."""
    ops = []
    camp_rn = c.get_service("CampaignService").campaign_path(cid, str(campaign_id)) if campaign_id else None
    ag_rn = c.get_service("AdGroupService").ad_group_path(cid, str(ad_group_id)) if ad_group_id else None
    for i, fill in enumerate(assets, start=1):
        temp_rn = f"customers/{cid}/assets/-{i}"
        op = c.get_type("MutateOperation")
        asset = op.asset_operation.create
        asset.resource_name = temp_rn
        fill(asset)
        ops.append(op)
        link = c.get_type("MutateOperation")
        if ag_rn:
            la = link.ad_group_asset_operation.create
            la.ad_group = ag_rn
        else:
            la = link.campaign_asset_operation.create
            la.campaign = camp_rn
        la.asset = temp_rn
        la.field_type = getattr(c.enums.AssetFieldTypeEnum, field_type)
        ops.append(link)
    return ops


@mcp.tool()
def add_sitelinks(customer_id: str, campaign_id: str, sitelinks: List[Dict[str, str]], confirm: bool = False,
                  ad_group_id: Optional[str] = None) -> Dict[str, Any]:
    """Create sitelink assets and attach them to a campaign, or to one ad group when ad_group_id is given
    (ad-group sitelinks override the campaign's for that ad group).
    sitelinks: [{"link_text": <=25 chars, "final_url": "https://...", "description1": <=35, "description2": <=35}, ...]
    Link text must be unique and URLs should differ (Google will not serve two sitelinks with the same URL together).
    Dry run unless confirm=true."""
    cid = _cid(customer_id)
    payload = dict(campaign_id=campaign_id, ad_group_id=ad_group_id, sitelinks=sitelinks)
    tool = "add_sitelinks"
    if not sitelinks:
        return _fail(tool, cid, payload, "no sitelinks given")
    for s in sitelinks:
        for key, mx in (("link_text", 25), ("description1", 35), ("description2", 35)):
            val = s.get(key, "")
            if key == "link_text" and not val:
                return _fail(tool, cid, payload, "link_text required")
            if len(val) > mx:
                return _fail(tool, cid, payload, f"{key} too long ({len(val)} > {mx}): {val!r}")
        if not s.get("final_url", "").startswith("http"):
            return _fail(tool, cid, payload, f"final_url missing/invalid for {s.get('link_text')!r}")
        if bool(s.get("description1")) != bool(s.get("description2")):
            return _fail(tool, cid, payload, "description1 and description2 must be given together")
    try:
        campaign_id = _num_id(campaign_id, "campaign_id")
        if ad_group_id:
            ad_group_id = _num_id(ad_group_id, "ad_group_id")
    except ValueError as exc:
        return _fail(tool, cid, payload, str(exc))
    c = _get_client()

    def mk(s):
        def fill(asset):
            asset.sitelink_asset.link_text = s["link_text"]
            if s.get("description1"):
                asset.sitelink_asset.description1 = s["description1"]
                asset.sitelink_asset.description2 = s["description2"]
            asset.final_urls.append(s["final_url"])
        return fill

    ops = _campaign_asset_ops(c, cid, campaign_id, [mk(s) for s in sitelinks], "SITELINK", ad_group_id)
    return _run_mutate(tool, cid, ops, confirm, payload)


@mcp.tool()
def add_callouts(customer_id: str, campaign_id: str, callouts: List[str], confirm: bool = False) -> Dict[str, Any]:
    """Create callout assets (each <=25 chars) and attach them to a campaign. Dry run unless confirm=true."""
    cid = _cid(customer_id)
    payload = dict(campaign_id=campaign_id, callouts=callouts)
    tool = "add_callouts"
    err = _len_check(callouts, 25, "callout") if callouts else "no callouts given"
    if err:
        return _fail(tool, cid, payload, err)
    try:
        campaign_id = _num_id(campaign_id, "campaign_id")
    except ValueError as exc:
        return _fail(tool, cid, payload, str(exc))
    c = _get_client()

    def mk(text):
        def fill(asset):
            asset.callout_asset.callout_text = text
        return fill

    ops = _campaign_asset_ops(c, cid, campaign_id, [mk(t) for t in callouts], "CALLOUT")
    return _run_mutate(tool, cid, ops, confirm, payload)


@mcp.tool()
def set_status(customer_id: str, resource_name: str, status: str, confirm: bool = False) -> Dict[str, Any]:
    """Set ENABLED or PAUSED on a campaign, ad group, ad (adGroupAds/...~...) or keyword (adGroupCriteria/...~...).
    resource_name must be the full resource name from the read MCP, e.g. customers/123/campaigns/456.
    Dry run unless confirm=true. (REMOVED is intentionally not supported.)"""
    cid = _cid(customer_id)
    payload = dict(resource_name=resource_name, status=status)
    tool = "set_status"
    if status not in ("ENABLED", "PAUSED"):
        return _fail(tool, cid, payload, "status must be ENABLED or PAUSED")
    m = re.fullmatch(r"customers/(\d+)/(campaigns|adGroups|adGroupAds|adGroupCriteria)/\d+(~\d+)?", resource_name)
    if not m:
        return _fail(tool, cid, payload, "unsupported resource name; use customers/<id>/campaigns/<id>, "
                                         "adGroups/<id>, adGroupAds/<id>~<id> or adGroupCriteria/<id>~<id>")
    if m.group(1) != cid:
        return _fail(tool, cid, payload, "resource_name belongs to a different customer id than customer_id")
    c = _get_client()
    op = c.get_type("MutateOperation")
    if "/campaigns/" in resource_name:
        ent = op.campaign_operation.update
        ent.status = getattr(c.enums.CampaignStatusEnum, status)
        upd = op.campaign_operation
    elif "/adGroups/" in resource_name:
        ent = op.ad_group_operation.update
        ent.status = getattr(c.enums.AdGroupStatusEnum, status)
        upd = op.ad_group_operation
    elif "/adGroupAds/" in resource_name:
        ent = op.ad_group_ad_operation.update
        ent.status = getattr(c.enums.AdGroupAdStatusEnum, status)
        upd = op.ad_group_ad_operation
    elif "/adGroupCriteria/" in resource_name:
        ent = op.ad_group_criterion_operation.update
        ent.status = getattr(c.enums.AdGroupCriterionStatusEnum, status)
        upd = op.ad_group_criterion_operation
    else:
        return _fail(tool, cid, payload, "unsupported resource type; use campaigns/, adGroups/, adGroupAds/ or adGroupCriteria/")
    ent.resource_name = resource_name
    upd.update_mask.CopyFrom(protobuf_helpers.field_mask(None, ent._pb))
    return _run_mutate(tool, cid, [op], confirm, payload)


@mcp.tool()
def set_campaign_daily_budget(customer_id: str, campaign_id: str, daily_budget: float, confirm: bool = False) -> Dict[str, Any]:
    """Set a campaign's daily budget (account currency). Refuses if the budget is shared with other campaigns,
    and refuses amounts above the server's configured cap. Dry run unless confirm=true."""
    cid = _cid(customer_id)
    payload = dict(campaign_id=campaign_id, daily_budget=daily_budget)
    tool = "set_campaign_daily_budget"
    if MAX_DAILY_BUDGET is None:
        return _fail(tool, cid, payload, f"{MAX_BUDGET_ENV} is not set; refusing to change budgets")
    if not (0 < daily_budget <= MAX_DAILY_BUDGET):
        return _fail(tool, cid, payload, f"daily_budget must be above 0 and at most {MAX_DAILY_BUDGET:g}")
    try:
        campaign_id = _num_id(campaign_id, "campaign_id")
    except ValueError as exc:
        return _fail(tool, cid, payload, str(exc))
    c = _get_client()
    ga = c.get_service("GoogleAdsService")
    q = ("SELECT campaign.campaign_budget, campaign_budget.explicitly_shared, campaign_budget.amount_micros "
         f"FROM campaign WHERE campaign.id = {int(campaign_id)}")
    rows = list(ga.search(customer_id=cid, query=q))
    if not rows:
        return _fail(tool, cid, payload, "campaign not found")
    row = rows[0]
    if row.campaign_budget.explicitly_shared:
        return _fail(tool, cid, payload, "budget is explicitly shared; refusing to change it via this tool")
    payload["previous_daily_budget"] = row.campaign_budget.amount_micros / 1e6
    op = c.get_type("MutateOperation")
    b = op.campaign_budget_operation.update
    b.resource_name = row.campaign.campaign_budget
    b.amount_micros = int(round(daily_budget * 1_000_000))
    op.campaign_budget_operation.update_mask.CopyFrom(protobuf_helpers.field_mask(None, b._pb))
    return _run_mutate(tool, cid, [op], confirm, payload)


@mcp.tool()
def audit_log_tail(n: int = 20) -> List[Dict[str, Any]]:
    """Return the last n entries of this server's local audit log (dry runs and applied changes)."""
    if not os.path.exists(AUDIT_LOG):
        return []
    with open(AUDIT_LOG, encoding="utf-8") as fh:
        lines = fh.readlines()[-max(1, min(n, 200)):]
    return [json.loads(l) for l in lines]


def main() -> None:
    """Console entrypoint. Modes:
      google-ads-write-mcp                      run the MCP server on stdio
      google-ads-write-mcp --check              print resolved config (no secrets) and exit
      google-ads-write-mcp --list-tools         list tool names and exit
      google-ads-write-mcp --call TOOL ARGS.json  run one tool with JSON arguments and print the result
    """
    summary = _configure()
    if not ALLOWED_CUSTOMER_IDS and "--check" not in sys.argv:
        sys.exit(f"{ALLOWED_ENV} is not set: refusing to start without an account allow-list")
    if "--check" in sys.argv:
        print(json.dumps(summary, indent=1))
        missing = [k for k, v in summary.items() if str(v).startswith("MISSING")]
        sys.exit(1 if missing else 0)
    if "--list-tools" in sys.argv:
        import asyncio
        for t in asyncio.run(mcp.list_tools()):
            print(t.name)
        sys.exit(0)
    if "--call" in sys.argv:
        i = sys.argv.index("--call")
        tool_name, args_path = sys.argv[i + 1], sys.argv[i + 2]
        if tool_name not in TOOL_NAMES:
            sys.exit(f"unknown tool {tool_name!r}; available: {', '.join(TOOL_NAMES)}")
        fn = globals()[tool_name]
        with open(args_path) as fh:
            kwargs = json.load(fh)
        print(json.dumps(fn(**kwargs), indent=1, default=str))
        sys.exit(0)
    mcp.run()  # stdio


if __name__ == "__main__":
    main()
