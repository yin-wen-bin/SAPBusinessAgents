"""Owned full-scope population with proven same-source supplementary reads.

No union, narrowing, row repair or authorization. The Broker recomputes this
receipt from immutable evidence on validation and handoff; historical readers
only consume the matching server-owned accepted report envelope.
"""
import copy
import hashlib
import json
import re

from .source_semantics import digest

VERSION='sapba.source-population/1'


def plan(call):
    return (call.get('input') or call.get('safe_input') or {}).get('plan') or {}


def same_source(a,b):
    return all(a.get(k)==b.get(k) for k in ('service_name','odata_version','entity_set'))


def subset_filters(base, auxiliary):
    """Exact base predicates must remain present; eq/in can only narrow."""
    if not same_source(base,auxiliary):return False
    for value in (base,auxiliary):
        if any(value.get(k) for k in ('steps','top','tuple_filters','filter_from_previous','function_parameters')):
            return False
    for required in base.get('filters') or []:
        field=required.get('field');op=required.get('operator','eq');value=required.get('value')
        matches=[f for f in auxiliary.get('filters') or [] if f.get('field')==field]
        if any(f.get('operator','eq')==op and digest(f.get('value'))==digest(value) for f in matches):continue
        if op in {'eq','in'}:
            allowed={digest(v) for v in (value if op=='in' and isinstance(value,list) else [value])}
            if any(f.get('operator','eq') in {'eq','in'} and
                {digest(v) for v in (f['value'] if f.get('operator')=='in' and isinstance(f.get('value'),list) else [f.get('value')])} <= allowed
                for f in matches):continue
        return False
    return True


def _rows_index(rows,keys):
    result={}
    for row in rows:
        if not isinstance(row,dict) or any(row.get(k) in (None,'') for k in keys):return None
        key=digest([row[k] for k in keys])
        if key in result:return None
        result[key]=row
    return result


def make_population(*,run_id,binding,question_digest,sources,primary_refs):
    """sources contain verified calls, full raw rows and fresh assessments."""
    if len(sources)<2:return None
    candidates=[]
    for source in sources:
        call=source['call'];ctx=source['contexts']
        if call['evidence_ref'] not in primary_refs or len(ctx)!=1:continue
        primary=source['details'];keys=primary['technical_key'];index=_rows_index(source['rows'],keys)
        if index is None:continue
        kinds={digest(v['source_key']):(v['record_kind'],v['historical_status']) for v in primary['records']}
        good=True
        for other in sources:
            if len(other['contexts'])!=1 or not subset_filters(plan(call),plan(other['call'])):
                good=False;break
            detail=other['details']
            if (detail.get('source_id')!=primary['source_id'] or detail['technical_key']!=keys
                    or detail.get('source_complete') is not True):good=False;break
            related=_rows_index(other['rows'],keys)
            if related is None or not related.keys()<=index.keys():good=False;break
            for key,row in related.items():
                shared=(row.keys() & index[key].keys())-{'__metadata'}
                if any(digest(row[k])!=digest(index[key][k]) for k in shared):good=False;break
            for item in detail['records']:
                if kinds.get(digest(item['source_key']))!=(item['record_kind'],item['historical_status']):good=False;break
            if not good:break
        if good:candidates.append(source)
    if not candidates:return None
    # More than one full-scope read is allowed only when every original fact
    # matches, never because it was the last call or had the largest row count.
    chosen=sorted(candidates,key=lambda v:v['call']['call_id'])[0]
    body={'version':VERSION,'run_id':run_id,'binding':binding,'question_digest':question_digest,
          'primary_call_id':chosen['call']['call_id'],
          'technical_key':chosen['details']['technical_key'],
          'primary_key_hashes':sorted(digest([row[k] for k in chosen['details']['technical_key']]) for row in chosen['rows']),
          'sources':{}}
    for source in sources:
        call=source['call'];raw=source['raw']
        raw_hash=hashlib.sha256(json.dumps(raw,ensure_ascii=False,sort_keys=True,default=str).encode()).hexdigest()
        if call['evidence_ref']!='ev_'+raw_hash[:24]:return None
        body['sources'][call['call_id']]={'evidence_ref':call['evidence_ref'],'raw_sha256':raw_hash,
            'plan_digest':digest(plan(call)),'assessment_digest':digest(source['contexts']),
            'row_count':len(source['rows'])}
    return {**body,'receipt_ref':'population_'+digest(body).split(':')[-1]}


def mapped_contexts(calls,by_call,mapping,*,run_id,binding):
    """Validate saved lineage. This never approves an external tool call."""
    if not isinstance(mapping,dict):return None
    body={k:v for k,v in mapping.items() if k!='receipt_ref'}
    if (mapping.get('version')!=VERSION or mapping.get('run_id')!=run_id or mapping.get('binding')!=binding
            or not isinstance(mapping.get('primary_call_id'),str)
            or not isinstance(binding,str) or not re.fullmatch('sha256:[0-9a-f]{64}',binding)
            or not isinstance(mapping.get('question_digest'),str)
            or not re.fullmatch('sha256:[0-9a-f]{64}',mapping['question_digest'])
            or mapping.get('receipt_ref')!='population_'+digest(body).split(':')[-1]):return None
    owned={c['call_id']:c for c in calls if by_call.get(c.get('call_id'))}
    entries=mapping.get('sources')
    primary=owned.get(mapping.get('primary_call_id'))
    if not isinstance(entries,dict) or set(entries)!=set(owned) or len(entries)<2 or primary is None:return None
    for key,call in owned.items():
        item=entries[key]
        if (call.get('status')!='completed' or (call.get('tool') or call.get('tool_name'))!='sap_query_execute'
                or not isinstance(item,dict) or item.get('evidence_ref')!=call.get('evidence_ref')
                or not isinstance(item.get('raw_sha256'),str)
                or not re.fullmatch('[0-9a-f]{64}',item['raw_sha256'])
                or call.get('evidence_ref')!='ev_'+str(item.get('raw_sha256',''))[:24]
                or item.get('plan_digest')!=digest(plan(call))
                or item.get('assessment_digest')!=digest(by_call[key])
                or len(by_call[key])!=1 or item.get('row_count')!=by_call[key][0].get('row_count')
                or not subset_filters(plan(primary),plan(call))):return None
    result=copy.deepcopy(by_call[primary['call_id']])
    if (mapping.get('technical_key')!=result[0].get('technical_key')
            or not isinstance(mapping.get('primary_key_hashes'),list)
            or any(not isinstance(v,str) or not re.fullmatch('sha256:[0-9a-f]{64}',v) for v in mapping['primary_key_hashes'])
            or mapping['primary_key_hashes']!=sorted(set(mapping['primary_key_hashes']))
            or len(mapping['primary_key_hashes'])!=result[0].get('row_count')):return None
    result[0]['_population_key_proof']={'technical_key':mapping['technical_key'],
                                      'key_hashes':mapping['primary_key_hashes']}
    return result
