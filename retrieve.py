#!/usr/bin/env python3
"""Recover exact API-positive old frames, then collect one post-change window per event."""
import argparse, collections, datetime as dt, hashlib, html, io, json, math, os, shutil, sqlite3
from pathlib import Path
from urllib.parse import urlparse
import requests
from PIL import Image
import review

UTC=dt.timezone.utc
FIELDS='id,sequence,captured_at,computed_geometry,geometry,thumb_2048_url,camera_type,is_pano'

def timestamp(value):
    t=dt.datetime.fromisoformat(value.replace('Z','+00:00'))
    if t.tzinfo is None:raise ValueError('Timestamp lacks timezone')
    return t

def captured(item):
    return dt.datetime.fromtimestamp(int(item['captured_at'])/1000,UTC)

def position(item):
    return (item.get('computed_geometry') or item.get('geometry') or {}).get('coordinates')

def sequence_id(item):
    seq=item.get('sequence');return str(seq.get('id') if isinstance(seq,dict) else seq)

def distance(a,b):
    lon1,lat1,lon2,lat2=map(math.radians,[a[0],a[1],b[0],b[1]])
    q=math.sin((lat2-lat1)/2)**2+math.cos(lat1)*math.cos(lat2)*math.sin((lon2-lon1)/2)**2
    return 6371000*2*math.asin(min(1,math.sqrt(q)))

def allowed(item):
    return item.get('camera_type')=='perspective' and item.get('is_pano') is False

def read_attempts(source):
    p=Path(source)/'review.sqlite'
    if not p.exists():raise ValueError('Missing review.sqlite; do not infer positives from editable CSV')
    with sqlite3.connect('file:'+str(p.resolve())+'?mode=ro',uri=True) as c:
        c.row_factory=sqlite3.Row
        return [dict(r) for r in c.execute('SELECT * FROM attempts ORDER BY started_at,uid')]

def verify_request(row,attempt):
    """Bind the target, exact image bytes and prompt to the successful stored request."""
    if attempt['uid']!=row['uid']:raise ValueError('UID mismatch')
    canonical=review.digest(('\0'.join([row['dataset_repo'],row['dataset_revision'],row['event_key'],row['image_id']])).encode())
    if canonical!=row['uid']:raise ValueError('Source revision, event or image ID was modified')
    if not row['image_id'].isdigit():raise ValueError('Invalid Mapillary image ID')
    req=json.loads(attempt['request_json']);messages=req['messages']
    if len(messages)!=2 or messages[0]!={'role':'system','content':review.load_prompt()}:
        raise ValueError('Prompt or conversation differs from accepted protocol')
    user=messages[1]
    expected=[{'type':'text','text':row['target_name']},
              {'type':'image_url','image_url':{'url':'sha256:'+attempt['image_sha256'],'detail':'high'}}]
    if user!={'role':'user','content':expected}:raise ValueError('Image hash or POI name differs from stored API request')
    if timestamp(row['captured_at'])>=timestamp(row['change_time']):raise ValueError('Old image not before event')

def recover_rows(source,out,pairs,force_remote=False):
    """Verify exact sent bytes; recover from pinned HF tar when local cache is absent."""
    source=Path(source);out=Path(out);out.mkdir(parents=True,exist_ok=True)
    remote=[]
    for row,attempt in pairs:
        verify_request(row,attempt)
        dest=out/'old_images'/(row['image_id']+'_'+attempt['image_sha256'][:12]+'.jpg')
        if dest.exists():
            if review.digest(dest.read_bytes())!=attempt['image_sha256']:raise ValueError('Recovered image hash mismatch')
            if force_remote:
                copy=dict(row,local_path=str(dest.relative_to(out)));remote.append(copy)
        elif not force_remote and review.local_image(source,row).exists():
            data=review.local_image(source,row).read_bytes()
            if review.digest(data)!=attempt['image_sha256']:raise ValueError('Original API input was modified')
            dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(data)
        else:
            copy=dict(row,local_path=str(dest.relative_to(out)));remote.append(copy)
    if remote:
        staging=out/'download_recovery';staging.mkdir(exist_ok=True)
        copies=[]
        for row in remote:
            c=dict(row);c['local_path']='images/'+row['image_id']+'.jpg';copies.append(c)
        (staging/'input.jsonl').write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in copies))
        if force_remote:
            for row in copies:
                (staging/row['local_path']).unlink(missing_ok=True)
        review.download_input(staging)
        for row,attempt in pairs:
            dest=out/'old_images'/(row['image_id']+'_'+attempt['image_sha256'][:12]+'.jpg')
            if dest.exists() and not force_remote:continue
            data=(staging/'images'/(row['image_id']+'.jpg')).read_bytes()
            if review.digest(data)!=attempt['image_sha256']:raise ValueError('HF bytes differ from the actual API input')
            dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(data)
    return [dict(uid=r['uid'],image_id=r['image_id'],sha256=a['image_sha256'],matched=True,
                 old_image_path='old_images/'+r['image_id']+'_'+a['image_sha256'][:12]+'.jpg') for r,a in pairs]

