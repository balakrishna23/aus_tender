"""Import strictly whitelisted retained evidence; produce scoped RAP and state reports."""
import calendar
from datetime import date,datetime,timezone
import hashlib
import json
from pathlib import Path
import re
import uuid

from sqlalchemy import text

from .ingest import file_hash
from .parsers import EMAIL_PATTERN,SourceError,legal_key,name_key,valid_abn
from .reporting import write_report_files
from .resources import https_url

SCHEMAS={
 'rap_directory':{'record_key','organisation','rap_type','period_as_published','document_url','source_url','document_sha256','collection_date','licence'},
 'rap_commitments':{'record_key','organisation','reviewed_on','action','pdf_page','summary','timeline','source_url','period_start','period_end',
                    'candidate_abns','document_sha256','review_method','entity_scope','target_completion'},
 'state_contracts':{'record_key','state','source_file','row_no','agency','title','reference','procurement_method','unspsc','award_date','start_date',
                    'end_date','value','supplier','supplier_abn','panel','loaded_at','source_url','licence','source_modified','category_tag','category_rule'}
}


def import_research(engine,path,rap_collection=None):
    path=Path(path).resolve(strict=True);file_sha=file_hash(path);data=json.loads(path.read_text(encoding='utf-8'))
    # Acquisition time may change on a repeated export; unchanged evidence remains one content snapshot.
    sha=hashlib.sha256(json.dumps({k:data[k] for k in ['source','provenance','records']},sort_keys=True).encode()).hexdigest()
    source=data['source']
    if source in ['rap_directory','rap_commitments']:
        # Privacy clearance is part of the snapshot identity, allowing safe reimport of legacy exports.
        sha=hashlib.sha256((sha+json.dumps(data.get('privacy_review'),sort_keys=True)).encode()).hexdigest()
    if source not in SCHEMAS or data.get('contains_contact_data') is not False:raise SourceError('Unrecognised research export')
    if source=='rap_directory':
        import os
        directory_ids={v.strip() for v in os.environ.get('ILLOURA_RAP_DIRECTORY_REVIEWER_IDS','').split(',') if v.strip()}
        if (data.get('privacy_review',{}).get('reviewer_id') in directory_ids
                or data['provenance'].get('privacy_policy')):
            if rap_collection is None:raise SourceError('Automated directory import requires retained collection verification')
            from .rap_review import verify
            verify(engine,rap_collection,path)
    records=data['records']
    if not records or len({r['record_key'] for r in records})!=len(records):raise SourceError('Empty or duplicate research export')
    observed=datetime.fromisoformat(data['observed_at'])
    if observed.tzinfo is None or observed>datetime.now(timezone.utc):raise SourceError('Invalid research observation time')
    for row in records:
        if set(row)!=SCHEMAS[source] or EMAIL_PATTERN.search(json.dumps(row)):raise SourceError('Research export contains unsupported fields or contact data')
        https_url(row['source_url'])
        if source in ['rap_directory','rap_commitments']:
            from .rap_extract import privacy_check,public_url,reviewer_id,digest
            clearance=data.get('privacy_review',{})
            if set(clearance)!={'reviewer_id','contains_personal_data','payload_sha256'}:raise SourceError('Unsupported RAP privacy review fields')
            import os
            directory_ids={v.strip() for v in os.environ.get('ILLOURA_RAP_DIRECTORY_REVIEWER_IDS','').split(',') if v.strip()}
            scope='rap_directory' if source=='rap_directory' and clearance.get('reviewer_id') in directory_ids else 'rap_extract'
            reviewer_id(clearance.get('reviewer_id'),scope)
            if clearance.get('contains_personal_data') is not False or clearance.get('payload_sha256')!=digest({'records':records,'provenance':data['provenance']}):
                raise SourceError('RAP records require exact scoped privacy clearance')
            public_url(row['source_url'])
            for k,v in row.items():
                # Hash identities are structural values, not contact text. Decimal runs in a
                # SHA256 must not be mistaken for a phone number or an ABN.
                if (isinstance(v,str) and k not in ['source_url','document_url','document_sha256']
                        and not (k=='record_key' and re.fullmatch('[0-9a-f]{64}',v))):privacy_check(v)
        if source=='rap_directory':
            if row['rap_type'] not in ['Reflect','Innovate','Stretch','Elevate']:raise SourceError('Unexpected RAP type')
            date.fromisoformat(row['collection_date'])
            if row['document_url']:public_url(row['document_url'])
        if source=='rap_commitments':
            if not isinstance(row['pdf_page'],int) or row['pdf_page']<1:raise SourceError('RAP page citation required')
            for field in ['reviewed_on','period_start','period_end']:date.fromisoformat(row[field])
            for abn in row['candidate_abns']:valid_abn(abn)
        doc_sha=row.get('document_sha256')
        if doc_sha is not None and not re.fullmatch('[0-9a-f]{64}',doc_sha):raise SourceError('Invalid document checksum')
    if file_hash(path)!=file_sha:raise SourceError('Research export changed while reading')
    run=uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(text('SELECT pg_advisory_xact_lock(hashtext(:source))'),{'source':'market:research:'+source})
        existing=conn.execute(text('SELECT id FROM market.research_snapshots WHERE source=:source AND sha256=:sha'),{'source':source,'sha':sha}).scalar()
        if existing:return dict(status='unchanged',snapshot_id=str(existing),rows=len(records))
        snapshot=uuid.uuid4()
        conn.execute(text('''INSERT INTO market.research_snapshots(id,source,sha256,observed_at,provenance,row_count)
            VALUES(:id,:source,:sha,:observed,CAST(:provenance AS jsonb),:count)'''),dict(id=snapshot,source=source,sha=sha,observed=observed,
            provenance=json.dumps(dict(data['provenance'],rap_privacy_review=data['privacy_review']) if source in ['rap_directory','rap_commitments'] else data['provenance']),count=len(records)))
        for start in range(0,len(records),4000):
            conn.execute(text('INSERT INTO market.research_records(snapshot_id,record_key,payload) VALUES(:snapshot,:key,CAST(:payload AS jsonb))'),
                [dict(snapshot=snapshot,key=r['record_key'],payload=json.dumps(r)) for r in records[start:start+4000]])
        # Re-clearing the same retained RAP observation must replace the uncleared pointer.
        comparison='>=' if source in ['rap_directory','rap_commitments'] else '>'
        conn.execute(text(f'''INSERT INTO market.current_research_snapshots(source,snapshot_id) VALUES(:source,:id)
            ON CONFLICT(source) DO UPDATE SET snapshot_id=EXCLUDED.snapshot_id
            WHERE (SELECT observed_at FROM market.research_snapshots WHERE id=EXCLUDED.snapshot_id){comparison}
                  (SELECT observed_at FROM market.research_snapshots WHERE id=market.current_research_snapshots.snapshot_id)'''),dict(source=source,id=snapshot))
        conn.execute(text('''INSERT INTO market.pipeline_runs(id,source,status,snapshot_id,finished_at,metrics)
            VALUES(:id,:source,'complete',:snapshot,now(),CAST(:metrics AS jsonb))'''),dict(id=run,source=source,snapshot=snapshot,metrics=json.dumps({'rows':len(records)})))
    return dict(status='complete',snapshot_id=str(snapshot),rows=len(records))


