// Sample queries for the company graph. Copy ONE query at a time, up to its semicolon.
// "USE indiamarket" picks the database, so they work whichever database is selected.
// Part 1 lists everything. Part 2 answers questions. Add a query here only after running it.

// ---------------------------------------------------------------- Part 1: list everything

// How many nodes of each kind.
USE indiamarket
MATCH (n)
RETURN labels(n)[0] AS kind, count(*) AS total
ORDER BY kind;

// How many links of each kind.
USE indiamarket
MATCH (a)-[r]->(b)
RETURN labels(a)[0] AS from_kind, type(r) AS link, labels(b)[0] AS to_kind, count(*) AS total
ORDER BY link;

// All companies.
USE indiamarket
MATCH (c:Company)
RETURN c.company_id AS company_id, c.name AS name, c.symbol AS symbol, c.isin AS isin,
       c.listed AS listed
ORDER BY name;

// All indices.
USE indiamarket
MATCH (i:Index)
RETURN i.name AS index_name, i.category AS category
ORDER BY category, index_name;

// All sectors, with the name the trading app uses.
USE indiamarket
MATCH (s:Sector)
RETURN s.name AS sector, s.app_sector AS app_sector
ORDER BY sector;

// All company sizes.
USE indiamarket
MATCH (k:Cap)
RETURN k.name AS size
ORDER BY size;

// All business groups.
USE indiamarket
MATCH (g:Group)
RETURN g.name AS business_group
ORDER BY business_group;

// Every company with its sector. first_seen is the day we first saw it; ended is empty while it holds.
USE indiamarket
MATCH (c:Company)-[r:IN_SECTOR]->(s:Sector)
RETURN c.symbol AS symbol, c.name AS company, s.name AS sector, r.from AS first_seen,
       r.to AS ended, r.source AS source
ORDER BY company;

// Every company with its size.
USE indiamarket
MATCH (c:Company)-[r:HAS_CAP]->(k:Cap)
RETURN c.symbol AS symbol, c.name AS company, k.name AS size, r.from AS first_seen,
       r.to AS ended, r.source AS source
ORDER BY company;

// Every index with its companies: over 12,000 rows. Neo4j Desktop shows the first 5,000 unless you
// raise the limit in its settings. To see one index, put its name in: (i:Index {name: 'Nifty 50'})
USE indiamarket
MATCH (c:Company)-[r:MEMBER_OF]->(i:Index)
RETURN i.name AS index_name, i.category AS category, c.symbol AS symbol, c.name AS company,
       r.from AS first_seen, r.to AS ended, r.source AS source
ORDER BY index_name, company;

// Every company in a business group. Empty until rows in group_members.csv are marked reviewed=yes.
USE indiamarket
MATCH (c:Company)-[r:PART_OF]->(g:Group)
RETURN g.name AS business_group, c.symbol AS symbol, c.name AS company, r.from AS first_seen,
       r.to AS ended, r.source AS source
ORDER BY business_group, company;

// Who owns whom. Empty until rows in ownership.csv are marked reviewed=yes.
USE indiamarket
MATCH (a:Company)-[r:OWNS]->(b:Company)
RETURN a.name AS owner, b.name AS owned, r.as_of AS as_of, r.percent AS percent, r.source AS source
ORDER BY owner, owned, as_of DESC;

// ---------------------------------------------------------------- Part 2: questions

// Companies and the indexes they belong to (MEMBER_OF links Company -> Index).
USE indiamarket
MATCH (c:Company)-[r:MEMBER_OF]->(i:Index) WHERE r.`to` IS NULL
RETURN c, r, i LIMIT 50;

// Every index with its number of current members.
USE indiamarket
MATCH (c:Company)-[r:MEMBER_OF]->(i:Index) WHERE r.`to` IS NULL
RETURN i.name AS index_name, count(c) AS companies ORDER BY companies, index_name;

// One index as a picture: its companies and their sectors. Change the index name as needed.
USE indiamarket
MATCH (i:Index {name: 'Nifty Midcap Select'})<-[r:MEMBER_OF]-(c:Company)-[s:IN_SECTOR]->(x:Sector)
WHERE r.`to` IS NULL AND s.`to` IS NULL
RETURN i, r, c, s, x;

// Everything known about one company: indices, sector and cap.
USE indiamarket
MATCH (c:Company {symbol: 'RELIANCE'})-[r:MEMBER_OF|IN_SECTOR|HAS_CAP]->(x) WHERE r.`to` IS NULL
RETURN c, r, x;

// Sector mix of one index.
USE indiamarket
MATCH (:Index {name: 'Nifty Smallcap 250'})<-[r:MEMBER_OF]-(c:Company)-[s:IN_SECTOR]->(x:Sector)
WHERE r.`to` IS NULL AND s.`to` IS NULL
RETURN x.name AS sector, count(c) AS companies ORDER BY companies DESC, sector;

// Indices, different companies and links in each category.
USE indiamarket
MATCH (c:Company)-[r:MEMBER_OF]->(i:Index) WHERE r.`to` IS NULL
RETURN i.category AS category, count(DISTINCT i) AS indices,
       count(DISTINCT c) AS companies, count(r) AS links ORDER BY category;

