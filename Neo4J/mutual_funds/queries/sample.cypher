// Sample queries for the mutual fund graph. Copy ONE query at a time, up to its semicolon.
// "USE indiamutualfunds" picks the database, so they work whichever database is selected.
// Part 1 lists everything, ended links too. Part 2 answers simple questions: change the name in quotes.
// "o.to IS NULL" keeps only what is current.

// ---------------------------------------------------------------- Part 1: list everything

// How many nodes of each kind.
USE indiamutualfunds
MATCH (n)
RETURN labels(n)[0] AS kind, count(*) AS total
ORDER BY kind;

// How many links of each kind.
USE indiamutualfunds
MATCH (a)-[r]->(b)
RETURN labels(a)[0] AS from_kind, type(r) AS link, labels(b)[0] AS to_kind, count(*) AS total
ORDER BY link;

// All fund houses.
USE indiamutualfunds
MATCH (h:FundHouse)
RETURN h.name AS fund_house, h.company AS company
ORDER BY fund_house;

// All fund categories, with SEBI's rule.
USE indiamutualfunds
MATCH (c:FundCategory)
RETURN c.name AS category, c.asset_class AS asset_class, c.mandate_rule AS mandate_rule
ORDER BY category;

// All schemes. aum_cr (Rs crore) is filled only for funds whose holdings are loaded.
USE indiamutualfunds
MATCH (s:Scheme)
RETURN s.scheme_id AS scheme_id, s.name AS scheme, s.inception_date AS inception_date,
       s.aum_cr AS aum_cr, s.aum_as_of AS aum_as_of
ORDER BY scheme;

// All plans.
USE indiamutualfunds
MATCH (p:Plan)
RETURN p.amfi_code AS amfi_code, p.name AS name, p.plan AS plan, p.option AS option,
       p.isin AS isin, p.isin_reinvestment AS isin_reinvestment
ORDER BY name;

// All securities that funds hold.
USE indiamutualfunds
MATCH (s:Security)
RETURN s.isin AS isin, s.name AS name, s.asset_type AS asset_type
ORDER BY name;

// All companies that funds hold.
USE indiamutualfunds
MATCH (c:Company)
RETURN c.company_id AS company_id, c.name AS name, c.symbol AS symbol, c.isin AS isin,
       c.listed AS listed
ORDER BY name;

// All business groups. Empty until rows in group_members.csv are marked reviewed=yes.
USE indiamutualfunds
MATCH (g:Group)
RETURN g.name AS business_group
ORDER BY business_group;

// Every scheme with its fund house. first_seen is the day we first saw it, not its launch.
// ended is empty while the scheme is still offered.
USE indiamutualfunds
MATCH (h:FundHouse)-[r:OFFERS]->(s:Scheme)
RETURN h.name AS fund_house, s.name AS scheme, r.from AS first_seen, r.to AS ended,
       r.source AS source
ORDER BY fund_house, scheme;

// Every scheme with its category.
USE indiamutualfunds
MATCH (s:Scheme)-[r:IN_CATEGORY]->(c:FundCategory)
RETURN s.name AS scheme, c.name AS category, r.amfi_label AS amfi_label,
       r.from AS first_seen, r.to AS ended, r.source AS source
ORDER BY scheme;

// Every scheme with its plans.
USE indiamutualfunds
MATCH (s:Scheme)-[r:HAS_PLAN]->(p:Plan)
RETURN s.name AS scheme, p.name AS plan_name, r.from AS first_seen, r.to AS ended,
       r.source AS source
ORDER BY scheme, plan_name;

// Every holding of every loaded fund. market_value is in lakh rupees.
USE indiamutualfunds
MATCH (f:Scheme)-[h:HOLDS]->(s:Security)
RETURN f.name AS fund, s.name AS security, s.isin AS isin, s.asset_type AS asset_type,
       h.as_of AS as_of, h.percent AS percent, h.quantity AS quantity,
       h.market_value AS market_value, h.credit_rating AS credit_rating, h.source AS source