def period_range(value):
    """Published month/year periods only; unclear periods stay unknown."""
    found=re.fullmatch(r'([A-Za-z]+) (\d{4}) to ([A-Za-z]+) (\d{4})',value.strip())
    if not found:return None,None
    try:
        start=datetime.strptime(found[1]+' '+found[2],'%B %Y').date()
        end=datetime.strptime(found[3]+' '+found[4],'%B %Y').date()
        end=end.replace(day=calendar.monthrange(end.year,end.month)[1])
    except ValueError:return None,None
    return (start,end) if start<=end else (None,None)


STATE_TAG=r'(?:nsw|wa|sa|qld|vic|tas|nt|act)'
STATE_NAMES={'nsw':'New South Wales','wa':'Western Australia','sa':'South Australia','qld':'Queensland','vic':'Victoria',
             'tas':'Tasmania','nt':'Northern Territory','act':'Australian Capital Territory'}
MAX_VARIANT_CANDIDATES=3


def _specific(text_):
    """A variant must still name something: two words, or one word of at least five letters ('MCM', 'BP', 'Y' are not)."""
    tokens=name_key(text_).split()
    return len(tokens)>=2 or (len(tokens)==1 and len(tokens[0])>=5)


def _without_state_tag(value):
    s=re.sub(r'(?i)^'+STATE_TAG+r'\s+|\s+'+STATE_TAG+r'$','',value).strip()
    return s if len(s.split())>=2 else None


def _leading_acronym_dropped(value):
    found=re.fullmatch(r'[A-Z][A-Z&]{2,}\s+([^\s()]+(?:\s+[^\s()]+){2,})',value)
    return found[1] if found else None


