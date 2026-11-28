#!/usr/bin/env python3
"""Bounded, resumable single-image storefront review. No agent history or tools."""
import argparse, base64, csv, datetime as dt, hashlib, html, io, json, mimetypes
import os, re, sqlite3, tarfile
from pathlib import Path
from urllib.parse import quote, urlparse
import requests

DEFAULT_REPO = 'YuwenBu/persist-old-image-materials-perspective-v2'
PROMPT = Path(__file__).with_name('prompt.txt')
# The prompt is deliberately a file, never a template or an augmented instruction.
PROMPT_SHA256 = 'c4285fac0c5ec0cdddbb83cc420eba8e35eb18421f476380d4ca3dfaa2cd9ec9'

def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()

def digest(data):
    return hashlib.sha256(data).hexdigest()

def load_prompt():
    raw = PROMPT.read_bytes()
    if digest(raw) != PROMPT_SHA256:
        raise ValueError('prompt.txt differs from the accepted prompt; review before changing the pinned hash')
    return raw.decode('utf-8')

def write_json(path, value):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)

def hf_url(repo, revision, path):
    return f'https://huggingface.co/datasets/{repo}/resolve/{quote(revision, safe="")}/{quote(path, safe="/")}'

def safe_get(session, url, **kwargs):
    r = session.get(url, timeout=(15, 120), **kwargs)
    if not r.ok:
        code = r.status_code; r.close()
        raise RuntimeError(f'Dataset HTTP {code}')
    return r

def frame_rows(record, repo, revision, archive_path, offsets):
    event = record['event']; key = record['event_key']
    for track in record['old_trajectories']:
        frames = track['frames']
        if len(frames) != 11 or any(f.get('camera_type') != 'perspective' or f.get('is_pano') is not False for f in frames):
            raise ValueError('Dataset window violates perspective-only policy')
        for f in frames:
            if f['offset'] not in offsets:
                continue
            lon, lat = f['geometry']
            uid = digest((repo + '\0' + revision + '\0' + key + '\0' + f['image_id']).encode())
            yield dict(uid=uid, event_key=key, target_name=event['old_name'], image_id=f['image_id'],
                       sequence_id=track['center']['sequence_id'], offset=f['offset'],
                       image_lat=lat, image_lon=lon, poi_lat=event['poi_lat'], poi_lon=event['poi_lon'],
                       captured_at=f['captured_at'], change_time=event['change_time'],
                       camera_type=f['camera_type'], is_pano=f['is_pano'],
                       dataset_repo=repo, dataset_revision=revision, archive_path=archive_path,
                       archive_url=hf_url(repo, revision, archive_path), archive_member=f['path'],
                       image_url='https://www.mapillary.com/app/?pKey=' + f['image_id'] + '&focus=photo',
                       local_path='images/' + f['image_id'] + '.jpg')

def prepare(args):
    """Read pinned HF batch manifests, stream only required members to local files."""
    out = Path(args.output); out.mkdir(parents=True, exist_ok=True)
    if (out / 'input.jsonl').exists():
        raise ValueError('input.jsonl exists. Reuse it with review/export, or choose a new output directory.')
    if args.max_cases < 1:
        raise ValueError('--max-cases must be positive')
    session = requests.Session()
    token = os.environ.get('HF_TOKEN')
    # Authorization is used only for huggingface.co requests, not redirected CDN hosts.
    if token:
        session.headers['Authorization'] = 'Bearer ' + token
    api = safe_get(session, f'https://huggingface.co/api/datasets/{args.repo}/revision/{quote(args.revision, safe="")}').json()
    revision = api['sha']
    catalog = safe_get(session, hf_url(args.repo, revision, 'batches.jsonl')).text
    offsets = set(range(-5, 6)) if args.frames == 'all' else {0}
    rows = []; seen = set(); selected_archives = {}
    for line in catalog.splitlines():
        batch = json.loads(line)
        if batch['kind'] != 'full' and not args.include_partial:
            continue
        archive = batch['path']
        manifest = safe_get(session, hf_url(args.repo, revision, archive[:-4] + '.jsonl')).text
        for line in manifest.splitlines():
            rec = json.loads(line)
            if rec['event_key'] in seen:
                continue
            seen.add(rec['event_key'])
            batch_rows = list(frame_rows(rec, args.repo, revision, archive, offsets))
            rows.extend(batch_rows); selected_archives.setdefault(archive, []).extend(batch_rows)
            if len(seen) >= args.max_cases:
                break
        if len(seen) >= args.max_cases:
            break
    # Save the task list before downloads, so interrupted downloads are recoverable.
    with (out / 'input.jsonl').open('w', encoding='utf-8') as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + '\n')
    write_json(out / 'source.json', dict(repo=args.repo, revision=revision, cases=len(seen), images=len(rows),
                                       frames=args.frames, created_at=now()))
    download_input(out, session)
    print(json.dumps(dict(cases=len(seen), images=len(rows), revision=revision)))

