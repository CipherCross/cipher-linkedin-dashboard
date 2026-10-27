# Write every thread with an inbound reply, with its campaign and offer, in batches for the
# reply-reason classification (labels/OBJECTIONS_CODEBOOK.md). One thread = one person on one
# account. Output: data/objections/batch_NN.jsonl
import json, os, re
import pandas as pd
pd.set_option('future.infer_string', False)

camp = {c['id']: c['name'] for c in json.load(open('data/campaigns.json'))}
msgs = pd.DataFrame(json.load(open('data/messages.json')))
msgs['sent_at'] = pd.to_datetime(msgs.sent_at, utc=True, format='ISO8601')
msgs = msgs[msgs.body.notna() & (msgs.body.str.strip() != '')]
# manual and synced copies of one message carry different times: dedupe by normalized body + direction
msgs['nb'] = msgs.body.str.lower().str.replace(r'\s+', ' ', regex=True).str.strip()
msgs = msgs.sort_values('sent_at').drop_duplicates(['instance_id', 'profile_url', 'direction', 'nb'])

threads = []
for (inst, url), g in msgs.groupby(['instance_id', 'profile_url']):
    if not (g.direction == 'in').any(): continue
    g = g.sort_values('sent_at')
    camps = [camp.get(c, c) for c in g.campaign_id.dropna().unique()]
    lines = [f"CAMPAIGN: {' / '.join(camps) or 'unknown'}"]
    n_in = 0
    for _, r in g.iterrows():
        body = re.sub(r'\s+', ' ', r.body.strip())
        if r.direction == 'in':
            n_in += 1
            if n_in > 12: continue
            lines.append(f"[THEM {r.sent_at:%Y-%m-%d}] {body[:1500]}")
        else:
            lines.append(f"[US {r.sent_at:%Y-%m-%d}] {body[:700]}")
    if len(lines) > 30: lines = lines[:30] + [f"... ({len(lines) - 30} more messages omitted)"]
    threads.append({'thread_id': f'{inst}|{url}', 'transcript': '\n'.join(lines)})

print('threads', len(threads), 'chars', sum(len(t['transcript']) for t in threads))
N = int(os.environ.get('BATCHES', 8)); size = -(-len(threads) // N)
os.makedirs('data/objections', exist_ok=True)
for i in range(N):
    part = threads[i * size:(i + 1) * size]
    with open(f'data/objections/batch_{i:02d}.jsonl', 'w') as f:
        for t in part: f.write(json.dumps(t, ensure_ascii=False) + '\n')
    print(i, len(part))
