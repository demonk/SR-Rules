#!/usr/bin/env python3
"""Merge upstream domain lists with domains used by sr_top500_whitelist_ad.conf."""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
DIRECT_LIST_URL = (
    "https://cdn.jsdelivr.net/gh/Loyalsoldier/"
    "v2ray-rules-dat@release/direct-list.txt"
)
GFW_LIST_URL = (
    "https://cdn.jsdelivr.net/gh/Loyalsoldier/v2ray-rules-dat@release/gfw.txt"
)
ACTIONS = ("DIRECT", "PROXY")
APPLE_DOMAIN_SUFFIXES = (
    "apple.com", "apple.com.cn", "apple.news", "apple-dns.net", "apple-mapkit.com",
    "aaplimg.com", "cdn-apple.com", "icloud.com", "icloud.com.cn",
    "icloud-content.com", "me.com", "mzstatic.com", "itunes.com",
    "apple.com.akadns.net", "apple.com.edgekey.net",
    "apple.com.edgekey.net.globalredir.akadns.net",
    "apple-mapkit.com.akadns.net", "apple-support.akadns.net",
    "cdn-apple.com.akadns.net", "icloud.com.akadns.net", "itunes-apple.com.akadns.net",
    "ls-apple.com.akadns.net", "origin-apple.com.akadns.net",
    "push-apple.com.akadns.net", "apple.comscoreresearch.com",
)
APPLE_SUBDOMAIN_SUFFIXES = tuple(f".{suffix}" for suffix in APPLE_DOMAIN_SUFFIXES)


def normalize_domain(value: str) -> str:
    return value.strip().lower().rstrip(".")


def split_rule(line: str) -> list[str]:
    return [part.strip() for part in line.strip().split(",")]


def read_config(path: Path) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Read explicit domains and remote RULE-SET URLs for DIRECT and PROXY."""
    domains = {action: set() for action in ACTIONS}
    rulesets = {action: set() for action in ACTIONS}

    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue

        parts = split_rule(line)
        if len(parts) != 3:
            continue

        rule_type, value, action = parts[0].upper(), parts[1], parts[2].upper()
        if action not in ACTIONS:
            continue

        if rule_type in {"DOMAIN", "DOMAIN-SUFFIX"}:
            domain = normalize_domain(value)
            if domain:
                domains[action].add(domain)
        elif rule_type == "RULE-SET" and value.startswith(("https://", "http://")):
            # Non-URL values such as LAN are Shadowrocket built-in sets.
            rulesets[action].add(value)

    return domains, rulesets


def domains_from_plain_list(text: str) -> set[str]:
    domains = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        domain = normalize_domain(line)
        if domain:
            domains.add(domain)
    return domains


def domains_from_ruleset(text: str) -> set[str]:
    domains = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        parts = split_rule(line)
        if len(parts) >= 2 and parts[0].upper() in {"DOMAIN", "DOMAIN-SUFFIX"}:
            domain = normalize_domain(parts[1])
            if domain:
                domains.add(domain)
    return domains


def download(url: str, retries: int = 4, timeout: int = 90) -> str:
    """Download UTF-8 text, retrying transient network and HTTP errors."""
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            request = urllib.request.Request(
                url,
                headers={"User-Agent": "SR-Rules-domain-list-builder/1.0"},
            )
            with urllib.request.urlopen(request, timeout=timeout) as response:
                text = response.read().decode("utf-8-sig")
            if not text.strip():
                raise ValueError("downloaded file is empty")
            return text
        except (urllib.error.URLError, TimeoutError, UnicodeError, ValueError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(2 ** (attempt - 1))

    raise RuntimeError(f"download failed after {retries} attempts: {url}: {last_error}")


def atomic_write_lines(path: Path, lines: set[str]) -> None:
    """Write a deterministic plain domain list without timestamps."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
            output.write("\n".join(sorted(lines)))
            output.write("\n")
        os.chmod(temporary_name, 0o644)
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Expand DIRECT/PROXY RULE-SET rules in the whitelist_ad config and "
            "merge their domains into direct-list.txt and gfw.txt."
        )
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=REPO_ROOT / "dist" / "sr_top500_whitelist_ad.conf",
        help="generated Shadowrocket config (default: %(default)s)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=REPO_ROOT / "dist",
        help="output directory (default: %(default)s)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=6,
        help="parallel downloads (default: %(default)s)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.workers < 1:
        raise ValueError("--workers must be at least 1")
    if not args.config.is_file():
        raise FileNotFoundError(f"config not found: {args.config}")

    local_domains, rulesets = read_config(args.config)
    upstream_urls = {"DIRECT": DIRECT_LIST_URL, "PROXY": GFW_LIST_URL}
    all_ruleset_urls = set().union(*rulesets.values())
    urls = set(upstream_urls.values()) | all_ruleset_urls

    print(f"Config: {args.config}")
    print(
        f"Downloading {len(upstream_urls)} upstream lists and "
        f"{len(all_ruleset_urls)} unique remote RULE-SET files..."
    )
    contents: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {executor.submit(download, url): url for url in sorted(urls)}
        for future in as_completed(futures):
            url = futures[future]
            contents[url] = future.result()
            print(f"  downloaded: {url}")

    merged_lists = {}
    for action in ACTIONS:
        upstream = domains_from_plain_list(contents[upstream_urls[action]])
        if not upstream:
            raise ValueError(f"no domains found in upstream list: {upstream_urls[action]}")

        expanded = set(local_domains[action])
        print(
            f"[{action}] explicit domains: {len(local_domains[action])}; "
            f"RULE-SET files: {len(rulesets[action])}"
        )
        for url in sorted(rulesets[action]):
            rule_domains = domains_from_ruleset(contents[url])
            expanded.update(rule_domains)
            print(f"  {url}: {len(rule_domains)} domains")

        merged_lists[action] = upstream | expanded
        print(
            f"[{action}] upstream={len(upstream)}, expanded local={len(expanded)}, "
            f"added={len(expanded - upstream)}, overlap={len(expanded & upstream)}"
        )

    apple_domains = {
        domain for domain in merged_lists["PROXY"]
        if domain in APPLE_DOMAIN_SUFFIXES or domain.endswith(APPLE_SUBDOMAIN_SUFFIXES)
    }
    merged_lists["PROXY"].difference_update(apple_domains)
    merged_lists["DIRECT"].update(apple_domains)
    print(f"Moved {len(apple_domains)} Apple domains from PROXY to DIRECT")

    for action, output_name in (("DIRECT", "direct-list.txt"), ("PROXY", "gfw.txt")):
        output_path = args.output_dir / output_name
        atomic_write_lines(output_path, merged_lists[action])
        print(f"[{action}] total={len(merged_lists[action])}")
        print(f"  wrote: {output_path}")

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
