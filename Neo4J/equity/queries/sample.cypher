// Sample queries. Each one was run against the indiamarket database.
// Add one full, verified query here whenever a query is checked.
// Run `:use indiamarket` in Neo4j Browser first.

// Companies and the indexes they belong to (MEMBER_OF links Company -> Index).
MATCH (c:Company)-[r:MEMBER_OF]->(i:Index) RETURN c, r, i LIMIT 50;

// Every index with its number of current members.
MATCH (c:Company)-[r:MEMBER_OF]->(i:Index) WHERE r.`to` IS NULL
RETURN i.name AS index_name, count(c) AS companies ORDER BY companies, index_name;

// One index as a picture: its companies and their sectors. Change the index name as needed.
MATCH (i:Index {name: 'Nifty Midcap Select'})<-[r:MEMBER_OF]-(c:Company)-[s:IN_SECTOR]->(x:Sector)
WHERE r.`to` IS NULL AND s.`to` IS NULL
RETURN i, r, c, s, x;

// Everything known about one company: indices, sector and cap.
MATCH (c:Company {symbol: 'RELIANCE'})-[r:MEMBER_OF|IN_SECTOR|HAS_CAP]->(x) WHERE r.`to` IS NULL
RETURN c, r, x;

// Sector mix of one index.
MATCH (:Index {name: 'Nifty Smallcap 250'})<-[r:MEMBER_OF]-(c:Company)-[s:IN_SECTOR]->(x:Sector)
WHERE r.`to` IS NULL AND s.`to` IS NULL
RETURN x.name AS sector, count(c) AS companies ORDER BY companies DESC, sector;

// Indices, different companies and links in each category.
MATCH (c:Company)-[r:MEMBER_OF]->(i:Index) WHERE r.`to` IS NULL
RETURN i.category AS category, count(DISTINCT i) AS indices,
       count(DISTINCT c) AS companies, count(r) AS links ORDER BY category;

// Companies in the most strategy indices.
MATCH (c:Company)-[r:MEMBER_OF]->(i:Index {category: 'Strategy'}) WHERE r.`to` IS NULL
RETURN c.symbol AS symbol, c.name AS company, count(i) AS strategy_indices
ORDER BY strategy_indices DESC, symbol LIMIT 10;

// Companies in two indices at once.
MATCH (a:Index {name: 'Nifty India Defence'})<-[x:MEMBER_OF]-(c:Company)-[y:MEMBER_OF]->(b:Index {name: 'Nifty500 Momentum 50'})
WHERE x.`to` IS NULL AND y.`to` IS NULL
RETURN c.symbol AS symbol, c.name AS company ORDER BY symbol;

// How much of Nifty Bank is in other sectoral indices.
MATCH (a:Index {name: 'Nifty Bank'})<-[x:MEMBER_OF]-(c:Company)-[y:MEMBER_OF]->(b:Index {category: 'Sectoral'})
WHERE x.`to` IS NULL AND y.`to` IS NULL AND a <> b
RETURN b.name AS other_index, count(c) AS shared ORDER BY shared DESC, other_index;

// Listed companies that are in no index.
MATCH (c:Company {listed: true}) WHERE NOT EXISTS { (c)-[r:MEMBER_OF]->(:Index) WHERE r.`to` IS NULL }
RETURN count(c) AS companies_in_no_index;

// All sectoral indices with their companies, as a picture.
MATCH (c:Company)-[r:MEMBER_OF]->(i:Index {category: 'Sectoral'}) WHERE r.`to` IS NULL
RETURN c, r, i LIMIT 300;

// Top 50 small-cap stocks: members of NSE's Nifty Smallcap 50, with their sector.
MATCH (c:Company)-[r:MEMBER_OF]->(:Index {name: 'Nifty Smallcap 50'}) WHERE r.`to` IS NULL
OPTIONAL MATCH (c)-[s:IN_SECTOR]->(x:Sector) WHERE s.`to` IS NULL
RETURN c.symbol AS symbol, c.name AS company, x.name AS sector ORDER BY symbol;

// Adani group stocks: found by name, plus others listed by hand (not checked against filings).
MATCH (c:Company {listed: true})
WHERE toLower(c.name) CONTAINS 'adani' OR c.symbol IN ['ACC', 'AMBUJACEM', 'NDTV', 'ORIENTCEM', 'SANGHIIND']
OPTIONAL MATCH (c)-[s:IN_SECTOR]->(x:Sector) WHERE s.`to` IS NULL
RETURN c.symbol AS symbol, c.name AS company, x.name AS sector,
       CASE WHEN toLower(c.name) CONTAINS 'adani' THEN 'name' ELSE 'listed by hand' END AS found_by
ORDER BY found_by DESC, symbol;

// Energy sector stocks: oil and gas plus power, with size and whether they are in Nifty Energy.
MATCH (c:Company)-[s:IN_SECTOR]->(x:Sector) WHERE s.`to` IS NULL
  AND x.name IN ['Oil, Gas & Consumable Fuels', 'Power']
OPTIONAL MATCH (c)-[k:HAS_CAP]->(z:Cap) WHERE k.`to` IS NULL
OPTIONAL MATCH (c)-[r:MEMBER_OF]->(e:Index {name: 'Nifty Energy'}) WHERE r.`to` IS NULL
RETURN x.name AS sector, c.symbol AS symbol, c.name AS company, z.name AS size,
       e IS NOT NULL AS in_nifty_energy
ORDER BY sector, symbol;

// Which indices have the most companies in common with Nifty Bank? (similarity = share of all companies in either index that is in both)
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
MATCH (:`Index` {name: 'Nifty 50'})<-[m:MEMBER_OF]-(c:Company)-[r:IN_SECTOR]->(s:Sector)
WHERE m.`to` IS NULL AND r.`to` IS NULL
RETURN s.name AS sector, count(c) AS companies
ORDER BY companies DESC, sector;