ORDER BY fund, percent DESC;

// Every security with its company.
USE indiamutualfunds
MATCH (s:Security)-[r:ISSUED_BY]->(c:Company)
RETURN s.isin AS isin, s.name AS security, c.name AS company, c.symbol AS symbol,
       r.from AS first_seen, r.source AS source
ORDER BY security;

// Every company in a business group. Empty until rows in group_members.csv are marked reviewed=yes.
USE indiamutualfunds
MATCH (c:Company)-[r:PART_OF]->(g:Group)
RETURN g.name AS business_group, c.symbol AS symbol, c.name AS company, r.from AS first_seen,
       r.to AS ended, r.source AS source
ORDER BY business_group, company;

// Everything about every plan in one table: fund house, scheme, category and plan.
USE indiamutualfunds
MATCH (h:FundHouse)-[:OFFERS]->(s:Scheme)-[:HAS_PLAN]->(p:Plan)
MATCH (s)-[:IN_CATEGORY]->(c:FundCategory)
RETURN h.name AS fund_house, s.name AS scheme, c.name AS category, p.plan AS plan,
       p.option AS option, p.amfi_code AS amfi_code, p.isin AS isin,
       s.inception_date AS inception_date
ORDER BY fund_house, scheme, plan, option;

// ---------------------------------------------------------------- Part 2: simple questions

// All schemes of one fund house.
USE indiamutualfunds
MATCH (h:FundHouse {name: 'HDFC Mutual Fund'})-[o:OFFERS]->(s:Scheme)
WHERE o.to IS NULL
RETURN s.name AS scheme, s.inception_date AS inception_date
ORDER BY scheme;

// All schemes in one category, with their fund house.
USE indiamutualfunds
MATCH (h:FundHouse)-[o:OFFERS]->(s:Scheme)-[k:IN_CATEGORY]->(c:FundCategory {name: 'Small Cap Fund'})
WHERE o.to IS NULL AND k.to IS NULL
RETURN h.name AS fund_house, s.name AS scheme
ORDER BY fund_house, scheme;

// How many schemes each fund house has.
USE indiamutualfunds
MATCH (h:FundHouse)-[o:OFFERS]->(s:Scheme)
WHERE o.to IS NULL
RETURN h.name AS fund_house, count(s) AS schemes
ORDER BY schemes DESC, fund_house;

// Which funds have holdings loaded.
USE indiamutualfunds
MATCH (f:Scheme)-[h:HOLDS]->(s:Security)
RETURN f.name AS fund, h.as_of AS as_of, count(s) AS holdings, f.aum_cr AS aum_cr
ORDER BY fund, as_of;

// Everything one fund holds.
USE indiamutualfunds
MATCH (f:Scheme {name: 'HDFC Small Cap Fund'})-[h:HOLDS]->(s:Security)
RETURN h.as_of AS as_of, s.name AS security, s.asset_type AS asset_type, h.percent AS percent
ORDER BY as_of DESC, percent DESC;

// Which funds hold one stock. Give part of its name, in any letter case.
USE indiamutualfunds
MATCH (f:Scheme)-[h:HOLDS]->(s:Security)
WHERE toLower(s.name) CONTAINS toLower('hdfc bank')
RETURN s.name AS security, f.name AS fund, h.as_of AS as_of, h.percent AS percent
ORDER BY security, as_of DESC, percent DESC;

// How many funds hold each stock, most widely held first.
USE indiamutualfunds
MATCH (f:Scheme)-[:HOLDS]->(s:Security {asset_type: 'Equity'})
RETURN s.name AS stock, count(DISTINCT f) AS funds
ORDER BY funds DESC, stock;

// One fund house as a picture: its schemes and their categories.
USE indiamutualfunds
MATCH path = (:FundHouse {name: 'quant Mutual Fund'})-[:OFFERS]->(:Scheme)-[:IN_CATEGORY]->(:FundCategory)
RETURN path;
