"""Validate recorded rule identities without substituting the current indicator sources."""

import re

from vision import SYMBOLS, DataError, encode, sha


def require(condition, code):
    if not condition:
        raise DataError(code)


def release_demo(manifest, code):
    """Check the pinned release itself, independently of any directory markers."""
    require(isinstance(manifest, dict) and isinstance(manifest.get("series"), dict)
            and set(manifest["series"]) == set(SYMBOLS), code)
    demo = manifest.get("demo", False)
    usage = manifest.get("usage")
    require(type(demo) is bool and (usage is None or isinstance(usage, str)), code)
    label = (usage or "").strip().upper()
    if (label.startswith("DEMO") or "(DEMO)" in label
            or manifest.get("available_utc") == "Artificial daily candles for offline exercises only"):
        require(demo, code)
    for item in manifest["series"].values():
        require(isinstance(item, dict) and item.get("demo", demo) is demo, code)
        pages = item.get("pages", [])
        require(isinstance(pages, list) and all(
            isinstance(page, dict) and page.get("demo", False) is demo for page in pages
        ), code)
    return demo


def report_demo(summary, code):
    """A portable night must agree with every proposal about synthetic inputs."""
    def labelled(item):
        source = item.get("source", "")
        require(isinstance(source, str), code)
        label = source.strip().upper()
        synthetic = label.startswith("DEMO") or "(DEMO)" in label
        if "demo" in item:
            require(type(item["demo"]) is bool and (not label or item["demo"] is synthetic), code)
            return item["demo"]
        return synthetic

    demo = labelled(summary)
    for row in summary["rows"]:
        if "proposal" in row:
            proposal = row["proposal"]
            require(isinstance(proposal, dict) and labelled(proposal) is demo, code)
    return demo


def check_report_scope(summary, demo, code):
    """Bind the header and every recorded proposal to the verified release."""
    require(report_demo(summary, code) is demo, code)
    if demo and summary["spec"]["mode"] == "research":
        require(all("proposal" in row for row in summary["rows"]), code)


def semantic_rule(symbol, family, period):
    components = sorted(family.split("-and-"))
    return dict(symbol=symbol, period=period, components=components,
                operator="AND" if len(components) > 1 else "single",
                interval="1d", execution="next_close", portfolio="spot_long_or_cash")


def recorded_catalog(study, dataset):
    # Pre-L29 reports have no catalog or passports. Never reconstruct old
    # source digests from the code installed on the reviewing machine.
    if "catalog" not in study:
        return None
    catalog = study["catalog"]
    require(isinstance(catalog, dict) and catalog.get("schema") == "idea-catalog-v1"
            and catalog.get("dataset") == dataset
            and isinstance(catalog.get("sources"), dict)
            and isinstance(catalog.get("implementation"), dict), "TRIAL_CATALOG")
    for digest in catalog["implementation"].values():
        require(isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest), "TRIAL_CATALOG")
    return sha(encode(catalog))


def check_passport(proposal, idea, study, catalog_id):
    if catalog_id is None:
        require("passport" not in proposal, "TRIAL_PASSPORT")
        return
    ticket = proposal.get("passport")
    require(isinstance(ticket, dict) and ticket.get("schema") == "idea-v1"
            and ticket.get("proposedOn") == proposal["day"]
            and ticket.get("catalogSha256") == catalog_id, "TRIAL_PASSPORT")
    rule = semantic_rule(idea["symbol"], idea["family"], idea["period"])
    require(ticket.get("semanticKey") == sha(encode(rule)), "TRIAL_KEY")
    # Canonical JSON distinguishes integers from floats and booleans.
    require(encode({k: ticket.get(k) for k in rule}) == encode(rule), "TRIAL_PASSPORT")
    catalog = study["catalog"]
    for component in ticket["components"]:
        source = catalog["sources"].get(component)
        require(isinstance(source, dict) and isinstance(source.get("modules"), list) and source["modules"]
                and all(isinstance(m, str) and m in catalog["implementation"] for m in source["modules"]),
                "TRIAL_CATALOG")