def read_input(out):
    rows = [json.loads(s) for s in (Path(out) / 'input.jsonl').read_text(encoding='utf-8').splitlines() if s.strip()]
    ids = [r['uid'] for r in rows]
    if len(ids) != len(set(ids)):
        raise ValueError('Duplicate task UIDs')
    for row in rows:
        if not isinstance(row.get('target_name'), str) or not row['target_name'].strip():
            raise ValueError('Missing target POI name')
    return rows

def local_image(out, row):
    path = (Path(out) / row['local_path']).resolve()
    if not path.is_relative_to(Path(out).resolve()):
        raise ValueError('Image path escapes output directory')
    return path

def download_input(out, session=None):
    from PIL import Image
    out = Path(out); session = session or requests.Session()
    groups = {}
    for row in read_input(out):
        dest = local_image(out, row)
        if dest.exists():
            with Image.open(dest) as im:
                im.verify()
            continue
        groups.setdefault(row['archive_url'], {})[row['archive_member']] = dest
    for url, wanted in groups.items():
        if urlparse(url).hostname != 'huggingface.co':
            raise ValueError('Archive URL must point to huggingface.co')
        with safe_get(session, url, stream=True) as r:
            r.raw.decode_content = True
            with tarfile.open(fileobj=r.raw, mode='r|') as archive:
                for member in archive:
                    if member.name not in wanted:
                        continue
                    if not member.isfile():
                        raise ValueError('Expected a regular image member')
                    if member.size > 32 * 1024 * 1024:
                        raise ValueError('Image exceeds 32 MiB')
                    data = archive.extractfile(member).read()
                    with Image.open(io.BytesIO(data)) as im:
                        im.verify()
                    dest = wanted.pop(member.name); dest.parent.mkdir(parents=True, exist_ok=True)
                    temp = dest.with_suffix('.tmp'); temp.write_bytes(data); temp.replace(dest)
                    if not wanted:
                        break
        if wanted:
            raise ValueError('Archive missing selected image members')

def build_request(prompt, name, image, model, max_tokens=512):
    """Exactly one unchanged system prompt, one user turn, one name, one image."""
    b64 = base64.b64encode(image).decode('ascii')
    return {'model': model, 'max_tokens': max_tokens, 'messages': [
        {'role': 'system', 'content': prompt},
        {'role': 'user', 'content': [
            {'type': 'text', 'text': name},
            {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + b64, 'detail': 'high'}}
        ]}
    ]}

def parse_result(raw):
    if raw == '[不支持]':
        return False, ''
    m = re.fullmatch(r'\[支持\]\[([^\[\]\r\n]+)\]', raw)
    if m and m.group(1).strip() and m.group(1).replace('*', '').strip():
        return True, m.group(1)
    raise ValueError('invalid_output_format')

def ledger(out):
    c = sqlite3.connect(str(Path(out) / 'review.sqlite'), timeout=30)
    c.row_factory = sqlite3.Row
    c.execute('''CREATE TABLE IF NOT EXISTS attempts (
        run_hash TEXT, uid TEXT, status TEXT, started_at TEXT, finished_at TEXT,
        positive INTEGER, ocr_text TEXT, raw_output TEXT, error TEXT, response_id TEXT,
        usage TEXT, image_sha256 TEXT, request_json TEXT, finish_reason TEXT,
        PRIMARY KEY(run_hash,uid))''')
    if 'finish_reason' not in {r[1] for r in c.execute('PRAGMA table_info(attempts)')}:
        c.execute('ALTER TABLE attempts ADD COLUMN finish_reason TEXT')
    c.commit()
    return c