def positive_anchors(source,out,max_events=1,run_hash=None):
    rows={r['uid']:r for r in review.read_input(source)}
    latest={}
    for a in read_attempts(source):
        if run_hash is None or a['run_hash']==run_hash:latest[a['uid']]=a
    positives=[]
    for uid,a in latest.items():
        if a['status']!='ok' or a['positive']!=1:continue
        if uid not in rows:raise ValueError('Positive is missing from input.jsonl')
        supported,text=review.parse_result(a['raw_output'])
        if not supported or text!=a['ocr_text']:raise ValueError('Positive ledger response mismatch')
        positives.append((rows[uid],a))
    # One new window per event; preserve every positive anchor and explicitly mark selected primary.
    groups=collections.defaultdict(list)
    for pair in positives:groups[pair[0]['event_key']].append(pair)
    selected=[]
    for key in sorted(groups)[:max_events]:
        pairs=sorted(groups[key],key=lambda p:(abs(p[0]['offset']),p[0]['uid']))
        selected.append((key,pairs))
    all_pairs=[p for _,pairs in selected for p in pairs]
    checks=recover_rows(source,out,all_pairs) if all_pairs else []
    paths={r['uid']:r['old_image_path'] for r in checks};anchors=[]
    for key,pairs in selected:
        r,a=pairs[0]
        old=dict(image_id=r['image_id'],sequence_id=r['sequence_id'],offset=r['offset'],
                 geometry=[r['image_lon'],r['image_lat']],captured_at=r['captured_at'],
                 image_path=paths[r['uid']],sha256=a['image_sha256'])
        anchors.append(dict(event_key=key,review_uid=r['uid'],review_run_hash=a['run_hash'],
                            event=dict(event_id=key,old_name=r['target_name'],change_time=r['change_time'],
                                       poi_lat=r['poi_lat'],poi_lon=r['poi_lon']),old_image=old,
                            positive_evidence=dict(raw_output=a['raw_output'],ocr_text=a['ocr_text']),
                            source=dict(dataset_repo=r['dataset_repo'],dataset_revision=r['dataset_revision'],
                                        archive_path=r['archive_path'],archive_member=r['archive_member']),
                            all_positive_anchors=[dict(uid=x['uid'],image_id=x['image_id'],sequence_id=x['sequence_id'],
                                offset=x['offset'],geometry=[x['image_lon'],x['image_lat']],image_path=paths[x['uid']],
                                sha256=y['image_sha256'],ocr_text=y['ocr_text']) for x,y in pairs]))
    Path(out).mkdir(parents=True,exist_ok=True)
    (Path(out)/'old_anchors.jsonl').write_text(''.join(json.dumps(a,ensure_ascii=False)+'\n' for a in anchors))
    review.write_json(Path(out)/'old_image_identity_checks.json',checks)
    return anchors

