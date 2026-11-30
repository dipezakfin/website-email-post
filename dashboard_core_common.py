#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dashboard_core_common.py
Κοινό module για το business-logic ("core.py") κάθε dashboard app.
Αντιγράφεται αυτούσιο μέσα σε κάθε app (ίδια σύμβαση με το websign_sign.py —
κάθε app folder μένει self-contained, χωρίς cross-folder imports μέσω
sys.path). Χρησιμοποιείται από: το core.py business logic module, το CLI
entrypoint, και το gui.py.

Παρέχει:
  - RunLogger: συλλέκτης log γραμμών με ενιαία μορφή σε ΟΛΕΣ τις apps
    "{timestamp};{app_name};{LEVEL};{message}" — το κεντρικό dashboard.py
    διαβάζει αυτή τη μορφή για να δείχνει "τελευταία εκτέλεση" στα tiles.
  - log_final_status(logger, exit_code): γράφει την ΤΕΛΕΥΤΑΙΑ γραμμή log πριν
    το exit — σταθερή φράση ανά exit code, ώστε το tile-status parsing στο
    dashboard.py να δουλεύει με έναν απλό, αξιόπιστο κανόνα (διάβασε την
    τελευταία γραμμή του log, όχι heuristic σε πολλές γραμμές).

Συμβόλαιο για κάθε core.py που χρησιμοποιεί αυτό το module:
  - ΚΑΜΙΑ sys.exit() μέσα στο business logic (μόνο στο thin CLI entrypoint).
  - Κάθε run_xxx() function επιστρέφει dict με τουλάχιστον {'ok': bool,
    'exit_code': int}, ώστε το CLI entrypoint να κάνει sys.exit(exit_code)
    και το gui.py να μπορεί να τη «τυλίξει» σε JobManager χωρίς να ξέρει
    λεπτομέρειες της κάθε app.
  - Το CLI entrypoint καλεί log_final_status(logger, exit_code) ΩΣ ΤΕΛΕΥΤΑΙΟ
    βήμα, πριν το logger.write_log_file() / sys.exit().
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

STATUS_SUCCESS_MARKER = 'ΟΛΟΚΛΗΡΩΘΗΚΕ ΕΠΙΤΥΧΩΣ'
STATUS_WARNING_MARKER = 'ΟΛΟΚΛΗΡΩΘΗΚΕ ΜΕ ΠΡΟΕΙΔΟΠΟΙΗΣΕΙΣ'
STATUS_ERROR_MARKER   = 'ΟΛΟΚΛΗΡΩΘΗΚΕ ΜΕ ΣΦΑΛΜΑ'


def password_candidates(password: str, today: 'datetime | None' = None) -> list:
    """Λίστα (password, tag) προς δοκιμή για κωδικούς με ενσωματωμένο YYYYMM
    (π.χ. 'Dpe202602$$'), που αλλάζουν κάθε μήνα. Σειρά:
      1. ο κωδικός όπως είναι στο .env            (tag 'configured')
      2. ΜΙΑ μόνο επιπλέον δοκιμή: αν ο μήνας του .env είναι παλαιότερος από τον τρέχοντα,
         ο τρέχων μήνας (π.χ. 202602 → 202611)· αλλιώς ο επόμενος (202611 → 202612, 202612 → 202701).
    Αν ο κωδικός δεν περιέχει YYYYMM (έτος 20xx + μήνας 01-12),
    ισχύουν οι μορφές παρακάτω — πάντα το πολύ ΜΙΑ επιπλέον δοκιμή (κίνδυνος κλειδώματος
    λογαριασμού από αποτυχημένες προσπάθειες). Το tag δεν περιέχει ποτέ τον κωδικό.

    Δεύτερη μορφή — «αύξων αριθμός @ έτος» (π.χ. MySchool 'Dipez3@2026'): ΜΙΑ μόνο
    επιπλέον δοκιμή — αν το έτος του κωδικού είναι το τρέχον, ο επόμενος αριθμός
    ('Dipez4@2026')· αν άλλαξε η χρονιά, ο αριθμός 1 με το τρέχον έτος ('Dipez1@2027').

    Τρίτη μορφή — «αύξων αριθμός στο τέλος» (π.χ. ΔΙΑΣ 'Z11k$#18'): ΜΙΑ επιπλέον δοκιμή
    με τον τελευταίο αριθμό +1 ('Z11k$#19'), χωρίς εξάρτηση από το έτος."""
    import re
    m = re.search(r'(20\d{2})(0[1-9]|1[0-2])', password or '')
    out = [(password, 'configured')]
    now = today or datetime.now()
    if not m:
        s = re.search(r'(\d+)@(20\d{2})(?!\d)', password or '')
        if s:
            num, year = int(s.group(1)), int(s.group(2))
            num, year, why = (num + 1, year, 'επόμενος αριθμός') if year >= now.year \
                else (1, now.year, 'νέο έτος')
            out.append((password[:s.start()] + f'{num}@{year}' + password[s.end():],
                        f'{num}@{year} ({why})'))
            return out
        s = re.search(r'(\d+)(?=\D*$)', password or '')
        if s:
            num = str(int(s.group(1)) + 1).zfill(len(s.group(1)))
            out.append((password[:s.start()] + num + password[s.end():], f'…{num} (επόμενος αριθμός)'))
        return out
    year, month = int(m.group(1)), int(m.group(2))
    if (year, month) < (now.year, now.month):
        y, mo, why = now.year, now.month, 'τρέχων μήνας'
    else:
        y, mo, why = (year + 1, 1, 'επόμενος μήνας') if month == 12 else (year, month + 1, 'επόμενος μήνας')
    out.append((password[:m.start()] + f'{y:04d}{mo:02d}' + password[m.end():], f'{y:04d}{mo:02d} ({why})'))
    return out


