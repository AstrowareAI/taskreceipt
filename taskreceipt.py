#!/usr/bin/env python3
# Copyright 2026 Astroware Inc. Licensed under the Apache License 2.0.
"""taskreceipt: what your coding-agent tasks cost at API list price, read from your
own Claude Code and Codex logs.

  * Read-only on your logs. It opens your local Claude Code and Codex session logs for reading.
    With --image it writes one new file, a receipt image (PNG if Pillow is installed,
    otherwise SVG), in the folder you run it from. It never overwrites a file.
  * Offline. It imports nothing that talks to the network.
  * Totals only. It prints counts, tokens and dollars. It never prints prompts,
    file paths, project names, commands or tool inputs. The optional --sample
    mode prints redacted shapes: common command words only, every other word
    replaced by a placeholder.

Usage
  python3 taskreceipt.py                            # last 61 days, JSON totals
  python3 taskreceipt.py --since 2026-10-09 --until 2026-12-09
  python3 taskreceipt.py --sample 20                # plus 20 redacted repeats to check by hand
  python3 taskreceipt.py --image                    # plus a receipt image in the current folder

What it counts
  Repeated read-only checks: a read-only call (a shell look, a file, web,
  browser or app read) with the same tool, input and result as a call in the
  previous 20 calls of the same chat, with no edit, write, file-changing command
  or compaction in between. Pure waits (sleep, wait for a helper) are reported
  apart.
  Any repeated call: any call except plan and to-do updates with the same tool
  and input as an earlier call in the same chat. Failed calls count; the result
  need not match.
  Task: one request in a main chat plus every turn after it, helpers included,
  until the next request.

Cost
  Each API turn is priced at the provider's public list prices per million
  tokens (table below); a repeated call is charged the turn that issued it,
  split evenly if that turn issued several calls. These are list prices, not a
  bill: what you pay depends on your plan. Codex is reported in tokens unless
  you pass --codex-price. Only the tokens in the logs are counted.
"""
import argparse
import collections
import concurrent.futures as cf
import datetime as dt
import glob
import hashlib
import html
import json
import os
import random
import re
import sys

# USD per million tokens: input, output, cache write 5 min, cache write 1 h, cache read.
PRICES = {
    'claude-fable-5-2': (8, 40, 10, 16, 0.20),
    'claude-fable-5-1': (10, 50, 12.5, 20, 0.25),
    'claude-fable-5': (10, 50, 12.5, 20, 1.00),
    'claude-opus-5-5': (4, 20, 5, 8, 0.20),
    'claude-opus-5': (5, 25, 6.25, 10, 0.50),
    'claude-opus-4-8': (5, 25, 6.25, 10, 0.50),
    'claude-opus-4-7': (5, 25, 6.25, 10, 0.50),
    'claude-opus-4-6': (5, 25, 6.25, 10, 0.50),
    'claude-sonnet-5-5': (2, 10, 2.5, 4, 0.10),
    'claude-sonnet-5': (2, 10, 2.5, 4, 0.20),
    'claude-sonnet-4-6': (3, 15, 3.75, 6, 0.30),
    'claude-haiku-5-5': (0.10, 0.50, 0.125, 0.20, 0.01),
    'claude-haiku-4-5': (1, 5, 1.25, 2, 0.10),
}
HAIKU55_LONG = (0.50, 2.50, 0.625, 1.0, 0.05)  # Haiku 5.5 prompts over 100K tokens
FAST_MULT = 2.0                                # fast mode: 2x standard price
WEB_SEARCH_USD = 0.01                          # per web search request

WINDOW = 20
SYSREM = re.compile(r'<system-reminder>.*?</system-reminder>', re.S)

WAIT_NAMES = {'sleep', 'wait', 'wait_agent', 'ScheduleWakeup', 'Monitor'}
POLL_NAMES = {'BashOutput', 'TaskOutput', 'write_stdin'}
READ_NAMES = {'Read', 'NotebookRead'}
SEARCH_NAMES = {'Grep', 'Glob', 'LS'}
WEB_NAMES = {'WebFetch', 'WebSearch'}
SHELL_NAMES = {'Bash', 'exec', 'exec_command', 'shell', 'local_shell'}
BOOKKEEPING = re.compile(r'(update_plan|TodoWrite|TaskCreate|TaskUpdate|TaskList|TaskGet|wrap_up|mark_chapter|'
                         r'ExitPlanMode|EnterPlanMode|Skill|ToolSearch|AskUserQuestion)$')
OBS_VERB = re.compile(r'(^|[_-])(get|list|fetch|search|query|read|view|status|find|retrieve|describe|logs?|'
                      r'context|page_text|console|network|screenshot)([_-]|$)', re.I)
WRITE_PAT = re.compile(
    r'\b(rm|mv|cp|mkdir|touch|chmod|chown|ln|tee|kill|pkill|make|deploy|wrangler|vercel|launchctl|osascript|'
    r'apply_patch|writeFile|write_file|npx|install|uninstall|publish)\b'
    r'|sed\s+-i|(?<![=\-])>(?![&=])|-X\s*(POST|PUT|PATCH|DELETE)|--method|--data|\s-d\s|\s-F\s'
    r'|\bgit\s+(commit|push|pull|merge|rebase|checkout|switch|reset|add|stash|tag|cherry-pick|fetch|clone|apply|rm|mv|restore)'
    r'|\b(npm|pnpm|yarn|bun)\s+(run|i|add|remove|update|upgrade|ci)\b'
    r'|\bgh\s+(pr|issue|release|repo|run)\s+(create|merge|close|edit|comment|delete|rerun|cancel|reopen)'
    r'|\bdocker\s+(run|build|rm|stop|start|compose)|\bpython3?\s+(?!-c)\S|\bnode\s+\S|\bopen\s+\S')
NULL_REDIRECT = re.compile(r'[0-9&]?>\s*/dev/null|2>&1|>&2')
SAFE = set('''ls cat head tail grep rg find wc sed awk sort uniq cut tr echo printf pwd cd ps pgrep kill pkill sleep
stat du df date uptime which env jq file diff cmp tree lsof top curl wget gh git status log show branch fetch pull push
add commit rev-parse remote ls-files pr run view list checks api issue release npm npx pnpm yarn node python python3 pip
pytest test build lint dev start make docker compose kubectl mkdir cp mv rm touch chmod tee xargs timeout watch tar
ffmpeg ffprobe brew launchctl sqlite3 cargo go tsc vite next wrangler vercel ssh rsync while do done for if then fi in
true false exec_command cmd write_stdin await tools session_id chars wait sleep vm_stat memory_pressure'''.split())


