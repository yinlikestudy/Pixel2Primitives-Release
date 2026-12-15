"""Conservative, whole-object grouping of explicit three-face cuboid drawings.

No new edges, snapping of output geometry, rasterization or semantic model.
A closed six-edge boundary must be supported by three parallelogram faces and
ALL nine structural edges. Source members are retained verbatim inside a group.
Ambiguous ownership and paint-order interference leave the input unchanged.
"""
from collections import Counter
from copy import deepcopy
import hashlib
from itertools import combinations

import numpy as np
from shapely.geometry import Polygon


def _visible_fill(obj):
    style = obj.get('style', {})
    return bool(style.get('gradient')) or (style.get('fill') not in {None, 'none'}
                                          and style.get('fill_alpha', 1) > 0)


def _segments(obj):
    if obj.get('type') not in {'freeform', 'preset_shape', 'connector'}:
        return None
    style = obj.get('style', {})
    stroke = style if obj['type'] == 'connector' else style.get('line', {})
    if any(stroke.get(k) not in (None, 'none', False) for k in ('start_arrow', 'end_arrow')):
        return None
    commands = obj.get('geometry', {}).get('exact_path', {}).get('commands')
    if not commands or any(c['op'] not in {'M', 'L', 'Z'} for c in commands):
        return None
    filled = _visible_fill(obj)
    if not filled and not (stroke.get('color') not in {None, 'none'}
                           and stroke.get('width_pt', 0) > 0 and stroke.get('alpha', 1) > 0):
        return None
    parts, part = [], []
    for cmd in commands:
        if cmd['op'] == 'M':
            if part:
                if filled and part[-1] != part[0]:
                    part.append(part[0])
                parts.append(part)
            part = [cmd['p']]
        elif cmd['op'] == 'L':
            if not part:
                return None
            part.append(cmd['p'])
        elif part and part[-1] != part[0]:
            part.append(part[0])
    if part:
        if filled and part[-1] != part[0]:
            part.append(part[0])
        parts.append(part)
    return [np.asarray([a, b], dtype=float) for p in parts for a, b in zip(p, p[1:])
            if np.linalg.norm(np.asarray(a)-b) > 1e-6]


def _match(edge, network, tolerance):
    for i, target in enumerate(network):
        if min(np.max(np.linalg.norm(edge-target, axis=1)),
               np.max(np.linalg.norm(edge-target[::-1], axis=1))) <= tolerance:
            return i
    return None


def _networks(obj, tolerance):
    commands = obj.get('geometry', {}).get('exact_path', {}).get('commands', [])
    if (sum(c['op'] == 'M' for c in commands) != 1 or not commands
            or commands[-1]['op'] != 'Z' or any(c['op'] not in {'M','L','Z'} for c in commands)):
        return []
    points = np.asarray([c['p'] for c in commands if c['op'] in {'M','L'}])
    if len(points) > 1 and np.linalg.norm(points[-1]-points[0]) <= tolerance:
        points = points[:-1]
    if len(points) != 6:
        return []
    outline = Polygon(points)
    if not outline.is_valid or outline.area < 1 or outline.area/outline.convex_hull.area < .995:
        return []
    result = []
    for offset in (0,1):
        p = np.roll(points, offset, axis=0)
        centers = [p[i]+p[(i+2)%6]-p[(i+1)%6] for i in (0,2,4)]
        center = np.mean(centers, axis=0)
        if max(np.linalg.norm(c-center) for c in centers) > tolerance:
            continue
        faces = [Polygon([center,p[i],p[(i+1)%6],p[(i+2)%6]]) for i in (0,2,4)]
        if any(not f.is_valid or f.area < .1 for f in faces):
            continue
        if any(a.intersection(b).area > .02*min(a.area,b.area) for a,b in combinations(faces,2)):
            continue
        if abs(sum(f.area for f in faces)/outline.area-1) > .02:
            continue
        network = [np.array([a,b]) for a,b in zip(p,np.roll(p,-1,axis=0))]
        network.extend(np.array([center,p[i]]) for i in (0,2,4))
        result.append((network, center))
    return result


def _bbox(obj):
    return obj.get('paint_bbox_page') or obj.get('bbox_page') or obj.get('bbox')