VARIANT_STEPS=(
    ('without_brackets',lambda t:' '.join(re.sub(r'\([^()]*\)',' ',t).split())),
    ('without_leading_acronym',_leading_acronym_dropped),
    ('ampersand_as_and',lambda t:re.sub(r'\s*[&+]\s*',' and ',t)),
    ('and_as_ampersand',lambda t:re.sub(r'(?i)\s+and\s+',' & ',t)),
    ('without_apostrophes',lambda t:re.sub(r"['’`]",'',t)),
    ('primary_health_network_as_phn',lambda t:re.sub(r'(?i)\bprimary health network\b','PHN',t)),
    ('state_spelled_out',lambda t:re.sub(r'(?i)(?<![\w-])('+STATE_TAG+r')$',lambda m:STATE_NAMES[m[1].lower()],t)),
    ('state_abbreviated',lambda t:re.sub(r'(?i)\b(new south wales|western australia|south australia|northern territory)\b',
                                         lambda m:{v.lower():k.upper() for k,v in STATE_NAMES.items()}[m[1].lower()],t)),
    ('without_state_tag',_without_state_tag),
    ('without_group_or_country',lambda t:re.sub(r'(?i)\s+(?:group|australia|anz|australia (?:and|&) new zealand|aust)$','',t)),
)


def rap_name_variants(name):
    """Other spellings of a published RAP holder name, most literal first, as (basis, text).

    The RAP directory writes names its own way ('Australian Taxation Office (ATO)', 'WA Department of Communities',
    'Fire & Emergency'), while the registers hold the legal or business name. Each step applies to the name and to
    every earlier variant; a variant must still be specific (see _specific)."""
    out=[('as_published',name)];seen={name_key(name)}
    for inner in re.findall(r'\(([^()]*)\)',name):
        inner=re.sub(r'(?i)^(?:formerly|previously|fmr|prev\.?|was|t/a|trading as)\s+','',inner.strip())
        if len(inner.split())>=2 and name_key(inner) not in seen:
            seen.add(name_key(inner));out.append(('bracket_alias',inner))
    for basis,step in VARIANT_STEPS:
        for _,value in list(out):
            changed=step(value)
            if changed and name_key(changed) and name_key(changed) not in seen:
                seen.add(name_key(changed));out.append((basis,changed))
    # The bracket alias is a different name, so it ranks after the literal variants of the published one.
    out=[v for v in out[1:] if _specific(v[1])]
    return [v for v in out if v[0]!='bracket_alias']+[v for v in out if v[0]=='bracket_alias']


def name_state(name):
    found=re.search(r'(?i)(?:^|[\s(])('+STATE_TAG+r')(?:$|[\s)])',name)
    return found[1].upper() if found else None


def rap_candidate_abns(name,variants,names,legal_names,parties,party_legal,abn_state):
    """Candidate ABNs and how they were found: the exact or legal-form-free register name first (as before), then
    register name variants, then the exact names AusTender publishes for contract buyers and suppliers. A variant
    or contract name that fits more than MAX_VARIANT_CANDIDATES ABNs is too vague and is skipped; a state tag in the
    name keeps the entities registered in that state when that leaves any."""
    abns=set(names.get(name_key(name),set()))
    if abns:return abns,'register_exact_name'
    if legal_key(name):
        abns=set(legal_names.get(legal_key(name),set()))
        if abns:return abns,'register_name_without_legal_form'
    state=name_state(name)

    def narrowed(found):
        if state and len(found)>1:
            local={a for a in found if abn_state.get(a)==state}
            return local or found
        return found
    for basis,value in variants:
        found=narrowed(set(names.get(name_key(value)) or legal_names.get(legal_key(value)) or ()))
        if 0<len(found)<=MAX_VARIANT_CANDIDATES:return found,'register_name_variant:'+basis
    for basis,value in [('as_published',name)]+list(variants):
        found=narrowed(set(parties.get(name_key(value)) or party_legal.get(legal_key(value)) or ()))
        if 0<len(found)<=MAX_VARIANT_CANDIDATES:
            return found,'contract_party_name' if basis=='as_published' else 'contract_party_name:'+basis
    return set(),None


