# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The webgate HTTP surface — a UI-agnostic forward-auth gate (ADR-003).

Routes, all public (the gate IS the authenticator):

- ``GET  /gate/login``  — the password form (Axiom's default web auth UI).
- ``POST /gate/login``  — authenticate, set the session cookie, redirect.
- ``GET  /gate/forgot`` — password-help page (no email reset flow yet).
- ``GET  /gate/verify`` — the forward-auth check an edge proxy subrequests:
  200 + ``X-Axiom-User-*`` headers when a valid session is present, else 401.
- ``GET|POST /gate/logout`` — clear the session (GET so a browser navigation /
  a consumer UI's post-signout redirect can end the gate session in one hop).

The session cookie is a ``webauth`` ES256 token, so the OIDC fast-follow reuses
it verbatim: ``oauth``'s ``SubjectResolver`` reads the same cookie via
``session_from_cookies`` and an already-logged-in browser sails through
``/oauth/authorize`` — one login for cookie-session and OIDC alike.

The login UI is Axiom's default: theme-aware (light/dark), responsive, fully
self-contained (no external fonts/CDN — inline CSS/JS), and **brand-neutral** —
consumers pass a :class:`LoginBrand` to skin it (product name, accent, logo,
forgot/sign-up links). No consumer colour is baked into the platform default.
"""

from __future__ import annotations

import html
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from pydantic import BaseModel

from axiom.webauth import (
    User,
    UserStore,
    authenticate,
    get_user_store,
    issue_session_token,
    session_from_cookies,
)
from axiom.webauth.session import DEFAULT_SESSION_TTL, REMEMBER_SESSION_TTL, session_cookie_name

from ..oidc import (
    MAX_REAUTH_AGE,
    TXN_COOKIE,
    JwksCache,
    OidcSignIn,
    OidcSignInError,
    UrllibHttp,
    explain_idp_error,
    providers_from_env,
    verify_txn,
)
from ..oidc import (
    begin as oidc_begin,
)
from ..oidc import (
    complete as oidc_complete,
)
from ..oidc import (
    rediscover as oidc_rediscover,
)

_LOG = logging.getLogger("axiom.webgate")

# "Remember me" extends the session well beyond the default browser-session TTL.
# One value, declared in webauth, because the signing-key rotation's retire-after
# window is read from it.
REMEMBER_TTL = REMEMBER_SESSION_TTL

# Accent is injected into <style>; constrain it to a colour literal so config can
# never smuggle CSS (defence in depth — it is dev config, not user input).
_ACCENT_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$|^[a-zA-Z]{3,20}$")
_DEFAULT_ACCENT = (
    "#bf5700"  # Axiom's default brand accent (UT burnt orange); per-consumer overridable
)


def _branded(name: str, fallback: str) -> str:
    """One field of the ACTIVE product's branding, or ``fallback``.

    The login page said "Axiom" on every deployment, including ones whose CLI,
    banner and docs say something else — a sign-in screen is the first thing a
    user sees, and it named the platform underneath rather than the product
    they were handed. `BrandingConfig` has carried the product's identity all
    along; this page simply never asked.

    Never raises: a branding lookup must not be able to break sign-in.
    """
    try:
        from axiom.infra.branding import get_branding

        value = getattr(get_branding(), name, "") or ""
        return value if isinstance(value, str) and value else fallback
    except Exception:  # noqa: BLE001 - branding is cosmetic; sign-in is not
        return fallback


def _brand_product() -> str:
    """The name the sign-in page is headed by: the product's, when a product registered its
    branding, else the platform's as the application rail writes it ("Axiom OS"). The CLI's
    default ("Axiom", ``get_branding()``) is not a brand anyone supplied, so it never heads it."""
    from axiom.infra.web_brand import SIGN_IN_PRODUCT_NAME

    try:
        from axiom.infra.branding import supplied

        brand = supplied()
        name = getattr(brand, "product_name", "") if brand is not None else ""
        return name if isinstance(name, str) and name else SIGN_IN_PRODUCT_NAME
    except Exception:  # noqa: BLE001 - branding is cosmetic; sign-in is not
        return SIGN_IN_PRODUCT_NAME


def _brand_footer() -> str:
    return f"Protected by {_brand_product()}"


def _brand_accent() -> str:
    # `web_accent` is a CSS colour; `accent_color` is an ANSI escape and is
    # deliberately not consulted here.
    return _branded("web_accent", _DEFAULT_ACCENT)


@dataclass(frozen=True)
class LoginBrand:
    """How to skin the default login UI. All fields optional, and the defaults
    follow the ACTIVE product's `BrandingConfig` — so a consumer distribution
    is branded out of the box and overrides only what it needs."""

    product_name: str = field(default_factory=_brand_product)
    tagline: str = "Sign in to continue"
    accent: str = field(default_factory=_brand_accent)
    logo: str = ""  # inline SVG or an emoji; defaults to the product initial
    forgot_url: str = ""  # where "Forgot password?" links (default: /gate/forgot)
    signup_url: str = ""  # if set, show a "Create account" link
    login_hint: str = ""  # optional custom line under the form (overrides the default hint)
    support_email: str = ""  # if set, "ask your administrator" (and the forgot page) link to it
    footer: str = field(default_factory=_brand_footer)  # subtle footer; "" hides it

    def safe_accent(self) -> str:
        return self.accent if _ACCENT_RE.match(self.accent or "") else _DEFAULT_ACCENT

    def mark(self) -> str:
        # A visual anchor at the top of the card. Custom logo wins; otherwise the
        # product's initial in an accent-tinted tile.
        if self.logo:
            return self.logo
        return html.escape((self.product_name or "A").strip()[:1].upper())


def _issuer(request: Request) -> str:
    override = os.getenv("AXIOM_GATE_ISSUER") or os.getenv("OAUTH_ISSUER")
    if override:
        return override.rstrip("/")
    return str(request.base_url).rstrip("/")


def _default_secure() -> bool:
    # Secure cookies by default; opt out only for a local http bring-up.
    return os.getenv("AXIOM_GATE_INSECURE_COOKIE", "").lower() not in {"1", "true", "yes"}


def _safe_next(target: str | None) -> str:
    """Only permit a local path — never an absolute or protocol-relative URL.

    Prevents the login form's ``next`` from being turned into an open redirect.
    """
    if (
        not target
        or not target.startswith("/")
        or target.startswith("//")
        or target.startswith("/\\")
    ):
        return "/"
    return target


class _SessionLogin(BaseModel):
    """JSON login body for the XHR seam (the Vite UI). Field names mirror what a
    React auth client sends; ``remember`` extends the session like the form."""

    email: str
    password: str
    remember: bool = False


def _own_handle(sub: str, email: str, site: str | None) -> str:
    try:
        from axiom.extensions.builtins.webgate.api.self_key_route import _principal_of

        found = _principal_of({"sub": sub, "email": email, "site": site or ""})
        if found:
            return found
    except Exception:  # noqa: BLE001 - the probe still answers who is signed in
        pass
    from axiom.webauth.users import _handle_name

    name = _handle_name(sub)
    return f"@{name}:{site}" if site else f"@{name}"


def _signing_roles(claims: dict) -> list[str]:
    """The signing roles this session's person holds at their site (the log's role table, and
    any the site pairs with their gate roles), so a signing page can say "B. Lead, lead".

    Never the gate role in their place, and an empty list when the person cannot be named
    or no site is known: the probe still answers who is signed in.
    """
    try:
        from axiom.extensions.builtins.attest.naming import signer_handle, signer_site
        from axiom.extensions.builtins.attest.roles import roles_for
        from axiom.infra.paths import get_user_state_dir

        site = signer_site(claims)
        if not site:
            return []
        gate_roles = tuple(str(r) for r in (claims.get("roles") or ()))
        return list(
            roles_for(
                signer_handle(claims), site, state_dir=get_user_state_dir(), gate_roles=gate_roles
            )
        )
    except Exception:  # noqa: BLE001 - an unreadable role table leaves the identity answer intact
        return []


def _user_public(claims_or_user: dict | User) -> dict:
    """The identity a browser UI reads after login. Includes both ``roles`` (the
    Axiom shape) and ``role`` (first role) so a SoilMetrix-style client that reads
    ``role`` converges without changes.

    From a session it also says when that session signed in (``signed_in_at``,
    UTC ISO 8601, from the token's ``auth_time``), so a page that signs for the
    person can say "signed in at 14:31". A bare account (no session yet) has none.
    """
    signed_in_at: str | None = None
    if isinstance(claims_or_user, User):
        sub, email, name = claims_or_user.user_id, claims_or_user.email, claims_or_user.name
        roles = list(claims_or_user.roles)
        site = claims_or_user.site
    else:
        sub = str(claims_or_user.get("sub", ""))
        email = str(claims_or_user.get("email", ""))
        name = str(claims_or_user.get("name", ""))
        roles = list(claims_or_user.get("roles", []) or [])
        site = claims_or_user.get("site") or None
        auth_time = claims_or_user.get("auth_time")
        if isinstance(auth_time, (int, float)) and not isinstance(auth_time, bool):
            signed_in_at = datetime.fromtimestamp(int(auth_time), tz=UTC).isoformat()
    return {
        "sub": sub,
        "email": email,
        "name": name,
        "roles": roles,
        "role": roles[0] if roles else "",
        "site": site,
        # The handle the node knows this person by (the gate's own rule), so a page can say "you".
        "handle": _own_handle(sub, email, site),
        "signed_in_at": signed_in_at,
    }


_CSS = """
:root{
  --accent:%%ACCENT%%;
  --bg:#eef0f3; --card:#fff; --text:#1a1d21; --muted:#6b7280; --border:#dcdfe4;
  --input:#fff; --ring:color-mix(in srgb,var(--accent) 30%,transparent);
  --err-bg:#fdeceb; --err-bd:#f3c4c0; --err-tx:#b42318;
  --shadow:0 12px 34px rgba(16,24,40,.10),0 1px 3px rgba(16,24,40,.06);
}
@media (prefers-color-scheme:dark){:root{
  --bg:#0d1017; --card:#161a21; --text:#e7e9ec; --muted:#98a1ad; --border:#2a303a;
  --input:#0f131a; --err-bg:#3a1d1d; --err-bd:#6b2b2b; --err-tx:#f5b5b1;
  --shadow:0 12px 34px rgba(0,0,0,.5),0 1px 3px rgba(0,0,0,.4);
}}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;padding:24px;display:flex;align-items:center;justify-content:center;
  background:var(--bg);color:var(--text);line-height:1.5;-webkit-font-smoothing:antialiased;
  font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
.card{background:var(--card);width:100%;max-width:400px;border:1px solid var(--border);
  border-radius:16px;box-shadow:var(--shadow);padding:40px 36px}
.brand{display:flex;flex-direction:column;align-items:center;text-align:center;margin-bottom:26px}
.mark{width:46px;height:46px;border-radius:13px;display:flex;align-items:center;justify-content:center;
  background:color-mix(in srgb,var(--accent) 14%,transparent);color:var(--accent);
  font-size:22px;font-weight:700;margin-bottom:14px}
.title{font-size:20px;font-weight:640;margin:0}
.tagline{font-size:14px;color:var(--muted);margin:4px 0 0}
form{display:flex;flex-direction:column;gap:15px}
.field{display:flex;flex-direction:column;gap:6px}
label{font-size:13px;font-weight:560;color:var(--muted)}
.pw{position:relative;display:flex;align-items:center}
input[type=email],input[type=password],input[type=text]{
  width:100%;height:44px;padding:0 13px;font-size:16px;color:var(--text);background:var(--input);
  border:1px solid var(--border);border-radius:10px;outline:none;
  transition:border-color .15s,box-shadow .15s}
input::placeholder{color:var(--muted);opacity:.7}
input:focus{border-color:var(--accent);box-shadow:0 0 0 3px var(--ring)}
.pw input{padding-right:66px}
.toggle{position:absolute;right:5px;height:32px;padding:0 11px;border:0;background:transparent;
  color:var(--muted);font-size:12px;font-weight:650;cursor:pointer;border-radius:7px}
.toggle:hover{color:var(--text)}
.row{display:flex;align-items:center;justify-content:space-between;font-size:13px;margin-top:1px}
.remember{display:flex;align-items:center;gap:8px;color:var(--muted);cursor:pointer;user-select:none}
.remember input{width:16px;height:16px;accent-color:var(--accent);cursor:pointer}
a{color:var(--accent);text-decoration:none;font-weight:560}
a:hover{text-decoration:underline}
.submit{height:46px;margin-top:5px;border:0;border-radius:10px;background:var(--accent);color:#fff;
  font-size:15px;font-weight:620;cursor:pointer;transition:filter .15s}
.submit:hover{filter:brightness(1.07)}
.submit:active{filter:brightness(.94)}
.error{background:var(--err-bg);border:1px solid var(--err-bd);color:var(--err-tx);
  font-size:13px;padding:10px 12px;border-radius:10px;margin-bottom:16px}
.sso-list{display:flex;flex-direction:column;gap:10px;margin-bottom:18px}
.sso{display:flex;align-items:center;justify-content:center;gap:10px;height:46px;
  border:1px solid var(--border);border-radius:10px;background:var(--input);
  color:var(--text);font-size:15px;font-weight:620;text-decoration:none;transition:border-color .15s}
.sso:hover{border-color:var(--accent);text-decoration:none}
.sso svg{width:18px;height:18px;flex:0 0 18px}
.or{display:flex;align-items:center;gap:12px;color:var(--muted);font-size:12px;margin-bottom:16px}
.or:before,.or:after{content:"";flex:1;height:1px;background:var(--border)}
.alt{text-align:center;font-size:13px;color:var(--muted);margin:18px 0 0}
.footer{text-align:center;font-size:12px;color:var(--muted);margin-top:22px}
.help{font-size:14px;color:var(--muted);text-align:center;margin:0}
@media (max-width:440px){body{padding:16px}.card{padding:30px 22px;border-radius:14px}}
"""


def _shell(brand: LoginBrand, *, title: str, inner: str, status: int = 200) -> HTMLResponse:
    css = _CSS.replace("%%ACCENT%%", brand.safe_accent())
    doc = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{html.escape(title)}</title><style>{css}</style></head><body>"
        f'<main class="card">{inner}</main></body></html>'
    )
    # An auth page carries per-attempt state (the error, the pre-filled
    # address, the next target). None of it may be replayed from a cache
    # — least of all a shared one.
    return HTMLResponse(doc, status_code=status, headers={"cache-control": "no-store"})


def _brand_header(brand: LoginBrand) -> str:
    name = html.escape(brand.product_name)
    tag = f'<p class="tagline">{html.escape(brand.tagline)}</p>' if brand.tagline else ""
    return (
        '<div class="brand">'
        f'<div class="mark">{brand.mark()}</div>'
        f'<h1 class="title">{name}</h1>{tag}</div>'
    )


_GLYPHS = {
    # small inline marks; currentColor for the generic ones, brand colors for the known two
    "google": (
        '<svg viewBox="0 0 48 48" aria-hidden="true">'
        '<path fill="#EA4335" d="M24 9.5c3.5 0 6.6 1.2 9.1 3.6l6.8-6.8C35.7 2.4 30.2 0 24 0 14.6 0 6.5 5.4 2.6 13.2l7.9 6.2C12.4 13.4 17.7 9.5 24 9.5z"/>'
        '<path fill="#4285F4" d="M46.5 24.5c0-1.6-.1-3.1-.4-4.5H24v9h12.7c-.6 3-2.3 5.5-4.8 7.2l7.7 6c4.5-4.2 6.9-10.4 6.9-17.7z"/>'
        '<path fill="#FBBC05" d="M10.5 28.6a14.5 14.5 0 0 1 0-9.2l-7.9-6.2a24 24 0 0 0 0 21.6l7.9-6.2z"/>'
        '<path fill="#34A853" d="M24 48c6.2 0 11.4-2 15.2-5.6l-7.7-6c-2.1 1.4-4.8 2.3-7.5 2.3-6.3 0-11.6-3.9-13.5-9.4l-7.9 6.2C6.5 42.6 14.6 48 24 48z"/>'
        "</svg>"
    ),
    "entra": (
        '<svg viewBox="0 0 21 21" aria-hidden="true">'
        '<rect x="0" y="0" width="10" height="10" fill="#F25022"/>'
        '<rect x="11" y="0" width="10" height="10" fill="#7FBA00"/>'
        '<rect x="0" y="11" width="10" height="10" fill="#00A4EF"/>'
        '<rect x="11" y="11" width="10" height="10" fill="#FFB900"/>'
        "</svg>"
    ),
    "oidc": (
        '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        '<rect x="3" y="10" width="18" height="11" rx="2"/>'
        '<path d="M7 10V7a5 5 0 0 1 10 0v3"/>'
        "</svg>"
    ),
}


_GLYPHS.update(
    {
        "aws": '<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
        '<path d="M12 2l9 5v10l-9 5-9-5V7z" fill="none" stroke="#ff9900" stroke-width="2"/>'
        '<path d="M12 12l9-5M12 12L3 7M12 12v10" stroke="#ff9900" stroke-width="2" fill="none"/></svg>',
        "cloudflare": '<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
        '<path d="M19 18H7a4 4 0 1 1 .6-7.96A5.5 5.5 0 0 1 18.2 12H19a3 3 0 0 1 0 6z" fill="#f6821f"/></svg>',
        "okta": '<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
        '<circle cx="12" cy="12" r="8" fill="none" stroke="#007dc1" stroke-width="5"/></svg>',
        "auth0": '<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
        '<path d="M12 2l8 3v7c0 5-3.5 8.5-8 10-4.5-1.5-8-5-8-10V5z" fill="#eb5424"/></svg>',
        "keycloak": '<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
        '<circle cx="8" cy="12" r="4" fill="none" stroke="#4d4d4d" stroke-width="2.5"/>'
        '<path d="M12 12h9m-3 0v4m-3-4v3" stroke="#4d4d4d" stroke-width="2.5" fill="none"/></svg>',
        "gitlab": '<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
        '<path d="M12 21L3 14l2-9 3 6h8l3-6 2 9z" fill="#fc6d26"/></svg>',
    }
)


def _first_time_hint(brand: LoginBrand, providers: list[OidcSignIn]) -> str:
    """One honest line about how an account comes to exist here."""
    from .account_flows import self_signup_enabled

    if brand.login_hint:
        return f'<p class="alt">{html.escape(brand.login_hint)}</p>'
    if self_signup_enabled():
        return '<p class="alt">New here? <a href="/gate/signup">Create an account</a></p>'
    if brand.signup_url:
        return (
            f'<p class="alt">New here? <a href="{html.escape(brand.signup_url, quote=True)}">'
            "Create an account</a></p>"
        )
    jit = next((p for p in providers if p.jit), None)
    if jit is not None:
        return (
            f'<p class="alt">First time here? Use <strong>{html.escape(jit.label)}</strong> '
            "and your account is created automatically.</p>"
        )
    if brand.support_email:
        mail = html.escape(brand.support_email, quote=True)
        return (
            f'<p class="alt">Need an account? <a href="mailto:{mail}?subject='
            f'{quote(brand.product_name + " account request")}">'
            "Ask your administrator</a> for an invite.</p>"
        )
    return '<p class="alt">Need an account? Ask your administrator for an invite.</p>'


def _login_page(
    next_target: str,
    brand: LoginBrand,
    *,
    error: str | None = None,
    sso: OidcSignIn | list[OidcSignIn] | None = None,
) -> HTMLResponse:
    providers: list[OidcSignIn] = (
        [] if sso is None else ([sso] if isinstance(sso, OidcSignIn) else list(sso))
    )
    safe = html.escape(_safe_next(next_target), quote=True)
    err = f'<div class="error" role="alert">{html.escape(error)}</div>' if error else ""
    sso_block = ""
    if providers:
        parts: list[str] = []
        for p in providers:
            href = html.escape(p.login_path + "?next=" + _safe_next(next_target), quote=True)
            tid = html.escape(p.name, quote=True)
            glyph = _GLYPHS.get(p.kind, _GLYPHS["oidc"])
            label = html.escape(p.label)
            parts.append(
                f'<a class="sso" href="{href}" data-testid="login-sso-{tid}">'
                f"{glyph}<span>{label}</span></a>"
            )
        joined = "".join(parts)
        sso_block = (
            f'<div class="sso-list" data-testid="login-sso">{joined}</div>'
            '<div class="or">or sign in with a password</div>'
        )
    forgot = html.escape(brand.forgot_url or "/gate/forgot", quote=True)
    signup = _first_time_hint(brand, providers)
    if brand.support_email and "mailto:" not in signup:
        _mail = html.escape(brand.support_email, quote=True)
        _subj = quote(brand.product_name + " support")
        signup += (
            f'<p class="alt">Trouble signing in? '
            f'<a href="mailto:{_mail}?subject={_subj}">Contact support</a>.</p>'
        )
    footer = f'<p class="footer">{html.escape(brand.footer)}</p>' if brand.footer else ""
    inner = f"""{_brand_header(brand)}{err}{sso_block}
<form method="post" action="/gate/login" autocomplete="on">
  <div class="field">
    <label for="email">Email</label>
    <input id="email" name="email" type="email" autocomplete="username"
           autofocus required placeholder="you@example.org">
  </div>
  <div class="field">
    <label for="password">Password</label>
    <div class="pw">
      <input id="password" name="password" type="password"
             autocomplete="current-password" required placeholder="Your password">
      <button type="button" class="toggle" id="pwtoggle" aria-label="Show password">Show</button>
    </div>
  </div>
  <div class="row">
    <label class="remember"><input type="checkbox" name="remember" value="1">Remember me</label>
    <a href="{forgot}">Forgot password?</a>
  </div>
  <input type="hidden" name="next" value="{safe}">
  <button type="submit" class="submit">Sign in</button>
</form>{signup}{footer}
<script>
(function(){{var b=document.getElementById('pwtoggle'),p=document.getElementById('password');
if(b&&p)b.addEventListener('click',function(){{var s=p.type==='password';p.type=s?'text':'password';
b.textContent=s?'Hide':'Show';b.setAttribute('aria-label',(s?'Hide':'Show')+' password');p.focus();}});}})();
</script>"""
    return _shell(
        brand, title=f"Sign in · {brand.product_name}", inner=inner, status=401 if error else 200
    )


def _forgot_page(brand: LoginBrand) -> HTMLResponse:
    # Self-service account help: email reset + passwordless sign-in link.
    # Both post to enumeration-proof endpoints (account_flows) and show the
    # generic confirmation whatever the email. The admin contact stays as
    # the escalation footer.
    if brand.support_email:
        mail = html.escape(brand.support_email, quote=True)
        admin = (
            f'Still stuck? Contact <a href="mailto:{mail}?subject='
            f'{quote(brand.product_name + " password reset")}">your administrator</a>.'
        )
    else:
        admin = "Still stuck? Contact your administrator."
    inner = (
        f"{_brand_header(brand)}"
        "<h2>Reset your password</h2>"
        '<form data-post="/gate/forgot">'
        '<label for="fe">Email</label>'
        '<input id="fe" name="email" type="email" autocomplete="email" required>'
        '<button type="submit">Email me a reset link</button></form>'
        '<div class="or">or</div>'
        "<h2>Sign in without a password</h2>"
        '<form data-post="/gate/magic-link">'
        '<label for="me">Email</label>'
        '<input id="me" name="email" type="email" autocomplete="email" required>'
        '<button type="submit">Email me a sign-in link</button></form>'
        '<p class="msg" aria-live="polite"></p>'
        f'<p class="help">{admin}</p>'
        '<p class="alt"><a href="/gate/login">← Back to sign in</a></p>'
        "<script>for(const f of document.querySelectorAll('form[data-post]')){"
        "f.onsubmit=async(e)=>{e.preventDefault();"
        "const r=await fetch(f.dataset.post,{method:'POST',"
        "headers:{'Content-Type':'application/json'},"
        "body:JSON.stringify({email:f.querySelector('input').value})});"
        "const j=await r.json();document.querySelector('.msg').textContent=j.detail||'';};}"
        "</script>"
    )
    return _shell(brand, title=f"Password help · {brand.product_name}", inner=inner)


def _spa_brand_payload(brand: LoginBrand, sso: OidcSignIn | list[OidcSignIn] | None = None) -> dict:
    """The runtime brand the built SPA reads from ``window.__AXIOM_GATE_BRAND__``.

    Field names are the frontend's camelCase (``src/lib/brand.js``), mapped from
    the :class:`LoginBrand` server config. ``logo`` may be inline SVG or an emoji.
    ``sso`` (``{url, label}``) carries the first configured provider for older
    bundles; ``providers`` carries all of them (``{name, url, label, kind}``),
    and the SPA renders one button per entry, appending its own ``?next=``.
    """
    providers: list[OidcSignIn] = (
        [] if sso is None else ([sso] if isinstance(sso, OidcSignIn) else list(sso))
    )
    payload = {
        "productName": brand.product_name,
        "tagline": brand.tagline,
        "logoSvg": brand.logo or None,
        "accent": brand.safe_accent(),
        "footer": brand.footer,
        "loginHint": brand.login_hint,
        "signupUrl": brand.signup_url,
        "supportEmail": brand.support_email,
    }
    if providers:
        payload["sso"] = {"url": providers[0].login_path, "label": providers[0].label}
        payload["providers"] = [
            {
                "name": p.name,
                "url": p.login_path,
                "label": p.label,
                "kind": p.kind,
                "jit": bool(p.jit),
            }
            for p in providers
        ]
    return payload


def _inject_brand(index_html: str, brand: LoginBrand, sso: OidcSignIn | None = None) -> str:
    """Splice ``window.__AXIOM_GATE_BRAND__`` into the built ``index.html``
    before the module script boots (mechanics shared with every surface via
    ``http.spa`` — extracted when receipts became the second consumer)."""
    from axiom.extensions.builtins.http.spa import inject_bootstrap_global

    return inject_bootstrap_global(
        index_html, "__AXIOM_GATE_BRAND__", _spa_brand_payload(brand, sso)
    )


_AUTO = object()  # sentinel: resolve OIDC config from the environment


def _build_key_store():
    """The API-key store, or ``None`` when this node serves no keys."""
    raw = os.getenv("AXIOM_GATE_API_KEYS_FILE")
    if not raw:
        return None
    from axiom.webauth.api_keys import JsonFileApiKeyStore

    return JsonFileApiKeyStore(Path(raw))


def _presented_bearer(request: Request) -> str | None:
    """The bearer token the caller presented, or ``None`` if they presented none.

    An ``Authorization`` header of another scheme returns the empty string rather
    than ``None``: the caller presented a credential of the wrong kind, and
    treating that as "no credential" would fall through to the cookie.
    """
    raw = request.headers.get("authorization") or request.headers.get("Authorization")
    if not raw:
        return None
    scheme, _, token = raw.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return token.strip()


def _key_headers(identity) -> dict[str, str]:
    """The contract for a key. Every header is present, even when empty.

    A missing header and an empty one read differently to a front door, and the
    absent one is what becomes a KeyError at three in the morning.

    ``Email`` and ``Name`` are empty rather than filled with something
    plausible. A principal handle is not an address, and a key's label says what
    the key is for rather than who holds it; either rendered in the wrong field
    is a small lie that something downstream will act on.

    ``Roles`` is empty, and that is not an oversight: a role is resolved through
    the bundles when the key is issued and only the resulting scopes are stored,
    so the node cannot say afterwards which role a key came from. Gate on
    ``Scopes``.
    """
    return {
        "X-Axiom-Auth": "api-key",
        "X-Axiom-User-Id": str(getattr(identity, "principal", "") or ""),
        "X-Axiom-User-Email": "",
        "X-Axiom-User-Name": "",
        "X-Axiom-User-Roles": "",
        "X-Axiom-User-Site": str(getattr(identity, "site", "") or ""),
        "X-Axiom-User-Scopes": ",".join(getattr(identity, "scopes", ()) or ()),
        "X-Axiom-Key-Id": str(getattr(identity, "key_id", "") or ""),
    }


def _session_headers(claims: dict) -> dict[str, str]:
    """The contract for a session — the five headers this already emitted, plus
    the two that say which family answered and carry no scopes."""
    return {
        "X-Axiom-Auth": "session",
        "X-Axiom-User-Id": str(claims.get("sub", "")),
        "X-Axiom-User-Email": str(claims.get("email", "")),
        "X-Axiom-User-Name": str(claims.get("name", "")),
        "X-Axiom-User-Roles": ",".join(claims.get("roles", []) or []),
        "X-Axiom-User-Site": str(claims.get("site") or ""),
        "X-Axiom-User-Scopes": "",
        "X-Axiom-Key-Id": "",
    }


def build_webgate_router(
    user_store: UserStore | None = None,
    *,
    secure_cookies: bool | None = None,
    brand: LoginBrand | None = None,
    spa_dist: Path | None = None,
    oidc: OidcSignIn | None | object = _AUTO,
    http: object | None = None,
    jwks: JwksCache | None = None,
) -> APIRouter:
    """Assemble the ``/gate`` forward-auth router.

    ``user_store`` defaults to the process-wide store; ``secure_cookies`` defaults
    to True (set the ``Secure`` flag — requires HTTPS) unless overridden for a
    local http bring-up; ``brand`` skins the login UI (brand-neutral when omitted).

    ``oidc`` adds the "Sign in with …" route pair (see ``webgate.oidc``). By
    default it is read from ``AXIOM_GATE_OIDC_*``; pass ``None`` to force
    password-only, or an :class:`OidcSignIn` explicitly. ``http`` / ``jwks`` are
    injection seams for tests (a fake IdP); production uses the standard library.

    ``spa_dist`` is the optional path to a built Vite bundle (``dist/``). When it
    is given AND ``spa_dist/index.html`` exists, the ``GET /gate/login`` and
    ``GET /gate/forgot`` routes serve that single brand-neutral bundle with the
    brand injected at ``window.__AXIOM_GATE_BRAND__``, and static assets are
    served from ``spa_dist/assets``. When it is absent (tests, or any deploy
    without a build) everything behaves exactly as the server-rendered default.
    """
    router = APIRouter(tags=["webgate"])
    secure = _default_secure() if secure_cookies is None else secure_cookies
    the_brand = brand if brand is not None else LoginBrand()
    if oidc is _AUTO:
        providers: list[OidcSignIn] = providers_from_env()
    elif oidc is None:
        providers = []
    elif isinstance(oidc, OidcSignIn):
        providers = [oidc]
    else:
        providers = list(oidc)  # type: ignore[arg-type]
    the_http = http if http is not None else (UrllibHttp() if providers else None)
    # one JWKS cache per provider; an injected ``jwks`` (tests) serves them all
    jwks_by_name: dict[str, JwksCache] = {}
    for _p in providers:
        if jwks is not None:
            jwks_by_name[_p.name] = jwks
        elif _p.idp.jwks_uri:
            jwks_by_name[_p.name] = JwksCache(the_http, _p.idp.jwks_uri)

    spa_root = spa_dist if spa_dist is None else Path(spa_dist)
    spa_active = spa_root is not None and (spa_root / "index.html").is_file()
    assets_root = (spa_root / "assets").resolve() if spa_active else None

    def _branded_index() -> str:
        """Read per request, like every other appkit-shell surface: a
        rebuild that reaches the server must also reach the browser."""
        return _inject_brand(
            (spa_root / "index.html").read_text(encoding="utf-8"), the_brand, providers
        )

    def _store() -> UserStore:
        return user_store if user_store is not None else get_user_store()

    # A dev lane's test identity provider, mounted on a dev lane only (dev_test_idp.lane_for).
    from .dev_test_idp import register_dev_test_idp_routes

    register_dev_test_idp_routes(router, store=_store)

    def _set_session(response: Response, token: str, *, ttl: timedelta) -> None:
        response.set_cookie(
            session_cookie_name(),
            token,
            max_age=int(ttl.total_seconds()),
            httponly=True,
            secure=secure,
            samesite="lax",
            path="/",
        )

    if spa_active:
        # Serve the built Vite bundle. The SPA reads `?next=` client-side and owns
        # its own /login and /forgot routes (react-router basename="/gate"), so
        # both paths serve the same brand-injected index.html.
        from axiom.extensions.builtins.http.spa import (
            ASSET_CACHE_CONTROL,
            INDEX_CACHE_CONTROL,
        )

        @router.get("/gate/login")
        async def login_page() -> HTMLResponse:
            return HTMLResponse(_branded_index(), headers={"cache-control": INDEX_CACHE_CONTROL})

        @router.get("/gate/forgot")
        async def forgot_page() -> HTMLResponse:
            return HTMLResponse(_branded_index(), headers={"cache-control": INDEX_CACHE_CONTROL})

        @router.get("/gate/assets/{path:path}")
        async def assets(path: str) -> Response:
            from axiom.extensions.builtins.http.spa import safe_asset_path

            target = safe_asset_path(assets_root, path)
            if target is None:
                return Response(status_code=404)
            return FileResponse(target, headers={"cache-control": ASSET_CACHE_CONTROL})

        _favicon = spa_root / "favicon.svg"
        if _favicon.is_file():

            @router.get("/gate/favicon.svg")
            async def favicon() -> Response:
                return FileResponse(_favicon, media_type="image/svg+xml")
    else:

        @router.get("/gate/login")
        async def login_page(request: Request) -> HTMLResponse:
            # Accept `return_to` as an alias for `next` so the oauth AS's login
            # redirect (which uses return_to) round-trips back through authorize.
            q = request.query_params
            return _login_page(q.get("next") or q.get("return_to") or "/", the_brand, sso=providers)

        @router.get("/gate/forgot")
        async def forgot_page() -> HTMLResponse:
            return _forgot_page(the_brand)

    @router.post("/gate/login")
    async def login(
        request: Request,
        email: str = Form(...),
        password: str = Form(...),
        next: str = Form("/"),
        remember: str = Form(""),
    ) -> Response:
        user = authenticate(_store(), email, password)
        if user is None:
            return _login_page(next, the_brand, error="Invalid email or password.", sso=providers)
        ttl = REMEMBER_TTL if remember else DEFAULT_SESSION_TTL
        token = issue_session_token(user, ttl=ttl, issuer=_issuer(request), amr=("pwd",))
        redirect = RedirectResponse(_safe_next(next), status_code=303)
        _set_session(redirect, token, ttl=ttl)
        return redirect

    @router.post("/gate/session")
    async def session_login(request: Request, body: _SessionLogin) -> Response:
        # The XHR/JSON login seam for the Vite UI: inline errors (no full-page
        # redirect), same cookie session as the form path. A SoilMetrix-style
        # client converges onto this by pointing at it with credentials:'include'.
        user = authenticate(_store(), body.email, body.password)
        if user is None:
            return JSONResponse({"detail": "Incorrect email or password"}, status_code=401)
        ttl = REMEMBER_TTL if body.remember else DEFAULT_SESSION_TTL
        token = issue_session_token(user, ttl=ttl, issuer=_issuer(request), amr=("pwd",))
        resp = JSONResponse(_user_public(user))
        _set_session(resp, token, ttl=ttl)
        return resp

    @router.get("/gate/me")
    async def me(request: Request) -> Response:
        # The "am I logged in?" probe the SPA calls on boot (replaces a bearer
        # /auth/me). 200 + identity JSON on a valid session, else 401 + {detail}.
        claims = session_from_cookies(request.cookies, issuer=_issuer(request))
        if claims is None:
            return JSONResponse({"detail": "Not authenticated"}, status_code=401)
        return JSONResponse({**_user_public(claims), "signing_roles": _signing_roles(claims),
                             "sites": _sites_for(claims)})

    def _sites_for(claims: dict) -> list[dict]:
        """The sites this person may act in, home first (ADR-130 section 5)."""
        from axiom.webauth.live import account_store

        from .membership_route import sites_of

        active = str(claims.get("site") or "") or None
        record = None
        try:
            store = account_store()
            user = store.get_by_id(str(claims.get("sub") or "")) if store is not None else None
            if user is not None:
                record = {"site": user.site, "attributes": user.attributes}
        except Exception:  # noqa: BLE001 - the list is a courtesy; the session stands without it
            record = None
        home = (record or {}).get("site") or os.getenv("AXIOM_SITE") or None
        if record is None:
            home = home or active
        return sites_of(record, home=home, active=active)

    from .membership_route import register_membership_routes

    register_membership_routes(
        router,
        claims_of=lambda request: session_from_cookies(request.cookies, issuer=_issuer(request)),
        issuer_of=_issuer,
        set_session=_set_session,
        home_site=lambda: os.getenv("AXIOM_SITE") or None,
        user_public=_user_public,
    )

    # One store for the router's lifetime, not one per request. It caches its
    # parse by mtime and its scrypt verification per key, and a front door calls
    # /gate/verify on every request — rebuilding it would turn a memory-hard
    # hash into per-request work on a hot path. It still re-reads on mtime
    # change, so revocation stays immediate.
    _key_store = _build_key_store()

    @router.get("/gate/verify")
    async def verify(request: Request) -> Response:
        """Forward-auth: who is this? Answers for a session or an API key.

        Two credential families. A presented bearer is resolved and **never
        falls back to the cookie**: a caller whose key was revoked must not keep
        working because they also hold a session, and nobody looking at the
        revoked key would understand why it still worked.

        The header contract is in
        `tests/test_verify_answers_for_a_key_as_well_as_a_session.py`, which is
        where somebody building a front door should read it.
        """
        presented = _presented_bearer(request)
        if presented is not None:
            identity = _key_store.resolve(presented) if _key_store else None
            if identity is None:
                return Response(status_code=401)
            return Response(status_code=200, headers=_key_headers(identity))

        claims = session_from_cookies(request.cookies, issuer=_issuer(request))
        if claims is None:
            return Response(status_code=401)
        return Response(status_code=200, headers=_session_headers(claims))

    def _account_set_session(response: Response, user: User, request: Request) -> None:
        # Only the magic-link redemption signs in through here: possession of
        # the mailbox. RFC 8176 has no value for it, so say what it was.
        token = issue_session_token(
            user, ttl=DEFAULT_SESSION_TTL, issuer=_issuer(request), amr=("email",)
        )
        _set_session(response, token, ttl=DEFAULT_SESSION_TTL)

    def _account_shell(*, title: str, inner: str, status: int = 200) -> HTMLResponse:
        return _shell(
            the_brand,
            title=f"{title} · {the_brand.product_name}",
            inner=f"{_brand_header(the_brand)}{inner}",
            status=status,
        )

    from .account_flows import register_account_routes

    register_account_routes(
        router,
        store=_store,
        issuer_of=_issuer,
        set_session=_account_set_session,
        shell=_account_shell,
        providers=lambda: list(providers),
        default_site=lambda: os.getenv("AXIOM_SITE") or None,
    )

    from .signing import register_signing_routes

    register_signing_routes(router, issuer_of=_issuer, secure=secure)

    # A notice's action links (prd-notices NT-AC-1, 2, 6). Public by necessity: the
    # person opening one may not be signed in yet; only the POST acts, and only for them.
    from .notice_action_route import register_notice_action_routes

    register_notice_action_routes(router, issuer_of=_issuer, shell=_account_shell)

    # Invitation redemption. On the gate's public mount by necessity: the
    # invitation is what authenticates the holder, and the people redeeming one
    # are exactly the people with no account on this node yet.
    from .redeem_route import register_redeem_route
    from .self_key_route import register_self_key_route

    def _invitations_path() -> Path | None:
        raw = os.getenv("AXIOM_GATE_INVITATIONS_FILE")
        if raw:
            return Path(raw)
        keys = os.getenv("AXIOM_GATE_API_KEYS_FILE")
        return Path(keys).with_name("invitations.json") if keys else None

    def _keys_path() -> Path | None:
        raw = os.getenv("AXIOM_GATE_API_KEYS_FILE")
        return Path(raw) if raw else None

    register_redeem_route(
        router, invitations_path=_invitations_path, keys_path=_keys_path
    )

    # The self-service door: somebody who has already signed in mints their own
    # key. No invitation, nothing for an administrator to generate or send.
    register_self_key_route(
        router,
        keys_path=_keys_path,
        claims_of=lambda request: session_from_cookies(
            request.cookies, issuer=_issuer(request)
        ),
    )

    # The command line's browser sign-in: the same decision as the Keys page, the
    # key delivered to a listener on the person's own computer instead of a page.
    from .cli_signin_route import register_cli_signin_routes

    register_cli_signin_routes(
        router,
        keys_path=_keys_path,
        invitations_path=_invitations_path,
        claims_of=lambda request: session_from_cookies(
            request.cookies, issuer=_issuer(request)
        ),
        shell=_account_shell,
        providers=lambda: list(providers),
    )

    def _register_oidc(the_sso: OidcSignIn) -> None:
        # The two-leg OIDC sign-in (webgate.oidc), one route pair per provider.
        # Same session cookie as the password path, so nothing downstream
        # distinguishes how a user got in.
        the_jwks = jwks_by_name.get(the_sso.name)
        callback_path = (
            "/gate/oidc/callback"
            if the_sso.name == "sso"
            else f"/gate/oidc/{the_sso.name}/callback"
        )

        @router.get(the_sso.login_path)
        async def oidc_login(request: Request) -> Response:
            nonlocal the_sso, the_jwks
            q = request.query_params
            next_target = _safe_next(q.get("next") or q.get("return_to") or "/")
            remember = q.get("remember", "") not in {"", "0", "false"}
            # ?max_age=N asks the IdP to sign the person in again (ADR-146).
            max_age = None
            if q.get("max_age") is not None:
                try:
                    max_age = int(q["max_age"])
                    if not 0 <= max_age <= MAX_REAUTH_AGE:
                        raise ValueError
                except ValueError:
                    return JSONResponse(
                        {"detail": f"max_age must be 0..{MAX_REAUTH_AGE} seconds"},
                        status_code=400,
                    )
            try:
                if the_sso.unreachable:
                    # The issuer did not answer when the gate was built (#1842).
                    # Ask again now; until it answers nobody is sent anywhere.
                    the_sso = oidc_rediscover(the_sso, the_http)
                    if the_jwks is None and the_sso.idp.jwks_uri:
                        the_jwks = JwksCache(the_http, the_sso.idp.jwks_uri)
                url, txn = oidc_begin(
                    the_sso,
                    base_url=str(request.base_url),
                    next_target=next_target,
                    remember=remember,
                    issuer=_issuer(request),
                    max_age=max_age,
                )
            except OidcSignInError as exc:
                _LOG.warning("oidc sign-in not started (%s): %s", the_sso.name, exc.detail)
                return _login_page(next_target, the_brand, error=exc.public, sso=providers)
            redirect = RedirectResponse(url, status_code=302)
            redirect.set_cookie(
                TXN_COOKIE,
                txn,
                max_age=int(the_sso.txn_ttl.total_seconds()),
                httponly=True,
                secure=secure,
                samesite="lax",
                path="/gate/oidc",
            )
            return redirect

        @router.get(callback_path)
        async def oidc_callback(request: Request) -> Response:
            q = request.query_params
            txn = verify_txn(request.cookies.get(TXN_COOKIE), issuer=_issuer(request))
            next_target = _safe_next(str((txn or {}).get("next") or "/"))

            def _fail(public: str, detail: str) -> Response:
                _LOG.warning("oidc sign-in refused (%s): %s", the_sso.name, detail)
                page = _login_page(next_target, the_brand, error=public, sso=providers)
                page.delete_cookie(TXN_COOKIE, path="/gate/oidc")
                return page

            if txn is None:
                return _fail(
                    "Your sign-in expired. Please try again.", "missing/invalid transaction cookie"
                )
            if q.get("error"):
                named = explain_idp_error(
                    the_sso,
                    str(q.get("error") or ""),
                    str(q.get("error_description") or ""),
                    base_url=str(request.base_url),
                )
                return _fail(
                    named or "The sign-in was not completed.", f"idp error={q.get('error')!r}"
                )
            code, state = q.get("code", ""), q.get("state", "")
            if not code or not state:
                return _fail("The sign-in was not completed.", "callback without code/state")
            try:
                # The provider calls (token, keys) are blocking HTTP: run them in a worker thread,
                # never on the event loop, which would stall every request the node serves and
                # could never reach a provider served by this same node (a lane's test sign-in).
                from starlette.concurrency import run_in_threadpool

                user, id_claims = await run_in_threadpool(
                    oidc_complete,
                    the_sso,
                    http=the_http,
                    jwks=the_jwks,
                    store=_store(),
                    base_url=str(request.base_url),
                    txn=txn,
                    code=code,
                    state=state,
                )
            except OidcSignInError as exc:
                return _fail(exc.public, exc.detail)
            ttl = REMEMBER_TTL if txn.get("remember") else DEFAULT_SESSION_TTL
            idp_amr = id_claims.get("amr")
            amr = (
                tuple(str(x) for x in idp_amr)
                if isinstance(idp_amr, list) and idp_amr
                else ("oidc",)
            )
            idp_auth_time = id_claims.get("auth_time")
            token = issue_session_token(
                user,
                ttl=ttl,
                issuer=_issuer(request),
                amr=amr,
                auth_time=idp_auth_time if isinstance(idp_auth_time, int) else None,
            )
            redirect = RedirectResponse(next_target, status_code=303)
            _set_session(redirect, token, ttl=ttl)
            redirect.delete_cookie(TXN_COOKIE, path="/gate/oidc")
            return redirect

    for _provider in providers:
        _register_oidc(_provider)

    @router.api_route("/gate/logout", methods=["GET", "POST"])
    async def logout() -> Response:
        # GET so a browser *navigation* logs out too, not just the SPA's fetch
        # (POST): a consumer UI's post-signout redirect can point here to end the
        # gate session in one hop — e.g. Open WebUI's WEBUI_AUTH_SIGNOUT_REDIRECT_URL,
        # which exists precisely so a trusted-header UI isn't re-authed straight
        # back in. Either method clears the session cookie and returns to login.
        redirect = RedirectResponse("/gate/login", status_code=303)
        redirect.delete_cookie(session_cookie_name(), path="/")
        return redirect

    return router


__all__ = ["LoginBrand", "build_webgate_router"]
