# Reply reasons + segment funnel: joins the reply-reason labels (data/objections/out_*.jsonl) to
# one row per thread (person x account) and writes data/objections/reply_reasons.xlsx:
#   Summary, Replies (every labelled reply), QA sample (for hand review), Segments (funnel per
#   segment), Accepted no reply (follow-up pool by touches since accept).
# Run after objection_threads.py, the labelling step and features.py.
import glob, json, os, re, warnings
import numpy as np, pandas as pd
warnings.filterwarnings('ignore')
SNAP = pd.Timestamp(os.environ.get('SNAP', '2026-10-13'), tz='UTC')
OBJ = os.environ.get('OBJ_DIR', 'data/objections')
CATS = ['active_need', 'relevant_not_now', 'no_need', 'no_outsourcing', 'no_budget', 'wrong_person',
        'misunderstood_offer', 'neutral_polite', 'other']
LATE_STAGES = {'negotiations_call', 'proposal_presented', 'client'}

def wilson(k, n, z=1.96):
    if n == 0: return (np.nan, np.nan)
    p = k / n; d = 1 + z * z / n; c = (p + z * z / (2 * n)) / d; h = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (c - h, c + h)

# ---- labels
lab = [json.loads(l) for f in sorted(glob.glob(f'{OBJ}/out_*.jsonl')) for l in open(f) if l.strip()]
inp = [json.loads(l) for f in sorted(glob.glob(f'{OBJ}/batch_*.jsonl')) for l in open(f) if l.strip()]
assert [x['thread_id'] for x in lab] == [x['thread_id'] for x in inp], 'labels do not line up with the batches'
Lb = pd.DataFrame(lab).merge(pd.DataFrame(inp), on='thread_id')
assert Lb.primary.isin(CATS).all() and Lb.secondary.dropna().isin(CATS).all()

# ---- messages: first reply text and date, deduped like the batches
msgs = pd.DataFrame(json.load(open('data/messages.json')))
msgs['sent_at'] = pd.to_datetime(msgs.sent_at, utc=True, format='ISO8601')
msgs = msgs[msgs.body.notna() & (msgs.body.str.strip() != '')]
msgs['nb'] = msgs.body.str.lower().str.replace(r'\s+', ' ', regex=True).str.strip()
msgs = msgs.sort_values('sent_at').drop_duplicates(['instance_id', 'profile_url', 'direction', 'nb'])
msgs['thread_id'] = msgs.instance_id + '|' + msgs.profile_url
inn = msgs[msgs.direction == 'in']
first_in = inn.groupby('thread_id').agg(first_reply_at=('sent_at', 'min'), replies=('sent_at', 'size'),
                                         first_reply_text=('body', 'first'))
out = msgs[msgs.direction == 'out']

# ---- one row per thread at its first invite on that account
df = pd.read_pickle('data/features.pkl')
df['thread_id'] = df.instance_id + '|' + df.profile_url
camps = df.sort_values('invited_at').groupby('thread_id').campaign_name.agg(lambda s: ' / '.join(dict.fromkeys(s.dropna())))
stage = df.groupby('thread_id').pipeline_stage.agg(lambda s: next((x for x in s if x in LATE_STAGES), s.dropna().iloc[0] if s.notna().any() else None))
T = df.sort_values('invited_at').drop_duplicates('thread_id').set_index('thread_id')
T['campaigns'] = camps; T['pipeline_stage'] = stage
T['accepted'] = df.groupby('thread_id').accepted.any()
T['connected_at'] = df.groupby('thread_id').connected_at.min()
T = T.join(first_in)
T['replied'] = df.groupby('thread_id').replied.any() | T.first_reply_at.notna()
T['reply_text_available'] = T.first_reply_at.notna()

def role(r):
    if r['hl_founder'] or r['hl_ceo'] or r['hl_owner/md/partner']: return 'Founder / CEO / owner'
    if r['hl_cto'] or r['hl_engineer/developer']: return 'CTO / technical'
    if r['hl_coo'] or r['hl_product'] or r['hl_head/director/vp']: return 'COO / product / head'
    if r['hl_clinician (MD/PhD/physician)']: return 'Clinician'
    return 'Other / unknown'
T['role'] = T.apply(role, axis=1)
T['offer'] = T.offer.fillna('unspecified')
T['campaign_persona'] = T.campaign_persona.fillna('unspecified')

