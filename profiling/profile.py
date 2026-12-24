"""Stage 0 profiling. Read-only checks on the pinned raw files.

Run: uv run --no-project --python 3.12 --with duckdb python -I profiling/profile.py data/raw
"""
import sys

import duckdb

d = sys.argv[1]
c = duckdb.connect()
for f in ["members", "providers", "medical_claims", "pharmacy_claims", "adherence"]:
    c.execute(
        f"create table {f} as select * from "
        f"read_csv('{d}/{f}.csv', all_varchar=true, header=true, nullstr='')"
    )

NUM = ["billed_amount", "allowed_amount", "paid_amount", "member_deductible", "member_copay",
       "member_coinsurance", "member_oop", "cob_amount", "service_units", "length_of_stay"]
c.execute("create view m as select * replace("
          + ", ".join(f"{x}::decimal(12,2) as {x}" for x in NUM)
          + ", service_date_from::date as service_date_from, service_date_to::date as service_date_to,"
          " adjudication_date::date as adjudication_date), year(service_date_from::date) as yr"
          " from medical_claims")
RX = ["ingredient_cost", "dispensing_fee", "gross_amount_due", "copay_amount", "plan_paid", "dir_fee_amount"]
c.execute("create view p as select * replace("
          + ", ".join(f"{x}::decimal(12,2) as {x}" for x in RX)
          + ", fill_date::date as fill_date, paid_date::date as paid_date, end_date::date as end_date,"
          " days_supply::int as days_supply), year(fill_date::date) as yr from pharmacy_claims")