// Companies in the most strategy indices.
USE indiamarket
MATCH (c:Company)-[r:MEMBER_OF]->(i:Index {category: 'Strategy'}) WHERE r.`to` IS NULL
RETURN c.symbol AS symbol, c.name AS company, count(i) AS strategy_indices
ORDER BY strategy_indices DESC, symbol LIMIT 10;

// Companies in two indices at once.
USE indiamarket
MATCH (a:Index {name: 'Nifty India Defence'})<-[x:MEMBER_OF]-(c:Company)-[y:MEMBER_OF]->(b:Index {name: 'Nifty500 Momentum 50'})
WHERE x.`to` IS NULL AND y.`to` IS NULL
RETURN c.symbol AS symbol, c.name AS company ORDER BY symbol;

// How much of Nifty Bank is in other sectoral indices.
USE indiamarket
MATCH (a:Index {name: 'Nifty Bank'})<-[x:MEMBER_OF]-(c:Company)-[y:MEMBER_OF]->(b:Index {category: 'Sectoral'})
WHERE x.`to` IS NULL AND y.`to` IS NULL AND a <> b
RETURN b.name AS other_index, count(c) AS shared ORDER BY shared DESC, other_index;

// Listed companies that are in no index.
USE indiamarket
MATCH (c:Company {listed: true}) WHERE NOT EXISTS { (c)-[r:MEMBER_OF]->(:Index) WHERE r.`to` IS NULL }
RETURN count(c) AS companies_in_no_index;

// Sectoral indices with their companies, as a picture. Shows the first 300 links only.
USE indiamarket
MATCH (c:Company)-[r:MEMBER_OF]->(i:Index {category: 'Sectoral'}) WHERE r.`to` IS NULL
RETURN c, r, i LIMIT 300;

// Top 50 small-cap stocks: members of NSE's Nifty Smallcap 50, with their sector.
USE indiamarket
MATCH (c:Company)-[r:MEMBER_OF]->(:Index {name: 'Nifty Smallcap 50'}) WHERE r.`to` IS NULL
OPTIONAL MATCH (c)-[s:IN_SECTOR]->(x:Sector) WHERE s.`to` IS NULL
RETURN c.symbol AS symbol, c.name AS company, x.name AS sector ORDER BY symbol;

// Adani group stocks: found by name, plus others listed by hand (not checked against filings).
USE indiamarket
MATCH (c:Company {listed: true})
WHERE toLower(c.name) CONTAINS 'adani' OR c.symbol IN ['ACC', 'AMBUJACEM', 'NDTV', 'ORIENTCEM', 'SANGHIIND']
OPTIONAL MATCH (c)-[s:IN_SECTOR]->(x:Sector) WHERE s.`to` IS NULL
RETURN c.symbol AS symbol, c.name AS company, x.name AS sector,
       CASE WHEN toLower(c.name) CONTAINS 'adani' THEN 'name' ELSE 'listed by hand' END AS found_by
ORDER BY found_by DESC, symbol;

// Energy sector stocks: oil and gas plus power, with size and whether they are in Nifty Energy.
USE indiamarket
MATCH (c:Company)-[s:IN_SECTOR]->(x:Sector) WHERE s.`to` IS NULL
  AND x.name IN ['Oil, Gas & Consumable Fuels', 'Power']
OPTIONAL MATCH (c)-[k:HAS_CAP]->(z:Cap) WHERE k.`to` IS NULL
OPTIONAL MATCH (c)-[r:MEMBER_OF]->(e:Index {name: 'Nifty Energy'}) WHERE r.`to` IS NULL
RETURN x.name AS sector, c.symbol AS symbol, c.name AS company, z.name AS size,
       e IS NOT NULL AS in_nifty_energy
ORDER BY sector, symbol;

// Which indices have the most companies in common with Nifty Bank? (similarity = share of all companies in either index that is in both)
USE indiamarket
MATCH (a:`Index` {name: 'Nifty Bank'})<-[m:MEMBER_OF]-(c:Company)
WHERE m.`to` IS NULL
WITH a, collect(c) AS members
UNWIND members AS c
MATCH (c)-[n:MEMBER_OF]->(b:`Index`)
WHERE n.`to` IS NULL AND b <> a
WITH b, size(members) AS in_a, count(c) AS in_both
WITH b.name AS other_index, in_both, in_a + COUNT { (b)<-[x:MEMBER_OF]-() WHERE x.`to` IS NULL } - in_both AS in_either
RETURN other_index, in_both, round(100.0 * in_both / in_either, 1) AS similarity_percent
ORDER BY similarity_percent DESC, other_index LIMIT 12;

// How many Nifty 50 companies are in each sector?
USE indiamarket
MATCH (:`Index` {name: 'Nifty 50'})<-[m:MEMBER_OF]-(c:Company)-[r:IN_SECTOR]->(s:Sector)
WHERE m.`to` IS NULL AND r.`to` IS NULL
RETURN s.name AS sector, count(c) AS companies
ORDER BY companies DESC, sector;
