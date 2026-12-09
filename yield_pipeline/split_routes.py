"""Evaluate continuous selected paths, then assign yields to real split features.
No geometry is written back. Unsplit paths use the original engine unchanged.
"""
from dataclasses import replace
from collections import defaultdict
from . import geometry as geo
from .config import split_multi, vru_kind
from .extract import build_junction, ExtractionError, way_id_says_reversed
from .rules import evaluate
from .model import PipelineResult, YieldRelation, ConflictType


def _attrs(f): return f['attributes']

def _id(f, s):
    a=_attrs(f)
    return str(a.get('fid') or f'{a.get(s.road_id)}/{a.get(s.way_id)}')

def _explicit(a,s):
    d=str(a.get(s.direction) or '').lower().strip()
    return 1 if d in ('forward','1') else -1 if d in ('backward','reverse','-1') else 0


def selected_lanes(features,cfg):
    s=cfg.schema
    return [f for f in features if not vru_kind(_attrs(f),s)
            and str(_attrs(f).get(s.lane_type) or '').lower()==s.centerline_value
            and str(_attrs(f).get(s.lane_morphology) or '').lower()==s.intersection_value]


def join_selected(features,cfg):
    """Only reciprocal unique end joins; never connect forks or sharp turns.
    Endpoints may be digitised either way. Actual orientation is inferred on
    the complete path by the existing extractor, or explicit direction wins.
    """
    s=cfg.schema; lanes=selected_lanes(features,cfg)
    endpoints=[]; warnings=[]
    for i,f in enumerate(lanes):
        p=f.get('geometry') or []
        if len(p)<2 or geo.polyline_length(p)<=0:
            raise ExtractionError(f'{_id(f,s)}: invalid selected centerline geometry')
        endpoints.extend([(i,0,p[0]),(i,1,p[-1])])
    neighbors=defaultdict(list)
    for n,(i,e,p) in enumerate(endpoints):
        for j,h,q in endpoints[n+1:]:
            if i==j or geo.distance(p,q)>cfg.geometry.point_snap: continue
            neighbors[i,e].append((j,h)); neighbors[j,h].append((i,e))
    links={}
    for (i,e),ns in neighbors.items():
        if len(ns)!=1 or len(neighbors[ns[0]])!=1:
            if cfg.rules.data_quality_warnings:
                warnings.append(f'{_id(lanes[i],s)}: ambiguous endpoint; no automatic split join')
            continue
        j,h=ns[0]
        a,b=lanes[i],lanes[j]
        p=list(a['geometry']); q=list(b['geometry'])
        if e==0: p.reverse()
        if h==1: q.reverse()
        # Heading at the shared endpoint, not the overall short-segment turn.
        delta=abs(geo.normalise_angle(geo.heading_at_start(q,1.0)-geo.heading_at_end(p,1.0)))
        if delta>60: continue
        aa,bb=_attrs(a),_attrs(b)
        # Explicit incompatible direction, lane index or phase forbids joining.
        da,db=_explicit(aa,s),_explicit(bb,s)
        if da and db and da*(1 if e==1 else -1)!=db*(1 if h==0 else -1): continue
        if any(aa.get(k) not in (None,'') and bb.get(k) not in (None,'')
               and str(aa[k])!=str(bb[k]) for k in (s.lane_index,s.signal_group,s.turn_intent)): continue
        links[i,e]=(j,h)
    seen=set(); chains={}; synthetic=[]
    for i in range(len(lanes)):
        if i in seen: continue
        # Walk to an open end of this nonbranching component.
        cur=i; end=0; trail=set()
        while (cur,end) in links:
            if cur in trail: break
            trail.add(cur); cur,connected=links[cur,end]; end=1-connected
        if (cur,end) in links: # closed loop, not a split through-path
            warnings.append(f'{_id(lanes[i],s)}: closed endpoint chain; not joined')
            seen.add(i); synthetic.append(lanes[i]); continue
        pieces=[]; directions=[]; encoded=[]; visited=set()
        while cur not in visited:
            visited.add(cur); f=lanes[cur]; p=list(f['geometry'])
            if end==1: p.reverse()
            pieces.append((f,p)); d=_explicit(_attrs(f),s)
            if d: directions.append(d*(1 if end==0 else -1))
            inferred=way_id_says_reversed(str(_attrs(f).get(s.way_id) or ""),f["geometry"],cfg)
            if inferred is not None: encoded.append((-1 if inferred else 1)*(1 if end==0 else -1))
            if (cur,1-end) not in links: break
            cur,end=links[cur,1-end]
        seen.update(visited)
        if len(pieces)==1:
            synthetic.append(pieces[0][0]); continue
        # Do not combine inconsistent annotations across a chain.
        conflicts=any(len({str(_attrs(f)[k]) for f,p in pieces if _attrs(f).get(k) not in (None,'')})>1
                      for k in (s.signal_group,s.turn_intent,s.lane_index))
        if conflicts or len(set(directions))>1:
            warnings.append('Split chain has inconsistent explicit controls/direction; not joined')
            synthetic.extend(f for f,p in pieces); continue
        a=dict(_attrs(pieces[0][0])); path=[]; rules=[]
        for f,p in pieces:
            path.extend(p if not path or path[-1]!=p[0] else p[1:])
            rules.extend(split_multi(_attrs(f).get(s.traffic_rule),s.multi_value_separators))
            for k in (s.signal_group,s.turn_intent,s.lane_index,'protected'):
                if a.get(k) in (None,'') and _attrs(f).get(k) not in (None,''): a[k]=_attrs(f)[k]
        a[s.traffic_rule]=','.join(dict.fromkeys(rules))
        # Explicit directions take precedence. Consistent local way-ID
        # evidence resolves the route independent of selection/digitisation order.
        if not directions and len(set(encoded))>1:
            warnings.append('Split chain has conflicting way-ID directions; not joined')
            synthetic.extend(f for f,p in pieces); continue
        orientation=directions or encoded
        a[s.direction]=('forward' if orientation[0]==1 else 'backward') if orientation else None
        key=_id(pieces[0][0],s)
        chains[key]=pieces; synthetic.append({'attributes':a,'geometry':path})
        warnings.append('Split route joined: '+' -> '.join(_id(f,s) for f,p in pieces))
    ids={id(f) for f in lanes}
    return [f for f in features if id(f) not in ids]+synthetic,chains,warnings


