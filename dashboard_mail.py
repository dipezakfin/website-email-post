#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dashboard_mail.py — ΚΟΙΝΗ βιβλιοθήκη αποστολής email για όλα τα dashboard apps (μόνο stdlib).

Γιατί υπάρχει: κάθε app είχε δικό του αντίγραφο κώδικα SMTP και τα περισσότερα δεν έβαζαν τα headers/ρυθμίσεις
που κρίνουν αν ένα email πάει στα εισερχόμενα ή στα spam (Date, Message-ID, plain-text μέρος, σωστό MIME τύπο
συνημμένων, FQDN στο EHLO αντί για το όνομα του υπολογιστή, κ.λπ.). Εδώ είναι ΜΙΑ υλοποίηση.

Χρήση (πηγή ρυθμίσεων = dict με τα EMAIL_* του .env, ή καλούμενο get(key, default), ή None → os.environ):

    import dashboard_mail as dmail
    ok, err = dmail.send(config, to=['x@y.gr'], subject='Θέμα', text='Κείμενο', html='<p>…</p>',
                         attachments=[Path('a.pdf')], cc=[], bcc=[], reply_to=None, logger=logger.log)
    # auto=True → μήνυμα συστήματος (Auto-Submitted)· auto=False (default) → προς ανθρώπους
    # self_to=True → παραλήπτης ο ίδιος ο αποστολέας (ειδοποιήσεις/alerts)

Έλεγχος υποδομής (SPF/DMARC/DKIM/MX/IP του SMTP):
    python dashboard_mail.py --check            # με τα EMAIL_* του περιβάλλοντος / dashboard/.env
    python dashboard_mail.py --check --domain dipe.zak.sch.gr --smtp mail.sch.gr
    python dashboard_mail.py --test you@sch.gr  # στέλνει δοκιμαστικό μήνυμα με όλα τα headers