def api_key(config):
    value = os.environ.get(config.get('api_key_env', 'OPENAI_API_KEY'), '').strip()
    if value:
        return value
    if config.get('api_key_file'):
        text = Path(config['api_key_file']).expanduser().read_text().strip()
        # Handles a plain key file or the supplied 'Key: ...' attachment.
        match = re.search(r'(?m)^\s*Key\s*[:=]\s*(\S+)\s*$', text)
        return match.group(1) if match else text
    raise ValueError('Set API key environment variable or api_key_file; do not commit keys')

def review(args):
    out = Path(args.output); rows = read_input(out); config = json.loads(Path(args.config).read_text())
    prompt = load_prompt(); base = config['base_url'].rstrip('/'); model = config['model']
    if urlparse(base).scheme != 'https' and urlparse(base).hostname not in {'localhost','127.0.0.1'}:
        raise ValueError('API endpoint must use HTTPS')
    max_calls = config.get('max_calls', 3)
    if type(max_calls) is not int or max_calls < 0:
        raise ValueError('max_calls must be a nonnegative integer')
    signature = dict(base_url=base, model=model, prompt_sha256=digest(prompt.encode()),
                     max_tokens=config.get('max_tokens', 512), request_format_version=1)
    run_hash = digest(json.dumps(signature, sort_keys=True).encode())
    write_json(out / 'run.json', dict(signature, run_hash=run_hash, max_calls=max_calls))
    key = api_key(config); c = ledger(out)
    for row in rows:
        if c.execute('SELECT 1 FROM attempts WHERE run_hash=? AND uid=?', (run_hash,row['uid'])).fetchone():
            continue
        data = local_image(out,row).read_bytes()
        payload = build_request(prompt,row['target_name'],data,model,signature['max_tokens'])
        # Reserve BEFORE the HTTP request. A crash consumes the reservation, never auto-repeats it.
        c.execute('BEGIN IMMEDIATE')
        # Lifetime cap for this output directory, across provider/model/prompt switches.
        used = c.execute('SELECT count(*) FROM attempts').fetchone()[0]
        if used >= max_calls:
            c.rollback(); break
        if c.execute('SELECT 1 FROM attempts WHERE run_hash=? AND uid=?',(run_hash,row['uid'])).fetchone():
            c.rollback(); continue
        request_record = {'model':model,'max_tokens':signature['max_tokens'], 'messages':[
            payload['messages'][0], {'role':'user','content':[
                payload['messages'][1]['content'][0], {'type':'image_url','image_url':{
                    'url':'sha256:'+digest(data), 'detail':'high'}}]}]}
        c.execute('INSERT INTO attempts(run_hash,uid,status,started_at,image_sha256,request_json) VALUES(?,?,?,?,?,?)',
                  (run_hash,row['uid'],'attempted',now(),digest(data),json.dumps(request_record,ensure_ascii=False)))
        c.commit()
        result = dict(status='error', positive=None, ocr_text='', raw_output='', error='', response_id='', usage={}, finish_reason='')
        try:
            # requests has no automatic HTTP retries. Exactly one paid POST per reserved row.
            response = requests.post(base + '/chat/completions', headers={'Authorization':'Bearer '+key},
                                     json=payload, timeout=(15,config.get('timeout_seconds',120)))
            if not response.ok:
                raise RuntimeError('HTTP '+str(response.status_code))
            body = response.json(); result['response_id'] = body.get('id',''); result['usage'] = body.get('usage',{})
            raw = body['choices'][0]['message']['content']; result['raw_output'] = raw
            result['finish_reason'] = body['choices'][0].get('finish_reason','')
            if result['finish_reason'] != 'stop':
                raise ValueError('incomplete_response')
            positive, text = parse_result(raw)
            result.update(status='ok', positive=int(positive), ocr_text=text)
        except (requests.RequestException, KeyError, TypeError, ValueError, RuntimeError) as exc:
            # Never store the request URL, API key, error response body or potentially secret exception string.
            result['error'] = str(exc) if isinstance(exc,(ValueError,RuntimeError)) else type(exc).__name__
        c.execute('UPDATE attempts SET status=?,finished_at=?,positive=?,ocr_text=?,raw_output=?,error=?,response_id=?,usage=?,finish_reason=? WHERE run_hash=? AND uid=?',
                  (result['status'],now(),result['positive'],result['ocr_text'],result['raw_output'],result['error'],
                   result['response_id'],json.dumps(result['usage']),result['finish_reason'],run_hash,row['uid']))
        c.commit(); export(out)
        print(json.dumps(dict(image_id=row['image_id'],status=result['status'],positive=result['positive'],
                              ocr_text=result['ocr_text'],error=result['error']),ensure_ascii=False),flush=True)
        if result['error'] in {'HTTP 401','HTTP 402','HTTP 403','HTTP 429'}:
            break  # Credential, billing or quota errors never drain the remaining budget.
    export(out)