LBCOLS = ['primary', 'secondary', 'other_kind', 'reason_explicit', 'tags', 'call_agreed', 'last_state', 'language',
          'confidence', 'evidence', 'note', 'transcript']
T = T.join(Lb.set_index('thread_id')[LBCOLS])
# threads with any synced outbound after the accept: without one, "0 touches" may be a sync gap, not silence
T['has_synced_chat'] = T.index.isin(msgs[msgs.has_ext.fillna(False).astype(bool)].thread_id.unique())
T['interested'] = T.primary.eq('active_need')
# "interest wins" puts a lead who took a free audit and then declined under active_need; keep those apart
OBJECTIONS = {'no_need', 'relevant_not_now', 'no_outsourcing', 'no_budget', 'wrong_person'}
T['weak_interest'] = T.interested & (T.confidence.eq('low') | T.secondary.isin(OBJECTIONS))
T['call_or_later'] = T.call_agreed.fillna(False).astype(bool) | T.pipeline_stage.isin(LATE_STAGES)

# ---- outbound touches after the accept, for the accepted-but-silent pool
acc_at = T.connected_at.dropna()
o = out[out.thread_id.isin(acc_at.index)].copy(); o['acc'] = o.thread_id.map(acc_at)
T['touches_after_accept'] = o[o.sent_at > o.acc].groupby('thread_id').size().reindex(T.index).fillna(0).astype(int)
T['days_since_accept'] = (SNAP - T.connected_at).dt.days

# ---- Replies sheet: everything the team asked to keep per reply
extra = Lb[~Lb.thread_id.isin(T.index)].set_index('thread_id')[LBCOLS]
extra['account'] = extra.index.str.split('|').str[0]
extra = extra.join(first_in)
lbl = pd.concat([T[T.primary.notna()], extra])
lbl['cr_sent'] = lbl.invited_at.notna()
lbl['weak_interest'] = lbl.primary.eq('active_need') & (lbl.confidence.eq('low') | lbl.secondary.isin(OBJECTIONS))
lbl['call_or_later'] = lbl.call_or_later.fillna(False).astype(bool) | lbl.call_agreed.fillna(False).astype(bool)
replies = lbl.rename_axis('thread_id').reset_index()[['thread_id', 'cr_sent', 'account', 'campaigns', 'offer', 'campaign_persona', 'role', 'headline', 'company',
    'industry', 'company_size', 'company_region', 'invited_at', 'connected_at', 'first_reply_at', 'replies', 'primary', 'secondary',
    'other_kind', 'weak_interest', 'reason_explicit', 'tags', 'call_agreed', 'pipeline_stage', 'last_state', 'confidence', 'language', 'evidence',
    'note', 'first_reply_text', 'transcript']]
replies['tags'] = replies.tags.map(lambda t: ', '.join(t) if isinstance(t, list) else '')

# ---- QA sample: every category represented, low-confidence labels over-sampled, fixed seed
rng = np.random.default_rng(7); qa = []
for c in CATS:
    g = replies[replies.primary == c]
    w = g.confidence.map({'low': 4, 'medium': 2, 'high': 1}).astype(float).values
    k = min(len(g), max(3, round(40 * len(g) / len(replies))))
    if k: qa.append(g.iloc[rng.choice(len(g), k, replace=False, p=w / w.sum())])
qa = pd.concat(qa)[['thread_id', 'account', 'campaigns', 'offer', 'role', 'primary', 'secondary', 'confidence', 'evidence', 'transcript']]
for c in ['reviewer_primary', 'reviewer_secondary', 'agree (y/n)', 'comment']: qa[c] = ''

# ---- Segments: rates on matured bases only (recent invites and accepts are still landing)
base = T[T.invited_at.notna()]
inv14 = base[(SNAP - base.invited_at).dt.days >= 14]
acc21 = base[base.accepted & ((SNAP - base.connected_at).dt.days >= 21)]
dims = {'Account': 'account', 'Offer': 'offer', 'Campaign persona': 'campaign_persona', 'Role (headline)': 'role',
        'Wave': 'wave', 'Company size': 'company_size', 'Industry': 'industry', 'Region': 'company_region'}
