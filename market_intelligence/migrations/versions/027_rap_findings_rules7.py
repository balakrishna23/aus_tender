"""RAP findings with the rules-7 reader (1 Dec 2026 spot check, 30 plans, 66.8% field accuracy before).

Same columns as 026. A number of First Nations businesses to work with is a procurement target (it was only a
supplier-relationship target), and a growth rate ("improve by 2% year on year", target_unit '% growth') is not the
share of spend or of staff that procurement_spend_percent and employment_target_percent report."""
from alembic import op

revision = '027_rap_findings_rules7'
down_revision = '026_rap_documents'


def upgrade():
    op.execute('''
 CREATE OR REPLACE VIEW market.current_rap_document_findings AS
 WITH latest AS (
 SELECT DISTINCT ON (record_key) * FROM market.rap_documents WHERE match_status='matched'
 -- A landing page can yield two matching plans (e.g. 2023-2026 and 2026-2029): prefer the later plan.
 ORDER BY record_key,(SELECT max(y[1]::int) FROM regexp_matches(coalesce(period_detected,''),'((19|20)[0-9]{2})','g') AS y) DESC NULLS LAST,
 extracted_at DESC NULLS LAST,sha256 DESC
 ), findings AS (
 SELECT d.record_key,d.organisation,d.sha256 AS document_sha256,d.source_url,
 coalesce(c.has_procurement_target,false) AS has_procurement_target,
 c.procurement_spend_percent,c.procurement_spend_money,c.supplier_relationships_target,
 coalesce(c.employment_target,false) AS employment_target,c.employment_target_percent,c.employment_target_count,
 coalesce(c.supply_nation_membership,false) AS supply_nation_membership,
 coalesce(c.procurement_strategy,false) AS procurement_strategy,
 p.name AS contact_name,p.title AS contact_title,p.email AS contact_email,p.phone AS contact_phone,
 ceo.name AS ceo_name,coalesce(c.certified_required,false) AS certified_required
 FROM latest d LEFT JOIN LATERAL (
 SELECT bool_or((category='procurement' AND (target_kind<>'none' OR deliverable ~* '(spend|percent|count)'))
                OR (category='supplier_relationships' AND target_kind='count')) AS has_procurement_target,
 max(target_value) FILTER(WHERE category='procurement' AND target_kind='percent' AND coalesce(target_unit,'%')='%') AS procurement_spend_percent,
 max(target_value) FILTER(WHERE category='procurement' AND target_kind='money') AS procurement_spend_money,
 max(target_value) FILTER(WHERE category='supplier_relationships' AND target_kind='count') AS supplier_relationships_target,
 bool_or(category='employment' AND target_kind<>'none') AS employment_target,
 max(target_value) FILTER(WHERE category='employment' AND target_kind='percent' AND coalesce(target_unit,'%')='%') AS employment_target_percent,
 max(target_value) FILTER(WHERE category='employment' AND target_kind='count') AS employment_target_count,
 bool_or(category='supply_nation' AND deliverable ~* '(member|membership)') AS supply_nation_membership,
 bool_or(category='procurement_strategy' OR deliverable ~* 'procurement strategy') AS procurement_strategy,
 bool_or(deliverable ~* '(require|must|only).{0,80}Supply Nation.{0,20}certif') AS certified_required
 FROM market.rap_commitments WHERE document_sha256=d.sha256
 ) c ON true
 LEFT JOIN LATERAL (SELECT * FROM market.rap_people WHERE document_sha256=d.sha256
 AND context IN ('contact','generic_contact') ORDER BY (context='contact') DESC,id LIMIT 1) p ON true
 LEFT JOIN LATERAL (SELECT name FROM market.rap_people WHERE document_sha256=d.sha256 AND context='ceo' ORDER BY id LIMIT 1) ceo ON true
 ) SELECT record_key,organisation,document_sha256,source_url,has_procurement_target,
 procurement_spend_percent,procurement_spend_money,supplier_relationships_target,employment_target,
 employment_target_percent,employment_target_count,supply_nation_membership,procurement_strategy,
 contact_name,contact_title,contact_email,contact_phone,ceo_name,
 jsonb_build_object('has_procurement_target',jsonb_build_object('value',has_procurement_target),
 'employment_target',jsonb_build_object('value',employment_target),
 'requires_supply_nation_certified',jsonb_build_object('value',CASE WHEN certified_required THEN 'yes' ELSE 'unknown' END)) AS fields
 FROM findings;
 ''')


def downgrade():
    raise RuntimeError('Retain document history; use a forward migration')