def h(s):
    return hashlib.sha256(s.encode('utf-8', 'replace')).hexdigest()[:20]


def norm_out(s):
    s = SYSREM.sub('', s)
    s = re.sub(r'Wall time: [\d.]+ seconds', '', s)
    s = re.sub(r'(?i)\b(session|chunk|process) id:? ?[\w-]+', r'\1 id', s)
    s = re.sub(r'Original token count: \d+', '', s)
    s = re.sub(r'"duration_seconds":\s*[\d.]+', '', s)
    return s.strip()


def result_text(content):
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for b in content:
            if not isinstance(b, dict):
                parts.append(str(b))
            elif b.get('type') == 'text' or 'text' in b:
                parts.append(str(b.get('text', '')))
            elif b.get('type') == 'image':
                parts.append('img:' + h(json.dumps(b.get('source', {}), sort_keys=True)))
            else:
                parts.append(json.dumps(b, sort_keys=True))
    elif content is not None:
        parts.append(json.dumps(content, sort_keys=True))
    return '\n'.join(parts)


def command_of(name, inp):
    if isinstance(inp, dict):
        for k in ('command', 'cmd', 'code', 'script'):
            if isinstance(inp.get(k), str):
                return inp[k]
        if isinstance(inp.get('command'), list):
            return ' '.join(map(str, inp['command']))
        return ''
    return inp if isinstance(inp, str) else ''


def may_change(cmd):
    return bool(WRITE_PAT.search(NULL_REDIRECT.sub(' ', cmd)))


def classify(name, inp):
    """Returns (category or None, may_change_state)."""
    last = name.split('__')[-1]
    if BOOKKEEPING.search(last):
        return None, False
    if last in WAIT_NAMES:
        return 'waiting', False
    if name in SHELL_NAMES or last in SHELL_NAMES:
        cmd = command_of(name, inp)
        if re.fullmatch(r'\s*sleep\s+[\d.]+\s*', cmd or ''):
            return 'waiting', False
        return 'shell', may_change(cmd or '')
    if last in POLL_NAMES:
        return 'job status', False
    if last in READ_NAMES:
        return 'file read', False
    if last in SEARCH_NAMES:
        return 'search', False
    if last in WEB_NAMES:
        return 'web read', False
    if last == 'computer':
        act = inp.get('action') if isinstance(inp, dict) else None
        return ('browser read', False) if act in ('screenshot', 'zoom') else (None, True)
    if 'Browser' in name or 'chrome' in name or last.startswith('browser'):
        return ('browser read', False) if OBS_VERB.search(last) else (None, True)
    if OBS_VERB.search(last):
        return 'app read', False
    return None, True  # edits, writes, sends and other actions never count, and break a repeat


EDIT_NAMES = {'Edit', 'Write', 'MultiEdit', 'NotebookEdit', 'apply_patch', 'str_replace_based_edit_tool'}


def action_kind(name):
    return 'edit or write' if name.split('__')[-1] in EDIT_NAMES else 'other action'


def shape(name, cat, inp):
    """Redacted shape for the hand check: common command words only."""
    last = name.split('__')[-1]
    label = last if (last in SHELL_NAMES | POLL_NAMES | READ_NAMES | SEARCH_NAMES | WEB_NAMES | WAIT_NAMES
                     or last == 'computer') else cat
    if cat in ('shell', 'waiting') and (name in SHELL_NAMES or last in SHELL_NAMES):
        toks = re.findall(r'&&|\|\||[;|]|[A-Za-z_][\w.-]*|-{1,2}[A-Za-z][\w-]*|\S', command_of(name, inp))
        out = []
        for t in toks[:60]:
            w = t if (t in SAFE or t in ('&&', '||', ';', '|') or re.fullmatch(r'-{1,2}[A-Za-z][\w-]{0,15}', t)) else '<…>'
            if not (w == '<…>' and out and out[-1] == '<…>'):
                out.append(w)
        return f"{label}: {' '.join(out)[:140]}"
    if isinstance(inp, dict):
        keys = sorted(k for k in inp if k not in ('description', 'action_summary'))
        extra = f" action={inp.get('action')}" if last == 'computer' else ''
        return f"{label}({', '.join(keys)}){extra}"
    return label


def key_in(name, inp):
    if isinstance(inp, dict):
        inp = {k: v for k, v in inp.items() if k not in ('description', 'action_summary', 'timeout')}
    return h(name + '\x00' + json.dumps(inp, sort_keys=True, default=str))


def ts_of(s):
    try:
        return dt.datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()
    except Exception:
        return None


def merge_usage(a, b):
    if a is None:
        return dict(b)
    out = dict(a)
    for k, v in b.items():
        if isinstance(v, (int, float)) and isinstance(out.get(k), (int, float)):
            out[k] = max(out[k], v)
        elif k not in out:
            out[k] = v
    return out


# ---------------------------------------------------------------- Claude Code
def unreadable(agent):
    return {'agent': agent, 'msgs': {}, 'results': {}, 'seqs': [], 'coststate': {}, 'prompts': [],
            'forked': set(), 'unreadable': 1}


def parse_claude(path):
    try:
        return _parse_claude(path)
    except OSError:  # a log file this user cannot read: skip it, count it
        return unreadable('claude_code')