CHECKS = [
 ("Keys: adherence member+class duplicates", "select count(*) from (select 1 from adherence group by member_id, therapeutic_class having count(*)>1)"),
 ("Orphans: medical, pharmacy, adherence members", "select (select count(*) from m anti join members using(member_id)), (select count(*) from p anti join members using(member_id)), (select count(*) from adherence anti join members using(member_id))"),
 ("NPI match: rendering, billing, billing<>rendering", "select count(*) filter(rendering_npi in (select provider_npi from providers)), count(*) filter(billing_npi in (select provider_npi from providers)), count(*) filter(billing_npi<>rendering_npi), count(*) from m"),
 ("NPI match: prescriber, pharmacy in providers", "select count(*) filter(prescriber_npi in (select provider_npi from providers)), count(*) filter(pharmacy_npi in (select provider_npi from providers)) from p"),
 ("Whitespace-padded values (claim_status, payer_type, specialty)", "select (select count(*) from m where claim_status<>trim(claim_status) or provider_specialty<>trim(provider_specialty)), (select count(*) from members where payer_type<>trim(payer_type))"),
 ("Distinct plan_id per member, medical (min, avg, max)", "select min(n),avg(n),max(n) from (select count(distinct plan_id) n from m group by member_id)"),
 ("Zip first digit by state", "select state, count(distinct left(zip_code,1)) first_digits, count(*) from members group by 1 order by 1"),
 ("Zip: CA members with a real CA zip prefix (90-96)", "select count(*) filter(left(zip_code,2) between '90' and '96'), count(*) from members where state='CA'"),
 ("Enrollment: start range, end range, start after 2021-01-01", "select min(enrollment_start),max(enrollment_start),min(enrollment_end),max(enrollment_end),count(*) filter(enrollment_start>'2021-01-01') from members"),
 ("Service outside enrollment: medical, pharmacy", "select (select count(*) from m join members b using(member_id) where service_date_from<b.enrollment_start::date or service_date_from>b.enrollment_end::date),(select count(*) from p join members b using(member_id) where fill_date<b.enrollment_start::date or fill_date>b.enrollment_end::date)"),
 ("Members with no medical / no pharmacy claim", "select (select count(*) from members anti join m using(member_id)),(select count(*) from members anti join p using(member_id))"),
 ("age vs blank age_band", "select age, count(*) from members where age_band is null group by 1"),
 ("n_chronic_conditions = sum of ccw flags?", "with u as (unpivot (select member_id, columns('ccw_.*') from members) on columns('ccw_.*') into name k value v), s as (select member_id, sum(v::int) n from u group by 1) select count(*) filter(n=n_chronic_conditions::int) equal, count(*) filter(n>n_chronic_conditions::int) flags_higher, count(*) filter(n<n_chronic_conditions::int) flags_lower, count(*) filter(n>=3) three_plus_by_flags, count(*) filter(n_chronic_conditions::int>=3) three_plus_by_column from s join members using(member_id)"),
 ("Male with endometrial cancer / female with prostate condition", "select count(*) filter(sex='M' and ccw_cancer_endometrial='1'), count(*) filter(sex='F' and (ccw_cancer_prostate='1' or ccw_bnign_prostate='1')) from members"),
 ("payer x plan", "select payer_type, plan_type, count(*) from members group by 1,2 order by 1,2"),
 ("payer age range and members", "select payer_type, min(age::int), max(age::int), count(*), count(*) filter(age::int<65) under65 from members group by 1"),
 ("Dates: to<from, adjudication<from, adjudication<to, to in 2024", "select count(*) filter(service_date_to<service_date_from), count(*) filter(adjudication_date<service_date_from), count(*) filter(adjudication_date<service_date_to), count(*) filter(service_date_to>='2024-01-01') from m"),
 ("Adjudication days min/avg/max; LOS = to-from?", "select min(adjudication_date-service_date_from),avg(adjudication_date-service_date_from),max(adjudication_date-service_date_from),count(*) filter(length_of_stay<>service_date_to-service_date_from) from m"),
 ("Status x money", "select claim_status, count(*), sum(billed_amount), sum(allowed_amount), sum(paid_amount), sum(member_oop), count(*) filter(paid_amount>0) paid_pos, count(*) filter(denial_code_carc is not null) has_code from m group by 1 order by 1"),
 ("Year x status", "select yr, claim_status, count(*), sum(paid_amount) from m group by 1,2 order by 1,2"),
 ("Money rules: paid>allowed, allowed>billed, oop>allowed, oop<>ded+copay+coins", "select count(*) filter(paid_amount>allowed_amount), count(*) filter(allowed_amount>billed_amount), count(*) filter(member_oop>allowed_amount), count(*) filter(abs(member_oop-member_deductible-member_copay-member_coinsurance)>0.02) from m"),
 ("paid+oop<>allowed by status; with COB", "select claim_status, count(*) filter(abs(paid_amount+member_oop-allowed_amount)>0.02), count(*) filter(abs(paid_amount+member_oop+cob_amount-allowed_amount)>0.02), count(*) filter(abs(paid_amount-greatest(allowed_amount-member_oop,0))<=0.02) paid_is_floor, count(*) filter(abs(paid_amount-greatest(allowed_amount-member_oop-cob_amount,0))<=0.02) paid_is_floor_cob, count(*) from m group by 1"),
 ("oop>allowed by status, excess dollars", "select claim_status, count(*), sum(member_oop-allowed_amount) from m where member_oop>allowed_amount group by 1"),
 ("Claim type x POS", "select claim_type, place_of_service, pos_description, count(*), count(*) filter(er_flag='1') er, avg(length_of_stay) los from m group by 1,2,3 order by 1,4 desc"),
 ("claim_type vs DRG and LOS", "select claim_type, count(*) filter(drg_code is not null) drg, count(*) filter(length_of_stay>0) los_pos, count(*) from m group by 1"),
 ("er_flag vs POS 23", "select er_flag, place_of_service='23' pos23, count(*) from m group by 1,2"),
 ("ER claims by claim_status", "select claim_status, count(*) from m where er_flag='1' group by 1"),
 ("ER and IP: claims, distinct member+date", "select 'ER',count(*),count(distinct (member_id,service_date_from)) from m where er_flag='1' union all select 'IP',count(*),count(distinct (member_id,service_date_from)) from m where claim_type='Institutional-IP'"),
 ("IP stays overlapping another IP stay of same member", "select count(distinct a.claim_id) from m a join m b on a.member_id=b.member_id and a.claim_id<>b.claim_id and a.claim_type='Institutional-IP' and b.claim_type='Institutional-IP' and a.service_date_from<=b.service_date_to and b.service_date_from<=a.service_date_to"),
 ("readmission flag by claim type", "select claim_type, count(*) filter(readmission_flag_30d='1') from m group by 1"),
 ("auth flag x auth_number present; denial rate by auth", "select auth_required_flag, count(auth_number), count(*), avg((claim_status='Denied')::int) filter(claim_status<>'Pended') from m group by 1"),
 ("Provider vs claim: network differs, specialty differs", "select count(*) filter(m.network_status<>v.network_status), count(*) filter(m.provider_specialty<>v.specialty) from m join providers v on rendering_npi=provider_npi"),
 ("Provider state = member state", "select avg((v.state=b.state)::int) from m join providers v on rendering_npi=provider_npi join members b using(member_id)"),
 ("specialty x taxonomy x type", "select specialty, count(*) providers, count(distinct nucc_taxonomy) tax, string_agg(distinct nucc_taxonomy, ',') , string_agg(distinct provider_type, ',') from providers group by 1 order by 1"),
 ("Specialty: decided claims, denied, rate, providers", "select provider_specialty, count(*) filter(claim_status<>'Pended') n, count(*) filter(claim_status='Denied') d, round(100.0*d/n,1) rate, count(distinct rendering_npi) from m group by 1 order by 4 desc"),
 ("Payer x network: decided claims, denied, rate, members", "select payer_type, m.network_status, count(*) filter(claim_status<>'Pended') n, count(*) filter(claim_status='Denied') d, round(100.0*d/n,1), count(distinct member_id) from m join members using(member_id) group by 1,2 order by 1,2"),
 ("ICD/CPT: chi2 / df for independence (about 1 = unrelated)", "with o as (select primary_icd10_cm i, cpt_code c, count(*) n from m group by 1,2), i as (select primary_icd10_cm i, count(*) n from m group by 1), k as (select cpt_code c, count(*) n from m group by 1), t as (select count(*) n from m) select sum((coalesce(o.n,0)-i.n*k.n/t.n)^2/(i.n*k.n/t.n))/((count(distinct i.i)-1)*(count(distinct k.c)-1)) from i cross join k cross join t left join o on o.i=i.i and o.c=k.c"),
 ("ICD Z23 with surgical CPT", "select cpt_code, cpt_category, count(*) from m where primary_icd10_cm='Z23' group by 1,2 order by 3 desc limit 5"),
 ("Fraud rate by payer (random?)", "select payer_type, avg(fraud_label::int) from m join members using(member_id) group by 1"),
 ("Fraud pattern x CPT category", "select fraud_pattern_type, cpt_category, count(*) from m where fraud_label='1' group by 1,2 order by 1,2"),
 ("Fraud: average billed", "select fraud_label, avg(billed_amount), median(billed_amount), avg((claim_status='Denied')::int) from m group by 1"),
 ("high_cost_flag threshold on billed / allowed / paid", "select high_cost_flag, min(billed_amount),max(billed_amount),min(allowed_amount),max(allowed_amount),min(paid_amount),max(paid_amount) from m group by 1"),
 ("Exact-duplicate medical claims ignoring id", "select count(*) from (select 1 from m group by member_id,service_date_from,rendering_npi,cpt_code having count(*)>1)"),
 ("dx2 null, billed>0", "select count(*) filter(dx2 is null), count(*) filter(billed_amount<=0) from m"),
 ("RX: gross = ingredient+fee; plan_paid = gross-copay; plan_paid = gross-copay-dir (floor 0)", "select count(*) filter(abs(gross_amount_due-ingredient_cost-dispensing_fee)<=0.02), count(*) filter(abs(plan_paid-(gross_amount_due-copay_amount))<=0.02), count(*) filter(abs(plan_paid-greatest(gross_amount_due-copay_amount-dir_fee_amount,0))<=0.02), count(*) from p"),
 ("RX: copay>gross, plan_paid=0, DIR total, plan_paid total, gross, copay", "select count(*) filter(copay_amount>gross_amount_due), count(*) filter(plan_paid=0), sum(dir_fee_amount), sum(plan_paid), sum(gross_amount_due), sum(copay_amount) from p"),
 ("RX: end_date - fill_date - days_supply", "select end_date-fill_date-days_supply, count(*) from p group by 1"),
 ("RX: paid before fill; paid in 2024", "select count(*) filter(paid_date<fill_date), count(*) filter(paid_date>='2024-01-01') from p"),
 ("RX: by year", "select yr, count(*), sum(plan_paid), sum(plan_paid+dir_fee_amount), count(distinct member_id) from p group by 1 order by 1"),
 ("RX: specialty share", "select specialty_rx_flag, count(*), sum(plan_paid) from p group by 1"),
 ("NDC, revenue, length and leading zeros", "select (select count(*) from p where ndc_11 like '0%'),(select count(*) from p where length(ndc_11)<>11),(select count(*) from m where revenue_code like '0%')"),
 ("PDC = total_days/1095 or /1096; PDC=MPR; days match fills", "select count(*) filter(abs(pdc::double-total_days_supply::double/1096)<0.0001),count(*) filter(abs(pdc::double-total_days_supply::double/1095)<0.0001),count(*) filter(pdc=mpr),count(*) from adherence"),
 ("Adherence rows vs pharmacy member+class; day total mismatch", "with x as (select member_id,therapeutic_class,sum(days_supply) s,count(*) n from p group by 1,2) select (select count(*) from x), count(*) filter(x.s<>a.total_days_supply::int), count(*) filter(x.n<>a.n_fills::int) from adherence a join x using(member_id,therapeutic_class)"),
 ("Cost by year (medical paid by claim type)", "select yr, claim_type, count(*), sum(paid_amount), avg(paid_amount) from m group by 1,2 order by 2,1"),
 ("Denied by year", "select yr, count(*) filter(claim_status='Denied') d, count(*) filter(claim_status<>'Pended') n, round(100.0*d/n,2) from m group by 1 order by 1"),
 ("Top denial codes: count, billed", "select denial_code_carc, count(*), sum(billed_amount) from m where claim_status='Denied' group by 1 order by 2 desc"),
 ("Members by payer x year in claims", "select payer_type, yr, count(distinct member_id) from m join members using(member_id) group by 1,2 order by 1,2"),
 ("Denial rate by specialty: chi2, df (chi2 near df = differences look like chance)", "with g as (select provider_specialty g, count(*) n, count(*) filter(claim_status='Denied') d from m  where claim_status<>'Pended' group by 1), t as (select sum(d)/sum(n) r from g) select round(sum((d-n*r)^2/(n*r*(1-r))),1) chi2, count(*)-1 df from g, t"),
 ("Denial rate by payer x network: chi2, df (chi2 near df = differences look like chance)", "with g as (select payer_type||m.network_status g, count(*) n, count(*) filter(claim_status='Denied') d from m join members using(member_id) where claim_status<>'Pended' group by 1), t as (select sum(d)/sum(n) r from g) select round(sum((d-n*r)^2/(n*r*(1-r))),1) chi2, count(*)-1 df from g, t"),
 ("Denial rate by payer: chi2, df (chi2 near df = differences look like chance)", "with g as (select payer_type g, count(*) n, count(*) filter(claim_status='Denied') d from m join members using(member_id) where claim_status<>'Pended' group by 1), t as (select sum(d)/sum(n) r from g) select round(sum((d-n*r)^2/(n*r*(1-r))),1) chi2, count(*)-1 df from g, t"),
 ("Denial rate by network: chi2, df (chi2 near df = differences look like chance)", "with g as (select network_status g, count(*) n, count(*) filter(claim_status='Denied') d from m  where claim_status<>'Pended' group by 1), t as (select sum(d)/sum(n) r from g) select round(sum((d-n*r)^2/(n*r*(1-r))),1) chi2, count(*)-1 df from g, t"),
 ("Denial rate by year: chi2, df (chi2 near df = differences look like chance)", "with g as (select yr g, count(*) n, count(*) filter(claim_status='Denied') d from m  where claim_status<>'Pended' group by 1), t as (select sum(d)/sum(n) r from g) select round(sum((d-n*r)^2/(n*r*(1-r))),1) chi2, count(*)-1 df from g, t"),
 ("Total cost share, members with 3+ conditions: by column, by flags", "with cost as (select member_id, sum(x) x from (select member_id, paid_amount x from m union all select member_id, plan_paid from p) group by 1), u as (unpivot (select member_id, columns('ccw_.*') from members) on columns('ccw_.*') into name k value v), s as (select member_id, sum(v::int) n from u group by 1) select round(100*sum(x) filter(n_chronic_conditions::int>=3)/sum(x),1), round(100*sum(x) filter(n>=3)/sum(x),1), sum(x) from cost join members using(member_id) join s using(member_id)"),
 ("Total cost including / excluding Pended paid", "select sum(paid_amount), sum(paid_amount) filter(claim_status<>'Pended') from m"),
 ("CO-15 (authorization) denials by auth_required_flag", "select auth_required_flag, count(*) from m where denial_code_carc='CO-15' group by 1"),
 ("CO-18 (duplicate) denials with a same member+date+CPT twin", "select count(*) from m a where denial_code_carc='CO-18' and exists(select 1 from m b where b.member_id=a.member_id and b.cpt_code=a.cpt_code and b.service_date_from=a.service_date_from and b.claim_id<>a.claim_id)"),
 ("Column always constant or empty (medical)", "select count(dx3), count(dx4), count(dx5), count(modifier1), count(modifier2), count(auth_number), count(denial_reason_desc) from m"),
]
for name, sql in CHECKS:
    print(f"\n## {name}")
    try:
        r = c.execute(sql)
    except duckdb.Error as e:
        print("    CHECK FAILED TO RUN:", e)
        continue
    cols = [x[0] for x in r.description]
    if not all("(" in x for x in cols):
        print("   ", [x[:32] for x in cols])
    for row in r.fetchall():
        print("   ", *[f"{v:.4f}" if isinstance(v, float) else v for v in row], sep=" | ")
