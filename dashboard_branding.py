#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dashboard_branding.py — ΚΟΙΝΗ ταυτότητα της ΔΙΠΕ Ζακύνθου για email (και, στη συνέχεια, έγγραφα PDF). Μόνο stdlib.

Ένα σταθερό πλαίσιο (email_wrapper.html: κεφαλίδα με εθνοσημο, σώμα, υπογραφή, disclaimer, footer)· αλλάζει ΜΟΝΟ η υπογραφή,
ανάλογα με το προφίλ αποστολέα (sender_profiles.json). Η εφαρμογή διαλέγει προφίλ με SENDER_PROFILE=<κλειδί> στο .env.

    import dashboard_branding as brand
    prof = brand.get_profile(config)                       # dict προφίλ (SENDER_PROFILE ή 'default')
    html, images = brand.wrap_email(body_html, prof)       # images = [(cid, bytes, subtype)] για το build_message
    text = brand.signature_text(prof)

Το dashboard_mail.send() το καλεί αυτόματα (wrap=True), άρα οι εφαρμογές δεν χρειάζεται να κάνουν τίποτα.
"""
from __future__ import annotations

import base64
import html as _html
import json
import os
import re
from collections.abc import Mapping
from pathlib import Path

__all__ = ['get_profile', 'list_profiles', 'signature_html', 'signature_text', 'wrap_email', 'is_wrapped', 'html_table']

HERE = Path(__file__).resolve().parent
WRAPPER_FILE = HERE / 'email_wrapper.html'
PROFILES_FILE = HERE / 'sender_profiles.json'
DEFAULT_KEY = 'default'
DEFAULT_CONTACT_EMAIL = 'dipezakfin@sch.gr'
WRAPPED_MARK = '<!--dipe-wrapped-->'
_DISCLAIMER_MARK = 'Διευκρίνιση ηλεκτρονικού ταχυδρομείου'      # και τα email που τυλίχτηκαν με το παλιό dashboard_email_wrapper
_DATA_IMG = re.compile(r'src="data:image/(png|jpeg|jpg|gif);base64,([A-Za-z0-9+/=\s]+)"')
_SIG = re.compile(r'<!--SIGNATURE-->.*?<!--/SIGNATURE-->', re.S)


def _read_json(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding='utf-8'))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


_REMOTE_TTL = 600           # δευτερόλεπτα· ο admin είναι η αυθεντική πηγή προφίλ υπαλλήλων


def _remote_profiles() -> dict:
    """Προφίλ υπαλλήλων από τον admin (staff_profiles, μέσω api/dir.php 'profiles') με cache· {} αν δεν έχει ρυθμιστεί ή αποτύχει.
    Ρυθμίσεις (.env): AD_URL + AD_DIR_TOKEN (του admin)· προαιρετικά παράκαμψη με DIPE_PROFILES_URL / DIR_API_TOKEN."""
    import tempfile
    import time
    import urllib.request
    ad = os.environ.get('AD_URL', '').strip().rstrip('/')       # ίδιες ρυθμίσεις με τον admin (AD_URL, AD_DIR_TOKEN) — δεν χρειάζονται νέες μεταβλητές
    url = os.environ.get('DIPE_PROFILES_URL', '').strip() or (ad + '/api/dir.php' if ad else '')
    token = os.environ.get('DIR_API_TOKEN', '').strip() or os.environ.get('AD_DIR_TOKEN', '').strip()
    if not url or not token:
        return {}
    cache = Path(tempfile.gettempdir()) / 'dipe_sender_profiles_cache.json'
    try:
        if cache.exists() and time.time() - cache.stat().st_mtime < _REMOTE_TTL:
            return _read_json(cache)
    except OSError:
        pass
    try:
        req = urllib.request.Request(url, data=b'{"action":"profiles"}', headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=8) as r:
            j = json.loads(r.read().decode('utf-8'))
        prof = j.get('profiles') if j.get('ok') else None
        if isinstance(prof, dict):
            cache.write_text(json.dumps(prof, ensure_ascii=False), encoding='utf-8')
            return prof
    except Exception:  # noqa: BLE001
        pass
    return _read_json(cache) if cache.exists() else {}


def list_profiles() -> dict[str, dict]:
    """Όλα τα προφίλ (χωρίς το «_about»): το αρχείο sender_profiles.json και από πάνω αυτά του admin (υπερισχύουν)."""
    out = {k: v for k, v in _read_json(PROFILES_FILE).items() if isinstance(v, dict)}
    for k, v in _remote_profiles().items():
        if isinstance(v, dict):
            out[k] = {**out.get(k, {}), **v}
    return out


def _env(src, key: str) -> str:
    if src is None:
        return os.environ.get(key, '')
    if callable(src):
        return str(src(key, '') or '')
    if isinstance(src, Mapping):
        return str(src.get(key) or os.environ.get(key, '') or '')
    return ''


def get_profile(src=None, key: str | None = None) -> dict:
    """Προφίλ αποστολέα: key, αλλιώς SENDER_PROFILE από το src (dict/callable/None=os.environ), αλλιώς 'default'.
    Τα πεδία που λείπουν συμπληρώνονται από το default."""
    profiles = list_profiles()
    key = (key or _env(src, 'SENDER_PROFILE') or DEFAULT_KEY).strip()
    base = dict(profiles.get(DEFAULT_KEY, {}))
    base.update(profiles.get(key, {}))
    base['key'] = key if key in profiles else DEFAULT_KEY
    return base


# ------------------------------------------------------------------ υπογραφή email
def signature_html(p: dict) -> str:
    esc = _html.escape
    link = 'style="color:#0E3D8B;text-decoration:none;"'
    tels = []
    for t in p.get('tel') or []:
        t = str(t)
        num = re.sub(r'\s*\(.*?\)\s*$', '', t).strip()              # «(+30) 26950 45091 (fax)» → τα ψηφία για το tel:
        note = t[len(num):].strip()
        digits = re.sub(r'\D', '', num)
        tels.append(f'<a class="lk" href="tel:+{digits}" {link}>{esc(num)}</a>' + (f' {esc(note)}' if note else ''))
    rows = [f'<strong style="color:#003375;">{esc(p["unit"])}</strong>' if p.get('unit') else '',
            '<strong style="color:#003375;">Διεύθυνση Πρωτοβάθμιας Εκπαίδευσης Ζακύνθου</strong>',
            ('Τ: ' + ' | '.join(tels)) if tels else '',
            f'Ε: <a class="lk" href="mailto:{esc(p["email"])}" {link}>{esc(p["email"])}</a>' if p.get('email') else '',
            f'W: <a class="lk" href="https://{esc(p["web"])}" target="_blank" rel="noopener noreferrer" {link}>{esc(p["web"])}</a>' if p.get('web') else '']
    return '<div style="border-top:1px solid #dce4ec;padding-top:14px;">' + '<br>'.join(r for r in rows if r) + '</div>'


def signature_text(p: dict) -> str:
    lines = [p.get('unit', ''), 'Διεύθυνση Πρωτοβάθμιας Εκπαίδευσης Ζακύνθου',
             ('Τ: ' + ' | '.join(map(str, p['tel']))) if p.get('tel') else '',
             ('Ε: ' + p['email']) if p.get('email') else '', ('W: ' + p['web']) if p.get('web') else '']
    return '-- \n' + '\n'.join(x for x in lines if x) + '\n'


# ------------------------------------------------------------------ πλαίσιο email
def is_wrapped(html: str) -> bool:
    return WRAPPED_MARK in (html or '') or _DISCLAIMER_MARK in (html or '')


def _inline_images(html: str) -> tuple[str, list]:
    images: list = []

    def repl(m):
        try:
            data = base64.b64decode(re.sub(r'\s+', '', m.group(2)))
        except Exception:  # noqa: BLE001
            return m.group(0)
        cid = f'img{len(images) + 1}@dashboard'
        images.append((cid, data, 'jpeg' if m.group(1) in ('jpg', 'jpeg') else m.group(1)))
        return f'src="cid:{cid}"'

    return _DATA_IMG.sub(repl, html), images


def wrap_email(body_html: str, profile: dict | None = None) -> tuple[str, list]:
    """Βάζει το σώμα στο κοινό πλαίσιο με την υπογραφή του προφίλ. → (html, images). Αν υπάρχει ήδη πλαίσιο ή λείπει το αρχείο,
    επιστρέφει το σώμα όπως είναι (και κάνει μόνο το cid των εικόνων)."""
    if is_wrapped(body_html):
        return _inline_images(body_html)
    try:
        wrapper = WRAPPER_FILE.read_text(encoding='utf-8')
    except OSError:
        return body_html, []
    if '{content}' not in wrapper:
        return body_html, []
    p = profile or get_profile()
    wrapper = _SIG.sub(lambda m: signature_html(p), wrapper, count=1)
    wrapper = wrapper.replace(DEFAULT_CONTACT_EMAIL, p.get('contact_email') or p.get('email') or DEFAULT_CONTACT_EMAIL)
    html = wrapper.replace('{content}', body_html, 1).replace('<body', WRAPPED_MARK + '<body', 1)
    return _inline_images(html)


# ------------------------------------------------------------------ πίνακας για το σώμα email
_TD = 'border:1px solid #c9d1dc;padding:6px 8px;vertical-align:top;font-size:13px'


def html_table(headers: list, rows: list) -> str:
    """Πίνακας με το στυλ του προτύπου email (σκούρα μπλε κεφαλίδα, γκρι περίγραμμα). Τα κελιά εσκεμμένα escaped εδώ."""
    esc = _html.escape
    head = ''.join(f'<th style="{_TD};background:#003375;color:#fff;text-align:left">{esc(str(h))}</th>' for h in headers)
    body = ''.join('<tr>' + ''.join(f'<td style="{_TD}">{esc(str(c))}</td>' for c in r) + '</tr>' for r in rows)
    return f'<table style="border-collapse:collapse;border:1px solid #c9d1dc"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>'
