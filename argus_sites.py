"""
ARGUS website module: version history, pre-publish checks, client export,
and approval-gated publishing to Netlify.

Design rules:
- Every overwrite of a generated site first snapshots the old file, so any
  change can be undone with `revert_site`.
- Publishing to the public internet never happens from an LLM tool call.
  It only runs when Kyle types `publish <slug>` himself or calls the
  authenticated /api/sites/{slug}/publish route.
- Render's disk is wiped on every redeploy, so Netlify (not /preview) is
  where client sites should live long term.
"""

import io
import os
import re
import time
import sqlite3
import zipfile
from typing import Callable, Dict, List, Optional

import httpx

NETLIFY_API = "https://api.netlify.com/api/v1"


def clean_slug(slug: str) -> str:
    return re.sub(r"[^a-z0-9\-]", "", (slug or "").lower())[:64]


class SiteManager:
    def __init__(self, demo_dir: str, get_conn: Callable[[], sqlite3.Connection],
                 netlify_token: Optional[str] = None, http_client: Optional[httpx.Client] = None):
        self.demo_dir = demo_dir
        self.history_dir = os.path.join(demo_dir, "_history")
        self.get_conn = get_conn
        self.netlify_token = (netlify_token if netlify_token is not None
                              else os.getenv("NETLIFY_AUTH_TOKEN", "")).strip()
        self.http = http_client
        os.makedirs(self.history_dir, exist_ok=True)
        self._init_table()

    # ------------------------------------------------------------------ storage
    def _init_table(self) -> None:
        conn = self.get_conn()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS site_deployments (
                slug TEXT PRIMARY KEY,
                provider TEXT NOT NULL DEFAULT 'netlify',
                site_id TEXT,
                url TEXT,
                admin_url TEXT,
                last_deploy_id TEXT,
                last_deployed_at REAL
            )
        """)
        conn.commit()
        conn.close()

    def site_path(self, slug: str) -> str:
        return os.path.join(self.demo_dir, f"{clean_slug(slug)}.html")

    def _slug_history_dir(self, slug: str) -> str:
        return os.path.join(self.history_dir, clean_slug(slug))

    # ------------------------------------------------------------------ versions
    def snapshot(self, slug: str) -> Optional[str]:
        """Copy the current file into history before it is overwritten. Returns snapshot name."""
        src = self.site_path(slug)
        if not os.path.exists(src):
            return None
        d = self._slug_history_dir(slug)
        os.makedirs(d, exist_ok=True)
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{len(os.listdir(d)) + 1:03d}.html"
        with open(src, "rb") as f_in, open(os.path.join(d, name), "wb") as f_out:
            f_out.write(f_in.read())
        return name

    def list_versions(self, slug: str) -> List[str]:
        d = self._slug_history_dir(slug)
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    def revert(self, slug: str, version: str = "") -> str:
        versions = self.list_versions(slug)
        if not versions:
            return f"No saved versions for `{clean_slug(slug)}`."
        target = version if version in versions else versions[-1]
        if version and version not in versions:
            return f"Version `{version}` not found. Available: {', '.join(versions[-10:])}"
        self.snapshot(slug)  # the revert itself is undoable
        with open(os.path.join(self._slug_history_dir(slug), target), "rb") as f_in, \
                open(self.site_path(slug), "wb") as f_out:
            f_out.write(f_in.read())
        return f"Reverted `{clean_slug(slug)}` to `{target}`. The previous state was saved too."

    # ------------------------------------------------------------------ checks
    def check(self, slug: str) -> Dict[str, List[str]]:
        """Pre-publish checks. Errors block publishing; warnings don't."""
        path = self.site_path(slug)
        if not os.path.exists(path):
            return {"errors": [f"`{clean_slug(slug)}.html` does not exist."], "warnings": []}
        html = open(path, encoding="utf-8", errors="ignore").read()
        low = html.lower()
        errors, warnings = [], []
        if "<html" not in low:
            errors.append("Not a full HTML document.")
        if not re.search(r"<title>\s*[^<\s][^<]*</title>", html, re.I):
            errors.append("Missing or empty <title>.")
        if 'name="viewport"' not in low and "name='viewport'" not in low:
            warnings.append("No mobile viewport meta tag; it may look broken on phones.")
        if not re.search(r'<meta[^>]+name=["\']description["\']', html, re.I):
            warnings.append("No meta description (hurts Google search results).")
        for marker in ["lorem ipsum", "example.com", "your business name", "(555)", "555-0", "todo", "placeholder"]:
            if marker in low:
                warnings.append(f"Contains placeholder text: '{marker}'.")
        imgs = re.findall(r"<img\b[^>]*>", html, re.I)
        no_alt = [i for i in imgs if not re.search(r"\balt=", i, re.I)]
        if no_alt:
            warnings.append(f"{len(no_alt)} image(s) missing alt text (accessibility).")
        if "http://" in low:
            warnings.append("Loads something over http:// (browsers may block it on an https site).")
        if len(html) > 2_000_000:
            warnings.append("File is over 2 MB; it may load slowly.")
        return {"errors": errors, "warnings": warnings}

    @staticmethod
    def format_check(slug: str, result: Dict[str, List[str]]) -> str:
        lines = [f"### Pre-publish check: `{clean_slug(slug)}`"]
        if not result["errors"] and not result["warnings"]:
            lines.append("- All checks passed.")
        lines += [f"- ❌ {e}" for e in result["errors"]]
        lines += [f"- ⚠️ {w}" for w in result["warnings"]]
        return "\n".join(lines)

    # ------------------------------------------------------------------ export
    def export_zip(self, slug: str) -> bytes:
        """Zip with the site as index.html, ready to hand to a client or upload anywhere."""
        path = self.site_path(slug)
        if not os.path.exists(path):
            raise FileNotFoundError(clean_slug(slug))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(path, "index.html")
        return buf.getvalue()

    # ------------------------------------------------------------------ publish
    def get_deployment(self, slug: str) -> Optional[Dict]:
        conn = self.get_conn()
        row = conn.execute("SELECT * FROM site_deployments WHERE slug = ?", (clean_slug(slug),)).fetchone()
        conn.close()
        return dict(row) if row else None

    def _client(self) -> httpx.Client:
        return self.http or httpx.Client(timeout=60.0)

    def publish(self, slug: str, allow_warnings: bool = True) -> str:
        """Deploy to Netlify. Call ONLY from a human-initiated path."""
        slug = clean_slug(slug)
        if not self.netlify_token:
            return "Publishing isn't set up: add `NETLIFY_AUTH_TOKEN` in Render's environment settings."
        result = self.check(slug)
        if result["errors"]:
            return self.format_check(slug, result) + "\n\nFix the errors above before publishing."
        if result["warnings"] and not allow_warnings:
            return self.format_check(slug, result) + "\n\nResend with `publish <slug> anyway` to publish with warnings."

        headers = {"Authorization": f"Bearer {self.netlify_token}", "User-Agent": "ARGUS"}
        client = self._client()
        try:
            dep = self.get_deployment(slug)
            if not dep or not dep.get("site_id"):
                r = client.post(f"{NETLIFY_API}/sites", headers=headers, json={})
                r.raise_for_status()
                site = r.json()
                dep = {"site_id": site["id"], "url": site.get("ssl_url") or site.get("url"),
                       "admin_url": site.get("admin_url", "")}
            r = client.post(f"{NETLIFY_API}/sites/{dep['site_id']}/deploys",
                            headers={**headers, "Content-Type": "application/zip"},
                            content=self.export_zip(slug))
            r.raise_for_status()
            deploy = r.json()
        except httpx.HTTPStatusError as e:
            return f"Netlify rejected the publish ({e.response.status_code}): {e.response.text[:300]}"
        except httpx.HTTPError as e:
            return f"Couldn't reach Netlify: {e}"
        finally:
            if self.http is None:
                client.close()

        conn = self.get_conn()
        conn.execute("""
            INSERT OR REPLACE INTO site_deployments
            (slug, provider, site_id, url, admin_url, last_deploy_id, last_deployed_at)
            VALUES (?, 'netlify', ?, ?, ?, ?, ?)
        """, (slug, dep["site_id"], dep["url"], dep.get("admin_url", ""), deploy.get("id", ""), time.time()))
        conn.commit()
        conn.close()

        out = [f"## 🌐 `{slug}` is live", f"- **Public URL:** {dep['url']}"]
        if dep.get("admin_url"):
            out.append(f"- **Netlify settings (custom domain etc.):** {dep['admin_url']}")
        if result["warnings"]:
            out.append("\n" + self.format_check(slug, result))
        return "\n".join(out)