def _parse_claude(path):
    msgs, results, coststate = {}, {}, {}
    prompts, forked = [], set()  # prompt times only, never prompt text
    seqs = collections.defaultdict(list)
    with open(path, 'r', errors='replace') as fh:
        for line in fh:
            if ('"usage"' not in line and 'tool_result' not in line and 'compact' not in line
                    and 'cost-state' not in line and '"user"' not in line and 'fork-context-ref' not in line):
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            t = r.get('type')
            sid = r.get('sessionId') or ''
            seq_key = r.get('agentId') or ('side' if r.get('isSidechain') else 'main')
            if t == 'fork-context-ref':
                forked.add(sid)
                continue
            if t == 'cost-state':
                if isinstance(r.get('totalCostUSD'), (int, float)):
                    coststate[sid] = max(coststate.get(sid, 0), r['totalCostUSD'])
                continue
            if (t == 'system' and r.get('subtype') == 'compact_boundary') or r.get('isCompactSummary'):
                seqs[seq_key].append(('boundary',))
                continue
            m = r.get('message') if isinstance(r.get('message'), dict) else None
            if not m:
                continue
            if t == 'assistant':
                mid = m.get('id')
                model = m.get('model') or ''
                if not mid or model == '<synthetic>':
                    continue
                mk = 'cc:' + mid + ':' + str(r.get('requestId') or '')
                u = m.get('usage') or {}
                rec = msgs.get(mk)
                if rec is None:
                    rec = msgs[mk] = {'ts': ts_of(r.get('timestamp', '')), 'model': model, 'usage': None,
                                      'fast': False, 'sid': sid, 'ntools': 0, 'seq': seq_key}
                rec['usage'] = merge_usage(rec['usage'], {k: v for k, v in u.items() if k != 'cache_creation'})
                cc = u.get('cache_creation')
                if isinstance(cc, dict):
                    rec['usage']['_5m'] = max(rec['usage'].get('_5m', 0), cc.get('ephemeral_5m_input_tokens', 0) or 0)
                    rec['usage']['_1h'] = max(rec['usage'].get('_1h', 0), cc.get('ephemeral_1h_input_tokens', 0) or 0)
                if u.get('speed') == 'fast':
                    rec['fast'] = True
                for b in m.get('content') or []:
                    if isinstance(b, dict) and b.get('type') == 'tool_use' and b.get('id'):
                        name, inp = b.get('name') or '?', b.get('input')
                        cat, chg = classify(name, inp)
                        rec['ntools'] += 1
                        seqs[seq_key].append(('call', 'cc:' + b['id'], cat, chg, key_in(name, inp), mk,
                                              rec['ts'], shape(name, cat, inp) if cat else action_kind(name)))
            elif t == 'user' and is_prompt(r, m):
                ts = ts_of(r.get('timestamp', ''))
                if ts:
                    prompts.append((sid, ts))
            elif t == 'user' and isinstance(m.get('content'), list):
                for b in m['content']:
                    if isinstance(b, dict) and b.get('type') == 'tool_result' and b.get('tool_use_id'):
                        txt = norm_out(result_text(b.get('content')))
                        results['cc:' + b['tool_use_id']] = (h(('E' if b.get('is_error') else 'O') + txt),
                                                             bool(b.get('is_error')), len(txt))
    return {'agent': 'claude_code', 'msgs': msgs, 'results': results, 'seqs': list(seqs.values()),
            'coststate': coststate, 'prompts': prompts, 'forked': forked}


NOT_A_TASK = ('<task-notification', '[SYSTEM NOTIFICATION', '<local-command-stdout', '<local-command-caveat',
              '<bash-input', '<bash-stdout', '<bash-stderr')


def is_prompt(r, m):
    """A new request typed or sent into a main thread (not a tool result, not a system notice)."""
    if r.get('isSidechain') or r.get('agentId') or r.get('isMeta') or r.get('isCompactSummary'):
        return False
    c = m.get('content')
    if isinstance(c, list):
        if any(isinstance(b, dict) and b.get('type') == 'tool_result' for b in c):
            return False
        c = ' '.join(str(b.get('text', '')) for b in c if isinstance(b, dict) and b.get('type') == 'text')
    if not isinstance(c, str):
        return False
    c = SYSREM.sub('', c).strip()  # harness reminders often sit in front of a real request
    return bool(c) and not c.startswith(NOT_A_TASK)


# ---------------------------------------------------------------------- Codex
def parse_codex(path):
    try:
        return _parse_codex(path)
    except OSError:
        return unreadable('codex')


def _parse_codex(path):
    msgs, results, seq, pending = {}, {}, [], []
    model = ''
    with open(path, 'r', errors='replace') as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except Exception:
                continue
            t = r.get('type')
            p = r.get('payload') if isinstance(r.get('payload'), dict) else {}
            pt = p.get('type')
            if t == 'turn_context' and p.get('model'):
                model = p['model']
            elif t == 'compacted' or pt == 'compaction':
                seq.append(('boundary',))
            elif pt in ('function_call', 'custom_tool_call') and p.get('call_id'):
                name = p.get('name') or '?'
                inp = p.get('input') if pt == 'custom_tool_call' else p.get('arguments')
                if pt == 'function_call' and isinstance(inp, str):
                    try:
                        inp = json.loads(inp)
                    except Exception:
                        pass
                cat, chg = classify(name, inp)
                ev = ['call', 'cx:' + p['call_id'], cat, chg, key_in(name, inp), None,
                      ts_of(r.get('timestamp', '')), shape(name, cat, inp) if cat else action_kind(name)]
                seq.append(ev)
                pending.append(ev)
            elif pt in ('function_call_output', 'custom_tool_call_output') and p.get('call_id'):
                txt = norm_out(result_text(p.get('output')))
                results['cx:' + p['call_id']] = (h('O' + txt), False, len(txt))
            elif t == 'token_usage_record' and isinstance(p.get('usage'), dict):
                mk = 'cx:' + str(p.get('response_id') or id(r))
                msgs[mk] = {'ts': ts_of(r.get('timestamp', '')), 'model': model or 'codex', 'usage': p['usage'],
                            'fast': False, 'sid': str(p.get('session_id') or ''), 'ntools': len(pending)}
                for ev in pending:
                    ev[5] = mk
                pending = []
    return {'agent': 'codex', 'msgs': msgs, 'results': results, 'seqs': [[tuple(e) for e in seq]],
            'coststate': {}, 'prompts': [], 'forked': set()}


# ---------------------------------------------------------------------- costs
def price_for(model):
    m = re.sub(r'\[.*\]$', '', model)
    best = None
    for k in PRICES:
        if m.startswith(k) and (best is None or len(k) > len(best)):
            best = k
    return best


def claude_cost(rec):
    k = price_for(rec['model'])
    if k is None:
        return None
    u = rec['usage'] or {}
    p = PRICES[k]
    inp, out = u.get('input_tokens', 0) or 0, u.get('output_tokens', 0) or 0
    cr, cc = u.get('cache_read_input_tokens', 0) or 0, u.get('cache_creation_input_tokens', 0) or 0
    c1h = u.get('_1h', 0)
    c5m = u.get('_5m', cc - c1h) if (u.get('_5m', 0) + c1h) else cc
    if k == 'claude-haiku-5-5' and inp + cr + cc > 100_000:
        p = HAIKU55_LONG
    cost = (inp * p[0] + out * p[1] + c5m * p[2] + c1h * p[3] + cr * p[4]) / 1e6
    if rec['fast']:
        cost *= FAST_MULT
    ws = (u.get('server_tool_use') or {}).get('web_search_requests', 0) if isinstance(u.get('server_tool_use'), dict) else 0
    return cost + (ws or 0) * WEB_SEARCH_USD