def _overlap(a,b):
    return not a or not b or (a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3])


def group_cuboids(scene, *, tolerance_pt=.20):
    """Group only complete unambiguous hexagon/ridge/seam cuboids.

    Other representations (e.g. curved cylinders, face-only ambiguous solids)
    stay unchanged and can enter the later VLM semantic assembly stage.
    """
    objects = scene.get('objects', [])
    segments = {o['id']: edges for o in objects if (edges := _segments(o))}
    bounds = {sid: (np.min(edges, axis=(0,1)), np.max(edges, axis=(0,1)))
              for sid, edges in segments.items()}
    proposals, seen = [], set()
    for outline in objects:
        if outline['id'] not in segments:
            continue
        for network, center in _networks(outline, tolerance_pt):
            chosen, covered = [], set()
            low_box, high_box = np.min(network, axis=(0,1)), np.max(network, axis=(0,1))
            for obj in objects:
                edges = segments.get(obj['id'])
                if not edges:
                    continue
                low, high = bounds[obj['id']]
                if np.any(low < low_box-tolerance_pt) or np.any(high > high_box+tolerance_pt):
                    continue
                matches = [_match(e,network,tolerance_pt) for e in edges]
                if all(i is not None for i in matches):
                    chosen.append(obj)
                    covered.update(matches)
            ids = tuple(sorted(o['id'] for o in chosen))
            if len(chosen) < 2 or covered != set(range(9)) or ids in seen:
                continue
            seen.add(ids)
            proposals.append({'objects': chosen, 'ids': ids, 'center': center.tolist(),
                              'edges': [e.tolist() for e in network]})
    ownership = Counter(sid for p in proposals for sid in p['ids'])
    result = deepcopy(scene)
    result.setdefault('components', [])
    claimed, records, rejected = set(), [], []
    # Include existing component members when checking interleaved paints.
    external = objects + [o for c in scene.get('components',[]) for o in c.get('objects',[])]
    for p in proposals:
        if any(ownership[sid] > 1 for sid in p['ids']):
            rejected.append({'member_ids': list(p['ids']), 'reason': 'ambiguous_cuboid_ownership'})
            continue
        children = sorted(p['objects'], key=lambda o:(float(o.get('z',0)),o['id']))
        boxes = [_bbox(o) for o in children]
        bbox = [min(b[0] for b in boxes),min(b[1] for b in boxes),max(b[2] for b in boxes),max(b[3] for b in boxes)]
        low, high = float(children[0].get('z',0)),float(children[-1].get('z',0))
        blockers = [o['id'] for o in external if o['id'] not in p['ids'] and
                    low <= float(o.get('z',0)) <= high and _overlap(bbox,_bbox(o))]
        if blockers:
            rejected.append({'member_ids':list(p['ids']), 'reason':'interleaved_paint_order', 'blockers':blockers})
            continue
        digest = hashlib.sha256('\0'.join(p['ids']).encode()).hexdigest()[:16]
        metadata = {'semantic_role':'shape', 'category':'shape', 'subtype':'other',
                    'component_kind':'cuboid', 'method':'exact_three_face_cuboid',
                    'geometry_verified':True, 'member_ids':list(p['ids']),
                    'common_vertex_page':p['center'], 'edge_tolerance_pt':tolerance_pt}
        group = {'id':f'CUBOID_{digest}', 'bbox':bbox, 'z':low, 'safe_group':True,
                 'powerpoint_group':True, 'objects':deepcopy(children), 'metadata':metadata,
                 'to_page': [1, 0, 0, 1, 0, 0], 'crop_bbox':bbox}
        result['components'].append(group)
        claimed.update(p['ids'])
        records.append({'group_id':group['id'], **metadata, 'edges_page':p['edges']})
    result['objects'] = [deepcopy(o) for o in objects if o['id'] not in claimed]
    return result, {'format':'exact-cuboid-groups-v1', 'grouped_cuboid_count':len(records),
                    'grouped_member_count':len(claimed), 'records':records, 'rejected':rejected,
                    'policy':'whole source objects; nine supported edges; no geometry or paint changes'}