class Mapillary:
    def __init__(self,token,cache):
        if not token:raise ValueError('Set MAPILLARY_TOKEN or --mapillary-token-file for new-image search')
        self.token=token;self.http=requests.Session();self.cache=Path(cache);self.cache.mkdir(parents=True,exist_ok=True)
    def graph(self,path,params=None):
        url=path if path.startswith('https://') else 'https://graph.mapillary.com/'+path.lstrip('/')
        if urlparse(url).hostname!='graph.mapillary.com':raise ValueError('Invalid Graph paging host')
        r=self.http.get(url,params=params,
                        headers={'Authorization':'OAuth '+self.token},timeout=(15,90))
        if not r.ok:raise RuntimeError('Mapillary HTTP '+str(r.status_code))
        return r.json()
    def sequence(self,seq):
        # Sequence membership endpoint preserves the source ordering used by the existing collector.
        path=self.cache/('sequence_'+review.digest(seq.encode())+'.json')
        if path.exists():return json.loads(path.read_text())
        data=self.graph('image_ids',{'sequence_id':seq});keys=[str(x['id']) for x in data['data']]
        pages=set()
        while data.get('paging',{}).get('next'):
            url=data['paging']['next']
            if url in pages:raise ValueError('Sequence pagination loop')
            pages.add(url);data=self.graph(url);keys.extend(str(x['id']) for x in data['data'])
        keys=list(dict.fromkeys(keys))
        review.write_json(path,keys);return keys
    def metadata(self,keys):
        result={}
        for n in range(0,len(keys),100):result.update(self.graph('',{'ids':','.join(keys[n:n+100]),'fields':FIELDS}))
        return result
    def candidates(self,anchor,radius):
        import mapbox_vector_tile
        lon,lat=anchor['old_image']['geometry'];scale=2**14
        def tile(a,b):return int((b+180)/360*scale),int((1-math.asinh(math.tan(math.radians(a)))/math.pi)/2*scale)
        dy=radius/111320;dx=dy/max(.1,math.cos(math.radians(lat)))
        xa,ya=tile(lat+dy,lon-dx);xb,yb=tile(lat-dy,lon+dx);ids=set()
        for x in range(xa,xb+1):
            for y in range(ya,yb+1):
                path=self.cache/f'tile_14_{x}_{y}.mvt'
                if not path.exists():
                    r=self.http.get(f'https://tiles.mapillary.com/maps/vtp/mly1_computed_public/2/14/{x}/{y}',
                                    params={'access_token':self.token},timeout=(15,90))
                    if not r.ok:raise RuntimeError('Mapillary tile HTTP '+str(r.status_code))
                    mapbox_vector_tile.decode(r.content);path.write_bytes(r.content)
                layer=mapbox_vector_tile.decode(path.read_bytes()).get('image',{});extent=layer.get('extent',4096)
                for feature in layer.get('features',[]):
                    props=feature.get('properties',{});geo=feature.get('geometry',{})
                    if geo.get('type')!='Point' or not props.get('id') or not props.get('captured_at'):continue
                    if captured(props)<=timestamp(anchor['event']['change_time']):continue
                    px,py=geo['coordinates'];point=[(x+px/extent)/scale*360-180,
                        math.degrees(math.atan(math.sinh(math.pi*(1-2*(y+(extent-py)/extent)/scale))))]
                    if distance([lon,lat],point)<=radius+3:ids.add(str(props['id']))
        return rank_candidates(self.metadata(sorted(ids)).values(),anchor,radius)
    def image(self,item):
        r=self.http.get(item['thumb_2048_url'],timeout=(15,90))
        if not r.ok:raise RuntimeError('Mapillary image HTTP '+str(r.status_code))
        with Image.open(io.BytesIO(r.content)) as im:im.verify()
        return r.content

def rank_candidates(items,anchor,radius=100):
    out=[]
    for item in items:
        if not item.get('captured_at') or not position(item) or not item.get('sequence') or not allowed(item):continue
        if captured(item)<=timestamp(anchor['event']['change_time']):continue
        d=distance(anchor['old_image']['geometry'],position(item))
        if d<=radius:out.append(dict(image_id=str(item['id']),sequence_id=sequence_id(item),
                                    captured_at=captured(item).isoformat(),geometry=position(item),distance_to_old_anchor_m=d))
    return sorted(out,key=lambda x:(x['distance_to_old_anchor_m'],x['captured_at'],x['image_id']))