def update_env_value(key: str, value: str) -> list:
    """Γράφει key=value στο .env όπου υπάρχει ήδη το key: σε packaged exe το config.env
    δίπλα στο exe, αλλιώς το .env του app και το κοινό dashboard .env (APP_DIR/../../.env).
    Διατηρεί quotes/comments/CRLF, κρατά backup .env.bak_<timestamp> και ενημερώνει και
    το os.environ. Επιστρέφει τα αρχεία που άλλαξαν."""
    import os
    import re
    os.environ[key] = value
    here = Path(__file__).resolve().parent
    if getattr(sys, 'frozen', False):
        paths = [Path(sys.executable).resolve().parent / 'config.env']
    else:
        paths = [here / '.env', (here / '..' / '..' / '.env').resolve()]
    line_re = re.compile(r'^(' + re.escape(key) + r'\s*=\s*)(["\']?)(.*?)\2(\s+#.*)?$')
    changed, seen = [], set()
    for p in paths:
        if p in seen or not p.is_file():
            continue
        seen.add(p)
        text = p.read_bytes().decode('utf-8')
        lines = text.splitlines()
        hit = False
        for i, line in enumerate(lines):
            m = line_re.match(line)
            if m:
                q = m.group(2) or ("'" if re.search(r'[\s#"\']', value) else '')
                lines[i] = f'{m.group(1)}{q}{value}{q}{m.group(4) or ""}'
                hit = True
        if not hit:
            continue
        p.with_name(p.name + '.bak_' + datetime.now().strftime('%Y%m%d_%H%M%S')).write_bytes(text.encode('utf-8'))
        nl = '\r\n' if '\r\n' in text else '\n'
        p.write_text(nl.join(lines) + (nl if text.endswith('\n') else ''), encoding='utf-8', newline='')
        changed.append(p)
    return changed


_login_rejected = False


def login_rejected(reset: bool = False) -> bool:
    """True αν η τελευταία try_login_with_fallback απέρριψε ΟΛΟΥΣ τους κωδικούς. Τα retry loops
    των apps το ελέγχουν ώστε να ΜΗΝ ξανατρέξουν τη σύνδεση (κίνδυνος κλειδώματος λογαριασμού).
    reset=True μηδενίζει τη σημαία (στην αρχή κάθε run)."""
    global _login_rejected
    was = _login_rejected
    if reset:
        _login_rejected = False
    return was


def try_login_with_fallback(password: str, attempt, log, env_key: str | None = None) -> str | None:
    """Καλεί attempt(pw) -> bool για κάθε υποψήφιο κωδικό (βλ. password_candidates)
    μέχρι να πετύχει. attempt() πρέπει να επιστρέφει False ΜΟΝΟ όταν απορρίφθηκαν τα
    στοιχεία (όχι σε δικτυακό σφάλμα — εκεί ας κάνει raise). Επιστρέφει τον κωδικό που
    δούλεψε ή None. Σε επιτυχία με εναλλακτικό κωδικό: αν δόθηκε env_key γράφεται ο νέος
    κωδικός στο .env (update_env_value), αλλιώς WARN να ενημερωθεί (χωρίς τον κωδικό)."""
    global _login_rejected
    _login_rejected = False
    for pw, tag in password_candidates(password):
        if attempt(pw):
            if tag != 'configured':
                saved = []
                if env_key:
                    try:
                        saved = update_env_value(env_key, pw)
                    except Exception as e:
                        log(f'Αποτυχία ενημέρωσης του .env ({env_key}): {e}', 'WARN')
                if saved:
                    log(f"Ο κωδικός του .env ΔΕΝ έγινε δεκτός — έγινε δεκτός ο κωδικός με {tag}. "
                        f"Ο {env_key} ενημερώθηκε αυτόματα στο " + ', '.join(str(p) for p in saved) + '.', 'WARN')
                else:
                    log(f"Ο κωδικός του .env ΔΕΝ έγινε δεκτός — έγινε δεκτός ο κωδικός με {tag}. "
                        f"Ενημέρωσε τον κωδικό στο .env.", 'WARN')
            return pw
        log('Η σύνδεση απορρίφθηκε' + ('' if tag == 'configured' else f' (δοκιμή {tag})')
            + '.', 'WARN' if tag == 'configured' else 'DEBUG')
    _login_rejected = True
    return None