def build_rap(engine,as_of):
    with engine.connect().execution_options(isolation_level='REPEATABLE READ') as conn,conn.begin():
        records=[dict(r) for r in conn.execute(text("SELECT * FROM market.current_research WHERE source='rap_directory' AND provenance->'rap_privacy_review'->>'contains_personal_data'='false'")).mappings()]
        # A matching legal name only proposes a candidate ABN. It never establishes the scope of a group RAP.
        # Look up only the plans' own names (registered, trading or legal-form-stripped): the national
        # registers hold millions of rows and must never be read whole.
        variants={r['payload']['organisation']:rap_name_variants(r['payload']['organisation']) for r in records}
        spellings=list(variants)+[v for found in variants.values() for _,v in found]
        wanted=dict(keys=sorted({name_key(v) for v in spellings}-{''}),legal=sorted({legal_key(v) for v in spellings}-{''}))
        names={};legal_names={};abn_state={}
        for r in conn.execute(text('''SELECT DISTINCT e.abn,e.name_key,e.legal_key,e.state FROM market.current_register_entities e
                WHERE NOT e.is_individual AND e.abn IS NOT NULL AND (e.name_key=ANY(:keys) OR e.legal_key=ANY(:legal))
            UNION SELECT DISTINCT e.abn,n.name_key,n.legal_key,e.state FROM market.register_names n
                JOIN market.current_register_entities e ON e.snapshot_id=n.snapshot_id AND e.record_id=n.record_id
                WHERE NOT e.is_individual AND e.abn IS NOT NULL AND (n.name_key=ANY(:keys) OR n.legal_key=ANY(:legal))'''),wanted):
            if r.name_key:names.setdefault(r.name_key,set()).add(r.abn)
            if r.legal_key:legal_names.setdefault(r.legal_key,set()).add(r.abn)
            if r.state:abn_state[r.abn]=r.state.upper()
        # One scan of the contracts (about a minute on production) gives each supplier's totals and the exact buyer and
        # supplier names AusTender publishes with their ABNs (grouping sets 7, 3 and 4).
        contracts={};parties={};party_legal={};keyset=set(wanted['keys']);legalset=set(wanted['legal'])
        for r in conn.execute(text('''SELECT supplier_abn,supplier,buyer_abn,buyer,count(*) AS contracts,
                sum(original_value) AS original_award_value,GROUPING(supplier,buyer_abn,buyer) AS grouping_set
            FROM market.current_analytical_contracts WHERE supplier_abn IS NOT NULL OR buyer_abn IS NOT NULL
            GROUP BY GROUPING SETS ((supplier_abn),(supplier_abn,supplier),(buyer_abn,buyer))''')).mappings():
            if r['grouping_set']==7:
                if r['supplier_abn']:
                    contracts[r['supplier_abn']]=dict(supplier_abn=r['supplier_abn'],contracts=r['contracts'],
                                                      original_award_value=r['original_award_value'])
                continue
            party,abn=(r['supplier'],r['supplier_abn']) if r['grouping_set']==3 else (r['buyer'],r['buyer_abn'])
            if party and abn and (name_key(party) in keyset or legal_key(party) in legalset):
                parties.setdefault(name_key(party),set()).add(abn);party_legal.setdefault(legal_key(party),set()).add(abn)
        approved={r['document_sha256']:dict(r) for r in conn.execute(text('SELECT * FROM market.current_approved_rap_extractions')).mappings()}
        document_findings={r['record_key']:dict(r) for r in conn.execute(text('SELECT * FROM market.current_rap_document_findings')).mappings()}
        certification=conn.execute(text("SELECT value FROM market.illoura_profile WHERE key='supply_nation_status'")).scalar()
    directory=records
    out=[]
    for row in directory:
        p=row['payload'];start,end=period_range(p['period_as_published'])
        # Legacy manual commitments lack an accountable exact-document approval event.
        # Keep them out of reports; only the reviewed extraction view supplies findings.
        same=[]
        abns,match_basis=rap_candidate_abns(p['organisation'],variants[p['organisation']],names,legal_names,
                                            parties,party_legal,abn_state)
        active=bool(start and start<=as_of<=end)
        renewing=bool(active and (end-as_of).days<=365)
        proposed=[dict(abn=a,**contracts[a]) for a in sorted(abns) if a in contracts]
        points={'rap_type':{'Reflect':5,'Innovate':10,'Stretch':15,'Elevate':20}[p['rap_type']] if active else 0,
                'reviewed_commitments':min(len(same),5)*5 if active else 0,'renewal_window':15 if renewing else 0,
                'candidate_government_supplier':10 if active and proposed else 0}
        extracted=approved.get(p['document_sha256']);extracted_fields=extracted['fields'] if extracted else {}
        finding=document_findings.get(p['record_key']) if not extracted else None
        if finding:extracted_fields=finding['fields']
        certified_required=extracted_fields.get('requires_supply_nation_certified',{}).get('value')
        blocked=(certification.strip().casefold()!='certified') if certified_required=='yes' and certification else None
        points['approved_procurement_target']=10 if active and extracted_fields.get('has_procurement_target',{}).get('value') is True else 0
        out.append(dict(p,lane='private',period_start=start,period_end=end,period_status='within_published_period' if active else 'expired' if end and end<as_of else 'future' if start and start>as_of else 'unknown',
            score=sum(points.values()),score_components=points,candidate_abns=sorted(abns),entity_match_status='candidate_only' if abns else 'unmatched',
            entity_match_basis=match_basis,
            reviewed_commitments=same,candidate_supplier_context=proposed,commitment_count=len(same),
            why_now='Published RAP ends within 12 months' if renewing else 'Page-cited procurement commitment requires follow-up research' if active and same else 'Verify current plan and procurement relevance',
            target_roles='unknown; commitment category review required',delivery_shortfall='unknown',eligibility='unknown; profile and specific requirements need review',
            approved_extraction=extracted_fields,approved_extraction_run_id=str(extracted['id']) if extracted else None,
            approved_extraction_provenance=dict(document_sha256=extracted['document_sha256'],source_url=extracted['source_url'],
                licence=extracted['licence'],pages=extracted['pages'],**extracted['provenance']) if extracted else
                dict(document_sha256=finding['document_sha256'],source_url=finding['source_url'],
                     source='rule_based_document_extraction') if finding else None,
            blocked_until_certified=blocked,
            provenance_snapshot_id=str(row['snapshot_id'])))
    out.sort(key=lambda r:(-r['score'],r['organisation'],r['record_key']))
    for rank,r in enumerate(out,1):r['rank']=rank
    return dict(as_of=as_of,status='draft RAP research; no missed targets inferred',targets=out,
        summary=dict(directory_entries=len(out),privacy_exclusions=max((r['provenance'].get('privacy_partition',{}).get('quarantined',0) for r in records),default=0),
                     malformed_periods=max((r['provenance'].get('privacy_partition',{}).get('malformed_periods',0) for r in records),default=0),
                     cleared_malformed_periods=sum(period_range(r['payload']['period_as_published'])==(None,None) for r in records),
                     reviewed_commitments=sum(len(r['reviewed_commitments']) for r in out),
                     entries_with_same_document_evidence=sum(bool(r['reviewed_commitments']) for r in out),
                     entries_with_candidate_abns=sum(bool(r['candidate_abns']) for r in out)),
        limitations=['Directory coverage is limited to the retained collection date; quarantined privacy exclusions are disclosed in the summary.',
                     'Published RAP commitments are not proof of unspent budget, missed targets, supplier acceptance or eligibility.',
                     'Legal-name matches are proposals; a group RAP may cover several legal entities.',
                     'Legacy findings require exact-document approval; matched own-site RAP documents also supply rule-based findings. Uncleared directory snapshots are excluded.',
                     'Expired and future plans receive no current priority points. Role/category, results and certification requirements remain unassessed.',
                     'Internal research only; source copyright retained and commercial redistribution rights are not established.'])


