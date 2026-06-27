#!/usr/bin/env python3
"""
Batch HTML review for stores still MEDIUM after auto_confirm.

Run:  python3 pipeline/review_server.py
Opens http://localhost:5050 in your default browser.

UI:
  - One row per pending store
  - Columns: store name, candidate domains (clickable to open in new tab),
             [✓] confirm-this-domain buttons, custom-domain input box, [✗] None
  - Clicking ✓ on a candidate -> stamps USER_CONFIRMED -> row becomes HIGH
  - Pasting a custom domain + clicking "Use this" -> same, with your domain
  - Clicking ✗ None -> stays MEDIUM, will appear in needs_manual_review.csv

Saves to intermediate/stores_with_domains.csv on every click.
Stop with Ctrl+C.
"""

import csv
import json
import sys
import threading
import webbrowser
import logging
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).parent.parent))
from pipeline.config import DOMAINS_CSV

PORT = 5050

logging.basicConfig(level=logging.INFO, format="%(asctime)s │ %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("review")

_csv_lock = threading.Lock()


# ─── CSV I/O ─────────────────────────────────────────────────────────────────

def load_rows() -> list[dict]:
    with open(DOMAINS_CSV, newline='', encoding='utf-8') as f:
        return list(csv.DictReader(f))


def save_rows(rows: list[dict]):
    if not rows:
        return
    with _csv_lock:
        with open(DOMAINS_CSV, 'w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()), extrasaction='ignore')
            w.writeheader()
            w.writerows(rows)


def get_review_rows() -> list[dict]:
    """
    Rows still needing human eyes — anything that isn't HIGH or already
    USER_CONFIRMED. Includes LOW / empty-website rows (e.g. Kjergaard Sports
    case where Phase 4 found no candidates) so you can check them manually
    via the Search Bing button.
    """
    out = []
    for r in load_rows():
        conf = (r.get('confidence') or '').strip().upper()
        if conf == 'HIGH':
            continue
        if 'USER_CONFIRMED' in (r.get('verification_reasons') or ''):
            continue
        out.append(r)
    return out


def get_candidates(row: dict) -> list[str]:
    """Pull unique candidate domains from row's website + all_candidates JSON."""
    out: list[str] = []
    if row.get('website'):
        out.append(row['website'].strip())
    raw = row.get('all_candidates') or ''
    if raw:
        try:
            for c in json.loads(raw):
                d = (c.get('domain') or '').strip()
                if d and d not in out:
                    out.append(d)
        except Exception:
            pass
    return out[:6]


def _normalize_domain(s: str) -> str:
    """Strip protocol, www., paths — return bare host."""
    s = (s or '').strip().lower()
    if not s:
        return ''
    if not s.startswith(('http://', 'https://')):
        s = 'https://' + s
    try:
        host = urlparse(s).netloc.lower()
        return host[4:] if host.startswith('www.') else host
    except Exception:
        return ''


# ─── HTML page ───────────────────────────────────────────────────────────────

PAGE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Domain Review</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, sans-serif;
         max-width: 1200px; margin: 24px auto; padding: 0 16px; color: #222; }
  h1 { font-size: 18px; margin: 0 0 12px; }
  .stats { background: #fffbe6; border: 1px solid #ffe58f; padding: 10px 14px;
           border-radius: 6px; margin-bottom: 14px; font-size: 14px; }
  table { width: 100%; border-collapse: collapse; }
  th { background: #f4f6f8; text-align: left; font-size: 12px; padding: 8px;
       border-bottom: 1px solid #e2e6ea; }
  td { padding: 10px 8px; border-bottom: 1px solid #eee; vertical-align: top; font-size: 13px; }
  .name { font-weight: 600; min-width: 180px; }
  .name small { color: #888; font-weight: 400; display: block; margin-top: 2px; }
  .candidates a { display: inline-block; color: #1a73e8; text-decoration: none;
                  margin-right: 6px; padding: 2px 4px; border-radius: 3px; }
  .candidates a:hover { background: #f0f6ff; }
  button { font-size: 12px; padding: 4px 10px; margin-right: 4px; cursor: pointer;
           border-radius: 4px; border: 1px solid #ccc; background: #fff; }
  button.confirm { background: #4caf50; color: white; border-color: #4caf50; }
  button.confirm:hover { background: #43a047; }
  button.none { background: #f44336; color: white; border-color: #f44336; }
  button.none:hover { background: #e53935; }
  button.custom { background: #2196f3; color: white; border-color: #2196f3; }
  input[type=text] { padding: 4px 8px; font-size: 13px; border: 1px solid #ccc;
                     border-radius: 4px; width: 220px; }
  tr.done { opacity: 0.45; background: #f8f8f8; }
  tr.done .candidates, tr.done .actions { display: none; }
  .verdict { font-size: 14px; color: #2e7d32; font-weight: 600; }
  .verdict.rejected { color: #c62828; }
  .row-cands { display: flex; flex-wrap: wrap; gap: 4px; margin-bottom: 4px; }
  .row-cands .cand { display: flex; align-items: center; gap: 2px;
                     padding: 2px 4px; background: #f7f9fb; border-radius: 4px; }
  .empty-cands { color: #888; font-style: italic; font-size: 12px; margin-bottom: 4px; }
  .search-link { display: inline-block; padding: 3px 8px; margin-top: 4px;
                 background: #e3f2fd; color: #1565c0; border-radius: 4px;
                 text-decoration: none; font-size: 12px; }
  .search-link:hover { background: #bbdefb; }
</style></head>
<body>
<h1>Domain Review</h1>
<div class="stats">
  Pending: <b id="remaining">__COUNT__</b>.
  Click a candidate domain to open in a new tab, then ✓ to confirm.
  Or paste a custom domain into the box and click "Use this".
</div>
<table>
<thead><tr>
  <th class="name">Store</th>
  <th>Candidates (click to open, ✓ to confirm)</th>
  <th>Custom domain</th>
  <th>None</th>
</tr></thead>
<tbody id="rows">__ROWS__</tbody>
</table>
<script>
function api(path, data){
  return fetch(path, {method:'POST', headers:{'Content-Type':'application/json'},
                       body: JSON.stringify(data)}).then(r=>r.json());
}
function markDone(tr, label, klass){
  tr.classList.add('done');
  const v = tr.querySelector('.actions');
  if (v) v.innerHTML = '<span class="verdict ' + (klass||'') + '">' + label + '</span>';
  const n = document.getElementById('remaining');
  n.textContent = Math.max(0, parseInt(n.textContent)-1);
}
function confirmCandidate(sid, dom, btn){
  api('/confirm', {seller_id: sid, domain: dom}).then(_=>{
    markDone(btn.closest('tr'), '✓ ' + dom);
  });
}
function customConfirm(sid, btn){
  const tr = btn.closest('tr');
  const inp = tr.querySelector('input.cust');
  const dom = (inp.value||'').trim();
  if (!dom) { inp.focus(); return; }
  api('/confirm', {seller_id: sid, domain: dom}).then(_=>{
    markDone(tr, '✓ ' + dom);
  });
}
function rejectRow(sid, btn){
  api('/reject', {seller_id: sid}).then(_=>{
    markDone(btn.closest('tr'), '✗ None', 'rejected');
  });
}
</script>
</body></html>
"""


def build_page() -> str:
    from urllib.parse import quote
    rows = get_review_rows()
    rendered = []
    for r in rows:
        sid  = r['seller_id']
        name = (r.get('store_name') or '').replace('<', '&lt;').replace('>', '&gt;')
        cands = get_candidates(r)

        # Bing search link — pre-filled with the store name + "firearms"
        bing_q = quote(f'{r.get("store_name", "")} firearms')
        bing_link = (
            f'<a href="https://www.bing.com/search?q={bing_q}" target="_blank" '
            f'rel="noopener" class="search-link">🔎 Search Bing</a>'
        )

        if cands:
            cand_html = '<div class="row-cands">'
            for c in cands:
                safe = c.replace('"', '%22')
                cand_html += (
                    f'<span class="cand">'
                    f'<a href="https://{safe}" target="_blank" rel="noopener">{c}</a>'
                    f'<button class="confirm" onclick="confirmCandidate(\'{sid}\',\'{safe}\',this)">✓</button>'
                    f'</span>'
                )
            cand_html += '</div>' + bing_link
        else:
            cand_html = (
                f'<div class="empty-cands">No candidates found by Phase 4. '
                f'Click 🔎 to search:</div>{bing_link}'
            )

        custom_html = (
            f'<input type="text" class="cust" placeholder="paste correct domain…">'
            f'<button class="custom" onclick="customConfirm(\'{sid}\',this)">Use this</button>'
        )
        action_html = (
            f'<div class="actions">'
            f'<button class="none" onclick="rejectRow(\'{sid}\',this)">✗ None</button>'
            f'</div>'
        )
        rendered.append(
            f'<tr data-sid="{sid}">'
            f'<td class="name">{name}<small>id:{sid}</small></td>'
            f'<td class="candidates">{cand_html}</td>'
            f'<td>{custom_html}</td>'
            f'<td>{action_html}</td>'
            f'</tr>'
        )
    return PAGE.replace('__COUNT__', str(len(rows))).replace('__ROWS__', '\n'.join(rendered))


# ─── HTTP handler ────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def _json(self, status: int, payload: dict):
        body = json.dumps(payload).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ('/', '/index.html'):
            html = build_page().encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(html)))
            self.end_headers()
            self.wfile.write(html)
        else:
            self._json(404, {'ok': False, 'error': 'not_found'})

    def do_POST(self):
        try:
            length = int(self.headers.get('Content-Length', '0'))
            data = json.loads(self.rfile.read(length).decode('utf-8'))
        except Exception:
            return self._json(400, {'ok': False, 'error': 'bad_json'})

        if self.path == '/confirm':
            sid = (data.get('seller_id') or '').strip()
            dom = _normalize_domain(data.get('domain'))
            if not sid or not dom:
                return self._json(400, {'ok': False, 'error': 'missing_args'})
            rows = load_rows()
            updated = False
            for r in rows:
                if r.get('seller_id') == sid:
                    r['website']           = dom
                    r['confidence']        = 'HIGH'
                    r['marketplace_only']  = 'FALSE'
                    existing = (r.get('verification_reasons') or '').strip()
                    parts = [p for p in existing.split('|') if p]
                    if 'USER_CONFIRMED' not in parts:
                        parts.append('USER_CONFIRMED')
                    if 'MANUAL_REVIEW_HTML' not in parts:
                        parts.append('MANUAL_REVIEW_HTML')
                    r['verification_reasons'] = '|'.join(parts)
                    updated = True
                    break
            if updated:
                save_rows(rows)
                log.info(f"CONFIRM   id={sid}  →  {dom}")
            return self._json(200, {'ok': updated})

        if self.path == '/reject':
            sid = (data.get('seller_id') or '').strip()
            if not sid:
                return self._json(400, {'ok': False, 'error': 'missing_sid'})
            rows = load_rows()
            updated = False
            for r in rows:
                if r.get('seller_id') == sid:
                    existing = (r.get('verification_reasons') or '').strip()
                    parts = [p for p in existing.split('|') if p]
                    if 'MANUAL_REJECTED' not in parts:
                        parts.append('MANUAL_REJECTED')
                    r['verification_reasons'] = '|'.join(parts)
                    updated = True
                    break
            if updated:
                save_rows(rows)
                log.info(f"REJECT    id={sid}")
            return self._json(200, {'ok': updated})

        self._json(404, {'ok': False, 'error': 'not_found'})

    def log_message(self, *args, **kwargs):
        return  # silence default request logging


def main():
    pending = len(get_review_rows())
    log.info(f"Pending review: {pending}")
    if pending == 0:
        log.info("Nothing to review — all rows already confirmed or HIGH.")
        return
    url = f"http://localhost:{PORT}"
    log.info(f"Server: {url}")
    log.info("Press Ctrl+C to stop.")
    threading.Timer(0.7, lambda: webbrowser.open(url)).start()
    server = HTTPServer(('localhost', PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Stopped.")


if __name__ == "__main__":
    main()