def evaluate_selected(features,cfg):
    """Project full-path priority results to actual interacting segments."""
    from shapely.geometry import LineString
    synthetic,chains,warnings=join_selected(features,cfg)
    full=evaluate(build_junction(synthetic,cfg),cfg)
    full.warnings.extend(warnings)
    if not chains: return full
    s=cfg.schema; parts={}; ordered=[]
    for m in full.junction.movements:
        if m.feature_id not in chains or m.is_vru:
            parts[m.feature_id]=[m]; ordered.append(m); continue
        pieces=chains[m.feature_id]
        if geo.distance(m.geometry[0],pieces[-1][1][-1])<geo.distance(m.geometry[0],pieces[0][1][0]):
            pieces=[(f,list(reversed(p))) for f,p in reversed(pieces)]
        segs=[]
        for f,p in pieces:
            a=_attrs(f)
            seg=replace(m,feature_id=_id(f,s),road_id=str(a.get(s.road_id) or ''),
                        way_id=str(a.get(s.way_id) or ''),geometry=p,raw=a,
                        reg_ids=split_multi(a.get(s.traffic_rule),s.multi_value_separators))
            segs.append(seg); ordered.append(seg)
        parts[m.feature_id]=segs
    targets={m.feature_id:[] for m in ordered}; rels=[]; seen=set()
    for r in full.relations:
        aa,bb=parts[r.ego.feature_id],parts[r.other.feature_id]
        if len(aa)==len(bb)==1: pairs=[(aa[0],bb[0])]
        else:
            distances=[(a,b,LineString(a.geometry).distance(LineString(b.geometry))) for a in aa for b in bb]
            exact=[(a,b) for a,b,d in distances if d<=1e-8]
            pairs=exact or ([(a,b) for a,b,d in distances if d<=cfg.geometry.conflict_clearance]
                            if not r.other.is_vru else [])
            if not pairs:
                full.warnings.append(f'{r.ego.key} -> {r.other.key}: route conflict has no local split-segment interaction; no segment assigned')
        for a,b in pairs:
            key=(a.feature_id,b.feature_id)
            if key in seen: continue
            seen.add(key); targets[a.feature_id].append(b)
            rels.append(YieldRelation(a,b,r.conflict,r.reason))
    # Only the first yielding segment may generate the primary wait line.
    # Later segments still receive their own freshly calculated yield_to.
    skip=set()
    for segs in parts.values():
        if len(segs)<2: continue
        veh=[m for m in segs if any(not t.is_vru for t in targets[m.feature_id])]
        skip.update(m.feature_id for m in veh[1:])
        if len(veh)>1: full.warnings.append('Split route: later vehicle conflict segments receive yield_to but no additional primary de341')
        if veh and any(any(t.is_vru for t in targets[m.feature_id]) for m in segs if m is not veh[0]):
            full.warnings.append('Split route: secondary across a different feature deferred; no unverified second line')
    # QGIS FIDs distinguish split features even when the map's public road/way
    # identifier does not. Never invent a different annotation ID.
    duplicate_ids=defaultdict(list)
    for m in ordered:
        if not m.is_vru: duplicate_ids[(m.road_id,m.way_id)].append(m.feature_id)
    for (road,way),fids in duplicate_ids.items():
        if len(fids)>1: full.warnings.append(f'{road}_{way}: duplicate road/way identity on {fids}; yield_to format cannot distinguish these targets')
    j=replace(full.junction,movements=ordered)
    result=PipelineResult(j,rels,targets,full.decisions,full.warnings)
    result.skip_primary_ids=skip
    return result
