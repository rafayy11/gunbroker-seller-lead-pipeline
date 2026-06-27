import csv
from collections import Counter

rows = list(csv.DictReader(open('intermediate/instantly_vibe_enriched_stores.csv')))
types = Counter(r['email_type'] for r in rows)
conf = Counter(r['email_confidence'] for r in rows)

print('ENRICHMENT RESULTS WITH INSTANTLY + VIBE')
print('=' * 60)
print(f'Total stores processed: {len(rows)}')
print()
print('EMAIL TYPE BREAKDOWN:')
for t in ['enriched', 'generic', 'none']:
    c = types.get(t, 0)
    pct = round(100 * c / len(rows), 1)
    print(f'  {t:12} {c:3} ({pct:5}%)')

print()
print('CONFIDENCE BREAKDOWN:')
for c in ['HIGH', 'MEDIUM', 'none']:
    cnt = conf.get(c, 0)
    pct = round(100 * cnt / len(rows), 1)
    print(f'  {c:12} {cnt:3} ({pct:5}%)')

print()
print('SAMPLE ENRICHED RESULTS:')
for r in [x for x in rows if x['email_type'] == 'enriched'][:4]:
    name = r['person_name'].strip()
    title = r['person_title'].strip()
    print(f'  {r["store_name"][:30]:30} | {r["email"]:28} | {name} ({title})')

print()
print('SAMPLE GENERIC RESULTS:')
for r in [x for x in rows if x['email_type'] == 'generic'][:4]:
    alts = sum(1 for i in range(1,6) if r.get(f'email_{i}', '').strip())
    print(f'  {r["store_name"][:30]:30} | {r["email"]:28} | +{alts} alternatives')

print()
print('OUTPUT: intermediate/instantly_vibe_enriched_stores.csv')