class RunLogger:
    """Συλλέκτης log γραμμών· κοινή μορφή σε όλες τις dashboard apps:
    "{timestamp};{app_name};{LEVEL};{message}". Υποστηρίζει subscribers
    (callback(line, level)) ώστε ένα GUI να κάνει live-stream το log."""

    def __init__(self, app_name: str, debug: bool = False):
        self.app_name = app_name
        self.lines: list[str] = []
        self.has_warnings = False
        self.has_errors = False
        self.debug = debug
        self._subscribers = []

    def subscribe(self, callback) -> None:
        self._subscribers.append(callback)

    def log(self, message: str, level: str = 'INFO') -> None:
        if level == 'DEBUG' and not self.debug:
            return
        ts   = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        line = f'{ts};{self.app_name};{level};{message}'
        self.lines.append(line)
        if level == 'WARN':
            self.has_warnings = True
        if level == 'ERROR':
            self.has_errors = True
        try:
            print(line)
        except UnicodeEncodeError:
            # Η κονσόλα δεν υποστηρίζει κάποιον χαρακτήρα (π.χ. cp1253 σε
            # ελληνικά Windows χωρίς UTF-8 codepage) — γράφουμε bytes
            # απευθείας στο buffer με replace στο ΠΡΑΓΜΑΤΙΚΟ encoding της
            # κονσόλας, αντί για ένα ενδιάμεσο encode/decode που μπορεί να
            # παράγει U+FFFD (μη αναπαραστάσιμο κι αυτό, ξανακρασάρει).
            enc = getattr(sys.stdout, 'encoding', None) or 'utf-8'
            try:
                sys.stdout.buffer.write(line.encode(enc, errors='replace') + b'\n')
                sys.stdout.flush()
            except Exception:
                pass
        for cb in list(self._subscribers):
            try:
                cb(line, level)
            except Exception:
                pass

    def write_log_file(self, log_file: str, app_dir: Path) -> None:
        if not log_file:
            return
        try:
            p = Path(log_file)
            if not p.is_absolute():
                p = app_dir / p
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, 'a', encoding='utf-8') as f:
                f.write('\n'.join(self.lines) + '\n')
        except Exception as e:
            self.log(f'Αποτυχία εγγραφής log file: {e}', 'WARN')


class SafeDict(dict):
    """dict.format_map helper — placeholders χωρίς τιμή γίνονται κενό string
    αντί για KeyError."""
    def __missing__(self, key):
        return ''


def log_final_status(logger: RunLogger, exit_code: int) -> None:
    """Γράφει την τελευταία γραμμή log πριν το exit, με σταθερή φράση ανά
    exit code — το κεντρικό dashboard.py διαβάζει ΜΟΝΟ την τελευταία γραμμή
    του log file για να αποφασίσει το χρώμα του tile (success/warning/error),
    αντί για ασταθές heuristic πάνω σε πολλές γραμμές."""
    if exit_code == 0:
        logger.log(STATUS_SUCCESS_MARKER)
    elif exit_code == 2:
        logger.log(STATUS_WARNING_MARKER, 'WARN')
    else:
        logger.log(STATUS_ERROR_MARKER, 'ERROR')


def read_last_run_status(log_file_path: Path) -> dict:
    """Διαβάζει την τελευταία γραμμή ενός log αρχείου (μορφή RunLogger) και
    επιστρέφει {'status': 'success'|'warning'|'error'|'unknown'|'never_run',
    'timestamp': str|None, 'message': str|None}. Χρησιμοποιείται από το
    κεντρικό dashboard.py για τα tiles."""
    if not log_file_path.exists():
        return {'status': 'never_run', 'timestamp': None, 'message': None}
    try:
        with open(log_file_path, 'r', encoding='utf-8', errors='replace') as f:
            lines = [ln.strip() for ln in f if ln.strip()]
    except Exception:
        return {'status': 'unknown', 'timestamp': None, 'message': None}
    if not lines:
        return {'status': 'never_run', 'timestamp': None, 'message': None}

    last = lines[-1]
    parts = last.split(';', 3)
    ts = parts[0] if len(parts) > 0 else None
    level = parts[2] if len(parts) > 2 else ''
    message = parts[3] if len(parts) > 3 else last

    if STATUS_SUCCESS_MARKER in last:
        status = 'success'
    elif STATUS_WARNING_MARKER in last:
        status = 'warning'
    elif STATUS_ERROR_MARKER in last or level == 'ERROR':
        status = 'error'
    else:
        status = 'unknown'
    return {'status': status, 'timestamp': ts, 'message': message}