def validate_window(center,keys,metadata,change_time):
    i=keys.index(center['image_id'])
    if i<5 or i+5>=len(keys):raise ValueError('incomplete_eleven_frame_window')
    wanted=keys[i-5:i+6]
    if len(set(wanted))!=11:raise ValueError('duplicate_image_ids')
    for key in wanted:
        item=metadata.get(key,{})
        if not allowed(item):raise ValueError('non_perspective_frame')
        if not item.get('thumb_2048_url') or not position(item):raise ValueError('missing_image_or_gps')
        if not item.get('captured_at') or captured(item)<=timestamp(change_time):raise ValueError('frame_not_strictly_after_change')
        if sequence_id(item)!=center['sequence_id']:raise ValueError('mixed_sequence')
    return wanted,i

def collect_new(anchor,out,client,radius=100):
    folder=Path(out)/'events'/review.digest(anchor['event_key'].encode())[:24];folder.mkdir(parents=True,exist_ok=True)
    target=folder/'material.json'
    if target.exists():
        record=json.loads(target.read_text())
        if record.get('old_anchor',{}).get('review_uid')!=anchor['review_uid'] or record.get('old_anchor',{}).get('old_image',{}).get('sha256')!=anchor['old_image']['sha256']:
            raise ValueError('Existing collection belongs to another anchor; choose a new output directory')
        for f in (record.get('new_trajectory') or {}).get('frames',[]):
            data=(Path(out)/f['path']).read_bytes()
            if review.digest(data)!=f['sha256']:raise ValueError('Existing new image hash mismatch')
        return record
    candidates=client.candidates(anchor,radius);errors=[];window=None
    for center in candidates:
        try:
            keys=client.sequence(center['sequence_id']);index=keys.index(center['image_id'])
            if index<5 or index+5>=len(keys):raise ValueError('incomplete_eleven_frame_window')
            wanted=keys[index-5:index+6];metadata=client.metadata(wanted)
            wanted,index=validate_window(center,keys,metadata,anchor['event']['change_time'])
            current=rank_candidates([metadata[center['image_id']]],anchor,radius)
            if not current or abs(current[0]['distance_to_old_anchor_m']-center['distance_to_old_anchor_m'])>.01:
                raise ValueError('center_geometry_changed_restart_search')
            frames=[]
            for offset,key in enumerate(wanted,-5):
                item=metadata[key];path=folder/'new_trajectory'/f'{offset:+03}_{key}.jpg';path.parent.mkdir(exist_ok=True)
                data=client.image(item);temp=path.with_suffix('.tmp');temp.write_bytes(data);temp.replace(path)
                frames.append(dict(image_id=key,sequence_id=center['sequence_id'],offset=offset,sequence_index=index+offset,
                                   geometry=position(item),captured_at=captured(item).isoformat(),
                                   camera_type=item['camera_type'],is_pano=item['is_pano'],sha256=review.digest(data),path=str(path.relative_to(out))))
            window=dict(center=current[0],frames=frames);break
        except ValueError as e:errors.append(dict(image_id=center['image_id'],reason=str(e)))
    record=dict(event_key=anchor['event_key'],old_anchor=anchor,new_trajectory=window,
                status='complete' if window else 'no_complete_postchange_window',candidate_count=len(candidates),
                selection_errors=errors,selection='nearest_camera_gps_to_exact_API_positive_old_image',
                radius_m=radius,projection_policy='all_11_frames_perspective_and_not_pano',at=review.now())
    review.write_json(target,record);return record

