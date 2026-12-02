import hashlib
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from deploy.vps import onboard_location_site as site

HOST = "jp.notes.example.com"
IP = "203.0.113.8"


def test_unproxied_exact_record_is_reused_and_conflicts_are_refused():
    correct = {"type": "A", "content": IP, "proxied": False}
    assert site.classify_records([], IP) == "create"
    assert site.classify_records([correct], IP) == "keep"
    for rows in (
        [{**correct, "proxied": True}],
        [{**correct, "content": "203.0.113.9"}],
        [correct, {"type": "AAAA", "content": "2001:db8::1"}],
        [{"type": "CNAME", "content": "elsewhere.example.com"}],
        [correct, correct],
    ):
        with pytest.raises(site.SiteOnboardingError, match="conflicting DNS"):
            site.classify_records(rows, IP)


def test_cloudflare_writes_only_new_dns_only_a(monkeypatch):
    calls = []
    rows = []

    def request(method, *, payload):
        calls.append((method, payload))
        rows.append(payload)

    fake = SimpleNamespace(zone_name="example.com", records=lambda _name: list(rows), request=request)
    monkeypatch.setattr(site, "public_ips", lambda _: [{IP}, {IP}] if rows else [set(), set()])
    assert site.plan_dns(HOST, IP, fake) == "create"
    assert not calls
    site.ensure_dns(HOST, IP, fake, timeout=5)
    site.ensure_dns(HOST, IP, fake, timeout=5)
    assert calls == [("POST", {"type": "A", "name": HOST, "content": IP, "proxied": False, "ttl": 300})]


def test_manual_dns_and_wildcard_are_not_overwritten(monkeypatch):
    monkeypatch.setattr(site, "public_ips", lambda _: [{IP}, {IP}])
    assert site.plan_dns(HOST, IP, None) == "keep"
    with pytest.raises(site.SiteOnboardingError, match="shadow"):
        site.plan_dns(HOST, IP, SimpleNamespace(zone_name="example.com", records=lambda _: []))
    with pytest.raises(site.SiteOnboardingError, match="zone apex"):
        site.check_zone(SimpleNamespace(zone_name="example.com"), "example.com")


def test_credentials_from_ignored_root_env_require_private_mode_and_never_repr_token(monkeypatch, tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("*.env\n")
    monkeypatch.setattr(site.add_server, "ROOT", tmp_path)
    p = tmp_path / ".env"
    token = "CLOUDFLARE_DUMMY_TEST_ONLY"
    p.write_text(f"CLOUDFLARE_API_TOKEN={token}\nCLOUDFLARE_ZONE_ID={'a' * 32}\nCLOUDFLARE_ZONE_NAME=example.com\n")
    p.chmod(0o644)
    with pytest.raises(site.SiteOnboardingError, match="0600"):
        site.load_cloudflare(p)
    p.chmod(0o600)
    assert token not in repr(site.load_cloudflare(p))
    subprocess.run(["git", "add", "-f", ".env"], cwd=tmp_path, check=True)
    with pytest.raises(site.SiteOnboardingError, match="ignored and untracked"):
        site.load_cloudflare(p)


def test_entry_website_uses_independent_origin_and_russian_pages(tmp_path):
    site.render_site_bundle(tmp_path, HOST, IP, port=18444, language="ru")
    cfg = (tmp_path / "Caddyfile").read_text()
    assert f"{HOST}:18444" in cfg and "/etc/aegis-location-site-18444/site" in cfg
    assert '<html lang="ru">' in (tmp_path / "index.html").read_text()


def test_website_bundle_has_real_pages_manifest_and_domain_specific_config(tmp_path):
    site.render_site_bundle(tmp_path, HOST, IP)
    expected = {
        "index.html",
        "https.html",
        "sha256.html",
        "journal.html",
        "style.css",
        "Caddyfile",
        "robots.txt",
        "sitemap.xml",
        "identity",
    }
    manifest = (tmp_path / "manifest.sha256").read_text().splitlines()
    entries = {line.split()[1]: line.split()[0] for line in manifest}
    assert set(entries) == expected
    assert all(
        hashlib.sha256((tmp_path / filename).read_bytes()).hexdigest() == digest for filename, digest in entries.items()
    )
    cfg = (tmp_path / "Caddyfile").read_text()
    assert f"{HOST}:18443" in cfg and f"bind {IP}" in cfg and "includeSubDomains" not in cfg
    assert 'Strict-Transport-Security "max-age=31536000"' in cfg
    assert f"https://{HOST}/sitemap.xml" in (tmp_path / "robots.txt").read_text()
    assert len((tmp_path / "sitemap.xml").read_text().split("<loc>")) == 5
    subprocess.run(["bash", "-n", str(Path(site.__file__).with_suffix(".sh"))], check=True)