seg = []
for dname, col in dims.items():
    for lvl in sorted(set(inv14[col].dropna()) | set(acc21[col].dropna()), key=str):
        a = inv14[inv14[col] == lvl]; b = acc21[acc21[col] == lvl]
        r = dict(dimension=dname, segment=lvl, invites_14d=len(a), accept_rate=a.accepted.mean() if len(a) else np.nan,
                 accepted_21d=len(b), reply_rate=b.replied.mean() if len(b) else np.nan,
                 active_need_per_accepted=b.interested.mean() if len(b) else np.nan,
                 call_or_later_per_accepted=b.call_or_later.mean() if len(b) else np.nan,
                 replies_labelled=int(b.primary.notna().sum()))
        for c in CATS: r[f'reply_share_{c}'] = (b.primary == c).sum() / max(1, b.primary.notna().sum())
        lo, hi = wilson(int(b.interested.sum()), len(b)); r['active_need_ci'] = f'{lo:.1%}–{hi:.1%}' if len(b) else ''
        r['small_sample'] = len(b) < 50
        seg.append(r)
seg = pd.DataFrame(seg)

# ---- accepted, no reply: who they are and how many touches they got after accepting
silent = base[base.accepted & ~base.replied]
pool = silent.assign(touch_bucket=pd.cut(silent.touches_after_accept, [-1, 0, 1, 2, 3, 99], labels=['0', '1', '2', '3', '4+']).astype(str),
                     age_bucket=pd.cut(silent.days_since_accept, [-1, 13, 30, 60, 9999], labels=['<14 d', '14–30 d', '31–60 d', '60+ d']).astype(str))
pool_tab = pool.pivot_table(index='touch_bucket', columns='age_bucket', values='profile_url', aggfunc='size', fill_value=0)
pool_people = pool.reset_index()[['thread_id', 'account', 'campaigns', 'offer', 'role', 'headline', 'company', 'company_size',
                                  'industry', 'connected_at', 'days_since_accept', 'touches_after_accept', 'has_synced_chat']]
pool_sync = pool.groupby(['account', 'has_synced_chat']).size().unstack(fill_value=0)

# ---- Summary
inbound_msgs = int(inn[inn.thread_id.isin(lbl.index)].shape[0])
summary = [('Snapshot', str(SNAP.date())), ('Connection requests sent (people x account)', len(base)),
           ('Accepted', int(base.accepted.sum())), ('Replied (any signal)', int(base.replied.sum())),
           ('Replied, reply text available', int(base.reply_text_available.sum())),
           ('Replied, no reply text in the database', int((base.replied & ~base.reply_text_available).sum())),
           ('Accepted, no reply', len(silent)),
           ('Threads labelled', len(lbl)), ('  of which outside a connection-request campaign', int((~lbl.cr_sent).sum())),
           ('Inbound messages in labelled threads', inbound_msgs),
           ('Reached a call or later', int(lbl.call_or_later.sum()))]
summary += [(f'Primary: {c}', int((lbl.primary == c).sum())) for c in CATS]
summary += [('  active_need that is weak (low confidence or a stated objection)', int(lbl.weak_interest.fillna(False).astype(bool).sum()))]
summary += [(f'Other: {k}', int(v)) for k, v in lbl.other_kind.value_counts().items()]
summary += [(f'Secondary: {c}', int((lbl.secondary == c).sum())) for c in CATS]
summary = pd.DataFrame(summary, columns=['metric', 'value'])

def tz(d):
    d = d.copy()
    for c in d.columns:
        if isinstance(d[c].dtype, pd.DatetimeTZDtype): d[c] = d[c].dt.tz_localize(None)
    return d
with pd.ExcelWriter(f'{OBJ}/reply_reasons.xlsx') as xw:
    summary.to_excel(xw, sheet_name='Summary', index=False)
    tz(replies).to_excel(xw, sheet_name='Replies', index=False)
    tz(qa).to_excel(xw, sheet_name='QA sample', index=False)
    seg.to_excel(xw, sheet_name='Segments', index=False)
    pool_tab.to_excel(xw, sheet_name='Accepted no reply')
    tz(pool_people).to_excel(xw, sheet_name='Accepted no reply', index=False, startrow=len(pool_tab) + 4)
T.to_pickle(f'{OBJ}/threads.pkl'); seg.to_pickle(f'{OBJ}/segments.pkl')
print(summary.to_string(index=False)); print(pool_tab); print(pool_sync); print('QA rows', len(qa))