def export_pairs(out,records,failures):
    out=Path(out);rows=[];cards=[]
    for rec in records:
        a=rec['old_anchor'];old=a['old_image'];new=rec.get('new_trajectory')
        for f in new['frames'] if new else [None]:
            rows.append(dict(event_key=a['event_key'],target_name=a['event']['old_name'],old_image_id=old['image_id'],
                             old_image_path=old['image_path'],old_image_sha256=old['sha256'],old_image_lon=old['geometry'][0],
                             old_image_lat=old['geometry'][1],ocr_text=a['positive_evidence']['ocr_text'],status=rec['status'],
                             new_image_id=f['image_id'] if f else '',new_offset=f['offset'] if f else '',
                             new_image_path=f['path'] if f else '',new_image_lon=f['geometry'][0] if f else '',
                             new_image_lat=f['geometry'][1] if f else '',new_captured_at=f['captured_at'] if f else '',
                             change_time=a['event']['change_time'],distance_to_old_anchor_m=new['center']['distance_to_old_anchor_m'] if new else ''))
        paths=[old['image_path']]+[f['path'] for f in (new or {}).get('frames',[])]
        cards.append('<section><h3>'+html.escape(a['event']['old_name'])+'</h3><p>'+html.escape(rec['status'])+
                     '</p>'+''.join('<img loading="lazy" width="360" src="'+html.escape(p,quote=True)+'">' for p in paths)+'</section>')
    (out/'manifest.jsonl').write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in records))
    (out/'pairs.jsonl').write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in rows))
    if rows:
        import csv
        with (out/'pairs.csv').open('w',encoding='utf-8-sig',newline='') as f:
            w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader()
            for r in rows:w.writerow({k:("'"+v if isinstance(v,str) and v.startswith(('=','+','-','@')) else v) for k,v in r.items()})
    (out/'review.html').write_text('<meta charset="utf-8"><title>Old / post-change retrieval</title>'+''.join(cards))
    review.write_json(out/'failures.json',failures)
    review.write_json(out/'progress.json',dict(events=len(records),complete=sum(r['status']=='complete' for r in records),
                                             without_window=sum(r['status']!='complete' for r in records),failed=len(failures)))

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--review-output',required=True);p.add_argument('--output',required=True)
    p.add_argument('--max-events',type=int,default=1);p.add_argument('--run-hash');p.add_argument('--anchors-only',action='store_true')
    p.add_argument('--run-review',action='store_true');p.add_argument('--config',default='config.json')
    p.add_argument('--mapillary-token-file',default=str(Path(__file__).with_name('.mapillary-token')));p.add_argument('--radius-m',type=float,default=100)
    p.add_argument('--verify-reviewed',action='store_true',help='Check all attempted old images, including negatives; no new-image search')
    p.add_argument('--force-remote',action='store_true',help='Identity audit downloads old bytes again from pinned HF tar')
    a=p.parse_args()
    if a.max_events<1 or not 0<a.radius_m<=1000:raise ValueError('Invalid limit/radius')
    out=Path(a.output);out.mkdir(parents=True,exist_ok=True)
    if Path(a.review_output).resolve()==out.resolve():raise ValueError('Retrieval output must differ from review output')
    if a.run_review:review.review(type('Args',(),dict(output=a.review_output,config=a.config)))
    if a.verify_reviewed:
        rows={r['uid']:r for r in review.read_input(a.review_output)}
        pairs=[(rows[x['uid']],x) for x in read_attempts(a.review_output) if x['uid'] in rows]
        checks=recover_rows(a.review_output,out,pairs,force_remote=a.force_remote)
        review.write_json(out/'old_image_identity_checks.json',checks)
        print(json.dumps(dict(verified=len(checks),source='pinned_HF_archive' if a.force_remote else 'local_or_HF_cache')));return
    anchors=positive_anchors(a.review_output,out,a.max_events,a.run_hash)
    if a.anchors_only or not anchors:
        print(json.dumps(dict(positive_events=len(anchors),anchors_file=str(out/'old_anchors.jsonl'))));return
    token=os.environ.get('MAPILLARY_TOKEN','').strip()
    if not token and a.mapillary_token_file and Path(a.mapillary_token_file).expanduser().exists():
        token=Path(a.mapillary_token_file).expanduser().read_text().strip()
    client=Mapillary(token,out/'cache');records=[];failures=[]
    for anchor in anchors:
        try:records.append(collect_new(anchor,out,client,a.radius_m))
        except Exception as e:
            # Do not expose signed image URLs/tokens from HTTP errors.
            failures.append(dict(event_key=anchor['event_key'],error=type(e).__name__))
        export_pairs(out,records,failures)
    print(json.dumps(dict(events=len(anchors),complete=sum(r['status']=='complete' for r in records),failed=len(failures))))

if __name__=='__main__':main()