def export(out):
    out = Path(out); rows = read_input(out); c = ledger(out)
    attempts = [dict(r) for r in c.execute('SELECT * FROM attempts ORDER BY started_at,uid')]; c.close()
    by_uid = {}
    for a in attempts:
        by_uid[a['uid']] = a
    enriched = []
    for row in rows:
        a = by_uid.get(row['uid'],{})
        enriched.append(dict(row, status=a.get('status','pending'), positive=a.get('positive'),
                             ocr_text=a.get('ocr_text',''), raw_output=a.get('raw_output',''),
                             error=a.get('error',''),finish_reason=a.get('finish_reason',''),run_hash=a.get('run_hash',''),
                             human_label='',human_ocr='',human_notes=''))
    with (out/'results.jsonl').open('w',encoding='utf-8') as f:
        for row in enriched:
            f.write(json.dumps(row,ensure_ascii=False)+'\n')
    with (out/'attempts.jsonl').open('w',encoding='utf-8') as f:
        for a in attempts:
            f.write(json.dumps(a,ensure_ascii=False)+'\n')
    if enriched:
        with (out/'results.csv').open('w',encoding='utf-8-sig',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=list(enriched[0]));writer.writeheader()
            for row in enriched:
                # Prevent spreadsheet formula execution in externally supplied POI/sign names.
                writer.writerow({k: ("'"+v if isinstance(v,str) and v.startswith(('=','+','-','@')) else v) for k,v in row.items()})
    cards = []
    for r in enriched:
        src = quote(r['local_path'],safe='/')
        cards.append('<tr><td>'+html.escape(r['image_id'])+'<br>'+html.escape(r['target_name'])+
                     '</td><td><a href="'+src+'"><img loading="lazy" width="360" src="'+src+'"></a></td><td>'+
                     html.escape(str(r['positive']))+' / '+html.escape(r['status'])+'</td><td>'+html.escape(r['ocr_text'])+
                     '</td><td>'+html.escape(str(r['image_lat']))+', '+html.escape(str(r['image_lon']))+'</td></tr>')
    (out/'review.html').write_text('<meta charset="utf-8"><title>Storefront review</title><p>Annotation: edit a COPY of results.csv; exports regenerate machine outputs.</p><table border="1"><tr><th>Image / POI</th><th>Image</th><th>Positive / status</th><th>OCR</th><th>Camera GPS</th></tr>'+''.join(cards)+'</table>',encoding='utf-8')
    totals = dict(images=len(rows), attempted=len(attempts), positive=sum(a['positive']==1 for a in by_uid.values()),
                  negative=sum(a['positive']==0 for a in by_uid.values()),errors=sum(a['status']!='ok' for a in by_uid.values()),
                  pending=len(rows)-len(by_uid))
    totals['total_tokens'] = sum(json.loads(a['usage'] or '{}').get('total_tokens',0) for a in attempts)
    write_json(out/'summary.json',totals)

def main():
    p=argparse.ArgumentParser(description=__doc__); sub=p.add_subparsers(dest='command',required=True)
    s=sub.add_parser('prepare');s.add_argument('--repo',default=DEFAULT_REPO);s.add_argument('--revision',default='main')
    s.add_argument('--max-cases',type=int,default=1);s.add_argument('--frames',choices=['center','all'],default='all')
    s.add_argument('--include-partial',action='store_true');s.add_argument('--output',required=True)
    s=sub.add_parser('download');s.add_argument('--output',required=True)
    s=sub.add_parser('review');s.add_argument('--config',default='config.json');s.add_argument('--output',required=True)
    s=sub.add_parser('export');s.add_argument('--output',required=True)
    args=p.parse_args()
    if args.command=='prepare':prepare(args)
    elif args.command=='download':download_input(args.output)
    elif args.command=='review':review(args)
    else:export(args.output)

if __name__=='__main__':
    main()