Ό,τι ΔΕΝ μπορεί να λύσει ο κώδικας (DNS/SPF/DKIM του domain, όρια του SMTP) το αναφέρει η --check.
"""
from __future__ import annotations

import html as _html
import ipaddress
import mimetypes
import os
import re
import smtplib
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.policy import SMTP as _SMTP_POLICY
from email.utils import format_datetime, formataddr, make_msgid, parseaddr
from datetime import datetime
from pathlib import Path

__all__ = ['MailSettings', 'load_settings', 'build_message', 'deliver', 'send', 'html_to_text', 'check_domain',
           'preflight', 'split_addrs', 'MAX_ATTACH_MB']

MAX_ATTACH_MB = 20            # τα περισσότερα όρια παρόχων είναι 20–25MB συνολικά (μετά το base64 +33%)
RETRY_DELAYS = (20, 90)       # προσωρινά (4xx / αποσύνδεση) σφάλματα: greylisting κ.λπ.
_ADDR_SPLIT = re.compile(r'[,;\s]+')
_EXTRA_MIME = {'.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
               '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
               '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
               '.pdf': 'application/pdf', '.zip': 'application/zip', '.csv': 'text/csv', '.json': 'application/json'}


# ------------------------------------------------------------------ ρυθμίσεις
def _getter(src):
    if src is None:
        return lambda k, d='': os.environ.get(k, d)
    if callable(src):
        return src
    if isinstance(src, Mapping):
        return lambda k, d='': src[k] if k in src and src[k] not in (None, '') else os.environ.get(k, d)
    raise TypeError('η πηγή ρυθμίσεων πρέπει να είναι dict, callable ή None')


def _truthy(v) -> bool:
    return str(v or '').strip().lower() in ('1', 'true', 'yes', 'on', 'ναι')


@dataclass
class MailSettings:
    from_addr: str = ''
    username: str = ''
    password: str = field(default='', repr=False)
    sender_name: str = ''
    host: str = ''
    port: int = 587
    use_ssl: bool = False
    reply_to: str = ''
    cc: list = field(default_factory=list)
    bcc: list = field(default_factory=list)

    @property
    def domain(self) -> str:
        return self.from_addr.rsplit('@', 1)[-1].lower() if '@' in self.from_addr else ''

    def missing(self) -> list[str]:
        return [n for n, v in (('EMAIL_SENDER_ADDRESS', self.from_addr), ('EMAIL_SENDER_USERNAME', self.username),
                               ('EMAIL_SENDER_PASSWORD', self.password), ('EMAIL_OUTGOING_SERVER', self.host)) if not v]


def split_addrs(v) -> list[str]:
    """«a@x.gr, b@y.gr; c@z.gr» ή λίστα → καθαρή λίστα χωρίς διπλότυπα (με τη σειρά)."""
    items = v if isinstance(v, (list, tuple, set)) else [v]
    out: list[str] = []
    for a in (p for it in items for p in _ADDR_SPLIT.split(str(it or ''))):
        a = parseaddr(str(a))[1].strip()
        if a and '@' in a and a.lower() not in [x.lower() for x in out]:
            out.append(a)
    return out


def load_settings(src=None, with_copies: bool = False) -> MailSettings:
    """Διαβάζει τα EMAIL_* (και τις δύο γραφές του SSL flag). with_copies: προσθέτει τα default CC/BCC του .env."""
    g = _getter(src)
    s = lambda k, d='': str(g(k, d) or d).strip()  # noqa: E731
    user = s('EMAIL_SENDER_USERNAME')
    try:
        port = int(s('EMAIL_OUTGOING_SERVER_PORT', '587') or 587)
    except ValueError:
        port = 587
    return MailSettings(
        from_addr=s('EMAIL_SENDER_ADDRESS'), username=user, password=str(g('EMAIL_SENDER_PASSWORD', '') or ''),
        sender_name=s('EMAIL_SENDER_NAME') or user, host=s('EMAIL_OUTGOING_SERVER'), port=port,
        use_ssl=_truthy(s('EMAIL_OUTGOING_SERVER_ENABLE_SSL') or s('EMAIL_OUTGOING_ENABLE_SSL')) or port == 465,
        reply_to=s('EMAIL_REPLY_TO'),
        cc=split_addrs(s('EMAIL_CC_ADDRESSES')) if with_copies else [],
        bcc=split_addrs(s('EMAIL_BCC_ADDRESSES')) if with_copies else [])


# ------------------------------------------------------------------ δημιουργία μηνύματος
def html_to_text(html: str) -> str:
    """Απλό plain-text από HTML (ένα HTML χωρίς plain εναλλακτική βαθμολογείται αρνητικά από τα spam filters)."""
    t = re.sub(r'(?is)<(script|style|head).*?</\1>', '', html or '')
    t = re.sub(r'(?i)<br\s*/?>|</p\s*>|</div\s*>|</tr\s*>|</h[1-6]\s*>|</li\s*>', '\n', t)
    t = re.sub(r'(?i)<li[^>]*>', '• ', t)
    t = re.sub(r'(?is)<a\s[^>]*href="([^"]+)"[^>]*>(.*?)</a>', lambda m: f'{_strip(m.group(2))} ({m.group(1)})' if m.group(1).startswith('http') and _strip(m.group(2)) != m.group(1) else _strip(m.group(2)), t)
    t = _strip(t, keep_nl=True)
    return re.sub(r'\n{3,}', '\n\n', t).strip() + '\n'


def _strip(s: str, keep_nl: bool = False) -> str:
    s = _html.unescape(re.sub(r'<[^>]+>', '', s))
    return re.sub(r'[ \t\xa0]+', ' ', s) if keep_nl else re.sub(r'\s+', ' ', s).strip()


def _mime_of(path: Path) -> tuple[str, str]:
    mt = _EXTRA_MIME.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
    a, _, b = mt.partition('/')
    return a, b or 'octet-stream'


def build_message(s: MailSettings, to, subject: str, text: str = '', html: str | None = None, attachments=(),
                  cc=(), bcc=(), reply_to: str | None = None, sender_name: str | None = None, auto: bool = False,
                  images=(), unsubscribe: str | None = None, priority: str | None = None, receipt: bool = False,
                  headers: dict | None = None) -> EmailMessage:
    """Φτιάχνει σωστό μήνυμα: Date, Message-ID (στο domain του αποστολέα), MIME-Version, plain+HTML, σωστοί MIME τύποι.
    images: [(cid, bytes, subtype)] ενσωματωμένες στο HTML (cid:). attachments: Path ή (Path, όνομα)."""
    to, cc = split_addrs(to), split_addrs(cc)
    msg = EmailMessage(policy=_SMTP_POLICY)
    msg['From'] = formataddr((sender_name or s.sender_name or '', s.from_addr))
    msg['To'] = ', '.join(to)
    if cc:
        msg['Cc'] = ', '.join(cc)
    ra = (reply_to if reply_to is not None else s.reply_to) or ''
    if ra and split_addrs(ra):
        msg['Reply-To'] = ', '.join(split_addrs(ra))
    msg['Subject'] = ' '.join(str(subject or '').split())       # χωρίς αλλαγές γραμμής/διπλά κενά
    msg['Date'] = format_datetime(datetime.now().astimezone())
    msg['Message-ID'] = make_msgid(domain=s.domain or None)
    if auto:
        msg['Auto-Submitted'] = 'auto-generated'
    if unsubscribe and split_addrs(unsubscribe):
        msg['List-Unsubscribe'] = f'<mailto:{split_addrs(unsubscribe)[0]}?subject=unsubscribe>'
    if priority in ('high', 'low'):
        msg['X-Priority'], msg['Importance'] = ('1 (Highest)', 'High') if priority == 'high' else ('5 (Lowest)', 'Low')
    if receipt:
        msg['Disposition-Notification-To'] = s.from_addr
    for k, v in (headers or {}).items():
        msg[k] = v
    plain = text or (html_to_text(html) if html else '')
    msg.set_content(plain or ' ', subtype='plain', charset='utf-8', cte='quoted-printable' if plain.isascii() else 'base64')
    if html:
        msg.add_alternative(html, subtype='html', charset='utf-8', cte='base64')
        if images:
            body = msg.get_payload()[1]
            for cid, data, subtype in images:
                body.add_related(data, 'image', subtype, cid=f'<{cid}>', disposition='inline')
    for a in attachments or ():
        path, name = (a if isinstance(a, tuple) else (a, None))
        path = Path(path)
        mt, st = _mime_of(path)
        msg.add_attachment(path.read_bytes(), maintype=mt, subtype=st, filename=name or path.name)
    return msg


# ------------------------------------------------------------------ αποστολή
def _transient(exc: Exception) -> bool:
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return bool(exc.recipients) and all(400 <= c < 500 for c, _ in exc.recipients.values())
    if isinstance(exc, smtplib.SMTPResponseException):
        return 400 <= exc.smtp_code < 500
    return isinstance(exc, (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, socket.timeout, TimeoutError, ConnectionError))


def _describe(exc: Exception) -> str:
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return ', '.join(f'{a}: {c} {(m.decode(errors="replace") if isinstance(m, bytes) else m)}' for a, (c, m) in exc.recipients.items())
    return str(exc) or exc.__class__.__name__


def _connect_once(s: MailSettings, msg: EmailMessage, rcpts: list[str], timeout: int) -> None:
    helo = s.domain or None                    # FQDN στο EHLO· αλλιώς μπαίνει το όνομα του υπολογιστή (π.χ. DESKTOP-XXXX) = σήμα spam
    ctx = ssl.create_default_context()
    if s.use_ssl and s.port == 465:
        smtp = smtplib.SMTP_SSL(s.host, s.port, local_hostname=helo, timeout=timeout, context=ctx)
    else:
        smtp = smtplib.SMTP(s.host, s.port, local_hostname=helo, timeout=timeout)
    with smtp:
        smtp.ehlo()
        if not isinstance(smtp, smtplib.SMTP_SSL):
            try:
                smtp.starttls(context=ctx)
            except ssl.SSLCertVerificationError:   # εσωτερικός/ιδιωτικός server: κρυπτογράφηση ναι, επαλήθευση όχι
                smtp.close()
                smtp = smtplib.SMTP(s.host, s.port, local_hostname=helo, timeout=timeout)
                smtp.ehlo()
                smtp.starttls(context=ssl._create_unverified_context())
            smtp.ehlo()
        smtp.login(s.username, s.password)
        refused = smtp.send_message(msg, from_addr=s.from_addr, to_addrs=rcpts)
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)


def deliver(s: MailSettings, msg: EmailMessage, rcpts: list[str], logger=None, timeout: int = 60,
            retry_delays=RETRY_DELAYS) -> tuple[bool, str]:
    """Στέλνει (με retry σε προσωρινά σφάλματα). rcpts = To+Cc+Bcc (το Bcc ΔΕΝ μπαίνει σε header). → (ok, σφάλμα)"""
    log = logger or (lambda *_a, **_k: None)
    miss = s.missing()
    if miss:
        return False, 'Ελλιπής διαμόρφωση SMTP: ' + ', '.join(miss)
    if not rcpts:
        return False, 'Δεν υπάρχει έγκυρος παραλήπτης'
    size = len(bytes(msg))
    if size > MAX_ATTACH_MB * 1024 * 1024:
        return False, f'Το μήνυμα είναι {size / 1048576:.1f}MB — πάνω από το όριο των {MAX_ATTACH_MB}MB (οι πάροχοι το απορρίπτουν)'
    last = ''
    for i in range(len(retry_delays) + 1):
        try:
            _connect_once(s, msg, rcpts, timeout)
            return True, ''
        except Exception as e:  # noqa: BLE001
            last = _describe(e)
            if _transient(e) and i < len(retry_delays):
                log(f'Προσωρινό SMTP σφάλμα (προσπάθεια {i + 1}) — νέα προσπάθεια σε {retry_delays[i]}s: {last}')
                time.sleep(retry_delays[i])
                continue
            return False, last
    return False, last


def _apply_branding(src, html, text, images, profile):
    """Τυλίγει το σώμα στο κοινό πλαίσιο (dashboard_branding). Αν η βιβλιοθήκη λείπει, στέλνει το μήνυμα όπως είναι."""
    try:
        import dashboard_branding as brand
    except ImportError:
        return html, text, images
    prof = profile if isinstance(profile, dict) else brand.get_profile(src, profile)
    if not html:
        if not text:
            return html, text, images
        html = ''.join(f'<p>{_html.escape(p).replace(chr(10), "<br>")}</p>' for p in re.split(r'\n\s*\n', text.strip()))
    elif not text and not brand.is_wrapped(html):
        text = html_to_text(html)
    fresh = not brand.is_wrapped(html)
    wrapped, imgs = brand.wrap_email(html, prof)
    if fresh and text and 'Τ: ' not in text:
        text = text.rstrip() + '\n\n' + brand.signature_text(prof)
    return wrapped, text, list(images) + imgs


def send(src=None, to=(), subject: str = '', text: str = '', html: str | None = None, attachments=(), cc=(), bcc=(),
         reply_to: str | None = None, sender_name: str | None = None, auto: bool = False, self_to: bool = False,
         default_copies: bool = False, images=(), unsubscribe: str | None = None, priority: str | None = None,
         receipt: bool = False, headers: dict | None = None, logger=None, dry_run: bool = False,
         timeout: int = 60, retry_delays=RETRY_DELAYS, wrap: bool = True, profile: str | dict | None = None) -> tuple[bool, str]:
    """Ένα βήμα: ρυθμίσεις από `src` → μήνυμα → αποστολή. self_to: παραλήπτης ο αποστολέας (alerts).
    default_copies: προσθέτει και τα EMAIL_CC_ADDRESSES/EMAIL_BCC_ADDRESSES του .env.
    wrap: κοινό πλαίσιο ΔΙΠΕ (εθνοσημο, υπογραφή, disclaimer) γύρω από το σώμα· profile: κλειδί/dict προφίλ αποστολέα
    (αλλιώς SENDER_PROFILE από το src, αλλιώς default) — αλλάζει μόνο η υπογραφή. wrap=False μόνο για τεχνικά μηνύματα."""
    if wrap:
        html, text, images = _apply_branding(src, html, text, images, profile)
    s = load_settings(src, with_copies=default_copies)
    if self_to:
        to = [s.from_addr]
    tos, ccs, bccs = split_addrs(to), split_addrs(list(split_addrs(cc)) + s.cc), split_addrs(list(split_addrs(bcc)) + s.bcc)
    if not tos:
        return False, 'Δεν υπάρχει έγκυρος παραλήπτης'
    try:
        msg = build_message(s, tos, subject, text, html, attachments, ccs, bccs, reply_to, sender_name, auto,
                            images, unsubscribe, priority, receipt, headers)
    except OSError as e:
        return False, f'Αδυναμία ανάγνωσης συνημμένου: {e}'
    rcpts = split_addrs(tos + ccs + bccs)
    if dry_run:
        if logger:
            logger(f'[DRY-RUN] email προς {", ".join(rcpts)}: {subject}')
        return True, ''
    return deliver(s, msg, rcpts, logger, timeout, retry_delays)


# ------------------------------------------------------------------ έλεγχος υποδομής (SPF / DMARC / DKIM / MX)
def _nslookup(rtype: str, name: str) -> list[str]:
    try:
        out = subprocess.run(['nslookup', f'-type={rtype}', name, '1.1.1.1'], capture_output=True, text=True, timeout=15,
                             encoding='utf-8', errors='replace').stdout
    except (OSError, subprocess.SubprocessError):
        return []
    out = out.split('Non-authoritative answer:')[-1] if 'Non-authoritative answer:' in out else out.split('Address:', 2)[-1]
    txt = re.findall(r'"([^"]*)"', out)
    if rtype.upper() == 'TXT':
        return [''.join(p) for p in _group_txt(out)] or txt
    if rtype.upper() == 'MX':
        return re.findall(r'mail exchanger = (\S+)', out)
    return re.findall(r'(?:internet address|Address:)\s*=?\s*([0-9a-fA-F:.]+)', out)


def _group_txt(out: str) -> list[list[str]]:
    """Κάθε εγγραφή TXT του nslookup (μπορεί να σπάει σε πολλά εισαγωγικά)· ομαδοποίηση ανά 'text ='."""
    return [re.findall(r'"([^"]*)"', blk) for blk in re.split(r'text\s*=', out)[1:]]


def _spf_ips(domain: str, depth: int = 0, seen: set | None = None) -> tuple[list, bool]:
    """(λίστα δικτύων που επιτρέπει το SPF, τελικό qualifier all). Υποστηρίζει ip4/ip6/a/mx/include/redirect."""
    seen = seen if seen is not None else set()
    if depth > 6 or domain in seen:
        return [], False
    seen.add(domain)
    rec = next((t for t in _nslookup('TXT', domain) if t.lower().startswith('v=spf1')), '')
    nets: list = []
    for tok in rec.split()[1:]:
        t = tok.lstrip('+')
        try:
            if t.startswith(('ip4:', 'ip6:')):
                nets.append(ipaddress.ip_network(t[4:], strict=False))
            elif t == 'a' or t.startswith('a:'):
                nets += [ipaddress.ip_network(a) for a in _a_records(t[2:] or domain)]
            elif t == 'mx' or t.startswith('mx:'):
                for mx in _nslookup('MX', t[3:] or domain):
                    nets += [ipaddress.ip_network(a) for a in _a_records(mx)]
            elif t.startswith('include:'):
                nets += _spf_ips(t[8:], depth + 1, seen)[0]
            elif t.startswith('redirect='):
                nets += _spf_ips(t[9:], depth + 1, seen)[0]
        except ValueError:
            continue
    return nets, bool(rec)


def _a_records(host: str) -> list[str]:
    try:
        return sorted({ai[4][0] for ai in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)})
    except OSError:
        return []


def check_domain(domain: str, smtp_host: str = '') -> list[tuple[str, str]]:
    """[(επίπεδο, μήνυμα)] — επίπεδο: OK / WARN / FAIL / INFO."""
    res: list[tuple[str, str]] = []
    add = lambda lv, m: res.append((lv, m))  # noqa: E731
    domain = domain.lower().strip()
    if not _nslookup('MX', domain):
        add('WARN', f'{domain}: δεν βρέθηκε MX — οι παραλήπτες δεν μπορούν να απαντήσουν/επαληθεύσουν το domain')
    spf = next((t for t in _nslookup('TXT', domain) if t.lower().startswith('v=spf1')), '')
    if not spf:
        add('FAIL', f'{domain}: δεν υπάρχει εγγραφή SPF')
    else:
        add('OK', f'{domain}: SPF = {spf}')
        if smtp_host:
            ips = _a_records(smtp_host)
            nets, _ = _spf_ips(domain)
            if not ips:
                add('WARN', f'{smtp_host}: δεν επιλύεται σε IP')
            for ip in ips:
                a = ipaddress.ip_address(ip)
                if a.is_private:
                    add('INFO', f'{smtp_host} = {ip} (εσωτερική IP) — ο έλεγχος SPF γίνεται στην IP εξόδου του παρόχου, δεν ελέγχεται από εδώ')
                elif any(a in n for n in nets):
                    add('OK', f'Ο SMTP {smtp_host} ({ip}) επιτρέπεται από το SPF του {domain}')
                else:
                    add('FAIL', f'Ο SMTP {smtp_host} ({ip}) ΔΕΝ περιλαμβάνεται στο SPF του {domain} — τα email θα πηγαίνουν σε spam/απορρίπτονται')
    dm = next((t for t in _nslookup('TXT', f'_dmarc.{domain}') if t.lower().startswith('v=dmarc1')), '')
    if not dm and '.' in domain:
        org = '.'.join(domain.split('.')[-3:]) if domain.endswith('.sch.gr') and domain.count('.') >= 3 else domain
        for cand in (org, '.'.join(domain.split('.')[1:])):
            dm = next((t for t in _nslookup('TXT', f'_dmarc.{cand}') if t.lower().startswith('v=dmarc1')), '')
            if dm:
                break
    add('OK' if dm else 'WARN', f'DMARC: {dm}' if dm else f'{domain}: δεν βρέθηκε DMARC (ούτε στο γονικό domain)')
    dk = [sel for sel in ('default', 'mail', 'dkim', 'selector1', 'selector2', 's1', 'google', 'k1')
          for dom in (domain, '.'.join(domain.split('.')[-2:])) if any('v=DKIM1' in t or 'p=' in t for t in _nslookup('TXT', f'{sel}._domainkey.{dom}'))]
    add('OK' if dk else 'INFO', f'DKIM: βρέθηκε selector ({dk[0]})' if dk else 'DKIM: δεν βρέθηκε κοινό selector — αν ο πάροχος υπογράφει με άλλο όνομα, είναι αναμενόμενο (έλεγξε το Authentication-Results σε ένα παραληφθέν email)')
    return res


def preflight(src=None) -> list[tuple[str, str]]:
    """Ρυθμίσεις + DNS για τον τρέχοντα αποστολέα."""
    s = load_settings(src)
    res: list[tuple[str, str]] = []
    if s.missing():
        res.append(('FAIL', 'Λείπουν: ' + ', '.join(s.missing())))
    if s.from_addr and s.username and s.domain:
        res.append(('INFO', f'From={s.from_addr}, SMTP login={s.username}@{s.host}:{s.port}'))
        if s.reply_to and s.reply_to.lower() == s.from_addr.lower():
            res.append(('INFO', 'Reply-To ίδιο με From — εντάξει'))
        res += check_domain(s.domain, s.host)
    return res


def _load_env_file() -> None:
    for p in [Path.cwd() / '.env', *(Path(__file__).resolve().parents[i] / '.env' for i in range(0, 4))]:
        if p.is_file():
            for line in p.read_text(encoding='utf-8', errors='replace').splitlines():
                m = re.match(r"\s*([A-Z0-9_]+)\s*=\s*(.*)$", line)
                if m and m.group(1) not in os.environ:
                    os.environ[m.group(1)] = m.group(2).strip().strip('\'"')
            return


def _main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(description='Έλεγχος/δοκιμή παράδοσης email')
    ap.add_argument('--check', action='store_true', help='έλεγχος SPF/DMARC/DKIM/MX του αποστολέα')
    ap.add_argument('--domain', help='domain αντί για του EMAIL_SENDER_ADDRESS')
    ap.add_argument('--smtp', help='SMTP host αντί για EMAIL_OUTGOING_SERVER')
    ap.add_argument('--test', metavar='ADDR', help='στέλνει δοκιμαστικό μήνυμα στη διεύθυνση')
    a = ap.parse_args(argv)
    _load_env_file()
    if a.check or not a.test:
        rows = check_domain(a.domain, a.smtp or '') if a.domain else preflight()
        for lv, m in rows:
            print(f'[{lv:4}] {m}')
        if any(lv == 'FAIL' for lv, _ in rows):
            return 1
    if a.test:
        ok, err = send(None, to=[a.test], subject='Δοκιμή παράδοσης email — ΔΙΠΕ Ζακύνθου',
                       text='Δοκιμαστικό μήνυμα για έλεγχο παράδοσης (headers, SPF, DKIM, DMARC). Δεν χρειάζεται ενέργεια.',
                       logger=print)
        print('Στάλθηκε.' if ok else f'ΑΠΟΤΥΧΙΑ: {err}')
        return 0 if ok else 1
    return 0


if __name__ == '__main__':
    sys.exit(_main(sys.argv[1:]))