def build_state(engine,as_of):
    with engine.connect() as conn:
        rows=[dict(r['payload'],provenance_snapshot_id=str(r['snapshot_id'])) for r in conn.execute(text("SELECT * FROM market.current_research WHERE source='state_contracts'")).mappings()]
    if not rows:raise ValueError('No retained state-contract export imported')
    relevant=[dict(r,lane='state',why_now='Historical supplier and category research; verify current procurement',target_roles=r['category_tag'])
              for r in rows if r['category_tag']!='other']
    return dict(as_of=as_of,status='historical retained state contracts; not current market coverage',contracts=relevant,
        summary=dict(rows=len(rows),relevant_rows=len(relevant),states=sorted({r['state'] for r in rows})),
        limitations=['Retained source covers WA financial years 2021-22, 2022-23 and 2023-24 only; other states and recent awards are not covered.',
                     'Rows are source observations, not confirmed unique awards; reference numbers and suppliers may repeat.',
                     'Values do not distinguish original and amended awards; no current addressable-spend estimate is inferred.',
                     'Buyer identities, panel access and supplier entity scope require review. Descriptions and addresses are not imported.'])


def write_rap(report,directory):
    return write_report_files(report,directory,'rap_targets',report['targets'],
        ['rank','organisation','rap_type','period_status','period_end','score','commitment_count','entity_match_status','why_now'],'RAP research targets')


def write_state(report,directory):
    return write_report_files(report,directory,'state_contracts',report['contracts'],
        ['state','agency','award_date','category_tag','supplier','value','source_url'],'Historical state-contract research')