def tokens_of(agent, u):
    u = u or {}
    if agent == 'codex':  # input_tokens already includes cached input
        return {'input': (u.get('input_tokens', 0) or 0) - (u.get('cached_input_tokens', 0) or 0),
                'cache_read': u.get('cached_input_tokens', 0) or 0,
                'cache_write': u.get('cache_write_input_tokens', 0) or 0,
                'output': u.get('output_tokens', 0) or 0}
    return {'input': u.get('input_tokens', 0) or 0, 'cache_read': u.get('cache_read_input_tokens', 0) or 0,
            'cache_write': u.get('cache_creation_input_tokens', 0) or 0, 'output': u.get('output_tokens', 0) or 0}


def codex_cost(rec, price):
    if not price:
        return None
    t = tokens_of('codex', rec['usage'])
    return (t['input'] * price[0] + t['cache_read'] * price[1] + t['output'] * price[2]) / 1e6


# ----------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    now = dt.datetime.now(dt.timezone.utc)
    ap.add_argument('--since', default=(now - dt.timedelta(days=61)).isoformat(),
                    help='start of the window, ISO date or time; UTC unless you add an offset like +04:00')
    ap.add_argument('--until', default=now.isoformat(), help='end of the window, same format as --since')
    cdirs = ['~/.claude/projects']
    if os.environ.get('CLAUDE_CONFIG_DIR'):
        cdirs.append(os.path.join(os.environ['CLAUDE_CONFIG_DIR'], 'projects'))
    ap.add_argument('--claude-dirs', nargs='*', default=cdirs)
    ap.add_argument('--codex-dirs', nargs='*', default=['~/.codex/sessions'])
    ap.add_argument('--codex-price', default='', help='USD per million: input,cached_input,output')
    ap.add_argument('--sample', type=int, default=0, help='print N flagged repeats as redacted shapes')
    ap.add_argument('--workers', type=int, default=4)
    ap.add_argument('--image', action='store_true',
                    help='also save a receipt image of your own totals in the current folder (PNG with Pillow, else SVG)')
    a = ap.parse_args()

    def parse_t(s):
        d = dt.datetime.fromisoformat(s.replace('Z', '+00:00'))
        return (d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)).timestamp()
    since, until = parse_t(a.since), parse_t(a.until)
    cprice = tuple(float(x) for x in a.codex_price.split(',')) if a.codex_price else None

    jobs = []
    for d in a.claude_dirs:
        for f in glob.glob(os.path.join(os.path.expanduser(d), '**', '*.jsonl'), recursive=True):
            if os.path.getmtime(f) >= since:
                jobs.append((parse_claude, f))
    for d in a.codex_dirs:
        for f in glob.glob(os.path.join(os.path.expanduser(d), '**', '*.jsonl'), recursive=True):
            if os.path.getmtime(f) >= since:
                jobs.append((parse_codex, f))
    jobs.sort(key=lambda j: -os.path.getsize(j[1]))

    msgs, results, seqs, coststate = {}, {}, [], {}
    prompts, forked = collections.defaultdict(set), set()
    files_n = collections.Counter()
    files_skipped = collections.Counter()
    with cf.ProcessPoolExecutor(max_workers=a.workers) as ex:
        for out in ex.map(lambda_job, jobs, chunksize=1):
            files_n[out['agent']] += 1
            files_skipped[out['agent']] += out.get('unreadable', 0)
            for k, v in out['msgs'].items():
                if k in msgs:
                    msgs[k]['usage'] = merge_usage(msgs[k]['usage'], v['usage'])
                    msgs[k]['ntools'] = max(msgs[k]['ntools'], v['ntools'])
                else:
                    v['agent'] = out['agent']
                    msgs[k] = v
            results.update(out['results'])
            for s in out['seqs']:
                seqs.append((out['agent'], s))
            for k, v in out['coststate'].items():
                coststate[k] = max(coststate.get(k, 0), v)
            for sid, ts in out['prompts']:
                prompts[sid].add(ts)
            forked |= out['forked']

    def in_win(ts):
        return ts is not None and since <= ts < until

    # Per-message cost and tokens.
    for rec in msgs.values():
        rec['cost'] = claude_cost(rec) if rec['agent'] == 'claude_code' else codex_cost(rec, cprice)
        tk = tokens_of(rec['agent'], rec['usage'])
        rec['tokens'] = sum(tk.values())
        rec['tk'] = tk

    agents = {}
    for ag in ('claude_code', 'codex'):
        rs = [r for r in msgs.values() if r['agent'] == ag and in_win(r['ts'])]
        tk = collections.Counter()
        for r in rs:
            tk.update(r['tk'])
        costs = [r['cost'] for r in rs if r['cost'] is not None]
        unpriced = collections.Counter(r['model'] for r in rs if r['cost'] is None)
        agents[ag] = {'log_files': files_n[ag], 'log_files_unreadable': files_skipped[ag], 'api_turns': len(rs), 'tokens': sum(tk.values()),
                      'tokens_by_type': dict(tk), 'cost_usd': round(sum(costs), 2) if costs else None,
                      'turns_without_price': sum(unpriced.values()),
                      'models': dict(collections.Counter(re.sub(r'\[.*\]$', '', r['model']) for r in rs)),
                      'sessions': len({r['sid'] for r in rs})}
        bym = collections.defaultdict(lambda: [0, 0, 0.0])
        for r in rs:
            m = bym[re.sub(r'\[.*\]$', '', r['model'])]
            m[0] += 1
            m[1] += r['tokens']
            m[2] += r['cost'] or 0.0
        agents[ag]['by_model'] = {m: {'turns': v[0], 'tokens': int(v[1]),
                                      'cost_usd': round(v[2], 2) if ag == 'claude_code' or cprice else None}
                                  for m, v in sorted(bym.items(), key=lambda x: -x[1][1])}

    # Repeats.
    counted = set()
    strict, loose, waits = [], [], []
    runs, run_seen = [], set()  # back-to-back identical looks
    anyrep, anyrep_chat, aruns, arun_seen = [], [], [], set()  # any call type, same tool and input
    any_runs5 = any_runs20 = 0
    all_calls = collections.Counter()
    sess_runs5 = sess_runs20 = 0
    for ag, seq in seqs:
        window = collections.deque(maxlen=WINDOW)  # entries: [key, changed_since]
        run = None  # dict(first, len, cost, t0, t1, cat, agent)
        best = 0
        any_window = collections.deque(maxlen=WINDOW)
        any_seen, any_last_out = set(), {}
        arun = None
        abest = 0

        def flush_any():
            nonlocal arun
            if arun and arun['len'] >= 2 and arun['first'] not in arun_seen and in_win(arun['t0']):
                arun_seen.add(arun['first'])
                aruns.append(arun)
            arun = None

        def flush():
            nonlocal run
            if run and run['len'] >= 2 and run['first'] not in run_seen and in_win(run['t0']):
                run_seen.add(run['first'])
                runs.append(run)
            run = None

        for ev in seq:
            if ev[0] == 'boundary':
                window.clear()
                flush()
                flush_any()
                continue
            _, cid, cat, chg, kin, mk, ts, shp = ev
            res = results.get(cid)
            rec = msgs.get(mk)
            share_cost = (rec['cost'] / max(rec['ntools'], 1)) if rec and rec['cost'] is not None else 0.0
            share_tok = (rec['tokens'] / max(rec['ntools'], 1)) if rec else 0.0
            first_time = cid not in counted
            counted.add(cid)
            if first_time and in_win(ts):
                all_calls[(ag, cat or 'action')] += 1
            if cat is not None or chg:  # every call except bookkeeping (plans, to-dos, skills)
                acat = cat if cat is not None else (shp or 'other action')
                err = bool(res and res[1])
                same = res is not None and any_last_out.get(kin) == res[0]
                if first_time and in_win(ts):
                    item = {'agent': ag, 'cat': acat, 'cost': share_cost, 'tokens': share_tok, 'err': err, 'same': same}
                    if kin in any_window:
                        anyrep.append(item)
                    if kin in any_seen:
                        anyrep_chat.append(item)
                any_window.append(kin)
                any_seen.add(kin)
                any_last_out[kin] = res[0] if res else None
                if acat != 'waiting':
                    if arun and arun['key'] == kin:
                        arun['len'] += 1
                        arun['cost'] += share_cost
                        arun['errs'] += err
                        arun['t1'] = ts or arun['t1']
                    else:
                        flush_any()
                        arun = {'key': kin, 'first': cid, 'len': 1, 'cost': 0.0, 'errs': int(err), 't0': ts, 't1': ts,
                                'cat': acat, 'agent': ag}
                    abest = max(abest, arun['len'])
            if cat is None or res is None:
                if chg:  # an edit, write or other action: earlier looks are now stale
                    for e in window:
                        e[1] = True
                    flush()
                window.append([None, True])
                continue
            k = (kin, res[0])
            hit_strict = hit_loose = None
            for dist, e in enumerate(reversed(window), 1):
                if e[0] == k:
                    hit_loose = dist
                    if not e[1]:
                        hit_strict = dist
                    break
            if first_time and in_win(ts) and hit_loose:
                item = {'agent': ag, 'cat': cat, 'cost': share_cost, 'tokens': share_tok,
                        'dist': hit_strict or hit_loose, 'shape': shp, 'err': res[1], 'out_len': res[2], 'ts': ts}
                if cat == 'waiting':
                    if hit_strict:
                        waits.append(item)
                else:
                    if hit_strict:
                        strict.append(item)
                    loose.append(item)
            if cat != 'waiting':
                if run and run['key'] == k:
                    run['len'] += 1
                    run['cost'] += share_cost
                    run['t1'] = ts or run['t1']
                else:
                    flush()
                    run = {'key': k, 'first': cid, 'len': 1, 'cost': 0.0, 't0': ts, 't1': ts, 'cat': cat, 'agent': ag}
                best = max(best, run['len'])
            if chg:  # a shell command that may change things: looks before it are stale
                for e in window:
                    e[1] = True
            window.append([k, False])
        flush()
        flush_any()
        sess_runs5 += best >= 5
        sess_runs20 += best >= 20
        any_runs5 += abest >= 5
        any_runs20 += abest >= 20

    def summarize(items, ag=None):
        its = [i for i in items if ag is None or i['agent'] == ag]
        bycat = collections.defaultdict(lambda: [0, 0.0, 0.0])
        for i in its:
            bycat[i['cat']][0] += 1
            bycat[i['cat']][1] += i['tokens']
            bycat[i['cat']][2] += i['cost']
        return {'calls': len(its), 'tokens': int(sum(i['tokens'] for i in its)),
                'cost_usd': round(sum(i['cost'] for i in its), 2),
                'errors_repeated': sum(1 for i in its if i['err']),
                'by_category': {c: {'calls': v[0], 'tokens': int(v[1]), 'cost_usd': round(v[2], 2)}
                                for c, v in sorted(bycat.items(), key=lambda x: -x[1][2])}}

    out = {'window_utc': [dt.datetime.fromtimestamp(since, dt.timezone.utc).isoformat(),
                          dt.datetime.fromtimestamp(until, dt.timezone.utc).isoformat()],
           'rule': f'same tool, same input, same result within the previous {WINDOW} calls of the same session; '
                   'no compaction and no possibly-changing call in between; look-type calls only',
           'agents': agents, 'tool_calls': {f'{a}/{c}': n for (a, c), n in sorted(all_calls.items())}}
    for ag in ('claude_code', 'codex', None):
        name = ag or 'all'
        s = summarize(strict, ag)
        tot_tok = sum(agents[x]['tokens'] for x in agents if ag in (None, x))
        tot_cost = sum((agents[x]['cost_usd'] or 0) for x in agents if ag in (None, x))
        s['share_of_tokens'] = round(s['tokens'] / tot_tok, 4) if tot_tok else None
        s['share_of_cost'] = round(s['cost_usd'] / tot_cost, 4) if tot_cost else None
        out[f'repeats_{name}'] = s
    out['upper_bound_any_identical_in_window'] = summarize(loose)
    out['waiting_repeats_not_in_headline'] = summarize(waits)

    def summarize_any(items):
        s_ = summarize(items)
        s_['failed_calls'] = sum(1 for i in items if i['err'])
        s_['failed_cost_usd'] = round(sum(i['cost'] for i in items if i['err']), 2)
        s_['same_result_calls'] = sum(1 for i in items if i['same'])
        s_['different_result_calls'] = sum(1 for i in items if not i['same'])
        for ag in ('claude_code', 'codex'):
            its = [i for i in items if i['agent'] == ag]
            s_[ag] = {'calls': len(its), 'cost_usd': round(sum(i['cost'] for i in its), 2),
                      'tokens': int(sum(i['tokens'] for i in its))}
        tot_c = agents['claude_code']['cost_usd'] or 0
        s_['share_of_claude_cost'] = round(s_['claude_code']['cost_usd'] / tot_c, 4) if tot_c else None
        return s_
    out['any_type_repeats_within_20_calls'] = summarize_any(anyrep)
    out['any_type_repeats_anywhere_in_chat'] = summarize_any(anyrep_chat)
    out['any_type_repeats_rule'] = ('same tool and same input as a call earlier in the same thread (within 20 calls, '
                                    'or anywhere in the thread); any call type except bookkeeping; failed calls '
                                    'included; result not required to match')
    aruns.sort(key=lambda r: (-r['len'], -r['cost']))
    out['any_type_runs'] = {'back_to_back_runs_of_2_plus': len(aruns), 'threads_with_a_run_of_5_plus': any_runs5,
                            'threads_with_a_run_of_20_plus': any_runs20,
                            'longest': [{'calls': r['len'], 'agent': r['agent'], 'category': r['cat'],
                                         'failed_calls': r['errs'], 'cost_usd_of_repeats': round(r['cost'], 2),
                                         'minutes': round(((r['t1'] or 0) - (r['t0'] or 0)) / 60, 1)}
                                        for r in aruns[:8]]}
    runs.sort(key=lambda r: (-r['len'], -r['cost']))
    out['runs'] = {'back_to_back_runs_of_2_plus': len(runs),
                   'sessions_with_a_run_of_5_plus': sess_runs5, 'sessions_with_a_run_of_20_plus': sess_runs20,
                   'longest': [{'calls': r['len'], 'agent': r['agent'], 'category': r['cat'],
                                'cost_usd_of_repeats': round(r['cost'], 2),
                                'minutes': round(((r['t1'] or 0) - (r['t0'] or 0)) / 60, 1)} for r in runs[:5]]}
    per_day = collections.defaultdict(lambda: [0.0, 0.0])
    for i in strict:
        if i['ts']:
            per_day[dt.datetime.fromtimestamp(i['ts'], dt.timezone.utc).date().isoformat()][0] += i['cost']
    for r in msgs.values():
        if in_win(r['ts']) and r['cost'] is not None:
            per_day[dt.datetime.fromtimestamp(r['ts'], dt.timezone.utc).date().isoformat()][1] += r['cost']
    out['per_day_usd'] = {d: {'repeats': round(v[0], 2), 'all': round(v[1], 2)} for d, v in sorted(per_day.items())}
    # Where the Claude money went, by token type.
    by_type = collections.Counter()
    rebuy = [0, 0.0]
    for r in msgs.values():
        if r['agent'] != 'claude_code' or not in_win(r['ts']) or r['cost'] is None:
            continue
        k = price_for(r['model'])
        u = r['usage'] or {}
        p = PRICES[k]
        mult = FAST_MULT if r['fast'] else 1.0
        cc = u.get('cache_creation_input_tokens', 0) or 0
        c1h = u.get('_1h', 0)
        c5m = u.get('_5m', cc - c1h) if (u.get('_5m', 0) + c1h) else cc
        cr = u.get('cache_read_input_tokens', 0) or 0
        if k == 'claude-haiku-5-5' and (u.get('input_tokens', 0) or 0) + cr + cc > 100_000:
            p = HAIKU55_LONG  # same price choice as claude_cost, so the split adds up to the total
        by_type['input'] += (u.get('input_tokens', 0) or 0) * p[0] * mult / 1e6
        by_type['output'] += (u.get('output_tokens', 0) or 0) * p[1] * mult / 1e6
        by_type['cache_write'] += (c5m * p[2] + c1h * p[3]) * mult / 1e6
        by_type['cache_read'] += cr * p[4] * mult / 1e6
        stu = u.get('server_tool_use') if isinstance(u.get('server_tool_use'), dict) else {}
        by_type['web_search'] += (stu.get('web_search_requests', 0) or 0) * WEB_SEARCH_USD
        if cc >= 100_000 and cc >= cr:  # 100K+ tokens written to the cache, at least as many as were read
            rebuy[0] += 1
            rebuy[1] += r['cost']
    tot = sum(by_type.values()) or 1
    out['claude_cost_by_token_type'] = {k: {'usd': round(v, 2), 'share': round(v / tot, 4)} for k, v in by_type.items()}
    out['claude_cost_by_token_type_sum_usd'] = round(tot, 2)
    cct = agents['claude_code']
    out['claude_context_per_turn_avg_tokens'] = int(cct['tokens_by_type'].get('cache_read', 0) / max(cct['api_turns'], 1))
    # How long did each big rewrite wait after the turn before it in the same thread?
    thread_ts = collections.defaultdict(list)
    for r in msgs.values():
        if r['agent'] == 'claude_code' and r['ts']:
            thread_ts[(r['sid'], r.get('seq'))].append(r['ts'])
    for v in thread_ts.values():
        v.sort()
    import bisect as _b
    gaps = collections.defaultdict(lambda: [0, 0.0, 0.0, 0, 0])
    for r in msgs.values():
        if r['agent'] != 'claude_code' or not in_win(r['ts']) or r['cost'] is None:
            continue
        u = r['usage'] or {}
        cc, cr = u.get('cache_creation_input_tokens', 0) or 0, u.get('cache_read_input_tokens', 0) or 0
        if not (cc >= 100_000 and cc >= cr):
            continue
        v = thread_ts[(r['sid'], r.get('seq'))]
        i = _b.bisect_left(v, r['ts'])
        g = (r['ts'] - v[i - 1]) / 60 if i > 0 else None
        b = ('first turn of a thread' if g is None else 'under 5 min after the last turn' if g < 5
             else '5 to 60 min after' if g < 60 else 'over 60 min after')
        p = PRICES[price_for(r['model'])]
        c1h = u.get('_1h', 0)
        c5m = u.get('_5m', cc - c1h) if (u.get('_5m', 0) + c1h) else cc
        extra = (c5m * p[2] + c1h * p[3] - (c5m + c1h) * p[4]) / 1e6 * (FAST_MULT if r['fast'] else 1.0)
        gaps[b][0] += 1
        gaps[b][1] += r['cost']
        gaps[b][2] += extra
        gaps[b][3] += c5m
        gaps[b][4] += c1h
    out['turns_rewriting_a_big_context'] = {'turns': rebuy[0], 'cost_usd': round(rebuy[1], 2),
                                            'rule': '100K+ tokens written to cache, more than was read from it',
                                            'by_wait_before': {k: {'turns': v[0], 'cost_usd': round(v[1], 2),
                                                                   'extra_vs_cache_read_usd': round(v[2], 2),
                                                                   'tokens_written_5min_cache': int(v[3]),
                                                                   'tokens_written_1h_cache': int(v[4])}
                                                               for k, v in sorted(gaps.items())}}

    # Per task: every turn (main thread and helpers) belongs to the latest prompt in its session.
    import bisect
    ptimes = {sid: sorted(v) for sid, v in prompts.items()}
    task_cost = collections.Counter()
    task_span = {}
    for r in msgs.values():
        if r['agent'] != 'claude_code' or not in_win(r['ts']) or r['cost'] is None:
            continue
        pts = ptimes.get(r['sid'], [])
        i = bisect.bisect_right(pts, r['ts']) - 1
        key = (r['sid'], pts[i] if i >= 0 else 'before-first-prompt')
        task_cost[key] += r['cost']
        lo, hi, n = task_span.get(key, (r['ts'], r['ts'], 0))
        task_span[key] = (min(lo, r['ts']), max(hi, r['ts']), n + 1)
    costs = sorted(task_cost.values())
    if costs:
        def pct(q):
            return round(costs[min(len(costs) - 1, int(q * len(costs)))], 2)
        total = sum(costs)
        top = sorted(task_cost.items(), key=lambda x: -x[1])
        n1 = max(1, len(costs) // 100)
        n10 = max(1, len(costs) // 10)
        half, acc, n_half = total / 2, 0.0, 0
        for _, c in top:
            acc += c
            n_half += 1
            if acc >= half:
                break
        pre = [c for k, c in task_cost.items() if k[1] == 'before-first-prompt']
        out['tasks_before_first_prompt'] = {'count': len(pre), 'cost_usd': round(sum(pre), 2)}
        out['tasks'] = {'count': len(costs), 'median_usd': pct(0.5), 'p90_usd': pct(0.9), 'p99_usd': pct(0.99),
                        'max_usd': round(costs[-1], 2),
                        'tasks_over_10_usd': sum(c >= 10 for c in costs), 'tasks_over_100_usd': sum(c >= 100 for c in costs),
                        'tasks_over_500_usd': sum(c >= 500 for c in costs),
                        'tasks_making_half_the_spend': n_half,
                        'top_1pct_share': round(sum(c for _, c in top[:n1]) / total, 3),
                        'top_10pct_share': round(sum(c for _, c in top[:n10]) / total, 3),
                        'priciest': [{'usd': round(c, 2), 'api_turns': task_span[k][2],
                                      'hours': round((task_span[k][1] - task_span[k][0]) / 3600, 1)} for k, c in top[:5]],
                        'rule': 'a task is one prompt in a main thread and every turn after it (helpers included) until '
                                'the next prompt in that session'}

    # Check our prices against Claude Code's own running estimate, where the log has one.
    # Forked sessions start from their parent's total, so they are left out of the check.
    per_sid = collections.Counter()
    for r in msgs.values():
        if r['agent'] == 'claude_code' and r['cost'] is not None and r['sid'] in coststate and r['sid'] not in forked:
            per_sid[r['sid']] += r['cost']
    if per_sid:
        own = sum(coststate[s] for s in per_sid)
        exact = sum(1 for s_ in per_sid if abs(per_sid[s_] - coststate[s_]) <= 0.01 * max(coststate[s_], 0.01))
        out['price_check'] = {'sessions_not_forked': len(per_sid), 'claude_code_own_estimate_usd': round(own, 2),
                              'this_script_usd': round(sum(per_sid.values()), 2),
                              'ratio': round(sum(per_sid.values()) / own, 3) if own else None,
                              'sessions_within_1pct': exact}
    if a.sample:
        rnd = random.Random(7)
        top = sorted(strict, key=lambda i: -i['cost'])[:a.sample // 2]
        rest = [i for i in strict if i not in top]
        pick = top + rnd.sample(rest, min(len(rest), a.sample - len(top)))
        out['sample'] = [{'agent': i['agent'], 'category': i['cat'], 'shape': i['shape'], 'calls_ago': i['dist'],
                          'cost_usd': round(i['cost'], 3), 'tokens': int(i['tokens']), 'error': i['err'],
                          'result_chars': i['out_len']} for i in pick]
    json.dump(out, sys.stdout, indent=1)
    if a.image:
        save_receipt_image(out)
    print()


PROJECT_NAME = 'taskreceipt'

INK, MUTED, RULE, PAPER, BG = '#16161A', '#5E5E66', '#C9C6BD', '#FBFAF6', '#E9E6DE'


def receipt_layout(out):
    """The receipt as drawing steps, built from the printed totals only (no names, paths or prompts)."""
    c = out['agents']['claude_code']
    bt, t = out['claude_cost_by_token_type'], out['tasks']
    wb = out['turns_rewriting_a_big_context']['by_wait_before']
    g1, g2 = wb.get('5 to 60 min after', {}), wb.get('over 60 min after', {})
    gap = g1.get('extra_vs_cache_read_usd', 0) + g2.get('extra_vs_cache_read_usd', 0)
    tot = c['cost_usd'] or 0
    rep_, anyr, top = out['repeats_claude_code'], out['any_type_repeats_anywhere_in_chat'], t['priciest'][0]
    usd = lambda x: f"${x:,.0f}"
    pct = lambda x: '<1%' if x < 0.005 else f"{x:.0%}"
    d0, d1 = (dt.datetime.fromisoformat(x) for x in out['window_utc'])
    when = f"{d0.day} {d0:%b} to {d1.day} {d1:%b %Y}"
    ops, y = [], 150

    def text(x, s_, size=26, anchor='start', bold=False, color=INK):
        ops.append(('text', x, y, s_, size, anchor, bold, color))

    def rule():
        nonlocal y
        y += 26
        ops.append(('rule', 144, y, 1056))
        y += 46

    def row(label, value, p=''):
        nonlocal y
        ops.append(('row', y, label, value, p))
        y += 46

    text(600, 'R E C E I P T', 46, 'middle', True); y += 52
    text(600, f'My Claude Code logs · {when}', 25, 'middle', color=MUTED); y += 38
    text(600, f"{c['api_turns']:,} turns · {t['count']:,} tasks", 25, 'middle', color=MUTED)
    rule(); y += 50
    text(600, usd(tot), 100, 'middle', True); y += 44
    text(600, 'these tokens at API list price', 26, 'middle', color=MUTED)
    rule()
    text(144, 'W H E R E   I T   W E N T', 24, bold=True, color=MUTED); y += 48
    for label, k in (('Re-reading the chat from the cache', 'cache_read'), ('Writing the chat to the cache', 'cache_write'),
                     ("The agent's own output", 'output'), ('Fresh input', 'input')):
        row(label, usd(bt[k]['usd']), pct(bt[k]['share']))
    rule()
    text(144, 'W H A T   S T A N D S   O U T', 24, bold=True, color=MUTED); y += 48
    row('Rewrites 5+ min after the last turn', usd(gap) + ' extra', pct(gap / tot) if tot else '')
    y -= 10
    text(168, f"{g1.get('turns', 0):,} after 5 to 60 min · {g2.get('turns', 0):,} after 60+ min", 21, color=MUTED)
    y += 44
    row('Half of it came from', f"{t['tasks_making_half_the_spend']:,} of {t['count']:,} tasks")
    row('Priciest single task', f"{usd(top['usd'])} · {top['api_turns']:,} turns · ~{top['hours']:.0f} h")
    row('Repeated read-only checks, same result', usd(rep_['cost_usd']), f"{(rep_['share_of_cost'] or 0):.2%}")
    row('Any call repeated in the same chat', usd(anyr['claude_code']['cost_usd']), f"{(anyr['share_of_claude_cost'] or 0):.1%}")
    rule()
    text(600, f'made with {PROJECT_NAME} · github.com/AstrowareAI/{PROJECT_NAME}', 21, 'middle', color=MUTED)
    return ops, y + 70


def receipt_svg(out):
    ops, h = receipt_layout(out)
    cw = 26 * 0.602  # Menlo-like monospace width at 26px
    parts = []
    for op in ops:
        if op[0] == 'text':
            _, x, y, s_, size, anchor, bold, color = op
            parts.append(f'<text x="{x}" y="{y}" font-size="{size}" text-anchor="{anchor}" '
                         f'font-weight="{"bold" if bold else "normal"}" fill="{color}">{html.escape(s_)}</text>')
        elif op[0] == 'rule':
            _, x1, y, x2 = op
            parts.append(f'<line x1="{x1}" y1="{y}" x2="{x2}" y2="{y}" stroke="{RULE}" stroke-width="3" stroke-dasharray="6 6"/>')
        else:
            _, y, label, value, p = op
            parts.append(f'<text x="144" y="{y}" font-size="26" fill="{INK}">{html.escape(label)}</text>')
            parts.append(f'<text x="960" y="{y}" font-size="26" text-anchor="end" font-weight="bold" fill="{INK}">{html.escape(value)}</text>')
            if p:
                parts.append(f'<text x="1056" y="{y}" font-size="26" text-anchor="end" fill="{MUTED}">{html.escape(p)}</text>')
            x1, x2 = 144 + len(label) * cw + 12, 960 - len(value) * cw * 1.04 - 12
            if x2 > x1:
                parts.append(f'<line x1="{x1:.0f}" y1="{y - 7}" x2="{x2:.0f}" y2="{y - 7}" stroke="{RULE}" '
                             f'stroke-width="3" stroke-dasharray="2 5"/>')
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="{h + 80}" viewBox="0 0 1200 {h + 80}" '
            f'font-family="Menlo, Consolas, \'DejaVu Sans Mono\', monospace">'
            f'<rect width="100%" height="100%" fill="{BG}"/><rect x="80" y="60" width="1040" height="{h - 20}" fill="{PAPER}"/>'
            + ''.join(parts) + '</svg>')


MONO_FONTS = [  # (regular, bold, regular index, bold index)
    ('/System/Library/Fonts/Menlo.ttc', '/System/Library/Fonts/Menlo.ttc', 0, 1),
    ('/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf', '/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf', 0, 0),
    ('/usr/share/fonts/TTF/DejaVuSansMono.ttf', '/usr/share/fonts/TTF/DejaVuSansMono-Bold.ttf', 0, 0),
    ('C:\\Windows\\Fonts\\consola.ttf', 'C:\\Windows\\Fonts\\consolab.ttf', 0, 0),
]


def receipt_png(out, path_x):
    """Optional: needs Pillow and a monospace font. Returns False if either is missing (caller falls back to SVG)."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return False
    font_paths = next((f for f in MONO_FONTS if os.path.exists(f[0]) and os.path.exists(f[1])), None)
    if not font_paths:
        return False
    cache = {}

    def font(size, bold):
        k = (size, bold)
        if k not in cache:
            cache[k] = ImageFont.truetype(font_paths[1] if bold else font_paths[0], size,
                                          index=font_paths[3] if bold else font_paths[2])
        return cache[k]

    ops, h = receipt_layout(out)
    img = Image.new('RGB', (1200, h + 80), BG)
    d = ImageDraw.Draw(img)
    d.rectangle([80, 60, 1120, 60 + h - 20], fill=PAPER)

    def put(x, y, s_, size, anchor='start', bold=False, color=INK):
        f = font(size, bold)
        w = d.textlength(s_, font=f)
        x0 = x - w if anchor == 'end' else x - w / 2 if anchor == 'middle' else x
        d.text((x0, y), s_, font=f, fill=color, anchor='ls')  # 'ls' = left, baseline, like SVG
        return w

    def dots(x1, x2, y, gap, length):
        x = x1
        while x < x2:
            d.line([(x, y), (min(x + length, x2), y)], fill=RULE, width=3)
            x += gap

    for op in ops:
        if op[0] == 'text':
            _, x, y, s_, size, anchor, bold, color = op
            put(x, y, s_, size, anchor, bold, color)
        elif op[0] == 'rule':
            _, x1, y, x2 = op
            dots(x1, x2, y, 12, 6)
        else:
            _, y, label, value, p = op
            wl = put(144, y, label, 26)
            wv = put(960, y, value, 26, 'end', True)
            if p:
                put(1056, y, p, 26, 'end', color=MUTED)
            if 960 - wv - 12 > 144 + wl + 12:
                dots(144 + wl + 12, 960 - wv - 12, y - 7, 7, 2)
    with open(path_x, 'xb') as fh:  # 'x' fails if the file exists
        img.save(fh, format='PNG')
    return True


def save_receipt_image(out):
    """Writes one new image in the current folder: PNG if Pillow is installed, SVG otherwise.
    Never overwrites; never writes anywhere else; prints only the file name."""
    if not out['agents']['claude_code']['api_turns'] or 'tasks' not in out:
        print('No priced Claude Code turns in the window, so no image.', file=sys.stderr)
        return
    base = f"{PROJECT_NAME}-{dt.date.today().isoformat()}"
    for n in range(1, 100):
        stem = base + ('' if n == 1 else f'-{n}')
        if os.path.exists(stem + '.png') or os.path.exists(stem + '.svg'):
            continue
        try:
            if receipt_png(out, stem + '.png'):
                print(f'Saved your receipt in this folder: {stem}.png', file=sys.stderr)
                return
            with open(stem + '.svg', 'x', encoding='utf-8') as fh:  # 'x' fails if the file exists
                fh.write(receipt_svg(out))
            print(f'Saved your receipt in this folder: {stem}.svg (install Pillow for a PNG)', file=sys.stderr)
            return
        except FileExistsError:
            continue


def lambda_job(job):
    fn, path = job
    return fn(path)


if __name__ == '__main__':
    main()
